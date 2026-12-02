import json
import re
from collections import Counter
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

import httpx

from .archive import ARCHIVE_SOURCE, RankedRepo
from .brief import Window, read_source, utc_text
from .collection_diagnostics import collection_progress
from .collection_http import Budget, CollectionError, fetch
from .github_history import RecentGitHub, repository_url


MAX_REPOS = 30
TARGET_REPOS = 5
TECH_LANGUAGES = frozenset({
    "assembly", "c", "c#", "c++", "clojure", "crystal", "cuda", "dart", "elixir", "erlang",
    "f#", "go", "haskell", "java", "javascript", "julia", "kotlin", "lua", "nim", "ocaml",
    "objective-c", "perl", "php", "powershell", "python", "r", "ruby", "rust", "scala",
    "shell", "swift", "typescript", "zig",
})
TECH_TERMS = re.compile(
    r"\b(?:ai|llms?|machine.learning|deep.learning|inference|software|programming|compiler|"
    r"framework|developer.tools?|cli|api|sdk|devops|database|docker|kubernetes|neural.network|"
    r"language.model|coding.agent|self.hosted|open.source.tools?)\b",
    re.IGNORECASE,
)


def quota_delay(status: int, headers: httpx.Headers, body: bytes) -> float | None:
    if status not in (403, 429):
        return None
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(1, int(retry_after))
        except ValueError:
            try:
                reset = parsedate_to_datetime(retry_after)
                return max(1, (reset - datetime.now(UTC)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    if headers.get("X-RateLimit-Remaining") == "0":
        try:
            return max(1, int(headers["X-RateLimit-Reset"]) - datetime.now(UTC).timestamp() + 1)
        except (KeyError, ValueError, OverflowError):
            return 60
    if status == 429 or b"rate limit" in body.lower():
        return 60
    return None


def fetch_metadata(client, url, budget, headers, before_send=None):
    for _ in range(5):
        status, response_headers, body = fetch(client, url, budget, max_bytes=1024**2, headers=headers,
                                               before_send=before_send)
        if status not in (301, 302, 307, 308):
            return status, response_headers, body
        location = response_headers.get("Location")
        if not location:
            break
        try:
            target = httpx.URL(url).join(location)
        except (httpx.InvalidURL, ValueError):
            break
        if (target.scheme != "https" or target.host != "api.github.com" or
                target.port not in (None, 443) or target.userinfo):
            break
        url = str(target)
    return status, response_headers, body


def fetch_repository(client, repo: RankedRepo, budget: Budget, headers: dict,
                     before_send=None) -> tuple[str, dict | None]:
    slug = "/".join(quote(part, safe="") for part in repo.repo_name.split("/"))
    url = f"https://api.github.com/repos/{slug}"
    for attempt in range(3):
        try:
            status, response_headers, body = fetch_metadata(client, url, budget, headers, before_send)
        except CollectionError as error:
            if error.collection_code == "collection_budget":
                raise
            if attempt < 2 and budget.wait(2 ** (attempt + 1)):
                continue
            return f"request_{error}", None
        if status == 401:
            raise CollectionError("GitHub REST 鉴权失败（HTTP 401）", code="github_auth")
        delay = quota_delay(status, response_headers, body)
        if delay is not None:
            if attempt < 2 and budget.wait(delay):
                continue
            raise CollectionError(f"GitHub REST 限流（HTTP {status}，服务要求等待约 {round(delay)} 秒）",
                                  code="github_rate_limit")
        if status >= 500 and attempt < 2 and budget.wait(2 ** (attempt + 1)):
            continue
        if status != 200:
            return f"http_{status}", None
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return "invalid_json", None
        if not isinstance(data, dict) or type(data.get("id")) is not int:
            return "invalid_metadata", None
        if data["id"] != repo.repo_id:
            return "repo_id_mismatch", None
        return "ok", data
    raise AssertionError("metadata retry loop exhausted")


def candidate_for_repo(repo: RankedRepo, data: dict, window: Window) -> dict | None:
    title = data.get("full_name")
    description = data.get("description")
    language = data.get("language")
    topics = data.get("topics", [])
    if not isinstance(topics, list) or any(not isinstance(topic, str) for topic in topics):
        raise ValueError("仓库主题无效")
    if not isinstance(title, str) or not title.strip() or (language is not None and not isinstance(language, str)):
        raise ValueError("仓库元数据不完整")
    if data.get("private") or data.get("disabled") or not isinstance(description, str) or not description.strip():
        return None
    topics = sorted(set(topics))
    evidence = " ".join([description, *topics])
    if (language or "").casefold() not in TECH_LANGUAGES and TECH_TERMS.search(evidence) is None:
        return None
    source = read_source({"name": "GitHub", "url": data.get("html_url")}, "repository")
    if urlsplit(source.url).hostname != "github.com":
        raise ValueError("非 GitHub 仓库链接")
    return {
        "id": f"github:{repo.repo_id}",
        "category": "github",
        "title": title,
        "repo_id": repo.repo_id,
        "name": title,
        "description": description,
        "language": language,
        "topics": topics,
        "stars_count": repo.stars_count,
        "stars_source": {
            "name": "GH Archive",
            "url": ARCHIVE_SOURCE,
            "window_start_utc": utc_text(window.start),
            "window_end_utc": utc_text(window.end),
        },
        "sources": [{"name": source.name, "url": source.url}],
    }


def github_headers(token):
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def collect_repositories(
    client: httpx.Client, ranked: list[RankedRepo], window: Window, budget: Budget, token: str | None,
    *, history: RecentGitHub = RecentGitHub(),
) -> tuple[list[dict], dict]:
    headers = github_headers(token)
    candidates = []
    outcomes: Counter[str] = Counter()
    pending = ranked[:MAX_REPOS]
    dedup = {"version": 1, "editions": list(history.editions), "excluded_id": 0, "excluded_link": 0,
             "rest_requests": 0, "candidate_count": 0, "unscanned": len(pending)}

    def requested():
        dedup["rest_requests"] += 1

    collection_progress(total=len(pending), processed=0, dedup=dict(dedup))
    for index, repo in enumerate(pending, 1):
        budget.timeout(15)
        completed = False
        try:
            if repo.repo_id in history.ids:
                dedup["excluded_id"] += 1
                completed = True
                continue
            collection_progress(attempted=index)
            outcome, data = fetch_repository(client, repo, budget, headers, requested)
            completed = True
            outcomes[outcome] += 1
            if data is None:
                continue
            url = data.get("html_url")
            if isinstance(url, str) and repository_url(url) in history.legacy_links:
                dedup["excluded_link"] += 1
                continue
            try:
                candidate = candidate_for_repo(repo, data, window)
            except ValueError:
                outcomes["ok"] -= 1
                outcomes["invalid_metadata"] += 1
                continue
            if candidate is not None:
                candidates.append(candidate)
        finally:
            dedup.update(candidate_count=len(candidates), unscanned=len(pending) - index)
            collection_progress(processed=index if completed else index - 1, dedup=dict(dedup))
        if len(candidates) == TARGET_REPOS:
            break
    if dedup["rest_requests"] and not any(outcomes[key] for key in ("ok", "http_404", "http_410", "repo_id_mismatch")):
        reasons = ", ".join(f"{status}={count}" for status, count in sorted(outcomes.items()) if count)
        raise CollectionError(f"GitHub REST 元数据整体不可用（{reasons}）", code="github_unavailable")
    if pending and dedup["excluded_id"] + dedup["excluded_link"] == len(pending):
        dedup["result"] = "all_recent"
    else:
        dedup["result"] = "filled" if len(candidates) == TARGET_REPOS else "insufficient"
    collection_progress(dedup=dict(dedup))
    return candidates, {
        "status": "ok" if candidates else "empty",
        "ranked_repositories": len(ranked),
        "queried_repositories": sum(outcomes.values()),
        "lookup_outcomes": {key: count for key, count in sorted(outcomes.items()) if count},
        "eligible_candidates": len(candidates),
        "dedup": dedup,
        "note": "查询范围内符合条件且有可用元数据的仓库不足 3 个" if len(candidates) < 3 else None,
    }
