import argparse
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from jinja2 import TemplateError

from .brief import Window, read_fixture
from .file_output import write_text_atomically
from .render import render_page
from .runtime_settings import RuntimeSettings
from .storage import initialize, read_edition, record_run, save_edition


RUN_ERRORS = (OSError, ValueError, OverflowError, sqlite3.Error, TemplateError, ZoneInfoNotFoundError)


def parse_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("请使用有效的北京时间期次日期（YYYY-MM-DD）")


def generate(fixture: Path, edition_date: date, db_path: Path, output: Path) -> None:
    started_at = datetime.now(UTC)
    date_text = edition_date.isoformat()
    if len({fixture.resolve(), db_path.resolve(), output.resolve()}) != 3:
        raise ValueError("样例、数据库与输出必须使用不同的路径")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        initialize(db)
        stage = "fixture"
        try:
            items = read_fixture(fixture)
            stage = "window"
            window = Window.for_date(edition_date)
            stage = "storage"
            save_edition(db, date_text, window, items)
            edition, stored_items = read_edition(db, date_text)
            stage = "render"
            page = render_page(edition, stored_items)
            stage = "output"
            write_text_atomically(output, page)
        except RUN_ERRORS as error:
            try:
                record_run(db, date_text, started_at, failure_stage=stage, error=str(error)[:300])
            except sqlite3.Error as log_error:
                print(f"写入运行记录失败（{log_error}）", file=sys.stderr)
            raise
        record_run(db, date_text, started_at)


def cli_settings(db_path, *files):
    paths = (db_path.resolve(), *(path.resolve() for path in files))
    if len(set(paths)) != len(paths) or any(
        left.exists() and right.exists() and left.samefile(right)
        for i, left in enumerate(paths) for right in paths[i+1:]
    ):
        raise ValueError("数据库、输入与输出必须使用不同路径")
    if any(path.is_relative_to(paths[0].parent / "credentials") for path in paths):
        raise ValueError("数据库和产物路径必须与凭据目录分开")
    settings = RuntimeSettings(db_path)
    settings.initialize()
    return settings


def collect_main(arguments: list[str]) -> int:
    from .collection import collect

    parser = argparse.ArgumentParser(
        prog="python -m ai_signal collect", description="采集指定北京时间期次的三类候选"
    )
    parser.add_argument("--date", required=True, type=parse_date, help="北京时间期次日期（YYYY-MM-DD）")
    parser.add_argument("--db", required=True, type=Path, help="所用工作台的 SQLite 数据库路径")
    parser.add_argument("--output", required=True, type=Path, help="候选 JSON 文件输出路径")
    args = parser.parse_args(arguments)
    try:
        settings = cli_settings(args.db, args.output)
        collect(args.date, args.output, settings=settings)
    except RUN_ERRORS as error:
        print(f"采集失败（{error}）", file=sys.stderr)
        return 1
    return 0


def analyze_main(arguments: list[str]) -> int:
    from .analysis import analyze
    from .model_selection import default_model

    parser = argparse.ArgumentParser(
        prog="python -m ai_signal analyze", description="整理采集候选并校验简报来源"
    )
    parser.add_argument("--input", required=True, type=Path, help="阶段 2 候选 JSON")
    parser.add_argument("--db", required=True, type=Path, help="所用工作台的 SQLite 数据库路径")
    parser.add_argument("--output", required=True, type=Path, help="中文简报 JSON 输出路径")
    args = parser.parse_args(arguments)
    try:
        settings = cli_settings(args.db, args.input, args.output)
        with closing(sqlite3.connect(settings.path)) as db:
            model, _ = default_model(db)
        analyze(args.input, args.output, model=model, settings=settings)
    except RUN_ERRORS as error:
        print(f"整理失败（{error}）", file=sys.stderr)
        return 1
    return 0


def publish_main(arguments: list[str]) -> int:
    from .publish import publish

    parser = argparse.ArgumentParser(
        prog="python -m ai_signal publish", description="采集、整理并原子发布正式简报"
    )
    parser.add_argument("--date", required=True, type=parse_date, help="北京时间期次日期（YYYY-MM-DD）")
    parser.add_argument("--db", required=True, type=Path, help="正式 SQLite 数据库路径")
    parser.add_argument("--output", required=True, type=Path, help="正式 HTML 输出路径")
    parser.add_argument("--refresh-page", action="store_true", help="按原发布时间从 SQLite 刷新当前首页")
    args = parser.parse_args(arguments)
    try:
        publish(args.date, args.db, args.output, refresh_page=args.refresh_page)
    except RUN_ERRORS as error:
        print(f"发布失败（{error}）", file=sys.stderr)
        return 1
    return 0


def workbench_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_signal workbench", description="启动本地制作与草稿审阅工作台")
    parser.add_argument("--db", required=True, type=Path, help="正式 SQLite 数据库路径")
    parser.add_argument("--output", required=True, type=Path, help="正式 HTML 输出路径")
    parser.add_argument("--port", type=int, default=8765, metavar="PORT",
                        help="回环地址端口（默认 8765）")
    parser.add_argument("--mode", choices=("local", "public"), default="local")
    parser.add_argument("--auth-db", type=Path)
    parser.add_argument("--totp-key-file", type=Path)
    parser.add_argument("--session-key-file", type=Path)
    parser.add_argument("--host")
    parser.add_argument("--socket", type=Path)
    args = parser.parse_args(arguments)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须介于 1 和 65535 之间")
    try:
        from .workbench import serve
    except ModuleNotFoundError as error:
        if error.name != "flask":
            raise
        print("请先安装工作台依赖（python -m pip install -e './backend[workbench]'）", file=sys.stderr)
        return 1
    try:
        public_options = (args.auth_db, args.totp_key_file, args.session_key_file, args.host, args.socket)
        if args.mode == "public":
            if not all(public_options):
                parser.error("公网模式需要 --auth-db、--totp-key-file、--session-key-file、--host 和 --socket")
            from .workbench_deploy import serve_public
            serve_public(args.db, args.output, *public_options)
        else:
            if any(public_options):
                parser.error("公网参数必须与 --mode public 一起使用")
            serve(args.db, args.output, args.port)
    except RUN_ERRORS as error:
        print(f"工作台启动失败（{error}）", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    if sys.argv[1:2] == ["auth"]:
        from .auth import auth_main
        return auth_main(sys.argv[2:])
    if sys.argv[1:2] == ["collect"]:
        return collect_main(sys.argv[2:])
    if sys.argv[1:2] == ["analyze"]:
        return analyze_main(sys.argv[2:])
    if sys.argv[1:2] == ["publish"]:
        return publish_main(sys.argv[2:])
    if sys.argv[1:2] == ["workbench"]:
        return workbench_main(sys.argv[2:])

    parser = argparse.ArgumentParser(
        description="从仓库根目录离线生成 AI-Signal 样例简报",
        epilog="入口用法见 python -m ai_signal collect、analyze、publish、workbench 的 --help",
    )
    parser.add_argument("--fixture", required=True, type=Path, help="UTF-8 JSON 样例路径")
    parser.add_argument("--date", required=True, type=parse_date, help="北京时间期次日期（YYYY-MM-DD）")
    parser.add_argument("--db", required=True, type=Path, help="SQLite 数据库路径")
    parser.add_argument("--output", required=True, type=Path, help="HTML 文件输出路径")
    args = parser.parse_args()

    try:
        generate(args.fixture, args.date, args.db, args.output)
    except RUN_ERRORS as error:
        print(f"生成失败（{error}）", file=sys.stderr)
        return 1

    print(f"已生成 {args.date.isoformat()} 期演示样例（{args.output}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
