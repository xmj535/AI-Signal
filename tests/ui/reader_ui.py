"""Publish isolated reader fixtures and verify the generated single-file site."""
import argparse
import json
import re
import subprocess
import sys
from html import escape
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfile
from tempfile import mkdtemp
from threading import Thread
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
ROUTES = {
    "home": "每日技术观察", "latest": "开源工程、科技与全球动态",
    "github": "GitHub 开源项目", "ai": "AI 与科技", "world": "全球重大事件", "archive": "往期简报",
}
LATEST = date(2026, 11, 21)
EMPTY_TECH = "2026-11-19"
WIDTHS = (1440, 1024, 801, 761, 760, 681, 680, 390, 320)


def build(output):
    sys.path.insert(0, str(ROOT / "tests"))
    from ai_signal.publish import publish
    from ai_signal.publication_files import read_marker
    from test_publish import make_archive_candidates, make_archive_draft, make_draft, selection_fixture

    class FixtureTime(datetime):
        published = datetime(2026, 11, 18, 10, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.published.astimezone(tz) if tz else cls.published.replace(tzinfo=None)

    def gather(day, path, *, settings=None):
        if day != LATEST:
            return make_archive_candidates(day, path)
        candidates, _ = selection_fixture()
        candidates["candidates"]["github"][1]["description"] = "An LLM test framework"
        path.parent.mkdir(parents=True, exist_ok=True)
        source = json.dumps(candidates, ensure_ascii=False)
        path.write_text(source.replace("2026-11-20", "2026-11-21").replace(
            "2026-11-19", "2026-11-20"), encoding="utf-8")

    def arrange(candidates, destination, *, model=None, settings=None):
        if candidates.parent.name != str(LATEST):
            return make_archive_draft(candidates, destination, model=model)
        _, reply = selection_fixture()
        make_draft(candidates, destination, reply, model=model)

    database = output / "private" / "reader.sqlite3"
    public = output / "public" / "index.html"
    with (patch("ai_signal.production.collect", side_effect=gather) as collect,
          patch("ai_signal.production.analyze", side_effect=arrange) as analyze,
          patch("ai_signal.publish.datetime", FixtureTime)):
        for offset in range(4):
            day = LATEST - timedelta(days=3 - offset)
            FixtureTime.published = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=10)
            publish(day, database, public)
        marker = read_marker(public)
        snapshot = database.parent / "backups" / str(LATEST) / "index.html"
        saved = snapshot.read_bytes()
        publish(LATEST, database, public, refresh_page=True)
        assert read_marker(public) == marker and snapshot.read_bytes() == saved
        assert (collect.call_count, analyze.call_count) == (4, 4)

    current = public.read_text(encoding="utf-8")
    data = payload(current)
    assert [item["date"] for item in data["history"]] == ["2026-11-20", EMPTY_TECH, "2026-11-18"]
    oldest = database.parent / "backups" / "2026-11-18" / "index.html"
    (output / "public" / "snapshot.html").write_bytes(oldest.read_bytes())
    assert not payload(oldest.read_text(encoding="utf-8"))["history"]
    print("四期发布、零额外采集/整理刷新、原发布时间和单文件快照检查通过。", flush=True)
    build_deletion_pages(database, public)


def build_deletion_pages(database, public):
    from ai_signal.draft_workflow import DraftWorkflow
    from ai_signal.workbench import create_app

    root = public.parent.parent / "deletion-fixture"
    db = root / "private" / database.name
    index = root / "public" / "index.html"
    db.parent.mkdir(parents=True)
    index.parent.mkdir()
    copyfile(database, db)
    copyfile(public, index)
    app = create_app(DraftWorkflow(db, index))
    with app.test_client() as client:
        for day, name in ((EMPTY_TECH, "after-archive"), (LATEST, "after-fallback")):
            target = f"/issues/{day}/delete"
            confirmation = client.get(target)
            assert confirmation.status_code == 200, confirmation.get_data(as_text=True)
            token = re.search(rb'name="confirmation" value="([^"]+)"', confirmation.data)[1].decode()
            with client.session_transaction() as session:
                csrf = session["csrf"]
            result = client.post(target, data={"csrf": csrf, "confirmation": token})
            assert result.status_code == 303, result.get_data(as_text=True)
            copyfile(index, public.parent / f"{name}.html")


def payload(markup):
    return json.loads(markup.split("const edition = ", 1)[1].split(";\n", 1)[0])


def with_payload(markup, data):
    left, right = markup.split("const edition = ", 1)
    _, tail = right.split(";\n", 1)
    text = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")
    return left + "const edition = " + text + ";\n" + tail


@contextmanager
def serve(directory):
    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=directory)) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/index.html"
        finally:
            server.shutdown()
            worker.join()


def visit(page, url, route, title=None):
    from playwright.sync_api import expect

    page.goto(url + "#/" + route)
    heading = page.locator("main h1")
    if title:
        expect(heading).to_have_text(title)
    else:
        expect(heading).to_be_visible()
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (route, page.viewport_size)


def screenshot(page, path):
    page.evaluate("document.fonts.ready")
    page.locator(".brand-logo").evaluate("image => image.decode()")
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    page.screenshot(path=path, animations="disabled", caret="hide")


def desktop_actions(page, url):
    from playwright.sync_api import expect

    visit(page, url, "home", ROUTES["home"])
    assert page.locator(".focus-entry").count() == 3
    if page.evaluate("matchMedia('(hover:hover) and (pointer:fine)').matches"):
        card = page.locator(".focus-entry").first
        top = card.evaluate("el => el.getBoundingClientRect().y + scrollY")
        card.hover()
        page.wait_for_function("el => getComputedStyle(el).transform !== 'none'", arg=card.element_handle())
        card.evaluate("el => Promise.allSettled(el.getAnimations().map(a=>a.finished))")
        settled = card.evaluate("el => el.getBoundingClientRect().y + scrollY")
        assert abs(settled - top + 3) < 1, (top, settled)

    visit(page, url, "github?type=all", ROUTES["github"])
    heading = page.locator("main h1").element_handle()
    controls = page.locator(".switches").element_handle()
    numbers = page.locator(".feeditem").evaluate_all("rows => rows.map(r=>r.dataset.article)")
    system = page.get_by_role("button", name="系统与开发工具")
    system.press("Enter")
    expect(system).to_be_focused()
    expect(system).to_have_attribute("aria-pressed", "true")
    page.evaluate("""() => {
        for(const key of ['ai','system','ai','all'])document.querySelector('[data-filter="'+key+'"]').click();
    }""")
    expect(page.get_by_role("button", name="全部项目")).to_have_attribute("aria-pressed", "true")
    assert heading.evaluate("el => el === document.querySelector('main h1')")
    assert controls.evaluate("el => el === document.querySelector('.switches')")
    assert page.locator(".feeditem").evaluate_all("rows => rows.map(r=>r.dataset.article)") == numbers
    page.wait_for_function("!document.querySelector('.feedlist').style.overflow")

    visit(page, url, "latest", ROUTES["latest"])
    article = page.locator(".story").first
    article.scroll_into_view_if_needed()
    original = article.bounding_box()
    article.hover(position={"x":8,"y":8})
    assert article.bounding_box() == original
    article.locator("summary").press("Enter")
    expect(article.locator("details")).to_have_attribute("open", "")
    article.locator("summary").press("Enter")
    expect(article.locator("details")).not_to_have_attribute("open", "")
    chapter = page.get_by_role("navigation", name="章节索引").get_by_role("link").last
    chapter.press("Enter")
    expect(page.locator("#chapter-politics")).to_be_focused()
    expect(page.locator(".reading-rail .toc a[aria-current]")).to_have_count(1)
    bottom = page.locator(".reading-rail .toc a").last
    bottom.press("Enter")
    expect(bottom).to_have_attribute("aria-current", "location")
    page.wait_for_function("""el => {
      const natural = el.getBoundingClientRect().top + scrollY - parseFloat(getComputedStyle(el).scrollMarginTop);
      const max = document.documentElement.scrollHeight - innerHeight;
      return Math.abs(scrollY - Math.min(natural, max)) < 3;
    }""", arg=page.locator("#" + bottom.get_attribute("data-jump")).element_handle())
    before = page.evaluate("scrollY")
    page.locator("#nav-desktop [data-route=archive]").press("Enter")
    expect(page.locator("main h1")).to_have_text(ROUTES["archive"])
    page.go_back()
    expect(page.locator("main h1")).to_have_text(ROUTES["latest"])
    page.wait_for_function("y => Math.abs(scrollY-y)<3", arg=before)
    page.evaluate("""() => {
      for(const key of ['home','world','ai','archive'])document.querySelector('#nav-desktop [data-route="'+key+'"]').click();
    }""")
    expect(page.locator("main h1")).to_have_text(ROUTES["archive"])
    expect(page.locator("#nav-desktop [aria-current=page]")).to_have_text("往期简报")


def portable_actions(page, url, *, touch=False):
    from playwright.sync_api import expect

    visit(page, url, "issue?date=" + EMPTY_TECH + "&item=2")
    expect(page.locator(".reading-head")).to_contain_text(EMPTY_TECH)
    expect(page.locator("#chapter-technology")).to_contain_text("采集窗口内暂无候选")
    expect(page.locator(".story#item-2")).to_be_visible()
    source = page.locator("#item-2 .source-link").first
    assert "fixture_edition=" + EMPTY_TECH in source.get_attribute("href")
    copy = page.locator("#item-2 [data-share]")
    copy.click()
    address = page.locator("#item-2 .copy-address")
    expect(address).to_have_value(url + "#/issue?date=" + EMPTY_TECH + "&item=2")
    assert address.evaluate("el => el.selectionStart === 0 && el.selectionEnd === el.value.length")

    visit(page, url, "latest?item=999999", ROUTES["latest"])
    if touch:
        toc = page.locator(".mobile-toc")
        toc.locator("summary").tap()
        target = toc.locator("[data-jump]").last
        target_id = target.get_attribute("data-jump")
        target.tap()
        expect(toc).not_to_have_attribute("open", "")
        expect(page.locator("#"+target_id)).to_be_focused()
        toc.locator("summary").tap()
        page.keyboard.press("Escape")
        expect(toc.locator("summary")).to_be_focused()
        expect(toc).not_to_have_attribute("open", "")
        toc.locator("summary").tap()
        expect(toc).to_have_attribute("open", "")
        page.locator(".brand").tap()
        expect(page.locator("main h1")).to_have_text(ROUTES["home"])
    visit(page, url, "issue?date=2026-02-31", "404")


def historical_supplement(page, output, generated, edition, target_url):
    from playwright.sync_api import expect

    github = [item for item in edition["items"] if item["section"] == "github"]
    world = next(item for item in edition["items"] if item["section"] == "politics")
    title = "历史补充条目测试"
    rows = [github[0], {**github[1], "title": title, "in_latest": False}, world]
    history = [{**edition["history"][0], "items": rows}]
    fixture = output / "historical-supplement.html"
    fixture.write_text(with_payload(generated, {**edition, "items": rows, "history": history}), encoding="utf-8")
    url = target_url(fixture)
    issue = "issue?date=" + history[0]["date"]
    deep_link = "#/" + issue + "&item=3"
    stories = page.locator(".story")
    supplement = page.locator("#item-3")
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 844})
        toc = page.locator(".reading-rail" if width == 1440 else ".mobile-toc")
        visit(page, url, issue)
        expect(page.locator(".reading-head .metadata")).to_contain_text("3 条资讯")
        expect(page.locator("#chapter-github .chapter-head")).to_contain_text("2 条资讯")
        expect(stories).to_have_count(3)
        expect(supplement.locator("h3")).to_have_text(title)
        expect(supplement.locator(".story-top")).to_contain_text("补充条目")
        expect(toc.locator("[data-toc-current]")).to_have_text("01 / 03")
        expect(toc.locator(".toc a")).to_have_count(3)
        if width == 390:
            toc.locator("summary").click()
        entry = toc.locator('[data-jump="item-3"]')
        expect(entry).to_be_visible()
        expect(entry).to_contain_text("03")
        expect(entry).to_contain_text(title)
        expect(entry).to_have_attribute("href", deep_link)
        page.goto(url + deep_link)
        expect(entry).to_have_attribute("aria-current", "location")
        expect(toc.locator("[data-toc-current]")).to_have_text("02 / 03")
        assert page.evaluate("scrollY") > 0
        assert supplement.evaluate("el => el.getBoundingClientRect().top < innerHeight")
        expect(stories).to_have_count(3)

        visit(page, url, "latest", ROUTES["latest"])
        expect(page.locator(".reading-head .metadata")).to_contain_text("2 条精选资讯")
        expect(stories).to_have_count(2)
        expect(toc.locator(".toc a")).to_have_count(2)
        expect(supplement).to_have_count(0)
        visit(page, url, "latest?item=3", ROUTES["latest"])
        expect(supplement.locator("h3")).to_have_text(title)


def content_sizes(page, output, generated, edition, target_url):
    from playwright.sync_api import expect

    for count in (0, 1, 2, 3, 5):
        seed = {}
        for item in edition["items"]:
            seed.setdefault(item["section"], item)
        rows = []
        for section, first in seed.items():
            for number in range(count):
                if number == count - 1:
                    row = {**first, "title": "长标题" * 36,
                           "fact": "讨论具体背景和事实。" * 25,
                           "sources": [{"name": "LongSourceName" * 12, "url": first["sources"][0]["url"]}]}
                else:
                    row = first
                rows.append({**row, "in_latest": False} if section == "github" and count == 5 and number == 4 else row)
        target = output / f"size-{count}.html"
        target.write_text(with_payload(generated, {**edition, "items": rows}), encoding="utf-8")
        for width in (1440, 320):
            page.set_viewport_size({"width": width, "height": 844})
            for route in ("github", "ai", "world"):
                visit(page, target_url(target), route, ROUTES[route])
                expect(page.locator(".feeditem")).to_have_count(count)
            visit(page, target_url(target), "latest", ROUTES["latest"])
            expect(page.locator(".story")).to_have_count(3 * count - (count == 5))
            if count == 5:
                visit(page, target_url(target), "latest?item=15", ROUTES["latest"])
                expect(page.locator("#item-15")).to_contain_text("长标题")
                if width == 320:
                    screenshot(page, output.parent / "320-long-reading.png")


def interaction_screens(page, url, output, width, prefix=""):
    from playwright.sync_api import expect

    visit(page, url, "home")
    page.get_by_role("heading", name="按领域发现").evaluate(
        "el => el.scrollIntoView({block:'center', behavior:'instant'})")
    screenshot(page, output / f"{width}-{prefix}home-topics.png")
    visit(page, url, "github?type=system")
    expect(page.locator('button[data-filter="system"]')).to_have_attribute("aria-pressed", "true")
    screenshot(page, output / f"{width}-{prefix}github-filter.png")
    if width == 390:
        visit(page, url, "latest")
        toc = page.locator(".mobile-toc")
        toc.locator("summary").click()
        expect(toc).to_have_attribute("open", "")
        screenshot(page, output / f"{width}-{prefix}toc-open.png")


def comparison_page(output):
    sections = []
    for width in (1440, 390):
        for route in (*ROUTES, "historical", "empty", "home-topics", "github-filter", "toc-open"):
            if route == "toc-open" and width != 390:
                continue
            names = (f"{width}-reference-{route}.png", f"{width}-{route}.png")
            for name in names:
                assert (output / name).is_file(), name
            figures = "".join(f'<figure><a href="{file}"><img loading="lazy" src="{file}" alt="{label}"></a>'
                              f'<figcaption>{label}</figcaption></figure>'
                              for file, label in zip(names, ("附件实际渲染", "隔离发布候选"), strict=True))
            sections.append(f'<section><h2>{width} px · {escape(ROUTES.get(route, route))}</h2><div>{figures}</div></section>')
    (output / "comparison.html").write_text("""<!doctype html><html lang="zh-CN">
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>公开简报端 UI 对照</title>
<style>
body { font: 14px/1.6 system-ui,sans-serif; color: #1d2c39; background: #f5f7f6; margin: 24px; }
main { max-width: 1600px; margin: auto; }
section { border-top: 1px solid #dce6e0; margin-top: 24px; }
section > div { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 12px; }
figure { margin: 0; }
img { display: block; max-width: 100%; border-radius: 8px; }
</style><main><h1>公开简报端 UI 对照</h1>
<p>两侧使用相同隔离数据和对应阅读状态。空归档使用首次发布快照。截图可点击查看原尺寸。</p>
"""+ "".join(sections) + "</main></html>", encoding="utf-8")


def browser_suite(output, args, url=None):
    from playwright.sync_api import expect, sync_playwright

    public = output / "public" / "index.html"
    url = url or public.as_uri()
    file_scheme = url.startswith("file:")
    generated = public.read_text(encoding="utf-8")
    data = payload(generated)
    reference_url = None
    if args.reference:
        reference = with_payload(Path(args.reference).read_text(encoding="utf-8"), data)
        reference = re.sub(r'const issueLabel=.*?;', f'const issueLabel="{LATEST} 期";', reference, count=1)
        reference = re.sub(r'(<span class="headissue">)[^<]+', rf'\g<1>{LATEST} 期', reference, count=1)
        compare_file = output / "reference.html"
        compare_file.write_text(reference, encoding="utf-8")
        reference_url = compare_file.as_uri()

    def target_url(path):
        return path.as_uri() if file_scheme else url.rsplit("/", 1)[0] + "/" + str(path.relative_to(output / "public")).replace("\\", "/")

    with sync_playwright() as runtime:
        engine = getattr(runtime, args.browser)
        executable = args.browser_executable if args.browser_executable else None
        options = {"args": ["--disable-partial-raster"]} if args.browser == "chromium" else {}
        browser = engine.launch(executable_path=executable, **options)
        print(f"{args.browser} {browser.version}", flush=True)
        settings = dict(locale="zh-CN", timezone_id="Asia/Shanghai", device_scale_factor=1,
                        color_scheme="light", reduced_motion="reduce")
        errors = []
        for width in WIDTHS:
            with browser.new_context(**settings, offline=file_scheme,
                                     viewport={"width": width, "height": 900 if width>=761 else 844 if width>320 else 568},
                                     has_touch=width<=760) as context:
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                for route, title in ROUTES.items():
                    visit(page, url, route, title)
                    if width in (1440,390):
                        screenshot(page, output / f"{width}-{route}.png")
                visit(page, url, "issue?date=" + EMPTY_TECH)
                if width in (1440,390):
                    screenshot(page, output / f"{width}-historical.png")
                if width in (1440,390) and reference_url:
                    for route in (*ROUTES, "historical"):
                        visit(page, reference_url, route if route!="historical" else "issue?date="+EMPTY_TECH)
                        screenshot(page, output / f"{width}-reference-{route}.png")
                if width in (1440,390) and reference_url:
                    interaction_screens(page, reference_url, output, width, "reference-")
                    interaction_screens(page, url, output, width)
                if width in (1440,390):
                    visit(page, target_url(output / "public" / "snapshot.html"), "archive", ROUTES["archive"])
                    expect(page.locator(".archive-empty")).to_contain_text("暂无往期简报")
                    screenshot(page, output / f"{width}-empty.png")
                    if reference_url:
                        single = output / "reference-single.html"
                        single.write_text(with_payload(reference, {**data, "history": []}), encoding="utf-8")
                        visit(page, single.as_uri(), "archive")
                        screenshot(page, output / f"{width}-reference-empty.png")
        with browser.new_context(**settings, offline=file_scheme, viewport={"width":1440,"height":900}) as context:
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            historical_supplement(page, output / "public", generated, data, target_url)
            content_sizes(page, output / "public", generated, data, target_url)
        for width in (1440, 390):
            with browser.new_context(**settings, offline=file_scheme, viewport={"width":width,"height":844 if width==390 else 900}) as context:
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                for name, removed in (("after-archive", EMPTY_TECH), ("after-fallback", str(LATEST))):
                    path = output / "public" / f"{name}.html"
                    address = target_url(path)
                    remaining = payload(path.read_text(encoding="utf-8"))
                    assert remaining["date"] == (str(LATEST) if name == "after-archive" else "2026-11-20")
                    assert EMPTY_TECH not in {issue["date"] for issue in remaining["history"]}
                    for route, title in ROUTES.items():
                        visit(page, address, route, title)
                    screenshot(page, output / f"{width}-{name}-archive.png")
                    visit(page, address, f"issue?date={removed}&item=1", "404")
                    screenshot(page, output / f"{width}-{name}-missing-link.png")
        with browser.new_context(**{**settings, "reduced_motion":"no-preference"},
                                 viewport={"width":1440,"height":900}) as context:
            page=context.new_page()
            page.on("pageerror",lambda error: errors.append(str(error)))
            desktop_actions(page,url)
        for width in (1440,390):
            with browser.new_context(**settings, offline=file_scheme, has_touch=width==390,
                                     viewport={"width":width,"height":844 if width==390 else 900}) as context:
                context.add_init_script("Object.defineProperty(navigator,'clipboard',{value:undefined});")
                page=context.new_page()
                page.on("pageerror",lambda error: errors.append(str(error)))
                portable_actions(page,url,touch=width==390)
        with serve(public.parent) as address, browser.new_context(**settings) as context:
            context.add_init_script("""Object.defineProperty(navigator,'clipboard',{value:{
              writeText:async value=>{window.copiedAddress=value;}}}); Element.prototype.animate=undefined;""")
            page=context.new_page()
            page.on("pageerror",lambda error: errors.append(str(error)))
            visit(page,address,"latest?item=1",ROUTES["latest"])
            page.locator("#item-1 [data-share]").click()
            expect(page.locator("#item-1 [data-share]")).to_contain_text("已复制")
            assert page.evaluate("window.copiedAddress")==address+"#/latest?item=1"
            page.locator("#nav-desktop [data-route=github]").click()
            expect(page.locator("main h1")).to_have_text(ROUTES["github"])
            page.emulate_media(forced_colors="active")
            visit(page,address,"latest?item=1",ROUTES["latest"])
            assert page.evaluate("""!CSS.supports('scrollbar-color','auto')
              || getComputedStyle(document.documentElement).scrollbarColor === 'auto'""")
            page.set_viewport_size({"width":390,"height":844})
            page.evaluate("document.querySelector('main').style.zoom='1.25'")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
        if reference_url:
            comparison_page(output)
        print("六页、历史单期、空栏、九个宽度、触控/键盘、滚动返回和复制通过。", flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-python", default=sys.executable)
    parser.add_argument("--browser", choices=("chromium","firefox","webkit"), default="chromium")
    parser.add_argument("--browser-executable")
    parser.add_argument("--reference")
    parser.add_argument("--build", type=Path)
    args=parser.parse_args()
    if args.build:
        build(args.build)
        return
    output=Path(mkdtemp(prefix="reader-ui-review-", dir=ROOT / "var")).resolve()
    print(output, flush=True)
    subprocess.run([args.app_python, __file__, "--build", str(output)], cwd=ROOT, check=True)
    if args.browser == "webkit":
        with serve(output / "public") as url:
            browser_suite(output,args,url)
    else:
        browser_suite(output,args)


if __name__=="__main__":
    main()
