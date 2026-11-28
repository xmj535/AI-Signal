import gzip
import json
import subprocess
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from .brief import Window
from .collection_diagnostics import COLLECTION_ERRORS, collection_progress
from .collection_http import Budget, CollectionError


ARCHIVE_ROOT = "https://data.gharchive.org"
ARCHIVE_SOURCE = "https://www.gharchive.org/"
MAX_ARCHIVE_BYTES = 64 * 1024**2
MAX_LINE_BYTES = 16 * 1024**2
MAX_EXPANDED_BYTES = 512 * 1024**2
RETRY_DELAYS = (5, 15, 45, 90, 180)


@dataclass(frozen=True)
class StarEvent:
    event_id: str
    repo_id: int
    repo_name: str
    created_at: datetime


@dataclass(frozen=True)
class RankedRepo:
    repo_id: int
    repo_name: str
    stars_count: int


@dataclass(frozen=True)
class HourResult:
    events: list[StarEvent]
    downloaded_bytes: int
    error: str | None = None


def archive_hours(window: Window) -> list[str]:
    hour = window.start.replace(minute=0, second=0, microsecond=0)
    hours = []
    while hour < window.end:
        hours.append(f"{hour:%Y-%m-%d}-{hour.hour}")
        hour += timedelta(hours=1)
    return hours


def download_archive(url: str, destination: Path, timeout: float) -> None:
    try:
        result = subprocess.run(
            [
                "curl", "-q", "--silent", "--fail", "--location", "--max-redirs", "3",
                "--proto", "=https", "--proto-redir", "=https",
                "--connect-timeout", str(min(8, timeout)), "--max-time", str(timeout),
                "--max-filesize", str(MAX_ARCHIVE_BYTES), "--output", str(destination),
                "--write-out", "%{http_code}", url,
            ],
            capture_output=True, text=True, timeout=timeout + 2,
        )
    except FileNotFoundError as error:
        raise CollectionError("找不到 curl") from error
    except subprocess.TimeoutExpired as error:
        raise CollectionError("curl 下载超时", code="archive_timeout") from error
    if result.returncode == 28:
        # An HTTP status can already be available when the body transfer times out.
        raise CollectionError("curl 下载超时（退出码 28）", code="archive_timeout")
    if result.returncode:
        code = result.stdout.strip()
        if len(code) == 3 and code.isdigit() and code != "000":
            raise CollectionError(f"HTTP {code}（curl {result.returncode}）",
                                  code="archive_missing" if code in {"404", "410"} else "archive_download")
        raise CollectionError(f"curl 下载失败（退出码 {result.returncode}）",
                              code="archive_download")


def required_event_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少必要的事件文本字段")
    return value


def invalid_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量 {value}")


def star_event(raw: object, window: Window) -> StarEvent | None:
    if not isinstance(raw, dict):
        raise ValueError("事件必须是 JSON 对象")
    if required_event_text(raw.get("type")) != "WatchEvent":
        return None
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("WatchEvent 缺少 payload")
    if required_event_text(payload.get("action")) != "started":
        return None
    event_id = required_event_text(raw.get("id"))
    created = datetime.fromisoformat(required_event_text(raw.get("created_at")))
    if created.utcoffset() is None:
        raise ValueError("WatchEvent 时间缺少时区")
    repo = raw.get("repo")
    if not isinstance(repo, dict) or type(repo.get("id")) is not int or repo["id"] <= 0:
        raise ValueError("WatchEvent 缺少有效的仓库 ID")
    name = required_event_text(repo.get("name"))
    components = name.split("/")
    if len(components) != 2 or any(not part or part in {".", ".."} for part in components):
        raise ValueError("WatchEvent 缺少有效的仓库名")
    if window.start <= created < window.end:
        return StarEvent(event_id, repo["id"], name, created.astimezone(UTC))
    return None


def read_hour(path: Path, window: Window, budget: Budget) -> list[StarEvent]:
    events = []
    expanded = 0
    line_number = 0
    with gzip.open(path, "rb") as stream:
        while line := stream.readline(MAX_LINE_BYTES + 1):
            line_number += 1
            expanded += len(line)
            if len(line) > MAX_LINE_BYTES or expanded > MAX_EXPANDED_BYTES:
                raise CollectionError("解压后超过大小上限")
            if line_number % 512 == 0:
                budget.timeout(60)
            try:
                value = json.loads(line.decode("utf-8"), parse_constant=invalid_json_constant)
                event = star_event(value, window)
            except (ValueError, OverflowError, RecursionError) as error:
                raise CollectionError(f"第 {line_number} 行 JSON 或事件字段无效（{type(error).__name__}）",
                                      code="archive_event_invalid") from error
            if event is not None:
                events.append(event)
    if line_number == 0:
        raise CollectionError("小时档案没有事件记录")
    budget.timeout(1)
    return events


def attempt_hour(hour, directory, window, budget, download) -> HourResult:
    with NamedTemporaryFile(dir=directory, prefix=f"{hour}-", suffix=".gz", delete=False) as temp:
        path = Path(temp.name)
    try:
        failure = "archive_download"
        try:
            download(f"{ARCHIVE_ROOT}/{hour}.json.gz", path, budget.timeout(60))
            failure = "archive_invalid"
            size = path.stat().st_size
            if not 0 < size <= MAX_ARCHIVE_BYTES:
                raise CollectionError("压缩档案大小无效")
            return HourResult(read_hour(path, window, budget), size)
        except (CollectionError, OSError, EOFError, zlib.error) as error:
            size = path.stat().st_size
            return HourResult([], size, getattr(error, "collection_code", None) or failure)
    finally:
        path.unlink(missing_ok=True)


def rank_events(hours: list[list[StarEvent]]) -> tuple[list[RankedRepo], int]:
    seen: set[str] = set()
    counts: Counter[int] = Counter()
    latest_name: dict[int, tuple[datetime, str]] = {}
    for events in hours:
        for event in events:
            if event.event_id in seen:
                continue
            seen.add(event.event_id)
            counts[event.repo_id] += 1
            observed = (event.created_at, event.repo_name)
            latest_name[event.repo_id] = max(latest_name.get(event.repo_id, observed), observed)
    ranked = sorted(counts, key=lambda repo_id: (-counts[repo_id], repo_id))
    return [RankedRepo(repo_id, latest_name[repo_id][1], counts[repo_id]) for repo_id in ranked], len(seen)


def collect_archives(
    window: Window,
    directory: Path,
    budget: Budget,
    *,
    download=download_archive,
    retry_delays=RETRY_DELAYS,
) -> tuple[list[RankedRepo], dict]:
    hours = archive_hours(window)
    validated = {}
    errors = {}
    tries = Counter()
    recovered = {}
    attempts = compressed_bytes = downloaded_bytes = 0
    pending = hours
    budget_exhausted = False

    def progress():
        collection_progress(expected_hours=len(hours), validated_hours=len(validated), attempts=attempts,
                            failed_hours=[{"hour": hour, "attempts": tries[hour], "error": errors[hour]}
                                          for hour in hours if hour in errors],
                            recovered_hours=[{"hour": hour, "attempts": tries[hour], "error": recovered[hour]}
                                             for hour in hours if hour in recovered])

    progress()
    with ThreadPoolExecutor(max_workers=2) as executor:
        for delay in (0, *retry_delays):
            if not pending:
                break
            if not budget.wait(delay):
                budget_exhausted = True
                break
            results = executor.map(
                lambda hour: attempt_hour(hour, directory, window, budget, download), pending
            )
            for hour, result in zip(pending, results, strict=True):
                attempts += 1
                tries[hour] += 1
                downloaded_bytes += result.downloaded_bytes
                if result.error:
                    errors[hour] = result.error
                else:
                    if hour in errors:
                        recovered[hour] = errors.pop(hour)
                    compressed_bytes += result.downloaded_bytes
                    validated[hour] = result.events
                progress()
            pending = [hour for hour in pending if hour not in validated]
    if pending:
        code = "collection_budget" if budget_exhausted else errors.get(pending[0], "collection_budget")
        for hour in pending:
            errors.setdefault(hour, "collection_budget")
        progress()
        reasons = "; ".join(f"{hour} UTC（{COLLECTION_ERRORS[errors[hour]]}）" for hour in pending)
        raise CollectionError(
            f"GitHub 小时档案已验证 {len(validated)}/{len(hours)}，"
            f"下载 {downloaded_bytes} 字节，未通过的小时：{reasons}", code=code,
        )
    ranked, unique_count = rank_events([validated[hour] for hour in hours])
    return ranked, {
        "source": {"name": "GH Archive", "url": ARCHIVE_SOURCE},
        "expected_hours": len(hours),
        "validated_hours": len(validated),
        "unique_star_events": unique_count,
        "compressed_bytes": compressed_bytes,
        "downloaded_bytes": downloaded_bytes,
        "attempts": attempts,
    }
