import re
from dataclasses import dataclass
from urllib.parse import urlsplit


CONFLICT = "github_recent_conflict"
UNAVAILABLE = "github_history_unavailable"


class GitHubHistoryConflict(ValueError):
    stage_code = CONFLICT

    def __init__(self):
        super().__init__("GitHub 入选项目已在近期刊出，请重新采集并制作新稿。")


class GitHubHistoryUnavailable(ValueError):
    stage_code = UNAVAILABLE

    def __init__(self):
        super().__init__("近期已刊 GitHub 项目读取失败，请检查正式数据库后重试。")


def repository_id(key):
    match = re.fullmatch(r"github:([0-9]{1,19})", key) if isinstance(key, str) else None
    return (int(match[1]) or None) if match else None


def repository_url(url):
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f]", url):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.port) not in {("https", None), ("https", 443), ("http", None), ("http", 80)}:
            return None
        if parsed.hostname != "github.com" or parsed.username is not None:
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/?", parsed.path)
    if match and match[2] not in {".", ".."}:
        return f"{match[1]}/{match[2]}".lower()
    return None


@dataclass(frozen=True)
class RecentGitHub:
    editions: tuple[str, ...] = ()
    ids: frozenset[int] = frozenset()
    legacy_links: frozenset[str] = frozenset()

    def matches(self, key, links):
        return repository_id(key) in self.ids or any(
            repository_url(link) in self.legacy_links for link in links
        )

    def includes_draft(self, items):
        return any(self.matches(item.dedupe_key, (source.url for source in item.sources))
                   for item in items if item.section == "github")

    def includes_stored(self, items):
        return any(self.matches(item["dedupe_key"], (source["url"] for source in item["sources"]))
                   for item in items if item["section"] == "github")

    def includes_candidates(self, edition):
        return any(self.matches(row["id"], (source["url"] for source in row["sources"]))
                   for row in edition.candidates["github"].values())
