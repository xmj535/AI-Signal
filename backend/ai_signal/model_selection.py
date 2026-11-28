import os

from .analysis_diagnostics import MODEL_PATTERN
from .deepseek import DEFAULT_MODEL


MODELS = {"deepseek-flash": "Flash", "deepseek-v4-pro": "Pro"}


class InvalidModelConfiguration(ValueError):
    code = "deepseek_invalid_model_config"


def validate_selection(value: str | None) -> str | None:
    if value not in (None, "") and value not in MODELS:
        raise ValueError("请选择 Flash、Pro 或使用默认模型。")
    return value or None


def environment_model() -> str:
    return os.environ.get("DEEPSEEK_MODEL", "").strip() or DEFAULT_MODEL


def deployment_model() -> tuple[str, str]:
    model = environment_model()
    if not MODEL_PATTERN.fullmatch(model) or model.startswith(("sk-", "ghp_", "github_pat_")):
        raise InvalidModelConfiguration("DEEPSEEK_MODEL 配置无效。请检查环境配置或在工作台保存一个默认模型。")
    return model, "environment" if os.environ.get("DEEPSEEK_MODEL", "").strip() else "builtin"


def default_model(db) -> tuple[str, str]:
    saved = db.execute("SELECT model FROM model_settings WHERE id = 1").fetchone()
    return (saved[0], "saved") if saved else deployment_model()


def save_default_model(db, value: str | None) -> None:
    model = validate_selection(value)
    if model is None:
        deployment_model()
        db.execute("DELETE FROM model_settings WHERE id = 1")
    else:
        db.execute("INSERT INTO model_settings (id, model) VALUES (1, ?) "
                   "ON CONFLICT (id) DO UPDATE SET model = excluded.model", (model,))
