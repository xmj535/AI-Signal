import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .brief import SECTIONS, Window, utc_text
from .storage import hold_snapshot_actions, pending_public_deletion, published_editions, read_section_status


PAGE_META = re.compile(r'<meta name="(ai-signal-edition|ai-signal-published-at)" content="([^"]+)">')
SCHEDULE_META = re.compile(r'<meta name="ai-signal-scheduled-token" content="([^"]*)">')
SNAPSHOT_FILES = {"index.html", "ai_signal.sqlite3"}
BACKUP_LIMIT = 7
SNAPSHOT_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(?:-[0-9a-f]{64})?")

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@dataclass(frozen=True)
class PageMarker:
    edition_date: str
    published_at: str
    scheduled_token: str | None = field(default=None, compare=False)

    def matches_artifact(self, other: "PageMarker") -> bool:
        return self == other and self.scheduled_token == other.scheduled_token


class PublicationBusy(ValueError):
    """Another process holds a lock for the database or public output."""


@contextmanager
def publication_lock(path: Path):
    """The OS releases the lock when a process exits, including on interruption."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise PublicationBusy("同一数据库或页面已有发布任务在运行") from error
        yield


def publication_paths(db_path: Path, output: Path) -> tuple[Path, Path, Path]:
    db_path, output = db_path.resolve(), output.resolve()
    demo_dbs = {(Path("var") / name).resolve() for name in ("ai_signal.sqlite3", "phase1-demo.sqlite3")}
    if db_path == output or db_path.is_relative_to(output.parent) or db_path in demo_dbs:
        raise ValueError("正式数据库必须独立，且位于公开目录之外")
    if output.is_relative_to(db_path.parent / "credentials") or output.is_relative_to(Path("dist").resolve()):
        raise ValueError("正式输出必须与演示和凭据目录分开")
    public_root = output.parent
    for directory in ("automatic", "editions"):
        artifacts = (db_path.parent / directory).resolve()
        if public_root.is_relative_to(artifacts) or artifacts.is_relative_to(public_root):
            raise ValueError("公开目录必须与私有自动制作产物目录分开")
    staging = output.parent.with_name(f".{output.parent.name}-staging")
    return db_path, output, staging


@contextmanager
def publication_locks(db_path: Path, output: Path, staging: Path):
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_lock = staging / f".{output.name}.publish.lock"
    db_lock = db_path.with_name(f".{db_path.name}.publish.lock")
    with publication_lock(output_lock), publication_lock(db_lock):
        yield


def page_marker(page: str) -> PageMarker:
    pairs = PAGE_META.findall(page)
    fields = dict(pairs)
    if len(pairs) != 2 or len(fields) != 2 or not page.rstrip().endswith("</body></html>"):
        raise ValueError("正式页面缺少完整的期次或发布时间标记")
    edition = fields["ai-signal-edition"]
    published = fields["ai-signal-published-at"]
    tokens = SCHEDULE_META.findall(page)
    if tokens and (len(tokens) != 1 or not re.fullmatch(r"[0-9a-f]{32}", tokens[0])):
        raise ValueError("正式页面的定时来源标记无效")
    try:
        day = date.fromisoformat(edition)
        timestamp = datetime.fromisoformat(published)
        if (day.isoformat() == edition and timestamp.utcoffset() is not None
                and utc_text(timestamp) == published and timestamp >= Window.for_date(day).end):
            return PageMarker(edition, published, tokens[0] if tokens else None)
    except (ValueError, OverflowError):
        pass
    raise ValueError("正式页面的期次或发布时间标记无效")


def read_marker(path: Path) -> PageMarker | None:
    try:
        page = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return page_marker(page)


def checked_page_marker(db: sqlite3.Connection, output: Path) -> tuple[PageMarker | None, str | None]:
    """Validate the homepage against its prepared edition without recording publication."""
    marker = read_marker(output)
    if marker is None:
        return None, None
    row = db.execute(
        "SELECT published_at_utc FROM editions WHERE edition_date = ?", (marker.edition_date,)
    ).fetchone()
    if row is None or read_section_status(db, marker.edition_date).keys() != SECTIONS.keys():
        raise ValueError("正式首页找不到对应的 SQLite 准备稿")
    recorded = row["published_at_utc"]
    if recorded is not None and recorded != marker.published_at:
        raise ValueError("首页与数据库发布时间不一致，请核对备份")
    return marker, recorded


@dataclass(frozen=True)
class PageEvidence:
    marker: PageMarker
    sha256: str
    publications: dict[str, str]

    def matches(self, other: "PageEvidence") -> bool:
        return (self.marker.matches_artifact(other.marker) and self.sha256 == other.sha256
                and self.publications == other.publications)


def page_evidence(content: bytes, *, legacy_publications=None) -> PageEvidence:
    page = content.decode("utf-8")
    marker = page_marker(page)
    if "const edition = " not in page and legacy_publications is not None:
        return PageEvidence(marker, hashlib.sha256(content).hexdigest(), legacy_publications)
    try:
        payload = json.JSONDecoder().raw_decode(page.split("const edition = ", 1)[1])[0]
        issues = (payload, *payload.get("history", []))
        dates = {issue["date"]: utc_text(datetime.fromisoformat(issue["published_at_local"])) for issue in issues}
        if len(dates) != len(issues) or payload["date"] != marker.edition_date or dates[marker.edition_date] != marker.published_at:
            raise ValueError
    except (AttributeError, ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError("正式首页与期次集合或时间不一致") from error
    return PageEvidence(marker, hashlib.sha256(content).hexdigest(), dates)


def snapshot_evidence(directory: Path) -> PageEvidence:
    if directory.is_symlink() or any((directory / name).is_symlink() for name in SNAPSHOT_FILES):
        raise ValueError("备份路径包含链接")
    db_path = directory / "ai_signal.sqlite3"
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
            "PRAGMA foreign_key_check"
        ).fetchall():
            raise ValueError("备份数据库完整性校验失败")
        publications = published_editions(db)
    evidence = page_evidence((directory / "index.html").read_bytes(), legacy_publications=publications)
    if (not publications or max(publications) != evidence.marker.edition_date
            or publications.get(evidence.marker.edition_date) != evidence.marker.published_at
            or publications != evidence.publications):
        raise ValueError("备份数据库与首页的期次或发布时间不一致")
    return evidence


def verify_snapshot(directory: Path) -> PageMarker:
    return snapshot_evidence(directory).marker


def snapshot_directories(root: Path, day: str | None = None):
    if not root.exists():
        return
    for directory in sorted(root.iterdir()):
        match = SNAPSHOT_NAME.fullmatch(directory.name)
        if match and (day is None or day == match[1]):
            yield directory


def find_snapshot(root: Path, marker: PageMarker, *, current: PageEvidence | None = None) -> Path | None:
    """Historical lookups match the publication identity; current lookups match the whole page."""
    for directory in snapshot_directories(root, marker.edition_date):
        try:
            evidence = snapshot_evidence(directory)
        except (OSError, ValueError, sqlite3.Error):
            continue
        if current:
            matches = current.matches(evidence)
        else:
            matches = marker == evidence.marker and (marker.scheduled_token is None or marker.matches_artifact(evidence.marker))
        if matches:
            return directory
    return None


def current_page_evidence(db, output, marker) -> PageEvidence:
    dates = published_editions(db)
    evidence = page_evidence(output.read_bytes(), legacy_publications=dates)
    if (not marker.matches_artifact(evidence.marker) or dates != evidence.publications
            or dates.get(marker.edition_date) != marker.published_at or max(dates) != marker.edition_date):
        raise ValueError("正式库的发布记录与公开首页不一致")
    return evidence


def publication_snapshot(db, output, root, marker, *, current):
    evidence = current_page_evidence(db, output, marker) if current else None
    return find_snapshot(root, marker, current=evidence)


def trim_snapshots(root: Path, current_day: str | None = None) -> None:
    completed = {}
    for directory in snapshot_directories(root):
        if not directory.is_dir():
            continue
        if directory.resolve().parent != root.resolve() or directory.is_symlink():
            continue
        entries = list(directory.iterdir())
        if {path.name for path in entries} != SNAPSHOT_FILES:
            continue
        if any(path.is_symlink() or not path.is_file() for path in entries):
            continue
        try:
            marker = verify_snapshot(directory)
        except (OSError, ValueError, sqlite3.Error):
            continue
        if marker.edition_date == SNAPSHOT_NAME.fullmatch(directory.name)[1]:
            completed.setdefault(marker.edition_date, []).append(directory)
    keep = sorted(set(completed) - {current_day})[-(BACKUP_LIMIT - 1 if current_day else BACKUP_LIMIT):]
    for day in set(completed) - {*keep, current_day}:
        for expired in completed[day]:
            for filename in SNAPSHOT_FILES:
                (expired / filename).unlink()
            expired.rmdir()


def backup_published(db: sqlite3.Connection, output: Path, root: Path, marker: PageMarker) -> Path:
    if pending_public_deletion(db):
        raise ValueError("公开首页有待恢复的删除操作，暂不能生成快照。")
    current = current_page_evidence(db, output, marker)
    root.mkdir(parents=True, exist_ok=True)
    snapshot = find_snapshot(root, marker, current=current)
    if snapshot is None:
        snapshot = root / marker.edition_date
        if os.path.lexists(snapshot):
            verify_snapshot(snapshot)
            snapshot = root / f"{marker.edition_date}-{current.sha256}"
            if os.path.lexists(snapshot):
                raise ValueError("同一首页摘要的备份证据不一致")
        with TemporaryDirectory(prefix=".pending-", dir=root) as temporary:
            staged = Path(temporary) / "snapshot"
            staged.mkdir()
            shutil.copyfile(output, staged / "index.html")
            with closing(sqlite3.connect(staged / "ai_signal.sqlite3")) as target:
                db.backup(target)
                with target:
                    hold_snapshot_actions(target)
            if not current.matches(snapshot_evidence(staged)):
                raise ValueError("备份校验结果与正式首页不一致")
            staged.rename(snapshot)
    trim_snapshots(root, marker.edition_date)
    return snapshot
