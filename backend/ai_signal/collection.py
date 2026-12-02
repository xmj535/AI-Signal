import json
import shutil
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx

from .archive import collect_archives
from .brief import Window, utc_text
from .collection_diagnostics import COLLECTION_ERRORS, CollectionDiagnostics
from .collection_http import Budget, CollectionError
from .file_output import write_text_atomically
from .github_collection import collect_repositories
from .github_history import UNAVAILABLE, GitHubHistoryUnavailable
from .news_collection import NEWS_CONFIG, collect_news
from .credentials import CredentialStorageError, contains_secret
from .feed_http import fetch_feed


def collect(edition_date: date, output: Path, *, settings) -> None:
    started = monotonic()
    diagnostics = CollectionDiagnostics()
    budget = Budget()
    window = Window.for_date(edition_date)
    if window.end > datetime.now(UTC):
        raise CollectionError("该期北京时间 08:00 截止点尚未到达")
    if output.resolve() == NEWS_CONFIG.resolve():
        raise CollectionError("候选输出路径必须与订阅源配置分开")
    print(f"采集 {edition_date.isoformat()} 期 [{utc_text(window.start)}, {utc_text(window.end)})", flush=True)
    try:
        history = settings.github_history(edition_date.isoformat())
    except (GitHubHistoryUnavailable, OSError, sqlite3.Error) as error:
        with diagnostics.step("github_rest", UNAVAILABLE):
            raise CollectionError(COLLECTION_ERRORS[UNAVAILABLE], code=UNAVAILABLE) from error
    try:
        sources, github_token = settings.collection()
    except CredentialStorageError:
        with diagnostics.step("github_rest", "github_credential_storage"):
            raise CollectionError("GitHub 凭据存储不可读，请检查采集设置。",
                                  code="github_credential_storage") from None
    except (OSError, ValueError, sqlite3.Error) as error:
        with diagnostics.step("rss", "rss_config"):
            raise CollectionError("订阅源配置读取失败", code="rss_config") from error
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CollectionError(COLLECTION_ERRORS["collection_output"], code="collection_output") from error
    with diagnostics.step("archive", "archive_download"):
        if shutil.which("curl") is None:
            raise CollectionError("GitHub 小时档案需要 PATH 中的 curl", code="archive_download")
        with TemporaryDirectory(prefix="gharchive-", dir=output.parent) as staging:
            ranked, archives = collect_archives(window, Path(staging), budget)
    print(
        f"GH Archive 已验证 {archives['validated_hours']}/{archives['expected_hours']} 小时，"
        f"下载 {archives['downloaded_bytes']} 字节，去重新增事件 {archives['unique_star_events']} 条，"
        f"耗时 {monotonic() - started:.1f} 秒",
        flush=True,
    )

    with httpx.Client(
        follow_redirects=False, headers={"User-Agent": "AI-Signal/0.1 collection"}
    ) as client:
        with diagnostics.step("github_rest", "github_unavailable"):
            repositories, metadata = collect_repositories(
                client, ranked, window, budget, github_token, history=history,
            )
        print(f"GitHub REST 产生 {len(repositories)} 个候选", flush=True)
        with diagnostics.step("rss", "rss_unavailable"):
            news, news_status = collect_news(sources, window, budget, fetcher=fetch_feed)
    candidates = {"github": repositories, **news}
    dedup = metadata.pop("dedup")
    payload = {
        "edition_date": edition_date.isoformat(),
        "window_start_utc": utc_text(window.start),
        "window_end_utc": utc_text(window.end),
        "candidates": candidates,
        "collection_status": {"github": {"archive": archives, "metadata": metadata, "dedup": dedup},
                              **news_status},
    }
    budget.timeout(1)
    if github_token and contains_secret(payload, github_token):
        raise CollectionError("候选包含不可保存的凭据信息。", code="collection_output")
    try:
        write_text_atomically(output, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except (OSError, UnicodeError) as error:
        raise CollectionError("候选文件写入失败", code="collection_output") from error
    counts = "，".join(f"{category} {len(items)} 条" for category, items in candidates.items())
    print(f"已保存候选（{output}），{counts}，总耗时 {monotonic() - started:.1f} 秒")
