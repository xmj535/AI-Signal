"""Run browser checks and capture workbench screenshots with fixed test data."""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from base64 import b64encode
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASELINES = HERE / "baselines"
# Avoid reusing partially rasterized tiles at continuous corners.
CHROMIUM_ARGS = ["--disable-partial-raster"]
DESKTOP = {"width": 1440, "height": 900}
MOBILE = {"width": 390, "height": 844}
SMALL = {"width": 320, "height": 568}
FAILED = "/issues/2026-11-20"
DRAFT = "/issues/2026-11-21/preview?version=1"
STALE_DRAFT = "/issues/2026-11-21/preview?version=99"
MODEL_CONFLICT = "/issues/2026-11-21/regenerate"


@contextmanager
def fixture_server(app_python, output, *, model="", before_cutoff=False, validation_retry=False,
                   stage_timer=False, draft_review=False, validation_timer=False, schedule=False, legacy_artifacts=False,
                   schedule_timer=False, config_probes=False, detail_errors=False, auth=False,
                   published_deletion=False, github_dedup="", name="server"):
    with TemporaryDirectory(prefix="ai-signal-ui-") as directory, (output / f"{name}.log").open("wb") as log:
        process = subprocess.Popen(
            [app_python, "-u", str(HERE / "fixture_server.py"), directory], cwd=ROOT,
            stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                 "DEEPSEEK_MODEL": model,
                 "AI_SIGNAL_UI_VALIDATION_RETRY": "1" if validation_retry else "",
                 "AI_SIGNAL_UI_DRAFT_REVIEW": "1" if draft_review else "",
                 "AI_SIGNAL_UI_VALIDATION_TIMER": "1" if validation_timer else "",
                 "AI_SIGNAL_UI_STAGE_TIMER": "1" if stage_timer else "",
                 "AI_SIGNAL_UI_SCHEDULE": "1" if schedule else "",
                 "AI_SIGNAL_UI_LEGACY_ARTIFACTS": "1" if legacy_artifacts else "",
                 "AI_SIGNAL_UI_GITHUB_DEDUP": github_dedup,
                 "AI_SIGNAL_UI_PUBLISHED_DELETION": str(published_deletion) if published_deletion else "",
                 "AI_SIGNAL_UI_CONFIG_PROBES": "1" if config_probes else "",
                 "AI_SIGNAL_UI_DETAIL_ERRORS": "1" if detail_errors else "",
                 "AI_SIGNAL_UI_SCHEDULE_TIMER": "1" if schedule_timer else "",
                 "AI_SIGNAL_UI_AUTH": "1" if auth else "",
                 "AI_SIGNAL_UI_BEFORE_CUTOFF": "1" if before_cutoff else ""},
        )
        try:
            port_file = Path(directory) / "port.txt"
            deadline = monotonic() + 15
            while monotonic() < deadline and process.poll() is None:
                if port_file.exists() and (port := port_file.read_text(encoding="ascii")):
                    base = f"http://127.0.0.1:{port}"
                    yield (base, Path(directory)) if schedule or auth else base
                    return
                sleep(.05)
            raise RuntimeError(f"隔离工作台启动失败，见 {output / (name + '.log')}")
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def screenshot(page, output, name, *, target=None, wait_frames=True):
    page.evaluate("document.fonts.ready")
    page.locator(".logo-wide").evaluate("image => image.decode()")
    if wait_frames:
        page.bring_to_front()
        wait_for_capture_layout(page.locator("html"), descendants=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
    capture = page if target is None else target
    capture.screenshot(path=output / f"{name}.png", animations="disabled", caret="hide", scale="css")


def wait_for_capture_layout(target, *, descendants=False):
    assert target.evaluate("""async (element, descendants) => {
      await document.fonts.ready;
      await Promise.allSettled(element.getAnimations({subtree: descendants})
        .filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime))
        .map(animation => animation.finished));
      const bounds = () => {
        const {x, y, width, height} = element.getBoundingClientRect();
        return [x, y, width, height, innerWidth, innerHeight, scrollX, scrollY].join(',');
      };
      const nextFrame = () => new Promise(done => requestAnimationFrame(done));
      for (let frame = 0; frame < 30; frame++) {
        const before = bounds();
        await nextFrame();
        if (bounds() !== before) continue;
        await nextFrame();
        if (bounds() === before) return true;
      }
      return false;
    }""", descendants), "截图区域的布局或滚动位置未稳定"


def screenshot_dialog(page, output, name, dialog):
    wait_for_capture_layout(dialog)
    # Keep the backdrop through the rounded corners independent of compositor blur.
    backdrop = dialog.evaluate_handle("""dialog => {
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(`
        #${dialog.id}[open] { scale: none; transition: none; animation: none; }
        #${dialog.id}::backdrop { backdrop-filter: none; background: #f8faf9; }
      `);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
      return sheet;
    }""")
    try:
        screenshot(page, output, name, target=dialog)
    finally:
        backdrop.evaluate("sheet => { document.adoptedStyleSheets = document.adoptedStyleSheets.filter(active => active !== sheet); }")
        backdrop.dispose()


def rendered_fonts(page):
    page.evaluate("document.fonts.ready")
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("DOM.enable")
        cdp.send("CSS.enable")
        root = cdp.send("DOM.getDocument")["root"]["nodeId"]
        fonts = set()
        for selector in ("h1", ".eyebrow", ".lead", ".focus-title", ".metric-caption"):
            node = cdp.send("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
            fonts.update(font["postScriptName"] for font in
                         cdp.send("CSS.getPlatformFontsForNode", {"nodeId": node})["fonts"])
        assert fonts, "未能识别截图实际使用的字体"
        return sorted(fonts)
    finally:
        cdp.detach()


def calendar(page):
    page.get_by_role("button", name="新建期次").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    return page.get_by_role("dialog")


def choose_model(group, name):
    toggle = group.locator("details:not([open]) > summary")
    if toggle.count():
        toggle.press("Enter")
    option = group.get_by_role("radio", name=name, exact=True)
    option.locator("..").locator("strong").click()
    expect(option).to_be_checked()


def dialog_bounds(dialog):
    assert dialog.evaluate("""dialog => {
      const body = dialog.querySelector('.create-body');
      return dialog.scrollTop === 0 && body.scrollWidth <= body.clientWidth &&
        [...dialog.querySelectorAll('.dialog-head, .dialog-actions, [data-close-dialog], #createSubmit')].every(node => {
          const rect = node.getBoundingClientRect();
          return rect.top >= 0 && rect.bottom <= innerHeight && rect.left >= 0 && rect.right <= innerWidth;
        });
    }""")

def capture_mobile_drawer(context, base, output):
    page = context.new_page()
    assert page.goto(base + "/").ok
    page.locator("#menuBtn").click()
    sidebar = page.locator("#sidebar")
    expect(sidebar).to_have_class(re.compile(r"\bmobile-open\b"))
    wait_for_capture_layout(sidebar)
    # A settled translation can still put the logo on a compositor layer.
    sidebar.evaluate("element => { element.style.transform = 'none'; }")
    screenshot(page, output, "mobile-drawer")
    page.close()


def visual_cases(context, base, output, device):
    page = context.new_page()
    fonts = []
    for name, path in (("overview", "/"), ("list", "/issues?status=ready"), ("failure", FAILED),
                       ("draft", DRAFT), ("published", "/issues/2026-11-19/published")):
        if device == "mobile" and name == "list":
            page.mouse.move(0, 0)
        assert page.goto(base + path).ok, path
        if device == "desktop" and name == "overview":
            fonts = rendered_fonts(page)
        if device == "mobile" and name == "list":
            expect(page.locator("#menuBtn")).to_have_css("color", "rgb(114, 129, 123)")
        if name == "failure":
            page.get_by_role("link", name="查看阶段记录", exact=True).click()
            expect(page.get_by_role("button", name="收起阶段记录 AI 整理")).to_be_visible()
            page.evaluate("window.scrollTo(0, 0)")
            page.mouse.move(0, 0)
            if device == "mobile":
                expect(page.locator("#menuBtn")).to_have_css("color", "rgb(114, 129, 123)")
                page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        screenshot(page, output, f"{device}-{name}")
        if device == "mobile" and name == "overview":
            capture_mobile_drawer(context, base, output)
        if device == "desktop" and name == "overview":
            page.locator("#collapseBtn").click()
            expect(page.locator(".logo-icon")).to_be_visible()
            screenshot(page, output, "desktop-collapsed")
            page.locator("#collapseBtn").click()
            calendar(page)
            screenshot(page, output, "desktop-calendar")
        if device == "mobile" and name == "draft":
            # mobile_publish covers the real tap. Capture the initial dialog without pointer feedback.
            page.get_by_role("button", name="确认发布").evaluate("button => button.click()")
            dialog = page.get_by_role("dialog")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_role("button", name="取消")).to_be_focused()
            screenshot_dialog(page, output, "mobile-confirm", dialog)
    if device == "desktop":
        assert page.goto(base + STALE_DRAFT).status == 409
        expect(page.get_by_role("heading", name="请核对操作")).to_be_visible()
        screenshot(page, output, "desktop-conflict")
    page.close()
    return fonts


def issue_toolbar_cases(context, base, output):
    page = context.new_page()
    for width, height in ((1440, 900), (390, 844), (320, 568)):
        page.set_viewport_size({"width": width, "height": height})
        page.goto(base + "/issues")
        search = page.get_by_role("searchbox", name="搜索期次日期")
        filters = page.locator(".filters")
        a, b = search.bounding_box(), filters.bounding_box()
        if width == 1440:
            assert a["x"] + a["width"] <= b["x"]
        else:
            assert a["y"] + a["height"] <= b["y"]
        screenshot(page, output, f"v13-toolbar-{width}")
        search.focus()
        page.keyboard.press("Tab")
        expect(filters.locator('[data-filter="all"]')).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(search).to_be_focused()
        search.fill("2026-11-21")
        ready = filters.locator('[data-filter="ready"]')
        ready.press("Enter")
        expect(page).to_have_url(base + "/issues?status=ready&q=2026-11-21")
        expect(ready).to_have_attribute("aria-current", "true")
        expect(page.locator(".edition-row:visible")).to_have_count(1)
        page.wait_for_function("""() => {
          const active = document.querySelector(".filter.active").getBoundingClientRect();
          const slider = document.querySelector(".filter-slider").getBoundingClientRect();
          return Math.abs(active.left - slider.left) < 1 && Math.abs(active.width - slider.width) < 1;
        }""")
        page.go_back()
        expect(search).to_have_value("2026-11-21")
        expect(filters.locator('[data-filter="all"]')).to_have_attribute("aria-current", "true")
    page.close()


def interaction_cases(context, base, reduced):
    page = context.new_page()
    page.add_init_script("""window.uiAnimations = [];
        const animate = Element.prototype.animate;
        Element.prototype.animate = function (frames, options) {
            window.uiAnimations.push([this.id, this.classList.contains('page-layer'), options.duration]);
            return animate.call(this, frames, options);
        };""")
    page.goto(base + "/")
    header = page.locator(".topbar").bounding_box()
    page.get_by_role("link", name="全部期次").click()
    layer = page.locator(".page-layer:not(.is-exiting)")
    expect(layer.get_by_role("heading", name="全部期次")).to_be_focused()
    expect(page.locator(".page-layer")).to_have_count(1)
    assert page.locator(".topbar").bounding_box() == header
    assert page.evaluate("window.scrollY") == 0
    assert page.evaluate("uiAnimations.some(([, layer, duration]) => layer && duration===250)") == (not reduced)
    search = page.get_by_role("searchbox", name="搜索期次日期")
    search.fill("2099")
    expect(page.get_by_text("没有匹配的期次")).to_be_visible()
    page.get_by_role("link", name="重置筛选").click()
    expect(page).to_have_url(base + "/issues")
    expect(search).to_have_value("")
    expect(page.locator(".page-layer")).to_have_count(1)
    search.fill("2026-11-21")
    ready = page.locator('[data-filter="ready"]')
    ready.click()
    expect(ready).to_have_attribute("aria-current", "true")
    assert page.locator(".filter-slider").evaluate("e=>parseFloat(getComputedStyle(e).transitionDuration)") == (0 if reduced else .22)
    expect(page.get_by_role("heading", name="待审草稿")).to_be_visible()
    row = page.locator('.edition-row:visible')
    expect(row).to_have_count(1)
    if not reduced:
        row.hover()
        expect(row.locator(".row-arrow")).to_have_css("transform", "matrix(1, 0, 0, 1, 3, 0)")
    assert page.evaluate("uiAnimations.some(([id,, duration]) => id==='issueList' && duration===180)") == (not reduced)
    row.click()
    expect(page.get_by_role("heading", name="2026-11-21")).to_be_focused()
    stage = page.get_by_role("button", name="查看阶段记录 AI 整理")
    stage.press("Enter")
    expect(page.get_by_role("button", name="收起阶段记录 AI 整理")).to_have_attribute("aria-expanded", "true")
    assert page.locator("#stage-extra-analyze").evaluate("e=>parseFloat(getComputedStyle(e).transitionDuration)") == (0.00001 if reduced else .24)
    page.get_by_role("link", name="预览草稿").click()
    expect(page.get_by_role("heading", name="简报内容")).to_be_focused()
    page.get_by_role("link", name="全球科技", exact=False).click()
    expect(page.locator("#technology")).to_be_visible()
    publish = page.locator("[data-open-dialog=confirm-publication]")
    publish.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("button", name="取消")).to_be_focused()
    duration = dialog.evaluate("""e => parseFloat(getComputedStyle(e)[
        CSS.supports('transition-behavior:allow-discrete') ? 'transitionDuration' : 'animationDuration'])""")
    assert duration == (.00001 if reduced else .18 if dialog.evaluate("CSS.supports('transition-behavior:allow-discrete')") else .22)
    page.keyboard.press("Escape")
    expect(publish).to_be_focused()
    page.goto(base + "/")
    dialog = calendar(page)
    expect(dialog.get_by_role("heading", name="新建制作期次")).to_be_focused()
    expect(dialog.locator("#newDate")).to_have_value("2026-11-22")
    expect(dialog.locator('button[data-date="2026-11-23"]')).to_be_disabled()
    expect(dialog.locator("#create-model")).to_contain_text("Flash")
    page.keyboard.press("Escape")
    expect(page.get_by_role("button", name="新建期次")).to_be_focused()
    dialog = calendar(page)
    expect(dialog.locator("#create-model")).to_contain_text("Flash")
    expect(dialog.get_by_role("radio")).to_have_count(0)
    dialog.get_by_role("button", name="上个月").click()
    assert page.evaluate("uiAnimations.some(([id,, duration]) => id==='calendarGrid' && duration===190)") == (not reduced)
    dialog.get_by_role("button", name="下个月").click()
    dialog.locator('button[data-date="2026-11-22"]').press("ArrowLeft")
    existing_day = dialog.locator('button[data-date="2026-11-21"]')
    expect(existing_day).to_be_focused()
    existing_day.press("End")
    expect(dialog.locator('button[data-date="2026-11-22"]')).to_be_focused()
    page.keyboard.press("ArrowLeft")
    existing_day.press("Enter")
    expect(existing_day).to_be_focused()
    expect(dialog.locator("#create-model")).to_be_hidden()
    expect(dialog.locator("#create-model input")).to_be_disabled()
    with page.expect_request(lambda request: request.url.endswith("/issues/2026-11-21")) as opened:
        dialog.get_by_role("button", name="查看期次").click()
    assert opened.value.method == "GET"
    expect(page.locator("#toast")).to_contain_text("已打开期次详情")
    page.close()


def mobile_keyboard(context, base, reduced):
    page = context.new_page()
    page.goto(base + "/issues?q=2026-11-21")
    page.locator(".filters.has-slider").wait_for()
    search = page.get_by_role("searchbox")
    fold, menu = page.locator("#collapseBtn"), page.locator("#menuBtn")
    for collapsed in (False, True):
        page.set_viewport_size({"width": 761, "height": 844})
        expect(fold).to_be_visible()
        if collapsed:
            fold.press("Enter")
        fold.focus()
        page.set_viewport_size({"width": 760, "height": 844})
        expect(menu).to_be_focused()
        page.keyboard.press("Enter")
        expect(menu).to_have_attribute("aria-expanded", "true")
        duration = page.locator(".sidebar").evaluate("e=>parseFloat(getComputedStyle(e).transitionDuration)")
        assert duration == (0 if reduced else .22)
        page.keyboard.press("Escape")
        expect(menu).to_be_focused()
        page.set_viewport_size({"width": 761, "height": 844})
        expect(fold).to_be_focused()
    search.focus()
    page.set_viewport_size({"width": 320, "height": 700})
    expect(search).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.close()


def check_model_dialog_reopens(page, opener, check_and_select):
    dialog = page.get_by_role("dialog")
    for reason in ("取消", "关闭弹窗", "Escape"):
        opener.press("Enter")
        expect(dialog.get_by_role("button", name="取消")).to_be_focused()
        check_and_select(dialog)
        if reason == "Escape":
            page.keyboard.press("Escape")
        else:
            dialog.get_by_role("button", name=reason, exact=True).click()
        expect(dialog).to_be_hidden()
        expect(opener).to_be_focused()


def model_actions(context, base, output):
    page = context.new_page()
    page.goto(base + "/")
    page.get_by_role("link", name="模型设置").press("Enter")
    expect(page.get_by_role("heading", name="模型设置")).to_be_focused()
    expect(page).to_have_title("模型设置 · AISignal 工作台")
    expect(page.locator("#breadcrumbCurrent")).to_have_text("模型设置")
    group = page.get_by_role("group", name="默认模型")
    save = page.get_by_role("button", name="保存设置")
    restore = page.get_by_role("button", name="恢复部署默认")
    effective = page.locator("#effective-model")
    expect(group.get_by_role("radio")).to_have_count(2)
    expect(effective).to_have_text("deepseek-flash")
    expect(restore).to_have_count(0)
    expect(save).to_be_disabled()
    choose_model(group, "Flash")
    save.click()
    expect(page.get_by_text("工作台设置", exact=True)).to_be_visible()
    choose_model(group, "Pro")
    expect(effective).to_have_text("deepseek-flash")
    expect(page.get_by_text("有未保存的更改")).to_be_visible()
    screenshot(page, output, "desktop-deepseek-unsaved")
    page.get_by_role("button", name="恢复选择").click()
    expect(group.get_by_role("radio", name="Flash")).to_be_checked()
    expect(page.get_by_text("有未保存的更改")).to_have_count(0)
    expect(save).to_be_disabled()
    group.get_by_role("radio", name="Flash").press("ArrowRight")
    expect(group.get_by_role("radio", name="Pro")).to_be_focused()
    expect(group.get_by_role("radio", name="Pro")).to_be_checked()
    posts = []
    page.on("request", lambda request: posts.append(request) if request.method == "POST"
            and request.url.endswith("/settings/deepseek") else None)
    with page.expect_navigation():
        save.evaluate("button => { const form = button.form; form.requestSubmit(); form.requestSubmit(); }")
    assert len(posts) == 1
    expect(page.get_by_text("默认模型设置已保存。")).to_be_visible()
    expect(page.locator("#effective-model")).to_have_text("deepseek-v4-pro")
    screenshot(page, output, "desktop-deepseek-settings")
    page.reload()
    expect(group.get_by_role("radio", name="Pro")).to_be_checked()
    expect(page.get_by_text("默认模型设置已保存。")).to_have_count(0)
    for width in (920, 810, 761):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert all(option.bounding_box()["height"] >= 44 for option in group.locator("label").all())
    columns = group.locator(".model-option-grid").evaluate("e => getComputedStyle(e).gridTemplateColumns")
    assert len(columns.split()) == 1
    narrow = context.new_page()
    narrow.set_viewport_size({"width": 761, "height": 800})
    assert narrow.goto(base + "/settings/deepseek").ok
    expect(narrow.locator("#effective-model")).to_have_text("deepseek-v4-pro")
    screenshot(narrow, output, "narrow-desktop-deepseek-settings")
    narrow.close()
    page.set_viewport_size(DESKTOP)
    choose_model(group, "Flash")
    save.click()
    expect(effective).to_have_text("deepseek-flash")
    expect(restore).to_have_count(0)
    expect(page.get_by_text("内建默认值", exact=True)).to_have_count(0)
    token = page.locator(".settings-form input[name=csrf]").input_value()
    rejected = page.request.post(base + "/settings/deepseek", form={"csrf": token, "model": "invalid"})
    assert rejected.status == 400 and "请选择 Flash" in rejected.text()
    choose_model(group, "Pro")
    save.click()
    expect(effective).to_have_text("deepseek-v4-pro")

    page.get_by_role("link", name="工作概览", exact=True).click()
    expect(page.get_by_role("heading", name="工作概览")).to_be_focused()
    page.go_back()
    expect(group.get_by_role("radio", name="Pro")).to_be_checked()
    expect(save).to_be_disabled()

    page.goto(base + "/")
    dialog = calendar(page)
    dialog.locator('[data-date="2026-11-21"]').click()
    dialog_bounds(dialog)
    month = dialog.locator(".calendar-panel").bounding_box()
    summary = dialog.locator(".create-selection").bounding_box()
    assert abs(month["x"] - summary["x"]) <= 1 and summary["y"] >= month["y"] + month["height"]
    screenshot(page, output, "desktop-calendar-existing")
    page.keyboard.press("Escape")

    page.goto(base + FAILED)
    choose_model(page.locator("#retry-model"), "Pro")
    page.mouse.move(0, 0)
    screenshot(page, output, "desktop-deepseek-retry")
    page.get_by_role("button", name="重试制作").press("Enter")
    usage = page.locator("#usage-toggle")
    usage.press("Enter")
    expect(page.locator("#usage-requests")).to_have_attribute("open", "")
    expect(page.get_by_role("link", name="预览草稿")).to_be_visible(timeout=15000)
    expect(page.locator("#stage-analyze")).to_contain_text("deepseek-v4-pro")
    expect(usage).to_have_text("调用明细（3）")
    expect(usage).to_be_focused()
    expect(page.locator("#usage-requests")).to_have_attribute("open", "")
    unmatched = page.locator("#usage-requests li").last
    expect(unmatched).to_contain_text("未能识别")
    expect(unmatched).not_to_contain_text("待核价")
    expect(unmatched).to_contain_text("395")
    expect(page.locator("#usage-total_tokens")).to_have_text("790")
    unmatched.evaluate("el => el.scrollIntoView({block: 'center'})")
    screenshot(page, output, "desktop-deepseek-response-model")

    settings_tab = context.new_page()
    settings_tab.goto(base + "/settings/deepseek")
    settings_group = settings_tab.get_by_role("group", name="默认模型")
    choose_model(settings_group, "Flash")
    settings_tab.get_by_role("button", name="保存设置").click()
    expect(settings_tab.locator("#effective-model")).to_have_text("deepseek-flash")
    page.goto(base + DRAFT)
    regenerate = page.get_by_role("button", name="重新整理")

    def select_pro(dialog):
        control = dialog.locator("#regeneration-model")
        summary = control.locator("summary")
        expect(summary).to_contain_text("Flash")
        expect(control.locator("details")).not_to_have_attribute("open", "")
        expect(control.locator('input[name="model"][value=""]')).to_be_checked()
        choose_model(control, "Pro")
        summary.press("Enter")
        expect(summary).to_contain_text("Pro")
        summary.press("Enter")
        expect(control.get_by_role("radio", name="Pro")).to_be_checked()

    check_model_dialog_reopens(page, regenerate, select_pro)
    choose_model(settings_group, "Pro")
    settings_tab.get_by_role("button", name="保存设置").click()
    expect(settings_tab.locator("#effective-model")).to_have_text("deepseek-v4-pro")
    settings_tab.close()
    status_url = base + "/issues/2026-11-21/status"
    before = page.request.get(status_url).json()
    regenerate.press("Enter")
    dialog = page.get_by_role("dialog")
    screenshot(page, output, "desktop-deepseek-regenerate")
    expect(dialog.locator("#regeneration-model summary")).to_contain_text("Flash")
    with page.expect_response(lambda response: response.url.endswith(MODEL_CONFLICT)) as conflict:
        dialog.get_by_role("button", name="确认重新整理").press("Enter")
    assert conflict.value.status == 409
    expect(page.get_by_text("默认模型已从 Flash 改为 Pro，请核对后重新提交")).to_be_visible()
    after = page.request.get(status_url).json()
    for field in ("pending", "attempts", "version", "ai_usage"):
        assert after[field] == before[field], field
    screenshot(page, output, "desktop-stale-default-conflict")
    page.goto(base + DRAFT)
    regenerate.press("Enter")
    expect(dialog.locator("#regeneration-model summary")).to_contain_text("Pro")
    screenshot(page, output, "desktop-default-reconfirmed")
    dialog.get_by_role("button", name="确认重新整理").press("Enter")
    expect(page.get_by_role("link", name="预览草稿")).to_have_attribute("href", re.compile(r"version=2$"), timeout=15000)
    expect(page.locator("#stage-analyze")).to_contain_text("deepseek-v4-pro")
    expect(page.locator("#usage-toggle")).to_have_text("调用明细（1）")
    expect(page.locator(".usage-panel")).to_contain_text("历史整理记录")
    page.close()


def calendar_switching(context, base, output, viewports):
    page = context.new_page()
    for viewport in viewports:
        width = viewport["width"]
        activate = "click" if viewport == DESKTOP else "tap"
        page.set_viewport_size(viewport)
        page.goto(base + "/")
        opener = page.get_by_role("button", name="新建期次")
        opener.evaluate("button => button.style.webkitTapHighlightColor = 'transparent'")
        getattr(opener, activate)()
        dialog = page.get_by_role("dialog")
        panel = dialog.locator(".calendar-panel")
        body = dialog.locator(".create-body")
        assert body.evaluate("e => e.scrollTop") == 0
        screenshot(page, output, f"calendar-{width}-new")
        initial = panel.bounding_box()

        shifts = []
        for date in ("2026-11-21", "2026-11-22", "2026-11-21"):
            existing = date == "2026-11-21"
            getattr(dialog.locator(f'[data-date="{date}"]'), activate)()
            expect(dialog.locator("#newDate")).to_have_value(date)
            expect(dialog.locator("#create-model")).to_be_visible(visible=not existing)
            expect(dialog.locator("#create-model input")).to_be_enabled(enabled=not existing)
            assert body.evaluate("e => e.scrollTop") == 0
            bounds = panel.bounding_box()
            shifts.append(abs(bounds["y"] - initial["y"]))
            assert abs(bounds["width"] - initial["width"]) <= 1, (viewport, initial, bounds)
            dialog_bounds(dialog)
        assert max(shifts) <= 1, f"{width}px 日历顶部偏移 {shifts}px"
        print(f"{width}×{viewport['height']} 日历顶部最大偏移 {max(shifts):.2f} px", flush=True)
        if viewport == DESKTOP:
            size = dialog.bounding_box()
            assert size["width"] <= 520 and size["height"] <= 500, size
            print(f"桌面已有期次弹窗 {size['width']:g}×{size['height']:.2f} px", flush=True)
        screenshot(page, output, f"calendar-{width}-existing")

        methods = []
        def remember(request):
            if request.url.startswith(base + "/issues"):
                methods.append(request.method)

        page.on("request", remember)
        getattr(dialog.get_by_role("button", name="查看期次"), activate)()
        expect(page).to_have_url(base + "/issues/2026-11-21")
        assert methods and set(methods) == {"GET"}
        page.remove_listener("request", remember)
    page.close()


def capture_mobile_model_dialogs(context, base, output):
    # Use fresh pages and programmatic actions so pointer feedback stays out of these screenshots.
    for viewport, name in ((MOBILE, "mobile-model-inherited"), (SMALL, "small-calendar-model")):
        page = context.new_page()
        page.set_viewport_size(viewport)
        page.goto(base + "/issues")
        page.get_by_role("button", name="新建期次").evaluate("button => button.click()")
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("heading", name="新建制作期次")).to_be_focused()
        model = dialog.locator("#create-model")
        expect(model).to_contain_text("Pro")
        expect(model.locator('input[name="displayed_default"]')).to_have_value("deepseek-v4-pro")
        expect(model.get_by_role("radio")).to_have_count(0)
        dialog.locator(".create-body").evaluate("e => e.scrollTop = e.scrollHeight")
        dialog_bounds(dialog)
        screenshot(page, output, name)
        page.close()


def mobile_publish(context, base, output):
    page = context.new_page()
    page.goto(base + "/settings/deepseek")
    expect(page.locator("#effective-model")).to_have_text("deepseek-v4-pro")
    screenshot(page, output, "mobile-deepseek-settings")
    page.set_viewport_size(SMALL)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert all(option.bounding_box()["height"] >= 44 for option in page.locator("#default-model label").all())
    page.set_viewport_size(MOBILE)
    page.goto(base + "/")
    menu = page.locator("#menuBtn")
    menu.tap()
    expect(menu).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".sidebar").get_by_role("link", name="模型设置", exact=True)).to_be_visible()
    page.locator(".sidebar").get_by_role("link", name="全部期次").tap()
    expect(page.get_by_role("heading", name="全部期次")).to_be_focused()
    expect(menu).to_have_attribute("aria-expanded", "false")
    create = page.get_by_role("button", name="新建期次")
    # The browser's touch highlight can linger behind the translucent dialog.
    create.evaluate("button => button.style.webkitTapHighlightColor = 'transparent'")
    create.tap()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading", name="新建制作期次")).to_be_focused()
    page.set_viewport_size(SMALL)
    # Allow the resized viewport to paint the dialog before measuring its bounds.
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    dialog_bounds(dialog)
    body = dialog.locator(".create-body")
    assert body.evaluate("e => e.scrollTop === 0")
    assert page.evaluate("getComputedStyle(document.documentElement).overflowY === 'hidden'")
    background = page.evaluate("window.scrollY")
    body.evaluate("e => e.scrollTop = e.scrollHeight")
    dialog_bounds(dialog)
    dialog.get_by_role("button", name="关闭弹窗").click(trial=True)
    dialog.get_by_role("button", name="开始制作").click(trial=True)
    assert page.evaluate("window.scrollY") == background
    page.keyboard.press("Escape")
    expect(create).to_be_focused()
    create.tap()
    expect(dialog.get_by_role("heading", name="新建制作期次")).to_be_focused()
    assert body.evaluate("e => e.scrollTop === 0")
    dialog_bounds(dialog)
    page.set_viewport_size(MOBILE)
    expect(dialog.locator("#create-model")).to_contain_text("Pro")
    expect(dialog.get_by_role("radio")).to_have_count(0)
    dialog_bounds(dialog)
    capture = context.new_page()
    assert capture.goto(base + "/issues").ok
    capture.get_by_role("button", name="新建期次").evaluate("button => button.click()")
    captured_dialog = capture.get_by_role("dialog")
    expect(captured_dialog.get_by_role("heading", name="新建制作期次")).to_be_focused()
    expect(captured_dialog.locator("#create-model")).to_contain_text("Pro")
    expect(captured_dialog.locator('input[name="displayed_default"]')).to_have_value("deepseek-v4-pro")
    assert captured_dialog.locator(".create-body").evaluate("element => element.scrollTop === 0")
    dialog_bounds(captured_dialog)
    screenshot(capture, output, "mobile-deepseek-create")
    capture.close()
    with page.expect_request(lambda request: request.method == "POST" and request.url.endswith("/issues")) as created:
        dialog.get_by_role("button", name="开始制作").tap()
    assert {"date=2026-11-22", "displayed_default=deepseek-v4-pro"} <= set(created.value.post_data.split("&"))
    page.wait_for_url("**/issues/2026-11-22")
    preview = page.get_by_role("link", name="预览草稿")
    expect(preview).to_be_visible(timeout=15000)
    expect(page.locator("#stage-analyze")).to_contain_text("deepseek-v4-pro")
    preview.tap()
    page.get_by_role("button", name="确认发布").tap()
    page.get_by_role("dialog").get_by_role("button", name="确认发布").tap()
    published = page.get_by_role("link", name="查看简报")
    expect(published).to_be_visible(timeout=15000)
    published.tap()
    expect(page).to_have_url(base + "/issues/2026-11-22/published")
    page.get_by_role("link", name="全球科技", exact=False).tap()
    expect(page.locator("#technology")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.close()


def invalid_config_and_cutoff(context, base, output):
    page = context.new_page()
    page.goto(base + "/settings/deepseek")
    expect(page.get_by_text("环境配置异常")).to_be_visible()
    expect(page.get_by_role("button", name="恢复部署默认")).to_have_count(0)
    assert "invalid/model" not in page.locator("main").inner_text()
    screenshot(page, output, "desktop-deepseek-invalid")
    def open_window(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "closed": "2026-11-22"})

    page.goto(base + "/")
    page.route("**/issues/calendar", open_window, times=1)
    dialog = calendar(page)
    expect(dialog.get_by_role("button", name="开始制作")).to_be_disabled()
    expect(dialog.get_by_role("link", name="前往模型设置")).to_be_visible()
    dialog.locator('[data-date="2026-11-21"]').click()
    dialog.get_by_role("button", name="查看期次").click()
    expect(page).to_have_url(base + "/issues/2026-11-21")
    page.goto(base + "/settings/deepseek")
    choose_model(page.get_by_role("group", name="默认模型"), "Flash")
    page.get_by_role("button", name="保存设置").click()
    expect(page.locator("#effective-model")).to_have_text("deepseek-flash")
    expect(page.get_by_role("button", name="恢复部署默认")).to_have_count(0)

    page.goto(base + "/")
    dialog = calendar(page)
    expect(dialog.locator("#newDate")).to_have_value("2026-11-21")
    expect(dialog.locator('[data-date="2026-11-22"]')).to_be_disabled()
    dialog.get_by_role("button", name="今天", exact=True).press("Enter")
    expect(dialog.locator("#newDate")).to_have_value("2026-11-22")
    expect(dialog.get_by_text("该期尚未到北京时间 08:00 截止点。")).to_be_visible()
    expect(dialog.get_by_role("button", name="开始制作")).to_be_disabled()
    expect(dialog.locator("#create-model")).to_be_hidden()
    expect(dialog.locator("#windowEnd")).to_have_text("11/22 08:00")
    expect(dialog.locator("#windowEnd")).to_have_attribute("datetime", "2026-11-22T08:00:00+08:00")
    capture = context.new_page()
    capture.goto(base + "/")
    calendar_dialog = capture.locator("dialog.create-dialog")
    capture.get_by_role("button", name="新建期次").press("Enter")
    expect(calendar_dialog.locator("#newDate")).to_have_value("2026-11-21")
    calendar_dialog.get_by_role("button", name="今天", exact=True).press("Enter")
    expect(calendar_dialog.locator("#newDate")).to_have_value("2026-11-22")
    expect(calendar_dialog.get_by_role("button", name="开始制作")).to_be_disabled()
    screenshot_dialog(capture, output, "desktop-calendar-before-cutoff", calendar_dialog)
    capture.close()
    page.close()


def legacy_settings_without_js(browser, base, legacy_model):
    with browser.new_context(java_script_enabled=False, viewport=SMALL) as context:
        page = context.new_page()
        page.goto(base + "/settings/deepseek")
        expect(page.locator("#effective-model")).to_have_text(legacy_model)
        expect(page.get_by_text("环境配置", exact=True)).to_be_visible()
        group = page.get_by_role("group", name="默认模型")
        expect(page.get_by_role("button", name="恢复部署默认")).to_have_count(0)
        choose_model(group, "Pro")
        save = page.get_by_role("button", name="保存设置")
        save.click()
        expect(page.locator("#effective-model")).to_have_text("deepseek-v4-pro")
        expect(page.get_by_role("button", name="恢复部署默认")).to_have_count(0)


def desktop_pro_creation(context, base):
    page = context.new_page()
    page.goto(base + "/")
    with page.expect_response("**/issues/calendar"):
        page.route("**/issues/calendar", lambda route: route.fulfill(json={
            "today": "2027-01-01", "closed": "2027-01-01", "latest": None, "dates": [],
        }), times=1)
        dialog = calendar(page)
    expect(dialog.locator("#windowStart")).to_have_text("2026年12月31日 08:00")
    expect(dialog.locator("#windowEnd")).to_have_text("2027年1月1日 08:00")
    page.keyboard.press("Escape")
    dialog = calendar(page)
    expect(dialog.locator("#create-model")).to_contain_text("Pro")
    settings = context.new_page()
    settings.goto(base + "/settings/deepseek")
    group = settings.get_by_role("group", name="默认模型")
    choose_model(group, "Flash")
    settings.get_by_role("button", name="保存设置").click()
    payload = dialog.locator("form").evaluate("form => Object.fromEntries(new FormData(form))")
    rejected = page.request.post(base + "/issues", form=payload)
    assert rejected.status == 409 and "默认模型已从 Pro 改为 Flash" in rejected.text()
    assert page.request.get(base + "/issues/2026-11-22/status").status == 404
    choose_model(group, "Pro")
    settings.get_by_role("button", name="保存设置").click()
    settings.close()
    page.goto(base + "/issues/2026-11-22")
    expect(page.locator("#start-model")).to_contain_text("Pro")
    expect(page.locator("#start-model").get_by_role("radio")).to_have_count(0)
    with page.expect_request(lambda request: request.method == "POST" and request.url == base + "/issues") as created:
        page.get_by_role("button", name="开始制作").press("Enter")
    assert {"date=2026-11-22", "displayed_default=deepseek-v4-pro"} <= set(created.value.post_data.split("&"))
    expect(page.get_by_role("link", name="预览草稿")).to_be_visible(timeout=15000)
    expect(page.locator("#stage-analyze")).to_contain_text("deepseek-v4-pro")
    expect(page.locator("#usage-total_tokens")).to_have_text("0")
    page.close()


def usage_cases(context, base, output, device):
    page = context.new_page()
    page.goto(base + FAILED)
    panel = page.locator(".usage-panel")
    expect(panel).to_contain_text("1 笔用量已知 · 1 笔用量待确认")
    expect(page.locator("#usage-total_tokens")).to_have_text("395")
    page.locator("#usage-toggle").press("Enter")
    expect(panel).to_contain_text("HTTP 429")
    expect(panel).to_contain_text("缓存命中输入")
    page.locator("#usage-heading").evaluate("el => el.scrollIntoView({block: 'start'})")
    screenshot(page, output, f"{device}-deepseek-usage")
    page.goto(base + "/issues/2026-11-19")
    expect(panel).to_contain_text("历史用量未知")
    page.goto(base + "/issues/2026-11-21")
    expect(panel).to_contain_text("历史用量不完整")
    expect(panel.get_by_text("35", exact=True)).to_be_visible()
    panel.locator("h3").evaluate("el => el.scrollIntoView({block: 'start'})")
    screenshot(page, output, f"{device}-deepseek-incomplete-history")
    page.close()


def draft_review_actions(context, base, output, device):
    page = context.new_page()
    page.goto(base + "/issues/2026-11-22")
    touch = device == "mobile"

    def activate(control):
        if touch:
            control.tap()
        else:
            control.press("Enter")

    def expect_tokens(attempt, expected):
        for label, value in expected.items():
            field = attempt.locator("dt", has_text=label).locator("xpath=following-sibling::dd[1]")
            expect(field).to_have_text(value)

    activate(page.get_by_role("button", name="开始制作"))
    preview = page.get_by_role("link", name="预览草稿")
    expect(preview).to_be_visible(timeout=15000)
    page.wait_for_load_state("load")
    analysis_toggle = page.locator("#attempt-toggle-analyze")
    activate(analysis_toggle)
    expect(analysis_toggle).to_have_attribute("aria-expanded", "true")
    first = page.locator("#attempt-analyze-1")
    expect(first).to_contain_text("原有 4 条，全部校验后保留前 3 条")
    activate(first.locator("summary"))
    expect(first.get_by_text("自然停止")).to_be_visible()
    expect_tokens(first, {"输入 Token": "18", "输出 Token": "7", "总 Token": "25", "缓存命中 Token": "0",
                          "缓存未命中 Token": "18"})
    activate(page.locator("#attempt-toggle-validate"))
    validation = page.locator("#stage-validate")
    expect(validation.locator("[data-toggle-stage]")).to_have_attribute("aria-expanded", "true")
    expect(validation).to_contain_text("校验通过")
    expect(validation).to_contain_text("3 条")
    expect(validation.locator(".stage-duration")).not_to_have_text("0 秒")
    first.evaluate("el => el.scrollIntoView({block: 'center'})")
    if touch:
        capture = context.new_page()
        assert capture.goto(base + "/issues/2026-11-22").ok
        for selector in ("#attempt-toggle-analyze", "#analysis-details-toggle-1", "#attempt-toggle-validate"):
            capture.locator(selector).evaluate("control => control.click()")
        captured_first = capture.locator("#attempt-analyze-1")
        expect(captured_first).to_contain_text("原有 4 条，全部校验后保留前 3 条")
        expect(captured_first.get_by_text("自然停止")).to_be_visible()
        expect(capture.locator("#attempt-toggle-validate")).to_have_attribute("aria-expanded", "true")
        wait_for_capture_layout(capture.locator(".workflow-panel"), descendants=True)
        captured_first.evaluate("element => element.scrollIntoView({block: 'center', behavior: 'instant'})")
        screenshot(capture, output, "mobile-draft-review-trimmed")
        capture.close()
    else:
        screenshot(page, output, "desktop-draft-review-trimmed")
    validation.evaluate("el => el.scrollIntoView({block: 'center'})")
    if touch:
        # Render the same expanded stages without the touch feedback from the interaction test.
        capture = context.new_page()
        capture.goto(base + "/issues/2026-11-22")
        for selector in ("#attempt-toggle-analyze", "#analysis-details-toggle-1", "#attempt-toggle-validate"):
            capture.locator(selector).evaluate("control => control.click()")
        captured_stage = capture.locator("#stage-validate")
        expect(captured_stage.locator(".stage-meta")).to_contain_text("校验通过")
        expect(captured_stage.locator("[data-toggle-stage]")).to_have_attribute("aria-expanded", "true")
        expect(capture.locator("#analysis-details-1")).to_have_attribute("open", "")
        captured_stage.evaluate("""async el => {
          const paint = () => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
          await document.fonts.ready;
          await paint();
          const animations = [...el.getAnimations({subtree: true}),
                              ...document.querySelector("#stage-analyze").getAnimations({subtree: true})];
          await Promise.allSettled(animations.map(animation => animation.finished));
          el.scrollIntoView({block: "center", behavior: "instant"});
          await paint();
        }""")
        screenshot(capture, output, "mobile-draft-review-validated")
        capture.close()
    else:
        screenshot(page, output, "desktop-draft-review-validated")

    preview.click()
    page.locator(".preview-header #regenerate-draft").click()
    dialog = page.locator("#confirm-regeneration")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="确认重新整理").click()
    old = page.get_by_role("link", name="只读预览上次草稿 v1")
    expect(old).to_be_visible(timeout=15000)
    expect(page.locator('[data-detail-region="toolbar"] #delete-issue')).to_be_visible()
    expect(page.get_by_text("暂无已校验草稿")).to_have_count(0)
    expect(validation).to_contain_text("本次未进入校验")
    stage_toggle = page.locator("#attempt-toggle-analyze")
    if stage_toggle.get_attribute("aria-expanded") == "false":
        activate(stage_toggle)
    second = page.locator("#attempt-analyze-2")
    expect(second).to_contain_text("第 4 条")
    expect(second).to_contain_text("来源不属于该条已选候选")
    activate(second.locator("summary"))
    expect(second.get_by_text("自然停止")).to_be_visible()
    expect_tokens(second, {"输入 Token": "10（部分待确认）", "输出 Token": "5（部分待确认）",
                           "总 Token": "15（部分待确认）", "缓存命中 Token": "0（部分待确认）"})
    activate(first.locator("summary"))
    expect(first.locator("details")).to_have_attribute("open", "")
    expect(second.locator("details")).to_have_attribute("open", "")
    second.evaluate("el => el.scrollIntoView({block: 'center'})")
    screenshot(page, output, f"{device}-draft-review-failed")

    page.mouse.move(0, 0)
    activate(old)
    expect(page.get_by_text("上一次已校验草稿")).to_be_visible()
    expect(page.get_by_text("只读", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="确认发布")).to_have_count(0)
    activate(page.get_by_role("link", name="全球时事政治"))
    expect(page.get_by_text("时事核验样例 3", exact=True)).to_be_visible()
    expect(page.locator('a[href="https://example.org/world/review-3"]')).to_be_visible()
    expect(page.get_by_text("时事核验样例 4", exact=True)).to_have_count(0)
    screenshot(page, output, f"{device}-draft-review-previous")
    page.close()


def validation_retry_actions(context, base, output):
    page = context.new_page()
    url = base + "/issues/2026-11-22"
    page.goto(url)
    expect(page.get_by_text("优先复用已有整理结果。")).to_be_visible()
    expect(page.locator("#usage-toggle")).to_have_text("调用明细（1）")
    screenshot(page, output, "desktop-model-validation-retry")
    opener = page.get_by_role("button", name="换模型重新整理")

    def select_pro(dialog):
        expect(dialog.get_by_role("button", name="确认重新整理")).to_be_disabled()
        expect(dialog.get_by_role("radio", name="Pro")).not_to_be_checked()
        choose_model(dialog.locator("#switch-model"), "Pro")

    check_model_dialog_reopens(page, opener, select_pro)
    opener.press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text("再次调用 AI", exact=False)).to_be_visible()
    expect(dialog.get_by_role("radio", name="Flash")).to_have_count(0)
    expect(dialog.get_by_role("radio", name="Pro")).not_to_be_checked()
    confirm = dialog.get_by_role("button", name="确认重新整理")
    expect(confirm).to_be_disabled()
    # The reopens above exercise reset and focus. Use a fresh document for that visual state.
    capture = context.new_page()
    capture.goto(url)
    expect(capture.locator("#sidebar .nav-link[aria-current=page]")).to_have_count(0)
    expect(capture.locator("#collapseBtn")).to_have_attribute("aria-expanded", "true")
    capture.get_by_role("button", name="换模型重新整理").press("Enter")
    reset = capture.get_by_role("dialog")
    expect(reset).to_be_visible()
    expect(reset.get_by_role("button", name="取消")).to_be_focused()
    expect(reset.get_by_role("radio", name="Pro")).not_to_be_checked()
    expect(reset.get_by_role("button", name="确认重新整理")).to_be_disabled()
    screenshot_dialog(capture, output, "desktop-switch-model-reset", reset)
    capture.close()

    choose_model(dialog.locator("#switch-model"), "Pro")
    expect(confirm).to_be_enabled()
    page.mouse.move(0, 0)
    screenshot_dialog(page, output, "desktop-model-switch-retry", dialog)
    confirm.press("Enter")
    expect(page.get_by_role("link", name="预览草稿")).to_be_visible(timeout=15000)
    expect(page.locator("#usage-toggle")).to_have_text("调用明细（2）")
    expect(page.locator("#stage-analyze")).to_contain_text("deepseek-v4-pro")
    page.close()


def track_detail_frames(page, selector):
    page.evaluate("""selector => {
        const element = document.querySelector(selector);
        const top = document.querySelector('.topbar').getBoundingClientRect().bottom;
        scrollTo({top: scrollY + element.getBoundingClientRect().top - top - 2, behavior: 'instant'});
        const samples = window.detailFrames = [];
        const record = () => {
            const target = document.querySelector(selector);
            samples.push({top: target?.getBoundingClientRect().top, y: scrollY});
        };
        const frame = () => { record(); window.detailFrame = requestAnimationFrame(frame); };
        frame();
    }""", selector)


def check_detail_frames(page, output, name):
    frames = page.evaluate("""async () => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        cancelAnimationFrame(window.detailFrame);
        return window.detailFrames;
    }""")
    assert len(frames) >= 3
    assert all(abs(frame["top"] - frames[0]["top"]) <= 2 for frame in frames), (name, frames)
    (output / f"{name}-frames.json").write_text(json.dumps(frames, indent=2), encoding="utf-8")


def stage_timer_actions(context, base, output):
    page = context.new_page()
    started_at = datetime(2026, 11, 22, 1, tzinfo=UTC)
    page.add_init_script("""(() => {
      const actualNow = Date.now;
      Date.now = () => Number(sessionStorage.getItem('fixture-stage-now') ?? actualNow());
    })();""")

    def set_time(seconds):
        page.evaluate("now => sessionStorage.setItem('fixture-stage-now', now)",
                      int((started_at + timedelta(seconds=seconds)).timestamp() * 1000))

    page.goto(base + FAILED)
    documents = []
    page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
    set_time(0)
    toggle = page.locator("#attempt-toggle-analyze")
    toggle.press("Enter")
    page.evaluate("window.timerDocumentIntact = true")
    choose_model(page.locator("#retry-model"), "Pro")
    page.get_by_role("button", name="重试制作").press("Enter")
    status_url = base + FAILED + "/status"
    deadline = monotonic() + 8
    while monotonic() < deadline:
        running = page.request.get(status_url).json()
        if running["stage"] == "analyze" and running["status"] == "running" and running["ai_usage"]["pending"] == 2:
            break
        sleep(.05)
    else:
        raise AssertionError("模型替身未进入受控执行状态")
    expect(page.locator("#stage-analyze .stage-meta .status")).to_have_text("进行中")
    expect(page.locator("#issue-failure")).to_have_count(0)
    expect(toggle).to_have_attribute("aria-expanded", "true")
    toggle.focus()
    top = page.locator("#stage-analyze .stage-duration")
    attempt = page.locator("#attempt-analyze-2")
    duration = attempt.locator(".attempt-duration")
    original = page.locator("#attempt-analyze-1 .attempt-duration")
    started = attempt.locator("time").inner_text()
    old_duration = original.inner_text()
    scroll = page.evaluate("window.scrollY")
    for seconds, expected in ((58, "58 秒"), (60, "1 分 0 秒"), (63, "1 分 3 秒")):
        set_time(seconds)
        expect(top).to_have_text(expected)
        expect(duration).to_have_text(expected)
        expect(attempt.locator("time")).to_have_text(started)
        expect(original).to_have_text(old_duration)
        assert page.request.get(status_url).json()["revision"] == running["revision"]
        assert page.evaluate("window.timerDocumentIntact && scrollY === " + str(scroll))
        expect(toggle).to_be_focused()
    toggle.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    screenshot(page, output, "desktop-stage-timer-running")

    attempt_details = attempt.locator("details")
    detail_toggle = attempt_details.locator("summary")
    detail_toggle.press("Enter")
    expect(attempt_details).to_have_attribute("open", "")
    wait_for_capture_layout(page.locator(".workflow-panel"), descendants=True)
    track_detail_frames(page, "#attempt-toggle-analyze")
    assert page.request.get(base + "/fixture/finish-analysis").status == 204
    deadline = monotonic() + 8
    while page.request.get(status_url).json()["status"] != "ready_for_review":
        if monotonic() >= deadline:
            raise AssertionError("模型替身完成后未生成草稿")
        sleep(.05)
    set_time(65)
    expect(page.get_by_role("link", name="预览草稿")).to_be_visible(timeout=15000)
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(attempt_details).to_have_attribute("open", "")
    expect(detail_toggle).to_be_focused()
    check_detail_frames(page, output, "stage-running-to-ready")
    assert not documents, documents
    expect(top).to_have_text("1 分 5 秒")
    expect(duration).to_have_text("1 分 5 秒")
    expect(page.locator("#stage-analyze [data-start]")).to_have_count(0)
    set_time(120)
    expect(duration).to_have_text("1 分 5 秒")
    expect(top).to_have_text("1 分 5 秒")
    expect(original).to_have_text(old_duration)
    screenshot(page, output, "desktop-stage-timer-finished")
    page.close()


def validation_timer_actions(context, base, output):
    page = context.new_page()
    started = datetime(2026, 11, 22, 1, tzinfo=UTC)
    timer_script = """(() => {
      const actualNow = Date.now;
      Date.now = () => Number(sessionStorage.getItem('fixture-validation-now') ?? actualNow());
    })();"""
    page.add_init_script(timer_script)

    def set_time(seconds):
        page.evaluate("now => sessionStorage.setItem('fixture-validation-now', now)",
                      int((started + timedelta(seconds=seconds)).timestamp() * 1000))

    page.goto(base + "/issues/2026-11-21?q=2026")
    documents = []
    page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
    set_time(0)
    page.locator("#regenerate-draft").click()
    page.locator("#confirm-regeneration").get_by_role("button", name="确认重新整理").click()
    stage = page.locator("#stage-validate")
    status = stage.locator(".stage-meta .status")
    summary = stage.locator(".stage-info p")
    top = stage.locator(".stage-duration")
    toggle = stage.locator("[data-toggle-stage]")
    analysis_stage = page.locator("#stage-analyze")
    expect(analysis_stage.locator(".stage-meta .status")).to_have_text("进行中", timeout=15000)
    expect(page.locator("#usage-toggle")).to_have_text("调用明细（1）")
    expect(analysis_stage.locator(".stage-duration")).to_have_text("0 秒")
    expect(status).to_have_text("等待校验")
    expect(summary).to_have_text("上次通过 · 草稿 v1")
    expect(top).to_have_text("—")
    toggle.press("Enter")
    expect(stage.locator("#stage-extra-validate")).to_contain_text("上次校验通过版本")
    stage.evaluate("el => el.scrollIntoView({block: 'center'})")
    page.mouse.move(0, 0)
    # A pointer over the previous page can tint the SVG in the replacement stage for one capture.
    capture = context.new_page()
    capture.add_init_script(timer_script)
    capture.add_init_script(f"sessionStorage.setItem('fixture-validation-now', {int(started.timestamp() * 1000)});")
    capture.goto(page.url)
    captured_stage = capture.locator("#stage-validate")
    expect(capture.locator("#stage-analyze .stage-duration")).to_have_text("0 秒")
    expect(captured_stage.locator(".stage-meta .status")).to_have_text("等待校验")
    expect(captured_stage.locator(".stage-duration")).to_have_text("—")
    expect(captured_stage.locator(".stage-info p")).to_have_text("上次通过 · 草稿 v1")
    captured_toggle = captured_stage.locator("[data-toggle-stage]")
    captured_toggle.press("Enter")
    expect(captured_toggle).to_have_attribute("aria-expanded", "true")
    expect(captured_stage.locator("#stage-extra-validate")).to_contain_text("上次校验通过版本")
    expect(capture.locator("#attempt-toggle-analyze .ico")).to_have_css("stroke", "rgb(99, 118, 109)")
    wait_for_capture_layout(captured_stage, descendants=True)
    captured_stage.evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
    wait_for_capture_layout(captured_stage)
    screenshot(capture, output, "desktop-validation-waiting")
    capture.close()

    assert page.request.get(base + "/fixture/release/analyze").status == 204
    expect(status).to_have_text("进行中", timeout=15000)
    expect(summary).to_have_text("上次通过 · 草稿 v1")
    expect(toggle).to_be_focused()
    duration = stage.locator("#attempt-validate-2 .attempt-duration")
    for seconds in (4, 8):
        set_time(seconds)
        expect(top).to_have_text(f"{seconds} 秒")
        expect(duration).to_have_text(f"{seconds} 秒")
    def capture_validation(name):
        page.wait_for_load_state("load")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(toggle).to_be_focused()
        panel = page.locator(".workflow-panel")
        wait_for_capture_layout(panel, descendants=True)
        panel.evaluate("""element => {
          const topbar = document.querySelector(".topbar").getBoundingClientRect().bottom;
          const top = scrollY + element.getBoundingClientRect().top - topbar - 16;
          scrollTo({top, behavior: "instant"});
        }""")
        wait_for_capture_layout(stage)

        def framing():
            return stage.evaluate("""element => {
              const {x, y, width, height} = element.getBoundingClientRect();
              return {scrollY, x, y, width, height};
            }""")

        before = framing()
        screenshot(page, output, name)
        after = framing()
        assert after == before, (name, before, after)
        print(f"{name}: {json.dumps(after)}", flush=True)

    capture_validation("desktop-validation-running")

    track_detail_frames(page, "#attempt-toggle-validate")
    page.locator("#show-progress").evaluate("link => link.focus({preventScroll: true})")
    assert page.request.get(base + "/fixture/release/validate").status == 204
    expect(status).to_have_text("校验通过", timeout=15000)
    expect(summary).to_have_text("草稿 v2 · 校验通过")
    check_detail_frames(page, output, "validation-running-to-ready")
    focused = page.evaluate("""() => {
        const active = document.activeElement;
        const rect = active.getBoundingClientRect();
        return {id:active.id, top:rect.top, bottom:rect.bottom,
                visible:rect.bottom > document.querySelector('.topbar').getBoundingClientRect().bottom
                     && rect.top < innerHeight && !!active.closest('.detail-layout')};
    }""")
    assert focused["visible"], focused
    toggle.evaluate("control => control.focus({preventScroll:true})")
    assert not documents, documents
    assert page.url.endswith("/issues/2026-11-21?q=2026")
    expect(stage.locator("[data-start]")).to_have_count(0)
    final_duration = top.inner_text()
    expect(duration).to_have_text(final_duration)
    set_time(20)
    expect(top).to_have_text(final_duration)
    capture_validation("desktop-validation-finished")
    page.close()


def fill_schedule_time(page, value):
    hour, minute = value.split(":")
    page.get_by_role("textbox", name="小时").fill(hour)
    page.get_by_role("textbox", name="分钟").fill(minute)


def detail_errors_and_submissions(browser, base, output):
    missing = "/issues/2026-11-22"
    status_url = base + FAILED + "/status"
    retry = re.compile(r"/issues/2026-11-20/retry(?:\?|$)")
    for label, viewport in (("desktop", DESKTOP), ("mobile", MOBILE), ("small", SMALL)):
        with browser.new_context(viewport=viewport, has_touch=label != "desktop", reduced_motion="reduce") as context:
            page = context.new_page()
            page.goto(base + missing)
            card = page.locator("#issue-failure")
            expect(card.get_by_role("heading")).to_have_text("AI 整理失败")
            expect(card).to_contain_text("缺少 DeepSeek API Key。请在模型设置中填写后重试。")
            settings = card.get_by_role("link", name="打开模型设置")
            record = card.get_by_role("link", name="查看阶段记录")
            expect(settings).to_have_attribute("href", "/settings/deepseek")
            if label != "desktop":
                assert settings.bounding_box()["height"] >= 44 and record.bounding_box()["height"] >= 44
                model = page.locator("#retry-model summary").bounding_box()
                retry_button = page.locator("#retry-production").bounding_box()
                assert model["height"] <= 72
                if label == "small":
                    assert retry_button["y"] >= model["y"] + model["height"]
                else:
                    assert model["x"] + model["width"] <= retry_button["x"]
            screenshot(page, output, f"{label}-detail-error-missing-key")
            (record.tap if label != "desktop" else lambda: record.press("Enter"))()
            toggle = page.locator("#attempt-toggle-analyze")
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expect(toggle).to_be_focused()
            if label == "mobile":
                settings.tap()
                expect(page.get_by_role("heading", name="模型设置", exact=True)).to_be_visible()
                page.go_back()
                expect(card).to_be_visible()

    with browser.new_context(viewport=SMALL, has_touch=True, reduced_motion="reduce") as context:
        page = context.new_page()
        for day, expected in ((15, "中断"), (16, "小时档案缺失"), (17, "鉴权失败"), (18, "限流")):
            page.goto(f"{base}/issues/2026-11-{day}")
            card = page.locator("#issue-failure")
            expect(card).to_contain_text(expected)
            settings = card.locator("#failure-settings")
            if day in (17, 18):
                expect(settings).to_have_attribute("href", "/settings/collection")
            else:
                expect(settings).to_have_count(0)
            expect(card.locator("#failure-attempt")).to_be_visible()
            screenshot(page, output, f"small-detail-error-{day}")

    with browser.new_page(viewport=DESKTOP, reduced_motion="reduce") as page:
        page.goto(base + missing)
        documents = []
        page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
        page.locator("#retry-production").click()
        expect(page.locator("#issue-failure")).to_contain_text("在模型设置中更换并测试 API Key 后重试", timeout=15000)
        expect(page.locator("[data-detail-announcement]")).to_contain_text("鉴权失败")
        assert not documents, documents
        screenshot(page, output, "desktop-detail-error-after-retry")

    with browser.new_context(viewport=MOBILE, java_script_enabled=False) as context:
        page = context.new_page()
        page.goto(base + missing)
        record = page.locator("#failure-attempt")
        record.click()
        expect(page).to_have_url(re.compile("#attempt-toggle-analyze$"))
        with page.expect_navigation():
            page.locator("#retry-production").click()
        expect(page).to_have_url(base + missing)

    with browser.new_context(viewport=DESKTOP, reduced_motion="no-preference") as context:
        page = context.new_page()
        page.goto(base + FAILED + "?q=2026")
        documents, posts = [], []
        page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
        form = page.locator("form[data-detail-submit]").first
        button = page.locator("#retry-production")
        feedback = page.locator("[data-detail-feedback]")
        model = page.locator("#retry-model")
        choose_model(model, "Pro")
        button.focus()
        revision = page.request.get(status_url).json()["revision"]

        def drop(route):
            posts.append(route.request.url)
            route.abort()

        page.route(retry, drop)
        form.evaluate("form => { form.requestSubmit(); form.requestSubmit(); }")
        expect(feedback).to_contain_text("正在核对期次状态")
        expect(feedback).to_have_text("已核对当前期次状态。请查看制作进度后决定是否重试。")
        expect(form).not_to_have_attribute("aria-busy", "true")
        expect(button).to_be_focused()
        expect(model.locator("details")).to_have_attribute("open", "")
        expect(model.get_by_role("radio", name="Pro", exact=True)).to_be_checked()
        assert page.request.get(status_url).json()["revision"] == revision
        assert len(posts) == 1
        page.unroute(retry, drop)

        attempts = form.locator('input[name="attempts"]')
        old = attempts.get_attribute("value")
        attempts.evaluate("input => input.value = '0'")
        with page.expect_response(lambda response: retry.search(response.url)) as conflict:
            button.press("Enter")
        assert conflict.value.status == 409
        expect(feedback).to_contain_text("刷新")
        expect(page).to_have_url(base + FAILED + "?q=2026")
        attempts.evaluate("(input, value) => input.value = value", old)

        held = []
        page.route(retry, lambda route: held.append(route))
        with page.expect_request(lambda request: retry.search(request.url)):
            button.press("Enter")
        expect(form).to_have_attribute("aria-busy", "true")
        page.locator('a[data-nav-key="overview"]').click()
        expect(page.get_by_role("heading", name="工作概览", exact=True)).to_be_visible()
        assert len(held) == 1
        held[0].abort()
        expect(page).to_have_url(base + "/")
        assert not documents, documents

    with browser.new_context(viewport={"width":1440, "height":720}, reduced_motion="no-preference") as context:
        page = context.new_page()
        url = base + FAILED + "?q=2026"
        page.goto(url)
        documents, accepted = [], []
        page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
        model = page.locator("#retry-model")
        choose_model(model, "Pro")
        toggle = page.locator("#attempt-toggle-analyze")
        toggle.press("Enter")
        details = page.locator("#analysis-details-1")
        details.locator("summary").press("Enter")
        before = page.request.get(status_url).json()

        def lose_acknowledgment(route):
            accepted.append(route.fetch(max_redirects=0).status)
            route.abort()

        feedback = page.locator("[data-detail-feedback]")

        def read_after_positioning(route):
            expect(feedback).to_contain_text("正在核对期次状态")
            expect(model.locator("details")).to_have_attribute("open", "")
            toggle.evaluate("control => control.focus({preventScroll:true})")
            wait_for_capture_layout(page.locator(".workflow-panel"), descendants=True)
            track_detail_frames(page, "#attempt-toggle-analyze")
            route.continue_()

        page.route(url, read_after_positioning, times=1)
        page.route(retry, lose_acknowledgment)
        with page.expect_response(url):
            page.locator("#retry-production").press("Enter")
        stage = page.locator("#stage-analyze")
        expect(stage.locator(".stage-meta .status")).to_have_text("进行中")
        expect(stage.locator(".stage-info")).to_contain_text("deepseek-v4-pro")
        expect(feedback).to_have_text("已核对当前期次状态，制作进度已更新。")
        expect(page.locator("form[aria-busy=true]")).to_have_count(0)
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(toggle).to_be_focused()
        expect(details).to_have_attribute("open", "")
        check_detail_frames(page, output, "retry-accepted-ack-lost")
        actual = page.request.get(status_url).json()
        assert actual["revision"] != before["revision"]
        assert sum(item["stage"] == "analyze" for item in actual["attempts"]) == (
            sum(item["stage"] == "analyze" for item in before["attempts"]) + 1
        )
        assert accepted == [303], accepted
        assert not documents and page.url == url, documents
        assert page.request.get(base + "/fixture/finish-analysis").ok
        expect(page.locator("#preview-draft")).to_be_visible(timeout=15000)


def expect_schedule_time(page, value):
    hour, minute = value.split(":")
    expect(page.get_by_role("textbox", name="小时")).to_have_value(hour)
    expect(page.get_by_role("textbox", name="分钟")).to_have_value(minute)


def schedule_time_validation(browser, fixture, output, errors):
    base, _ = fixture
    url = base + "/settings/schedule"
    for enabled_js in (True, False):
        with (browser_context(browser, DESKTOP, "reduce", errors) if enabled_js else
              browser.new_context(viewport=SMALL, java_script_enabled=False, locale="zh-CN",
                                  timezone_id="Asia/Shanghai", reduced_motion="reduce")) as context:
            page = context.new_page()
            page.goto(url)
            save = page.get_by_role("button", name="保存设置")
            plan = page.locator(".schedule-plan-facts")
            toggle = page.get_by_role("button", name="选择开始时间")
            posts = []
            page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)

            def expect_saved(value):
                expect(page.get_by_text("每日计划已保存。")).to_be_visible()
                page.reload()
                expect_schedule_time(page, value)
                expect(plan).to_contain_text(f"2026-11-22 {value}")

            page.get_by_role("checkbox", name="启用每日计划").check()
            fill_schedule_time(page, "08:15")
            save.click()
            expect_saved("08:15")
            posts.clear()
            for raw, invalid_part in (("1e1:46", "小时"), ("8.0:12", "小时"), ("-0:12", "小时"),
                                      ("09:1e1", "分钟"), ("09:8.0", "分钟"), ("09:-0", "分钟"),
                                      ("24:12", "小时"), ("09:60", "分钟"), ("０９:12", "小时")):
                fill_schedule_time(page, raw)
                if enabled_js:
                    toggle.press("Enter")
                    expect(page.get_by_role("listbox", name=invalid_part).get_by_role("option", selected=True)).to_have_count(0)
                    page.keyboard.press("Escape")
                    expect(toggle).to_be_focused()
                expect_schedule_time(page, raw)
                save.press("Enter")
                feedback = page.locator("#schedule-time-invalid")
                invalid_field = page.get_by_role("textbox", name=invalid_part)
                expect(feedback).to_be_visible()
                expect(invalid_field).to_be_focused()
                expect_schedule_time(page, raw)
                expect(plan).to_contain_text("2026-11-22 08:15")
                if raw == "1e1:46":
                    page.keyboard.press("Escape")
                    invalid_field.blur()
                    expect(invalid_field).not_to_be_focused()
                    expect(feedback).to_be_visible()
                    device = "desktop" if enabled_js else "small"
                    # The no-script context already has the static validation state.
                    # Its page timers do not advance for the animation-frame wait.
                    screenshot(page, output, f"{device}-schedule-time-invalid", wait_frames=enabled_js)
                page.reload()
                expect_schedule_time(page, "08:15")
                expect(plan).to_contain_text("2026-11-22 08:15")
            assert not posts

            fill_schedule_time(page, "9:6")
            save.press("Enter")
            expect_saved("09:06")
            if enabled_js:
                toggle.press("Enter")
                expect_time_options(page, "09:06")
                page.get_by_role("listbox", name="小时").get_by_role("option", name="10", exact=True).click()
                page.get_by_role("listbox", name="分钟").get_by_role("option", name="46", exact=True).click()
                expect_schedule_time(page, "10:46")
                expect(plan).to_contain_text("2026-11-22 09:06")
                save.click()
                expect_saved("10:46")
                toggle.press("Enter")
                page.get_by_role("button", name="使用 08:15").press("Enter")
                expect(toggle).to_be_focused()
                expect(plan).to_contain_text("2026-11-22 10:46")
                save.click()
                expect_saved("08:15")


def expect_time_options(page, value):
    hour, minute = value.split(":")
    for name, current in (("小时", hour), ("分钟", minute)):
        option = page.get_by_role("listbox", name=name).get_by_role("option", name=current, exact=True)
        expect(option).to_have_attribute("aria-selected", "true")
        assert option.evaluate("""option => {
          const item = option.getBoundingClientRect(), list = option.parentElement.getBoundingClientRect();
          return item.top >= list.top && item.bottom <= list.bottom;
        }""")


def capture_schedule_panel(page, output, name):
    toggle = page.get_by_role("button", name="选择开始时间")
    panel = page.locator("#schedule-time-panel")
    original = page.locator("#schedule-history").bounding_box()["y"]
    toggle.press("Enter")
    expect_time_options(page, "08:15")
    expect(panel).to_be_visible()
    assert panel.evaluate("""panel => {
      const rect = panel.getBoundingClientRect();
      const field = panel.previousElementSibling.getBoundingClientRect();
      return rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight
        && (rect.top >= field.bottom || rect.bottom <= field.top);
    }""")
    assert page.locator("#schedule-history").bounding_box()["y"] == original
    screenshot(page, output, name)
    page.keyboard.press("Escape")
    expect(toggle).to_be_focused()


def scheduled_stage_timer_actions(context, fixture, output):
    base, root = fixture
    page = context.new_page()
    page.goto(base + "/settings/schedule")
    page.get_by_role("checkbox", name="启用每日计划").check()
    page.get_by_role("button", name="保存设置").press("Enter")
    expect(page.get_by_text("每日计划已保存。")).to_be_visible()
    page.clock.set_fixed_time(datetime(2026, 11, 22, 0, 15, tzinfo=UTC))
    assert page.request.get(base + "/fixture/schedule-clock/30").status == 204
    issue_url = base + "/issues/2026-11-22"
    deadline = monotonic() + 10
    while monotonic() < deadline:
        response = page.request.get(issue_url + "/status")
        if response.ok and response.json()["latest"].get("collect", {}).get("status") == "running":
            break
        sleep(.1)
    else:
        raise AssertionError("未领取测试定时任务的采集阶段")
    page.goto(issue_url)
    for index, stage in enumerate(("collect", "analyze", "validate")):
        section = page.locator(f"#stage-{stage}")
        toggle = section.locator("[data-toggle-stage]")
        duration = section.locator(".stage-duration")
        stamp = datetime(2026, 11, 22, 0, 15, tzinfo=UTC) + timedelta(minutes=index)
        expect(section.locator(".stage-meta .status")).to_have_text("进行中", timeout=12000)
        if stage == "collect":
            expect(section.locator(".stage-info")).to_contain_text("12/24 小时")
        # Polling may expose the new stage markup before its module handles input.
        page.wait_for_load_state("load")
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.clock.set_fixed_time(stamp + timedelta(seconds=7))
        expect(duration).to_have_text("7 秒")
        expect(section.locator(".attempt-duration")).to_have_text("7 秒")
        expect(toggle).to_be_focused()
        if stage == "collect":
            section.evaluate("element => element.scrollIntoView({block:'center',behavior:'instant'})")
            screenshot(page, output, "desktop-schedule-collection-running")
        assert page.request.get(f"{base}/fixture/schedule-clock/{31 + index}").status == 204
        page.clock.set_fixed_time(stamp + timedelta(minutes=1))
        assert page.request.get(f"{base}/fixture/release/{stage}").status == 204
        expect(duration).to_have_text("1 分 0 秒")
        expect(section.locator(".stage-duration [data-start]")).to_have_count(0)
    expect(page.get_by_role("link", name="查看简报")).to_be_visible(timeout=12000)
    expect(page.get_by_role("link", name="预览草稿")).to_have_count(0)
    expect(page.locator("#stage-validate")).to_contain_text("校验通过")
    screenshot(page, output, "desktop-schedule-stages-completed")
    assert page.request.get(base + "/fixture/schedule-clock/1470").status == 204
    url = base + "/settings/schedule"
    failed = page.locator(".schedule-run").filter(has_text="2026-11-23")
    deadline = monotonic() + 10
    while monotonic() < deadline:
        page.goto(url)
        if failed.count() and "小时档案缺失" in failed.text_content():
            break
        sleep(.1)
    else:
        raise AssertionError("运行记录缺少测试采集失败原因")
    failed.locator('[data-schedule-focus="record"]').press("Enter")
    dialog = page.get_by_role("dialog", name="运行详情")
    expect(dialog.locator(".schedule-reason")).to_contain_text("采集与筛选")
    dialog.get_by_role("link", name="查看期次").press("Enter")
    collection = page.locator("#stage-collect")
    expect(collection.locator(".stage-meta .status")).to_have_text("失败")
    collection.locator("[data-toggle-stage]").press("Enter")
    expect(collection.locator(".collection-diagnostics")).to_contain_text("已验证 23/24 小时")
    expect(collection.locator(".collection-diagnostics")).to_contain_text("2026-11-22-23 UTC · 3 次")
    expect(collection.locator(".collection-diagnostics")).to_contain_text("0.015 秒")
    assert page.request.get(base + "/fixture/schedule-requests").json() == ["2026-11-22"]
    screenshot(page, output, "desktop-schedule-collection-failed")
    assert page.request.get(base + "/fixture/schedule-clock/4350").status == 204
    snapshot = root / "backups" / "2026-11-25" / "index.html"
    deadline = monotonic() + 12
    while not snapshot.is_file() and monotonic() < deadline:
        sleep(.1)
    assert snapshot.is_file(), "定时任务未发布 2026-11-25 统计样例"
    deadline = monotonic() + 5
    while monotonic() < deadline:
        status = page.request.get(base + "/issues/2026-11-25/status").json()
        if status["automatic_backup"] == "complete":
            break
        sleep(.25)
    else:
        raise AssertionError("2026-11-25 统计样例未记录备份完成")
    page.goto(base + "/")
    expect(page.locator(".pipeline-stat b")).to_have_text("9 / 68")
    expect(page.locator(".pipeline-bars .count")).to_have_text(["3 / 5", "3 / 44", "3 / 19"])
    screenshot(page, output, "desktop-schedule-selection-overview")
    page.goto(base + "/issues/2026-11-25")
    expect(page.locator("#statistics-heading tbody tr td.mono")).to_have_text(["5", "3", "44", "3", "19", "3"])
    screenshot(page, output, "desktop-schedule-selection-detail")


def schedule_actions(browser, fixture, output, errors):
    base, root = fixture
    url = base + "/settings/schedule"

    def wait_for_record(page, text):
        deadline = monotonic() + 12
        record = page.locator(".schedule-run").first
        while monotonic() < deadline:
            page.reload()
            if record.count() and text in record.text_content():
                return record
            sleep(.25)
        raise AssertionError(f"未出现预期的定时发布记录：{text}")

    def capture_desktop_plan(context, enabled):
        capture = context.new_page()
        capture.goto(url)
        expect(capture.get_by_role("link", name="定时发布")).to_have_attribute("aria-current", "page")
        expect(capture.locator("#collapseBtn")).to_have_attribute("aria-expanded", "true")
        expect(capture.locator("#sidebar")).to_have_css("width", "240px")
        expect_schedule_time(capture, "08:15")
        expect(capture.get_by_role("checkbox", name="启用每日计划")).to_be_checked(checked=enabled)
        logo = capture.locator(".logo-wide")
        expect(logo).to_be_visible()
        logo.evaluate("image => image.decode()")
        wait_for_capture_layout(logo)
        state = "enabled" if enabled else "disabled"
        screenshot(capture, output, f"desktop-schedule-{state}")
        capture.close()

    with browser_context(browser, MOBILE, "reduce", errors) as mobile:
        page = mobile.new_page()
        page.goto(url)
        expect(page.locator(".schedule-history")).to_contain_text("暂无运行记录")
        screenshot(page, output, "mobile-schedule-disabled")

    with browser_context(browser, DESKTOP, "reduce", errors) as desktop:
        page = desktop.new_page()
        page.goto(base + "/settings/deepseek")
        nav = page.get_by_role("link", name="定时发布")
        nav.press("Enter")
        expect(page.get_by_role("heading", name="定时发布")).to_be_focused()
        expect(nav).to_have_attribute("aria-current", "page")
        expect(page.locator(".schedule-history")).to_contain_text("暂无运行记录")
        expect_schedule_time(page, "08:15")
        expect(page.get_by_role("checkbox", name="启用每日计划")).not_to_be_checked()
        capture_desktop_plan(desktop, enabled=False)
        page.get_by_role("button", name="折叠侧边栏").press("Enter")
        expect(nav).to_be_visible()
        page.get_by_role("button", name="展开侧边栏").press("Enter")

        enabled = page.get_by_role("checkbox", name="启用每日计划")
        enabled.press("Space")
        save = page.get_by_role("button", name="保存设置")
        plan = page.locator(".schedule-plan-facts")
        fill_schedule_time(page, "24:00")
        assert not page.locator("[data-schedule-plan]").evaluate("form => form.checkValidity()")
        fill_schedule_time(page, "08:45")
        clock = page.get_by_role("button", name="选择开始时间")
        clock.press("Enter")
        expect_time_options(page, "08:45")
        expect(page.get_by_role("listbox", name="小时").get_by_role("option", name="08", exact=True)).to_be_focused()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowDown")
        expect_schedule_time(page, "09:46")
        page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="使用 08:15")).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="恢复设置")).to_be_focused()
        page.keyboard.press("Tab")
        expect(save).to_be_focused()
        expect(clock).to_have_attribute("aria-expanded", "false")
        expect(plan).to_contain_text("计划已关闭")
        for value, edition in (("00:00", "2026-11-22"), ("07:59", "2026-11-21"),
                               ("08:00", "2026-11-22"), ("23:59", "2026-11-22"), ("08:15", "2026-11-22")):
            fill_schedule_time(page, value)
            if value == "08:15":
                fill_schedule_time(page, "12:34")
                clock.press("Enter")
                page.get_by_role("button", name="使用 08:15").press("Enter")
                expect(clock).to_be_focused()
                expect_schedule_time(page, value)
                expect(plan.get_by_text("2026-11-22 23:59", exact=True)).to_be_hidden()
            with page.expect_response(lambda response: response.request.method == "POST" and response.url == url) as submitted:
                save.press("Enter")
            assert submitted.value.status == 303
            next_day = "2026-11-23" if value == "00:00" else "2026-11-22"
            expect(plan.get_by_text(f"{next_day} {value}", exact=True)).to_be_visible()
            expect(plan.get_by_text(edition, exact=True)).to_be_visible()
        capture_desktop_plan(desktop, enabled=True)
        page.goto(url)
        capture_schedule_panel(page, output, "desktop-schedule-time-open")
        page.set_viewport_size({"width": 1100, "height": 800})
        page.locator("[data-time-toggle]").blur()
        screenshot(page, output, "narrow-desktop-schedule-plan")
        capture_schedule_panel(page, output, "narrow-desktop-schedule-time-open")

    # Advance the fixture clock with no browser page open and watch the actual published file.
    with browser.new_context() as background:
        request = background.request
        assert request.get(base + "/fixture/schedule-clock/30").status == 204
        public = root / "public" / "index.html"
        deadline = monotonic() + 12
        while monotonic() < deadline:
            if (root / "backups" / "2026-11-22" / "index.html").is_file():
                break
            sleep(.05)
        else:
            raise AssertionError("浏览器关闭后未生成本期正式快照")
        assert request.get(base + "/fixture/schedule-requests").json() == ["2026-11-22"]

    with browser_context(browser, DESKTOP, "reduce", errors) as desktop:
        page = desktop.new_page()
        page.goto(url)
        record = wait_for_record(page, "备份已完成")
        expect(record).to_contain_text("2026-11-22 08:15:00")
        trigger = record.locator('[data-schedule-focus="record"]')
        trigger.focus()
        rect = record.bounding_box()
        scroll = page.evaluate("scrollY")
        trigger.press("Enter")
        dialog = page.get_by_role("dialog", name="运行详情")
        expect(dialog.get_by_role("heading", name="运行详情")).to_be_focused()
        expect(dialog).to_contain_text("2026-11-22 08:15:00")
        assert record.bounding_box() == rect
        assert page.evaluate("scrollY") == scroll
        assert dialog.evaluate("element => element.matches(':modal')")
        screenshot(page, output, "desktop-schedule-published")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(trigger).to_be_focused()
        page.get_by_role("button", name="失败", exact=True).click()
        expect(page.get_by_text("没有匹配的运行记录。")).to_be_visible()
        page.get_by_role("button", name="已发布", exact=True).click()
        expect(record).to_be_visible()
        trigger.press("Enter")
        dialog.get_by_role("link", name="查看期次").press("Enter")
        expect(page.get_by_role("link", name="查看简报")).to_be_visible()
        stamp = page.locator("#publication-heading + span time").get_attribute("datetime")
        assert stamp == "2026-11-22T00:15:00Z"
        reader = desktop.new_page()
        reader.goto(public.resolve().as_uri())
        assert reader.locator("meta[name='ai-signal-published-at']").get_attribute("content") == stamp
        expect(reader.locator("#nav-desktop").get_by_text("首页")).to_be_visible()
        reader.close()

        assert page.request.get(base + "/fixture/schedule-clock/1469").status == 204
        page.goto(base + "/issues/2026-11-23")
        page.get_by_role("button", name="开始制作").click()
        expect(page.get_by_role("link", name="预览草稿")).to_be_visible(timeout=15000)
        assert page.request.get(base + "/fixture/schedule-clock/1470").status == 204
        page.goto(url)
        manual = wait_for_record(page, "同期已由人工处理")
        expect(manual).to_contain_text("已跳过")
        expect(manual.get_by_role("button", name="重试制作")).to_have_count(0)
        manual.locator('[data-schedule-focus="record"]').press("Enter")
        expect(dialog.get_by_role("button", name="重试制作")).to_have_count(0)
        dialog.get_by_role("link", name="查看期次").click()
        page.get_by_role("link", name="预览草稿").click()
        page.locator(".preview-header").get_by_role("button", name="确认发布").click()
        page.get_by_role("dialog").get_by_role("button", name="确认发布").click()
        expect(page.get_by_role("link", name="查看简报")).to_be_visible(timeout=15000)

        assert page.request.get(base + "/fixture/schedule-clock/2910").status == 204
        page.goto(url)
        failed = wait_for_record(page, "DeepSeek 鉴权失败")
        save = page.get_by_role("button", name="保存设置")
        expect(save).to_be_disabled()
        fill_schedule_time(page, "09:15")
        expect(save).to_be_enabled()
        expect(page.locator("[data-preview-time]")).to_have_text("09:15")
        expect(page.locator("[data-preview-date]")).to_have_text("2026-11-24")
        expect(page.locator("[data-preview-edition]")).to_have_text("2026-11-24 期")
        screenshot(page, output, "desktop-schedule-draft-preview")
        failed_trigger = failed.locator('[data-schedule-focus="record"]')
        failed_trigger.press("Enter")
        expect(dialog.get_by_role("button", name="重试制作")).to_be_visible()
        assert '<meta name="ai-signal-edition" content="2026-11-23">' in public.read_text(encoding="utf-8")
        screenshot(page, output, "desktop-schedule-failed")
        dialog.get_by_role("button", name="关闭", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(failed_trigger).to_be_focused()
        page.get_by_role("button", name="恢复设置").click()
        expect(save).to_be_disabled()
        expect(page.locator("[data-preview-time]")).to_be_hidden()
        expect(page.locator(".schedule-next-clock time strong")).to_have_text("08:15")

    with browser_context(browser, MOBILE, "reduce", errors) as mobile:
        page = mobile.new_page()
        page.goto(base + "/")
        page.get_by_role("button", name="打开导航菜单").tap()
        page.get_by_role("link", name="定时发布").tap()
        expect(page.get_by_role("heading", name="定时发布")).to_be_focused()
        expect(page.get_by_role("button", name="打开导航菜单")).to_have_attribute("aria-expanded", "false")
        screenshot(page, output, "mobile-schedule-enabled")
        controls = mobile.new_page()
        controls.goto(url)
        capture_schedule_panel(controls, output, "mobile-schedule-time-open")
        controls.set_viewport_size(SMALL)
        controls.reload()
        screenshot(controls, output, "small-schedule-plan")
        capture_schedule_panel(controls, output, "small-schedule-time-open")
        fill_schedule_time(controls, "23:59")
        controls.get_by_role("button", name="选择开始时间").tap()
        expect_time_options(controls, "23:59")
        controls.get_by_role("listbox", name="小时").get_by_role("option", name="00", exact=True).tap()
        controls.get_by_role("listbox", name="分钟").get_by_role("option", name="00", exact=True).tap()
        expect_schedule_time(controls, "00:00")
        controls.get_by_role("button", name="使用 08:15").tap()
        expect_schedule_time(controls, "08:15")
        expect(controls.get_by_role("button", name="选择开始时间")).to_be_focused()
        controls.close()
        failed = page.locator(".schedule-run").first
        trigger = failed.locator('[data-schedule-focus="record"]')
        trigger.tap()
        expect(page.get_by_role("dialog", name="运行详情")).to_be_visible()
        assert not failed.locator(".schedule-record").get_attribute("open")
        capture = mobile.new_page()
        capture.goto(url)
        failed = capture.locator(".schedule-run").first
        fill_schedule_time(capture, "09:15")
        expect(capture.locator("[data-preview-edition]")).to_have_text("2026-11-24 期")
        screenshot(capture, output, "mobile-schedule-draft-preview")
        failed.locator('[data-schedule-focus="record"]').tap()
        screenshot(capture, output, "mobile-schedule-failed")
        capture.set_viewport_size(SMALL)
        assert capture.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(capture.get_by_role("dialog", name="运行详情").get_by_role("button", name="重试制作")).to_be_visible()
        screenshot(capture, output, "small-schedule-history")

    with browser.new_context(viewport=SMALL, java_script_enabled=False) as no_js:
        page = no_js.new_page()
        page.goto(url)
        expect(page.get_by_role("button", name="选择开始时间")).to_have_count(0)
        fill_schedule_time(page, "08:30")
        page.get_by_role("button", name="保存设置").click()
        expect(page.get_by_text("每日计划已保存。")).to_be_visible()
        expect_schedule_time(page, "08:30")
        fallback = page.locator(".schedule-record").first
        fallback.locator(":scope > summary").click()
        expect(fallback).to_have_attribute("open", "")
        expect(page.get_by_role("dialog", name="运行详情")).to_have_count(0)
        fallback.get_by_role("button", name="重试制作").click()
        expect(page.get_by_text("重试已接受（尝试 v2）。")).to_be_visible()
        expect(page.locator(".schedule-run").first.locator(".schedule-attempts > summary")).to_contain_text("尝试记录（2）")


def schedule_refresh_actions(browser, fixture, output, errors, device, viewport):
    base, root = fixture
    url = base + "/settings/schedule"

    def run_at(page, minutes, edition):
        assert page.request.get(f"{base}/fixture/schedule-clock/{minutes}").status == 204
        deadline = monotonic() + 12
        snapshot = root / "backups" / edition / "index.html"
        while not snapshot.is_file() and monotonic() < deadline:
            sleep(.05)
        assert snapshot.is_file(), f"缺少 {edition} 测试快照"

    def wait_for_published(page, row):
        # The snapshot can appear before the worker commits the displayed attempt result.
        published = row.locator(":scope > .schedule-record-grid .status-published")
        deadline = monotonic() + 12
        while not published.count() and monotonic() < deadline:
            sleep(.05)
            page.reload()
        expect(published).to_have_text("已发布")

    with browser_context(browser, viewport, "reduce", errors) as context:
        page = context.new_page()
        page.goto(url)
        enabled = page.get_by_role("checkbox", name="启用每日计划")
        save = page.get_by_role("button", name="保存设置")
        enabled.check()
        save.click()
        expect(page.get_by_text("每日计划已保存。")).to_be_visible()
        run_at(page, 30, "2026-11-22")
        page.reload()
        old_row = page.locator('[data-scheduled-at="2026-11-22T00:15:00Z"]')
        wait_for_published(page, old_row)
        published_filter = page.get_by_role("button", name="已发布", exact=True)
        published_filter.click()
        old_summary = old_row.locator('[data-schedule-focus="record"]')
        dialog = page.get_by_role("dialog", name="运行详情")

        fill_schedule_time(page, "09:40")
        enabled.uncheck()
        page.evaluate("window.scheduleRefreshDocument = true")
        refresh = page.get_by_role("button", name="刷新记录")
        feedback = page.locator("[data-schedule-refresh-message]")
        # A response without the history region must leave the current DOM usable.
        bad_response = lambda route: route.fulfill(status=200, content_type="text/html", body="<p>fixture</p>")
        page.route(url, bad_response, times=1)
        refresh.press("Enter")
        expect(feedback).to_be_visible()
        expect(feedback).to_have_text("刷新记录失败，请再试一次。")
        expect(refresh).to_be_focused()
        expect_schedule_time(page, "09:40")
        expect(enabled).not_to_be_checked()
        if device == "mobile":
            history = page.locator("#schedule-history")
            history.evaluate("element => element.scrollIntoView({block:'start',behavior:'instant'})")
            screenshot(page, output, "mobile-schedule-refresh-failed", target=history)
        else:
            feedback.evaluate("element => element.scrollIntoView({block:'center',behavior:'instant'})")
            screenshot(page, output, "desktop-schedule-refresh-failed")

        run_at(page, 1470, "2026-11-23")
        assert page.locator(".schedule-run").count() == 1
        saved_offset = []

        def focus_during_refresh(route):
            response = route.fetch()
            old_summary.evaluate("""element => {
              element.scrollIntoView({block:"center",behavior:"instant"});
              element.focus({preventScroll:true});
            }""")
            saved_offset.append(old_row.evaluate("node => node.getBoundingClientRect().top"))
            route.fulfill(response=response)

        page.route(url, focus_during_refresh, times=1)
        if device == "mobile":
            refresh.tap()
        else:
            refresh.press("Enter")
        expect(page.locator('[data-scheduled-at="2026-11-23T00:15:00Z"]')).to_contain_text("备份已完成")
        expect(feedback).to_have_text("运行记录已刷新。")
        expect(published_filter).to_have_attribute("aria-pressed", "true")
        expect(old_summary).to_be_focused()
        assert abs(old_row.evaluate("node => node.getBoundingClientRect().top") - saved_offset[0]) <= 1
        assert page.evaluate("window.scheduleRefreshDocument === true")
        expect_schedule_time(page, "09:40")
        expect(enabled).not_to_be_checked()
        if device == "mobile":
            # Reproduce the verified state without tapping the refresh button in the capture tab.
            capture = context.new_page()
            capture.goto(url)
            latest = capture.locator('[data-scheduled-at="2026-11-23T00:15:00Z"]')
            wait_for_published(capture, latest)
            fill_schedule_time(capture, "09:40")
            capture.get_by_role("checkbox", name="启用每日计划").evaluate("input => { input.checked = false; }")
            captured_row = capture.locator('[data-scheduled-at="2026-11-22T00:15:00Z"]')
            capture.evaluate("document.fonts.ready")
            captured_row.locator('[data-schedule-focus="record"]').evaluate("""element => {
              element.focus({preventScroll:true});
              element.scrollIntoView({block:'center',behavior:'instant'});
            }""")
            wait_for_capture_layout(captured_row)
            screenshot(capture, output, "mobile-schedule-refresh-preserved")
            capture.close()
        else:
            screenshot(page, output, "desktop-schedule-refresh-preserved")

        def open_during_refresh(route):
            response = route.fetch()
            old_summary.evaluate("element => element.click()")
            dialog.locator(".schedule-attempts > summary").evaluate("""element => {
                element.parentElement.open = true;
                element.focus();
            }""")
            route.fulfill(response=response)

        page.route(url, open_during_refresh, times=1)
        refresh.press("Enter")
        expect(feedback).to_have_text("运行记录已刷新。")
        expect(dialog.locator(".schedule-attempts")).to_have_attribute("open", "")
        expect(dialog.locator(".schedule-attempts > summary")).to_be_focused()
        page.keyboard.press("Escape")
        expect(old_summary).to_be_focused()
        save.click()
        expect(page.get_by_text("每日计划已保存。")).to_be_visible()
        page.reload()
        expect_schedule_time(page, "09:40")
        expect(enabled).not_to_be_checked()
        expect(page.locator(".schedule-plan-facts")).to_contain_text("计划已关闭")

    if device == "mobile":
        with browser.new_context(viewport=viewport, java_script_enabled=False) as context:
            page = context.new_page()
            page.goto(url)
            expect(page.get_by_text("关闭 JavaScript 时，刷新记录会重新载入整页。")).to_be_visible()
            fill_schedule_time(page, "10:00")
            with page.expect_navigation() as navigation:
                page.get_by_role("button", name="刷新记录").click()
            assert navigation.value.request.method == "GET"
            expect_schedule_time(page, "09:40")


def browser_context(browser, viewport, reduced, errors):
    context = browser.new_context(viewport=viewport, device_scale_factor=1, color_scheme="light",
                                  locale="zh-CN", timezone_id="Asia/Shanghai", reduced_motion=reduced,
                                  has_touch=viewport == MOBILE)

    def watch(page):
        page.on("pageerror", lambda error: errors.append(str(error)))

        def check_response(response):
            if response.status >= 400 and not (response.status == 409 and response.url.endswith((STALE_DRAFT, MODEL_CONFLICT))):
                errors.append(f"{response.status} {response.url}")

        def check_console(message):
            if message.type == "error" and not (message.location["url"].endswith((STALE_DRAFT, MODEL_CONFLICT))
                                                and "409" in message.text):
                errors.append(message.text)

        page.on("console", check_console)
        page.on("response", check_response)

    context.on("page", watch)
    return context


def within_raster_noise(page, actual, expected):
    # Chrome can round a few gradient pixels differently between identical runs.
    # Preserve the approved image and allow at most 16 one-level RGB differences.
    data = [b64encode(png).decode("ascii") for png in (actual, expected)]
    return page.evaluate("""async ([actual, expected]) => {
      async function pixels(data) {
        const image = new Image();
        image.src = `data:image/png;base64,${data}`;
        await image.decode();
        const canvas = new OffscreenCanvas(image.width, image.height);
        const context = canvas.getContext('2d');
        context.drawImage(image, 0, 0);
        return context.getImageData(0, 0, image.width, image.height);
      }
      const [a, b] = await Promise.all([pixels(actual), pixels(expected)]);
      if (a.width !== b.width || a.height !== b.height) return false;
      let changed = 0;
      for (let i = 0; i < a.data.length; i += 4) {
        if (a.data[i + 3] !== b.data[i + 3]) return false;
        const delta = Math.max(Math.abs(a.data[i] - b.data[i]),
                               Math.abs(a.data[i + 1] - b.data[i + 1]),
                               Math.abs(a.data[i + 2] - b.data[i + 2]));
        if (delta > 1 || (delta === 1 && ++changed > 16)) return false;
      }
      return true;
    }""", data)


def compare(browser, output, metadata):
    approved = json.loads((BASELINES / "environment.json").read_text(encoding="utf-8"))
    if metadata != approved:
        raise RuntimeError(f"截图环境与已批准基线不同，请用 --capture-only 做跨环境检查。当前 {metadata}")
    expected = {path.name for path in BASELINES.glob("*.png")}
    actual = {path.name for path in output.glob("*.png")}
    if expected != actual:
        raise RuntimeError(f"截图场景与基线不同。缺少 {expected - actual}，新增 {actual - expected}")
    changed = []
    with browser.new_page() as page:
        for name in sorted(actual):
            candidate = (output / name).read_bytes()
            baseline = (BASELINES / name).read_bytes()
            if candidate != baseline and not within_raster_noise(page, candidate, baseline):
                changed.append(name)
    if changed:
        raise RuntimeError(f"截图与已批准基线不同。{', '.join(changed)}。候选图位于 {output}")


def check_deletion_header(page, *, stacked):
    geometry = page.locator(".detail-top").evaluate("""top => {
        const rect = selector => top.querySelector(selector).getBoundingClientRect().toJSON();
        return {toolbar: rect(".detail-toolbar"), back: rect("#back-to-issues"),
          delete: rect("#delete-issue"), model: rect("#retry-model summary"),
          field: rect("#retry-model"), retry: rect("#retry-production"), note: rect(".detail-draft-note"),
          overflow: document.documentElement.scrollWidth > innerWidth};
    }""")
    toolbar, back, action = (geometry[key] for key in ("toolbar", "back", "delete"))
    model, field, retry, note = (geometry[key] for key in ("model", "field", "retry", "note"))
    assert not geometry["overflow"], geometry
    assert abs(back["left"] - toolbar["left"]) <= 1 and abs(action["right"] - toolbar["right"]) <= 1, geometry
    assert abs((back["top"] + back["bottom"]) - (action["top"] + action["bottom"])) <= 2, geometry
    assert abs(note["left"] - model["left"]) <= 1 and note["top"] >= max(field["bottom"], retry["bottom"]), geometry
    if stacked:
        assert retry["top"] >= field["bottom"] and abs(retry["width"] - model["width"]) <= 1, geometry
    else:
        assert abs(retry["top"] - model["top"]) <= 1 and retry["left"] >= model["right"], geometry
    assert page.locator("#retry-production").evaluate("button => button.scrollWidth <= button.clientWidth")


def deletion_entry_refresh(context, base, output, label):
    page = context.new_page()
    page.goto(base + FAILED + "?status=failed&q=2026")
    documents = []
    page.on("request", lambda request: documents.append(request.url) if request.resource_type == "document" else None)
    choose_model(page.locator("#retry-model"), "Pro")
    retry = page.get_by_role("button", name="重试制作")
    (retry.press("Enter") if label == "desktop" else retry.tap())
    toolbar = page.locator('[data-detail-region="toolbar"]')
    trigger = toolbar.locator("#delete-issue")
    expect(page.locator("#stage-analyze .stage-meta .status")).to_have_text("进行中")
    expect(trigger).to_have_count(0)
    expect(toolbar.locator("#back-to-issues")).to_be_visible()
    expect(page.locator("#issue-heading")).to_contain_text("待当前制作")
    toggle = page.locator("#attempt-toggle-analyze")
    toggle.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    wait_for_capture_layout(page.locator(".workflow-panel"), descendants=True)
    track_detail_frames(page, "#attempt-toggle-analyze")
    assert page.request.get(base + "/fixture/finish-analysis").status == 204
    expect(page.locator("#preview-draft")).to_be_visible(timeout=15000)
    # Heading, toolbar and dialog belong to the same SSR update.
    assert trigger.count() == 1 and page.locator("#confirm-deletion").count() == 1
    expect(trigger).to_have_attribute("href", FAILED + "/delete?status=failed&q=2026")
    expect(toggle).to_be_focused()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    check_detail_frames(page, output, f"{label}-deletion-entry-refresh")
    assert not documents, documents


def issue_deletion_cases(browser, app_python, output):
    evidence = output / "issue-deletion"
    evidence.mkdir()
    impact = "将删除本期草稿、制作记录和 AI 用量。此操作无法撤销。"
    for label, viewport, reduced in (("desktop", DESKTOP, "no-preference"),
                                     ("390", MOBILE, "no-preference"), ("320", SMALL, "reduce")):
        with fixture_server(app_python, output, name=f"deletion-{label}", legacy_artifacts=label == "390") as base:
            with browser.new_context(viewport=viewport, has_touch=label != "desktop", reduced_motion=reduced,
                                     locale="zh-CN", timezone_id="Asia/Shanghai") as context:
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(base + "/issues/2026-11-19")
                expect(page.locator("#view-published")).to_be_visible()
                expect(page.locator("#delete-issue")).to_be_visible()
                page.goto(base + "/issues/2026-11-21")
                expect(page.locator("#preview-draft")).to_be_visible()
                expect(page.locator('[data-detail-region="toolbar"] #delete-issue')).to_be_visible()
                listing = base + "/issues?status=failed&q=2026"
                page.goto(listing)
                row = page.locator('.edition-row[data-date="2026-11-20"]')
                (row.click if label == "desktop" else row.tap)()
                trigger = page.locator("#delete-issue")
                expect(trigger).to_have_attribute("href", FAILED + "/delete?status=failed&q=2026")
                check_deletion_header(page, stacked=label == "320")
                model = page.locator("#retry-model summary")
                model.press("Enter") if label == "desktop" else model.tap()
                expect(page.locator("#retry-model details")).to_have_attribute("open", "")
                wait_for_capture_layout(page.locator(".detail-top"), descendants=True)
                check_deletion_header(page, stacked=label == "320")
                model.press("Enter") if label == "desktop" else model.tap()
                expect(page.locator("#retry-model details")).not_to_have_attribute("open", "")
                dialog = page.locator("#confirm-deletion")
                if label == "desktop":
                    page.locator("#back-to-issues").focus()
                    page.keyboard.press("Tab")
                    expect(trigger).to_be_focused()
                    page.keyboard.press("Enter")
                else:
                    trigger.tap()
                cancel = dialog.get_by_role("button", name="取消")
                expect(cancel).to_be_focused()
                expect(dialog).to_have_accessible_name("删除 2026-11-20 期？")
                expect(dialog.locator("#deletion-impact")).to_have_text(impact)
                screenshot(page, evidence, f"{label}-confirmation")
                if label == "desktop":
                    page.keyboard.press("Escape")
                else:
                    cancel.tap()
                expect(trigger).to_be_focused()
                expect(dialog).not_to_be_visible()
                assert page.request.get(base + FAILED + "/status").status == 200
                screenshot(page, evidence, f"{label}-cancelled")
                (trigger.click if label == "desktop" else trigger.tap)()
                held = []
                page.route("**/issues/2026-11-20/delete?*", lambda route: held.append(route), times=1)
                confirm = dialog.get_by_role("button", name="确认删除")
                with page.expect_request(lambda req: req.method == "POST" and "/delete?" in req.url):
                    if label == "desktop":
                        confirm.focus()
                        page.keyboard.press("Enter")
                    else:
                        box = confirm.bounding_box()
                        page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                expect(dialog.get_by_role("button", name="正在删除…")).to_be_disabled()
                dialog.locator("form").evaluate("form => form.requestSubmit()")
                screenshot(page, evidence, f"{label}-submitting")
                assert len(held) == 1
                response = held[0].fetch(max_redirects=0)
                assert response.status == 303, response.text()
                held[0].fulfill(response=response)
                expect(page).to_have_url(listing)
                result = page.get_by_role("status").filter(has_text="已删除 2026-11-20 期")
                expect(result).to_be_visible()
                if label == "390":
                    expect(result).to_contain_text("旧版自动制作文件无法确认由本库独占，已保留。")
                expect(row).to_have_count(0)
                assert page.request.get(base + FAILED + "/status").status == 404
                screenshot(page, evidence, f"{label}-success")
                assert not errors, errors

                if label == "desktop":
                    page.goto(base + "/issues/2026-11-21")
                    page.locator("#delete-issue").click()
                    csrf = dialog.locator('input[name="csrf"]').input_value()
                    # Commit a competing approval while the old confirmation remains open.
                    approval = page.request.post(base + "/issues/2026-11-21/publish",
                                                 form={"csrf": csrf, "version": 1}, max_redirects=0)
                    assert approval.status == 303
                    deadline = monotonic() + 10
                    while True:
                        state = page.request.get(base + "/issues/2026-11-21/status").json()
                        if state["status"] == "published" and state["publication"]["backup_status"] == "complete":
                            break
                        assert monotonic() < deadline, "竞争审批未完成发布"
                        sleep(.05)
                    dialog.get_by_role("button", name="确认删除").click()
                    expect(dialog.locator("[data-deletion-feedback]")).to_contain_text("期次状态已变更")
                    assert page.request.get(base + "/issues/2026-11-21/status").status == 200
                    screenshot(page, evidence, "desktop-conflict")
            if label == "320":
                with browser.new_context(viewport=SMALL, java_script_enabled=False) as context:
                    page = context.new_page()
                    page.goto(base + "/issues/2026-11-21")
                    page.get_by_role("link", name="删除期次").click()
                    expect(page.get_by_role("heading", name="删除 2026-11-21 期？")).to_be_visible()
                    expect(page.locator("#deletion-impact")).to_have_text(impact)
                    page.screenshot(path=evidence / "320-native-confirmation.png", animations="disabled")
                    page.get_by_role("link", name="取消").click()
                    expect(page.locator("#issue-title")).to_have_text("2026-11-21")
                    page.get_by_role("link", name="删除期次").click()
                    page.get_by_role("button", name="确认删除").click()
                    expect(page.get_by_role("status").filter(has_text="已删除 2026-11-21 期")).to_be_visible()
        with (fixture_server(app_python, output, stage_timer=True, name=f"deletion-refresh-{label}") as base,
              browser.new_context(viewport=viewport, has_touch=label != "desktop", reduced_motion=reduced,
                                  locale="zh-CN", timezone_id="Asia/Shanghai") as context):
            deletion_entry_refresh(context, base, evidence, label)


def published_deletion_cases(browser, app_python, output):
    evidence = output / "published-deletion"
    evidence.mkdir()
    scenarios = (
        ("archive", "2026-11-20", "将从公开简报中移除本期，并删除工作台中的本期记录。"),
        ("latest", "2026-11-21", "将移除本期。公开首页将显示 2026-11-19 期。"),
        ("last", "2026-11-19", "将移除最后一期。发布新一期前，公开首页将无法访问。"),
    )
    for device, viewport in (("desktop", DESKTOP), ("390", MOBILE), ("320", SMALL)):
        with fixture_server(app_python, output, published_deletion=True, name=f"published-{device}") as base:
            with browser.new_context(viewport=viewport, has_touch=device != "desktop",
                                     reduced_motion="reduce" if device == "320" else "no-preference",
                                     locale="zh-CN", timezone_id="Asia/Shanghai") as context:
                page = context.new_page()
                for kind, day, body in scenarios:
                    detail = f"/issues/{day}"
                    page.goto(base + detail + "?status=published&q=2026")
                    action = page.locator("#delete-issue")
                    (action.press("Enter") if device == "desktop" else action.tap())
                    dialog = page.locator("#confirm-deletion")
                    cancel = dialog.get_by_role("button", name="取消")
                    expect(cancel).to_be_focused()
                    expect(dialog).to_have_accessible_name(f"删除 {day} 期？")
                    expect(dialog.locator("#deletion-impact")).to_have_text(body + "此操作无法撤销。")
                    screenshot(page, evidence, f"{device}-{kind}")
                    if device == "desktop":
                        page.keyboard.press("Escape")
                    else:
                        cancel.tap()
                    expect(action).to_be_focused()
                    if device == "320" and kind == "last":
                        with browser.new_context(viewport=viewport, java_script_enabled=False) as native:
                            fallback = native.new_page()
                            fallback.goto(base + detail + "?status=published&q=2026")
                            fallback.get_by_role("link", name="删除期次").click()
                            expect(fallback.locator("#deletion-impact")).to_have_text(body + "此操作无法撤销。")
                            fallback.screenshot(path=evidence / "320-last-native.png", animations="disabled")
                            fallback.get_by_role("button", name="删除并更新公开简报").click()
                            expect(fallback.get_by_role("status").filter(has_text="公开简报已更新")).to_be_visible()
                    else:
                        (action.press("Enter") if device == "desktop" else action.tap())
                        confirm = dialog.get_by_role("button", name="删除并更新公开简报")
                        (confirm.press("Enter") if device == "desktop" else confirm.tap())
                        expect(page).to_have_url(base + "/issues?status=published&q=2026")
                        expect(page.get_by_role("status").filter(has_text="公开简报已更新")).to_be_visible()
                    assert page.request.get(base + detail + "/published").status == 404
    with (fixture_server(app_python, output, published_deletion="recovery", name="published-recovery") as base,
          browser.new_context(viewport=DESKTOP, reduced_motion="reduce") as context):
        page = context.new_page()
        page.goto(base + FAILED)
        page.locator("#delete-issue").press("Enter")
        dialog = page.locator("#confirm-deletion")
        dialog.get_by_role("button", name="删除并更新公开简报").press("Enter")
        expect(dialog.locator("[data-deletion-feedback]")).to_contain_text("公开首页更新待恢复")
        expect(dialog.get_by_role("button", name="删除并更新公开简报")).to_be_enabled()
        screenshot(page, evidence, "desktop-recovery-feedback")
        page.goto(base + "/issues")
        expect(page.get_by_text("2026-11-20 期的公开首页更新待恢复。", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="新建期次")).to_have_count(0)
        screenshot(page, evidence, "desktop-recovery-queued")
        assert page.request.get(base + "/fixture/release-deletion").status == 204
        page.get_by_role("button", name="重试更新首页").click()
        expect(page.get_by_role("status").filter(has_text="公开简报已更新")).to_be_visible()


def github_dedup_cases(browser, app_python, output):
    target = "/issues/2026-12-02"
    errors = []
    for scenario, viewport, counts in (("full", DESKTOP, "REST 请求 5 · 候选 5 · 未扫描 24"),
                                       ("few", MOBILE, "REST 请求 2 · 候选 2 · 未扫描 0"),
                                       ("empty", DESKTOP, "REST 请求 0 · 候选 0 · 未扫描 0"),
                                       ("conflict", MOBILE, "REST 请求 2 · 候选 2 · 未扫描 0")):
        with (fixture_server(app_python, output, github_dedup=scenario, name=scenario) as base,
              browser_context(browser, viewport, "reduce", errors) as context):
            page = context.new_page()
            assert page.goto(base + "/issues/2026-12-01/published").status == 200
            expect(page.get_by_text("样例项目 1", exact=True)).to_be_visible()
            assert page.goto(base + target).status == 200
            if scenario == "conflict":
                page.locator("#preview-draft").click()
                page.locator('[data-open-dialog="confirm-publication"]').click()
                page.locator("#confirm-publication button[type=submit]").click()
                expect(page.get_by_text("GitHub 入选项目已在近期刊出。请重新制作并审批新版本。")).to_be_visible()
                expect(page.locator("#retry-publication")).to_have_count(0)
                heading = page.locator("#publication-heading").bounding_box()
                assert heading["width"] > heading["height"], heading
                screenshot(page, output, "github-dedup-conflict")
                page.locator("#regenerate-draft").click()
                expect(page.locator("#regeneration-impact")).to_contain_text("将从采集重新开始")
                screenshot(page, output, "github-dedup-recollect-confirm")
                page.locator("#regeneration-form button[type=submit]").click()
                expect(page.locator("#issue-title + .status ~ .version")).to_have_text("v2")
                assert page.goto(base + target + "/preview?version=1").status == 200
                expect(page.get_by_text("只读", exact=True)).to_be_visible()
                expect(page.get_by_text("样例项目 1", exact=True)).to_be_visible()
                assert page.goto(base + target + "/preview?version=2").status == 200
                expect(page.locator('[data-open-dialog="confirm-publication"]')).to_be_visible()
                expect(page.get_by_text("样例项目 2", exact=True)).to_be_visible()
                assert page.goto(base + target).status == 200
            page.locator("#attempt-toggle-collect").click()
            stage = page.locator("#stage-collect")
            expect(stage.get_by_text(counts, exact=False)).to_be_visible()
            expect(stage.get_by_text("近期已刊期次 2026-12-01 · ID 排除 1", exact=False)).to_be_visible()
            if scenario == "empty":
                expect(stage.get_by_text("扫描范围内项目均已在近期刊出。")).to_be_visible()
            screenshot(page, output, f"github-dedup-{scenario}-collection", target=stage)
            if scenario == "empty":
                page.locator("#preview-draft").click()
                expect(page.get_by_text("窗口内无候选", exact=False)).to_be_visible()
                screenshot(page, output, "github-dedup-empty-preview")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-python", default=sys.executable, help="安装了工作台依赖的 Python")
    parser.add_argument("--browser-executable", help="使用指定 Chrome/Chromium")
    parser.add_argument("--capture-only", action="store_true", help="运行交互检查并保存候选图")
    parser.add_argument("--deletion-only", action="store_true", help="仅验证单期删除并保存候选图")
    parser.add_argument("--github-dedup-only", action="store_true", help="仅验证 GitHub 跨期去重并保存候选图")
    args = parser.parse_args()
    var = ROOT / "var"
    var.mkdir(exist_ok=True)
    output = Path(mkdtemp(prefix="ui-review-", dir=var))
    print(f"浏览器证据目录 {output}", flush=True)
    errors = []
    if args.github_dedup_only:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=args.browser_executable, args=CHROMIUM_ARGS)
            github_dedup_cases(browser, args.app_python, output)
            print("GitHub 跨期去重浏览器检查通过。")
        return
    with fixture_server(args.app_python, output) as base, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.browser_executable, args=CHROMIUM_ARGS)
        if args.deletion_only:
            issue_deletion_cases(browser, args.app_python, output)
            published_deletion_cases(browser, args.app_python, output)
            print("单期删除浏览器检查通过。")
            return
        metadata = {"system": platform.system(), "os_version": platform.version(), "browser": browser.version,
                    "playwright": version("playwright"), "chromium_args": CHROMIUM_ARGS}
        for device, viewport in (("desktop", DESKTOP), ("mobile", MOBILE)):
            with browser_context(browser, viewport, "reduce", errors) as context:
                fonts = visual_cases(context, base, output, device)
                usage_cases(context, base, output, device)
                if fonts:
                    metadata["fonts"] = fonts
        (output / "environment.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        for reduced in (False, True):
            with browser_context(browser, DESKTOP, "reduce" if reduced else "no-preference", errors) as context:
                interaction_cases(context, base, reduced)
                mobile_keyboard(context, base, reduced)
        with browser_context(browser, DESKTOP, "reduce", errors) as context:
            issue_toolbar_cases(context, base, output)
            model_actions(context, base, output)
            calendar_switching(context, base, output, (DESKTOP,))
        with browser_context(browser, MOBILE, "reduce", errors) as context:
            calendar_switching(context, base, output, (MOBILE, SMALL))
            capture_mobile_model_dialogs(context, base, output)
            mobile_publish(context, base, output)
        with (fixture_server(args.app_python, output, model="invalid/model", before_cutoff=True,
                             name="invalid-config") as invalid_base,
              browser_context(browser, DESKTOP, "reduce", errors) as context):
            invalid_config_and_cutoff(context, invalid_base, output)
        legacy_model = "deepseek-" + "x" * 87
        with fixture_server(args.app_python, output, model=legacy_model, name="legacy-config") as legacy_base:
            legacy_settings_without_js(browser, legacy_base, legacy_model)
            with browser_context(browser, DESKTOP, "no-preference", errors) as context:
                desktop_pro_creation(context, legacy_base)
        with (fixture_server(args.app_python, output, validation_retry=True, name="validation-retry") as retry_base,
              browser_context(browser, DESKTOP, "reduce", errors) as context):
            validation_retry_actions(context, retry_base, output)
        with (fixture_server(args.app_python, output, stage_timer=True, name="stage-timer") as timer_base,
              browser_context(browser, DESKTOP, "reduce", errors) as context):
            stage_timer_actions(context, timer_base, output)
        with (fixture_server(args.app_python, output, validation_timer=True, name="validation-timer") as timer_base,
              browser_context(browser, DESKTOP, "reduce", errors) as context):
            validation_timer_actions(context, timer_base, output)
        with fixture_server(args.app_python, output, detail_errors=True, stage_timer=True, name="detail-errors") as detail_base:
            detail_errors_and_submissions(browser, detail_base, output)
        for device, viewport in (("desktop", DESKTOP), ("mobile", MOBILE)):
            with (fixture_server(args.app_python, output, draft_review=True, name=f"draft-review-{device}") as review_base,
                  browser_context(browser, viewport, "reduce", errors) as context):
                draft_review_actions(context, review_base, output, device)
        with fixture_server(args.app_python, output, schedule=True, name="schedule") as schedule_fixture:
            schedule_actions(browser, schedule_fixture, output, errors)
        with fixture_server(args.app_python, output, schedule=True, name="schedule-time-validation") as validation_fixture:
            schedule_time_validation(browser, validation_fixture, output, errors)
        with (fixture_server(args.app_python, output, schedule=True, schedule_timer=True,
                             name="schedule-stage-timer") as timer_fixture,
              browser_context(browser, DESKTOP, "reduce", errors) as context):
            scheduled_stage_timer_actions(context, timer_fixture, output)
        for device, viewport in (("desktop", {**DESKTOP, "height": 640}), ("mobile", MOBILE)):
            with fixture_server(args.app_python, output, schedule=True, name=f"schedule-refresh-{device}") as refresh_fixture:
                schedule_refresh_actions(browser, refresh_fixture, output, errors, device, viewport)
        assert not errors, "\n".join(errors)
        issue_deletion_cases(browser, args.app_python, output)
        published_deletion_cases(browser, args.app_python, output)
        if not args.capture_only:
            compare(browser, output, metadata)
    print("Playwright 交互、布局、动效与控制台检查通过。")


if __name__ == "__main__":
    main()
