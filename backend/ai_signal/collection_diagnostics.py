import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic


SOURCE_LABELS = {"archive": "GH Archive", "github_rest": "GitHub REST", "rss": "RSS"}
COLLECTION_ERRORS = {
    "archive_missing": "GH Archive 小时档案缺失。请等待档案补齐后重试。",
    "archive_timeout": "GH Archive 下载超时。请检查网络后重试。",
    "archive_invalid": "GH Archive 解压或格式校验失败。请重试档案下载。",
    "archive_event_invalid": "GH Archive JSON 或事件字段无效。请重试档案下载。",
    "archive_download": "GH Archive 下载失败。请检查网络和 curl。",
    "collection_budget": "采集总时限已到。请检查网络或稍后重试。",
    "github_rate_limit": "GitHub REST 限流。请等待配额恢复或检查采集设置。",
    "github_credential_storage": "GitHub 凭据存储不可读。请检查采集设置。",
    "github_auth": "GitHub REST 鉴权失败。请检查采集设置中的 GitHub Token。",
    "github_unavailable": "GitHub REST 元数据不可用。请检查网络和服务状态。",
    "github_history_unavailable": "近期已刊 GitHub 项目读取失败，请检查正式数据库后重试。",
    "rss_unavailable": "RSS 整栏来源采集失败。请检查订阅源和网络。",
    "rss_config": "RSS 订阅源配置无效。请检查来源清单。",
    "collection_output": "候选文件无法写入。请检查运行目录和磁盘空间。",
}

_observer = ContextVar("collection_observer", default=None)
_progress = ContextVar("collection_progress", default=None)


@contextmanager
def observe_collection(observer):
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


def collection_progress(**fields):
    update = _progress.get()
    if update:
        update(fields)

def collection_record(records, attempt, summary):
    def save(data):
        summary.update(data)
        try:
            records.note_stage_summary(attempt["id"], summary)
        except sqlite3.OperationalError:
            # The final stage write still contains the in-memory diagnostics.
            pass
    return observe_collection(save)


class CollectionDiagnostics:
    def __init__(self):
        self.summary = {"collection": {}}

    @contextmanager
    def step(self, source, default_error):
        started = monotonic()
        current = {"status": "running"}
        self.summary["collection"][source] = current

        def emit():
            observer = _observer.get()
            if observer:
                observer(self.summary)

        def progress(fields):
            if any(current.get(key) != value for key, value in fields.items()):
                current.update(fields)
                emit()

        token = _progress.set(progress)
        try:
            emit()
            yield
        except Exception as error:
            code = getattr(error, "collection_code", None) or default_error
            error.collection_code = code
            current.update(status="failed", error=code)
            raise
        else:
            current["status"] = "success"
        finally:
            _progress.reset(token)
            current["elapsed_seconds"] = round(monotonic() - started, 3)
            emit()
            print(f"采集诊断 {source} {json.dumps(current, ensure_ascii=False, sort_keys=True)}", flush=True)
