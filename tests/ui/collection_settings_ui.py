"""Exercise and capture the collection settings on an isolated workbench."""
import argparse
import json
import re
from pathlib import Path
from tempfile import mkdtemp

from playwright.sync_api import expect, sync_playwright

from workbench_ui import CHROMIUM_ARGS, ROOT, fixture_server, screenshot

WIDTHS = {1440: 900, 1024: 768, 390: 844, 320: 568}
SELECTORS = {
    "reference": {"confirm": "#cfg-confirm", "test": "#cfg-test", "save": "#cfg-save"},
    "workbench": {"confirm": "[data-config-save]", "test": "[data-config-test]", "save": "[data-config-save]"},
}


def settle(page):
    page.evaluate("""() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))""")


def nav(page, name):
    link = page.get_by_role("link", name=name, exact=True)
    if page.evaluate("innerWidth") <= 760:
        page.locator("#menuBtn").click()
    link.click()
    expect(page.get_by_role("heading", name=name, exact=True).first).to_be_visible()


def collect_screens(page, base, output, label, width):
    reference = label == "reference"
    selectors = SELECTORS[label]
    prefix = f"{width}-{label}-"
    start = base + ("#/settings/collection" if reference else "/settings/collection")
    page.goto(start)
    expect(page.locator("[data-config-sources]")).to_be_visible()

    def capture(name, *, require_fit=True):
        if reference:
            page.evaluate("document.fonts.ready")
            settle(page)
            if require_fit:
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=output / (prefix + name + ".png"), animations="disabled", caret="hide")
        else:
            screenshot(page, output, prefix + name)

    capture("collection")
    add = page.locator('[data-config-act="add"]')
    (add.tap if width <= 760 else add.click)()
    dialog = page.locator("dialog[open]")
    trigger = dialog.locator("#cfg-cat-trigger")
    expect(dialog).to_be_visible()
    capture("source-initial")
    if not reference:
        initial_height = dialog.bounding_box()["height"]
        if width in (1440, 320):
            assert initial_height <= {1440: 400, 320: 450}[width], initial_height
    trigger.press("ArrowDown")
    expect(dialog.get_by_role("listbox")).to_be_visible()
    capture("category")
    if not reference:
        page.keyboard.press("Escape")
        expect(trigger).to_be_focused()
        expect(dialog).to_be_visible()
        trigger.press("Enter")
        page.keyboard.press("End")
        expect(dialog.get_by_role("option", name="全球科技")).to_be_focused()
        page.keyboard.press("Enter")
        expect(trigger).to_contain_text("全球科技")
    else:
        dialog.get_by_role("option", name="全球科技").click()
    dialog.locator("#cfg-name").fill("Fixture RSS")
    url = dialog.locator("#cfg-url")
    test = dialog.locator(selectors["test"])
    status = dialog.get_by_role("status")
    url.fill("https://example.com/timeout")
    test.click()
    expect(status).to_contain_text(re.compile("失败|无法"))
    capture("feed-failed")
    url.fill("https://example.com/empty.xml")
    test.click()
    expect(status).to_contain_text("无条目")
    capture("feed-empty")
    dialog.locator(selectors["save"]).click()
    expect(dialog).to_have_count(0)
    row = page.locator(".source-row").filter(has_text="Fixture RSS")
    expect(row).to_be_visible()
    if not reference:
        expect(add).to_be_focused()
    row.locator('[data-config-act="edit"]').click()
    long_url = "https://example.com/" + "subfolder-" * 25 + "/empty.xml?Case=AbC&Kind=RSS"
    dialog.locator("#cfg-url").fill(long_url)
    dialog.locator(selectors["save"]).click()
    expect(dialog).to_have_count(0)
    expect(row).to_contain_text(long_url)
    row.scroll_into_view_if_needed()
    capture("long-source")
    toggle = row.locator('[data-config-act="toggle"]')
    toggle.click()
    expect(toggle).to_contain_text(re.compile("^启用"))
    capture("source-disabled")
    row.locator('[data-config-act="test-feed"]').click()
    expect(row.locator(".source-check")).to_contain_text("无条目")
    row.locator('[data-config-act="remove"]').click()
    capture("remove")
    dialog.locator(selectors["confirm"]).click()
    expect(row).to_have_count(0)

    def credential(service):
        card = page.locator(f'[data-config-cred="{service}"]')
        card.scroll_into_view_if_needed()
        capture(service + "-missing")
        edit = card.locator('[data-config-act="credential"]')
        edit.click()
        secret = dialog.locator("#cfg-secret")
        expect(secret).to_have_value("")
        secret.fill("demo-fail")
        dialog.locator(selectors["test"]).click()
        expect(status).to_contain_text(re.compile("检查中|模拟测试"))
        page.screenshot(path=output / (prefix + service + "-waiting.png"), animations="allow")
        expect(status).to_contain_text("原配置保持不变")
        expect(dialog.locator(selectors["save"])).to_be_disabled()
        capture(service + "-failed")
        secret.fill("demo-ok")
        dialog.locator(selectors["test"]).click()
        expect(dialog.locator(selectors["save"])).to_be_enabled()
        if not reference:
            secret.fill("demo-ok-edited")
            expect(dialog.locator(selectors["save"])).to_be_disabled()
            dialog.locator(selectors["test"]).click()
            expect(dialog.locator(selectors["save"])).to_be_enabled()
        dialog.locator(selectors["save"]).click()
        expect(dialog).to_have_count(0)
        expect(edit).to_contain_text("更换")
        assert "demo-ok" not in page.locator("body").inner_text()
        card.scroll_into_view_if_needed()
        capture(service + "-configured")
        card.locator('[data-config-act="test-credential"]').click()
        expect(card.locator(".cred-main-status").last).to_contain_text(re.compile("正常|通过"))
        clear = card.locator('[data-config-act="clear"]')
        clear.click()
        capture(service + "-clear")
        if not reference:
            page.keyboard.press("Escape")
            expect(clear).to_be_focused()
            clear.click()
        dialog.locator(selectors["confirm"]).click()
        expect(clear).to_be_disabled()

    credential("github")
    nav(page, "模型设置")
    model = page.get_by_role("radio").last
    model.locator("..").click()
    expect(model).to_be_checked()
    capture("model-unsaved")
    credential("deepseek")
    expect(model).to_be_checked()
    if not reference:
        expect(page.locator(".nav-link[aria-current=page]")).to_have_attribute("data-nav-key", "settings")
        page.go_back()
        expect(page).to_have_url(base + "/settings/collection", timeout=12000)
        expect(page.get_by_role("heading", name="采集设置", exact=True)).to_be_visible(timeout=12000)
        expect(page.locator(".nav-link[aria-current=page]")).to_have_attribute("data-nav-key", "collection")

    assert not page.evaluate("""() => [localStorage, sessionStorage].some(storage =>
        Object.values(storage).some(value => value.includes('demo-ok') || value.includes('demo-fail')))""")
    if width in (1440, 390):
        page.goto(base + ("#/" if reference else "/"))
        expect(page.get_by_role("heading", name="工作概览", exact=True)).to_be_visible()
        capture("overview")
        page.goto(base + ("#/settings/schedule" if reference else "/settings/schedule"))
        expect(page.get_by_role("heading", name="定时发布", exact=True)).to_be_visible()
        if reference:
            expect(page.get_by_role("switch")).to_have_attribute("aria-checked", "true")
        else:
            enabled = page.locator("#schedule-enabled")
            if not enabled.is_checked():
                enabled.check()
                save = page.get_by_role("button", name="保存设置")
                expect(save).to_be_enabled()
                save.click()
                expect(enabled).to_be_checked()
                expect(save).to_be_disabled()
        capture("schedule-enabled")
        page.goto(base + ("#/issues/2026-11-27" if reference else "/issues/2026-11-20"))
        summary = page.locator(".action-model details > summary").first
        expect(summary).to_be_visible()
        capture("detail-model-closed")
        summary.click()
        expect(summary.locator("..")).to_have_attribute("open", "")
        # The reference itself overflows after the detail disclosure opens.
        capture("detail-model-open", require_fit=not reference)


def motion(page, base, output, reduced):
    page.goto(base + "/")
    metric = page.locator(".metric").first
    initial = metric.bounding_box()
    metric.hover(position={"x": 20, "y": 20})
    metric.evaluate("element => Promise.allSettled(element.getAnimations().map(a => a.finished))")
    lifted = metric.bounding_box()
    assert abs(initial["y"] - lifted["y"] - (0 if reduced else 3)) < 1
    page.screenshot(path=output / f"overview-hover-{'reduced' if reduced else 'normal'}.png")
    page.locator("#collapseBtn").click()
    nav(page, "采集设置")
    expect(page.locator(".page-layer:not(.is-exiting)")).to_have_count(1)
    card = page.locator("[data-config-sources]")
    stable = card.bounding_box()
    card.locator('[data-config-act="test-feed"]').first.hover()
    settle(page)
    assert card.bounding_box() == stable
    add = card.locator('[data-config-act="add"]')
    add.click()
    dialog = page.locator("dialog[open]")
    trigger = dialog.locator("#cfg-cat-trigger")
    settle(page)
    # When transforms finish after the native dialog enters, the form stays at the same coordinates.
    dialog.evaluate("element => Promise.allSettled(element.getAnimations().map(a => a.finished))")
    button = dialog.locator("[data-config-save]")
    anchor = button.bounding_box()
    trigger.press("ArrowDown")
    expect(dialog.get_by_role("listbox")).to_be_visible()
    settle(page)
    assert button.bounding_box() == anchor
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    dialog.locator("#cfg-name").fill("Motion source")
    dialog.locator("#cfg-url").fill("https://example.com/empty.xml")
    dialog.locator("[data-config-test]").click()
    expect(dialog.get_by_role("status")).to_contain_text("检查中")
    settle(page)
    pending = button.bounding_box()
    assert pending["y"] > anchor["y"]
    expect(dialog.get_by_role("status")).to_contain_text("无条目")
    assert button.bounding_box() == pending
    page.keyboard.press("Escape")
    expect(add).to_be_focused()
    page.goto(base + "/issues/2026-11-20")
    details = page.locator(".action-model details")
    submit = page.locator("#retry-production")
    summary = details.locator("summary")
    motor = {"closed": submit.bounding_box()}
    summary.click()
    expect(details).to_have_attribute("open", "")
    details.evaluate("e => Promise.allSettled(e.getAnimations().map(a => a.finished))")
    motor["open"] = submit.bounding_box()
    assert all(abs(motor["open"][k] - motor["closed"][k]) <= 1 for k in motor["open"]), motor
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=output / f"detail-model-open-{'reduced' if reduced else 'normal'}.png")
    summary.click()
    summary.click()
    expect(details).to_have_attribute("open", "")
    summary.click()
    expect(details).not_to_have_attribute("open", "")
    return {"metric_delta_y": initial["y"] - lifted["y"], "detail_button": motor,
            "dialog_dropdown_stable": True, "dialog_result_slot_stable": True, "stable_card_hover": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-python", required=True)
    parser.add_argument("--browser", choices=("chromium", "firefox", "webkit"), default="chromium")
    parser.add_argument("--browser-executable")
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    output = Path(mkdtemp(prefix="collection-settings-review-", dir=ROOT / "var"))
    print(output, flush=True)
    evidence = {}
    with fixture_server(args.app_python, output, config_probes=True) as base, sync_playwright() as playwright:
        engine = getattr(playwright, args.browser)
        options = {"args": CHROMIUM_ARGS} if args.browser == "chromium" else {}
        browser = engine.launch(executable_path=args.browser_executable, **options)
        print(args.browser, browser.version, flush=True)
        errors = []
        for width, height in WIDTHS.items():
            with browser.new_context(viewport={"width": width, "height": height}, has_touch=width < 760,
                                     device_scale_factor=1, reduced_motion="reduce", locale="zh-CN",
                                     timezone_id="Asia/Shanghai") as context:
                if args.reference:
                    ref = context.new_page()
                    ref.route(re.compile("^https?://"), lambda route: route.abort())
                    collect_screens(ref, args.reference.resolve().as_uri(), output, "reference", width)
                    ref.close()
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                collect_screens(page, base, output, "workbench", width)
                print(f"{width}x{height} settings passed", flush=True)
        for reduced in (False, True):
            mode = "reduced" if reduced else "normal"
            with browser.new_context(viewport={"width":1440, "height":900}, reduced_motion="reduce" if reduced else "no-preference",
                                     record_video_dir=output / mode if args.browser == "chromium" else None) as context:
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                evidence[mode] = motion(page, base, output, reduced)
        assert not errors, errors
    (output / "motion.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print("Settings operations and motion checks passed.", flush=True)


if __name__ == "__main__":
    main()
