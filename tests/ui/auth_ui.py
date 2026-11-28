"""Operate the reference and real login in the same browser, saving paired evidence."""
import argparse
import base64
import hashlib
import hmac
import json
from pathlib import Path
import re
import struct
from tempfile import mkdtemp

from playwright.sync_api import expect, sync_playwright

from workbench_ui import CHROMIUM_ARGS, ROOT, fixture_server


REFERENCE_HASH = "34185ea4eeb280c87ba4704ff9bfb644c328cf3c6486623a3349b5705a09a7c1"
TARGET = "/issues/2026-11-20?q=2026"
DRAFT = "/issues/2026-11-21/preview?version=1"
VIEWPORTS = ((1440, 900), (1024, 768), (390, 844), (320, 568))
MOTION = """() => [...document.getAnimations()].map(a => {
  const {duration, delay} = a.effect.getTiming();
  return {name: a.animationName, duration, delay, playState: a.playState};
})"""


def tick(root, seconds):
    clock = root / "auth-clock.txt"
    count = int(clock.read_text(encoding="ascii")) + seconds
    tmp = clock.with_suffix(".tmp")
    tmp.write_text(str(count), encoding="ascii")
    tmp.replace(clock)
    return count


def otp(seed, seconds):
    value = hmac.digest(base64.b32decode(seed), struct.pack(">Q", seconds // 30), "sha1")
    number = struct.unpack_from(">I", value, value[-1] & 15)[0] & 0x7fffffff
    return f"{number % 1000000:06d}"


def forms(page):
    return (page.locator(selector) for selector in ("#as-user", "#as-password", "#as-submit", "#as-code", "#as-verify"))


def capture(page, folder, side, viewport, state, metrics, *, phase=2450, motion=False):
    key = f"{viewport}-{state}"
    path = folder / side / f"{key}.png"
    path.parent.mkdir(exist_ok=True, parents=True)
    page.evaluate("document.fonts.ready")
    page.locator(".as-brand img").evaluate("img => img.decode()")
    if not motion:
        page.evaluate("""async phase => {
            const scene = document.querySelector('.as-ribbon-art');
            const ribbons = scene.getAnimations({subtree:true});
            ribbons.forEach(a => { a.pause(); a.currentTime = phase; });
            try {
              await Promise.allSettled(document.getAnimations().filter(a =>
                Number.isFinite(a.effect.getComputedTiming().endTime)).map(a => a.finished));
            } finally {
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }
          }""", phase)
    result = page.evaluate("""() => {
      const info = selector => {
        const el = [...document.querySelectorAll(selector)].find(node => node.getClientRects().length);
        if (!el) return null;
        const {x,y,width,height} = el.getBoundingClientRect(), style = getComputedStyle(el);
        return {x,y,width,height, radius:style.borderRadius, corner:style.getPropertyValue('corner-shape'),
          backdrop:style.backdropFilter || style.webkitBackdropFilter || 'none', font:style.fontFamily};
      };
        const style = (selector, pseudo) => {
          const node = document.querySelector(selector);
          return node ? getComputedStyle(node, pseudo) : null;
        };
        return {width:innerWidth, overflow:document.querySelector('.as-auth').scrollWidth - innerWidth,
        height:innerHeight, focused:document.activeElement.id, wrapper:info('.as-form-wrap'), card:info('.as-form'),
          logo:info('.as-brand img'), submit:info('.as-submit'), cells:info('.as-code-cells'),
          motion: {
            phaseTransforms: [...document.querySelectorAll('.as-ribbon-back,.as-ribbon-front,.as-ribbon-glint')]
              .map(el => getComputedStyle(el).transform),
            arrive: style('.as-form-wrap').animationDuration,
            step: style('.as-step-in.as-form')?.animationDuration,
            underline: style('.as-field', '::after')?.transitionDuration,
            caret: style('.as-code-cells .current', '::after')?.animationDuration,
            arrow: style('.as-submit svg')?.transitionDuration,
          }};
    }""")
    assert result["overflow"] <= 0, result
    if not motion:
        assert result["wrapper"]["width"] == min(result["width"] - 44, 414 if result["width"] > 480 else 365), result
    metrics.setdefault(key, {})[side] = result
    page.screenshot(path=path, animations="allow", caret="hide")
    if not motion:
        page.evaluate("document.querySelector('.as-ribbon-art').getAnimations({subtree:true}).forEach(a=>a.play())")


def motion_audit(page, width, motion, metrics, side, state):
    value = page.evaluate(MOTION)
    metrics[f"{width}-motion-{state}"] = {**metrics.get(f"{width}-motion-{state}", {}), side: value}
    ribbons = {a["name"]: (a["duration"], a["delay"]) for a in value if (a.get("name") or "").startswith("as-ribbon-")}
    if motion == "reduce":
        assert ribbons == {}, ribbons
    else:
        assert ribbons == {"as-ribbon-sway": (12000, 0), "as-ribbon-float": (10000, -3000),
                           "as-ribbon-shine": (9000, -2000)}, ribbons


def exercise(page, base, root, folder, width, motion, metrics, *, reference=None):
    prototype = reference is not None
    side = "reference" if prototype else "workbench"
    fixture = None if prototype else json.loads((root / "auth-fixture.json").read_text(encoding="utf-8"))
    password = "aisignal-demo" if prototype else fixture["password"]
    page.goto(reference + "#/issues/2026-11-20" if prototype else base + TARGET)
    user, pwd, submit, code, verify = forms(page)
    title = page.locator("#as-login-title")
    error = page.locator("#as-error")
    badge = page.locator("#as-session-note")
    snap = lambda state, **options: capture(page, folder, side, width, state, metrics, **options)
    expect(title).to_have_text("欢迎回来")
    if not prototype:
        expect(page.locator("#shell")).to_have_count(0)
    motion_audit(page, width, motion, metrics, side, "login")
    snap("login")
    page.keyboard.press("Tab")
    expect(user).to_be_focused()
    snap("account-focus")
    submit.click()
    expect(error).to_contain_text("请输入")
    expect(user).to_be_focused()
    user.fill("dummy")
    pwd.fill("wrong")
    eye = page.locator("#as-eye")
    eye.tap() if str(width).startswith(("390", "320")) else eye.click()
    expect(pwd).to_have_attribute("type", "text")
    snap("password-visible")
    eye.click()
    expect(pwd).to_have_attribute("type", "password")
    submit.click()
    expect(error).to_contain_text("不正确")
    snap("login-error")
    user.fill("admin")
    pwd.fill(password)

    if prototype:
        pwd.press("Enter")
        if motion != "reduce":
            expect(submit).to_contain_text("正在验证")
            snap("pending", motion=True)
    else:
        def hold_response(route):
            # Keep a genuine response in the network layer long enough to inspect the busy UI.
            response = route.fetch()
            if route.request.method == "POST":
                expect(submit).to_contain_text("正在验证")
                expect(submit).to_be_disabled()
                if motion != "reduce":
                    snap("pending", motion=True)
            route.fulfill(response=response)
        page.route(re.compile(r"/login(?:\?|$)"), hold_response, times=1)
        pwd.press("Enter")

    expect(title).to_have_text("安全验证")
    expect(code).to_be_focused()
    motion_audit(page, width, motion, metrics, side, "verify")
    snap("verify")
    if not prototype:
        assert page.request.get(base + "/auth/session").status == 401
    chromium = page.context.browser.browser_type.name == "chromium"
    if chromium and not prototype and str(width) == "1440":
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
        page.evaluate("navigator.clipboard.writeText('０３a２')")
        code.press("Control+V")
    else:
        code.fill("０３a２")
    expect(code).to_have_value("032")
    code.press("Home")
    assert code.evaluate("e=>e.selectionStart") == 0
    code.press("ArrowRight")
    assert code.evaluate("e=>e.selectionStart") == 1
    if not prototype:
        x = page.locator(".as-code-cells span").nth(2).evaluate(
            "cell=>cell.offsetLeft + cell.offsetWidth/2")
        pointer = code.tap if str(width).startswith(("390", "320")) else code.click
        pointer(position={"x": x, "y": 18})
        assert code.evaluate("e=>e.selectionStart") == 2
    code.press("End")
    assert code.evaluate("e=>e.selectionStart") == 3
    expect(page.locator(".as-code-cells .current")).to_have_count(1)
    snap("code-edit")
    verify.click()
    expect(page.locator("#as-code-error")).to_contain_text("完整")
    wrong = "000000"
    if not prototype:
        now = tick(root, 0)
        if wrong in {otp(fixture["seed"], now + offset) for offset in (-30, 0, 30)}:
            wrong = "999999"
    code.fill(wrong)
    verify.click()
    expect(page.locator("#as-code-error")).to_contain_text("无效")
    snap("code-error")
    page.locator("#as-back").click()
    expect(pwd).to_be_focused()
    snap("back")
    pwd.fill(password)
    submit.click()
    expect(code).to_be_focused()
    if prototype:
        valid_code = "123456"
    else:
        now = tick(root, 30)
        valid_code = otp(fixture["seed"], now)
    code.fill(valid_code)
    if motion != "reduce":
        page.evaluate("""() => document.querySelector('.as-ribbon-art').getAnimations({subtree:true})
            .forEach(a => { a.pause(); a.currentTime = 2450; })""")
    verify.click()
    if motion != "reduce":
        page.wait_for_function("() => document.querySelector('#as-verify')?.classList.contains('as-done')")
        snap("success", motion=True)
    if prototype:
        expect(page.locator("#as-auth")).to_be_hidden()
        page.evaluate("AISignalPreview.expireSession()")
        target = page.url
    else:
        page.wait_for_url(base + TARGET)
        anchor = page.locator("#stages-heading")
        page.evaluate("""() => {
          history.replaceState(history.state, '', '#stages-heading');
          window.scrollTo(0, document.getElementById('stages-heading').getBoundingClientRect().top + scrollY - 100);
        }""")
        anchor_y = anchor.evaluate("e=>e.getBoundingClientRect().top")
        assert anchor_y >= 0
        tick(root, 1800)
        # The actual foreground-resume path probes without renewing the session.
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        target = base + TARGET + "#stages-heading"
    expect(badge).to_be_visible()
    snap("expired")
    user.fill("admin")
    pwd.fill(password)
    submit.click()
    expect(code).to_be_focused()
    code.fill("123456" if prototype else otp(fixture["seed"], tick(root, 30)))
    verify.click()
    if prototype:
        expect(page.locator("#as-auth")).to_be_hidden()
        assert page.url == target
    else:
        page.wait_for_url(target)
        assert abs(page.locator("#stages-heading").evaluate("e=>e.getBoundingClientRect().top") - anchor_y) < 3
        second = page.context.new_page()
        second.goto(base + "/issues")
        expect(second.locator("#shell")).to_be_visible()
        page.bring_to_front()
        if str(width).startswith(("390", "320")):
            page.locator("#menuBtn").tap()
        page.get_by_role("button", name="退出登录").click()
        expect(title).to_have_text("欢迎回来")
        second.bring_to_front()
        expect(second.locator("#as-session-note")).to_be_visible()
        second.go_back()
        second.close()


def native_forms(browser, base, root):
    fixture = json.loads((root / "auth-fixture.json").read_text(encoding="utf-8"))
    with browser.new_context(java_script_enabled=False, reduced_motion="reduce") as context:
        page = context.new_page()
        page.goto(base + TARGET)
        user, pwd, submit, code, verify = forms(page)
        user.fill("admin")
        pwd.fill(fixture["password"])
        pwd.press("Enter")
        page.wait_for_url("**/login/verify")
        expect(code).to_be_visible()
        assert code.evaluate("el => getComputedStyle(el).opacity") == "1"
        code.fill(otp(fixture["seed"], tick(root, 30)))
        code.press("Enter")
        page.wait_for_url(base + TARGET)
        page.get_by_role("button", name="退出登录").click()
        expect(page.locator("#as-login-title")).to_have_text("欢迎回来")


def limits_and_landscape(browser, base, root, folder, metrics):
    fixture = json.loads((root / "auth-fixture.json").read_text(encoding="utf-8"))
    with browser.new_context(viewport={"width": 320, "height": 568}, has_touch=True,
                             reduced_motion="reduce") as context:
        page = context.new_page()
        page.goto(base + TARGET)
        user, pwd, submit, code, _ = forms(page)
        user.fill("admin")
        pwd.fill("wrong")
        for _ in range(5):
            with page.expect_response(lambda r: "/login" in r.url and r.request.method == "POST") as result:
                pwd.press("Enter")
            assert result.value.status == 422
            expect(submit).to_be_enabled()
        with page.expect_response(lambda r: r.status == 429) as limited:
            pwd.press("Enter")
        assert limited.value.headers["retry-after"] == "1"
        expect(page.locator("#as-error")).to_contain_text("尝试次数过多")
        capture(page, folder, "workbench", 320, "rate-limit", metrics)
        tick(root, 900)
        page.reload()
        user.fill("admin")
        pwd.fill(fixture["password"])
        pwd.press("Enter")
        expect(code).to_be_focused()
        page.set_viewport_size({"width": 568, "height": 320})
        expect(code).to_be_in_viewport()
        assert page.evaluate("document.querySelector('.as-auth').scrollWidth === innerWidth")
        page.screenshot(path=folder / "workbench" / "568x320-landscape.png")
        tick(root, 301)
        code.fill("000000")
        code.press("Enter")
        expect(page.locator("#as-error")).to_contain_text("验证已过期")
        assert "next=" in page.url


def task_outlives_logout(browser, base, root):
    fixture = json.loads((root / "auth-fixture.json").read_text(encoding="utf-8"))
    with browser.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        page.goto(base + TARGET)

        def sign_in():
            user, pwd, _, code, _ = forms(page)
            user.fill("admin")
            pwd.fill(fixture["password"])
            pwd.press("Enter")
            code.fill(otp(fixture["seed"], tick(root, 30)))
            code.press("Enter")
            expect(page.locator("#shell")).to_be_visible()

        sign_in()
        page.goto(base + DRAFT)
        expect(page.locator('[data-page="preview"]')).to_be_visible()
        page.go_back()
        expect(page.locator("#issue-title")).to_be_visible()
        page.go_forward()
        expect(page.locator('[data-page="preview"]')).to_be_visible()
        page.goto(base + "/issues/2026-11-22")
        page.locator("#start-production").click()
        expect(page.locator("#issue-status")).to_contain_text(re.compile("排队|执行中|采集|整理|校验"))
        page.get_by_role("button", name="退出登录").click()
        expect(page.locator("#as-login-title")).to_have_text("欢迎回来")
        assert page.request.get(base + "/issues/2026-11-22/status").status == 401
        (root / "auth-release.txt").touch()
        page.goto(base + "/issues/2026-11-22")
        sign_in()
        expect(page.locator("#issue-status")).to_contain_text("待审", timeout=10000)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-python", required=True)
    parser.add_argument("--browser", choices=("chromium", "firefox", "webkit"), default="chromium")
    parser.add_argument("--browser-executable")
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--quick", action="store_true", help="只检查桌面和无脚本流程")
    args = parser.parse_args()
    if args.reference:
        assert hashlib.sha256(args.reference.read_bytes()).hexdigest() == REFERENCE_HASH
    folder = Path(mkdtemp(prefix="auth-ui-", dir=ROOT / "var"))
    print(folder, flush=True)
    metrics = {}
    with sync_playwright() as p:
        options = {"executable_path": args.browser_executable} if args.browser_executable else {}
        if args.browser == "chromium":
            options["args"] = CHROMIUM_ARGS
        browser = getattr(p, args.browser).launch(**options)
        with fixture_server(args.app_python, folder, auth=True, name="auth") as (base, root):
            for width, height in VIEWPORTS[:1] if args.quick else VIEWPORTS:
                motions = ("no-preference", "reduce") if width == 1440 and not args.quick else ("no-preference",)
                for motion in motions:
                    label = str(width) + ("-reduce" if motion == "reduce" else "")
                    sides = ("reference", "workbench") if args.reference else ("workbench",)
                    for side in sides:
                        context = browser.new_context(
                            viewport={"width": width, "height": height}, device_scale_factor=1,
                            locale="zh-CN", timezone_id="Asia/Shanghai", color_scheme="light",
                            has_touch=width < 500, reduced_motion=motion,
                            record_video_dir=folder / "motion" / side / label if width in (1440, 390) else None,
                        )
                        try:
                            page = context.new_page()
                            errors = []
                            page.on("pageerror", lambda error: errors.append(str(error)))
                            if side == "reference":
                                page.route(re.compile(r"^https?://"), lambda route: route.abort())
                            exercise(page, base, root, folder, label, motion, metrics,
                                     reference=args.reference.resolve().as_uri() if side == "reference" else None)
                            assert not errors, errors
                        finally:
                            context.close()
                            (folder / "measurements.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
            native_forms(browser, base, root)
            if not args.quick:
                limits_and_landscape(browser, base, root, folder, metrics)
                task_outlives_logout(browser, base, root)
                (folder / "measurements.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        print(f"Auth UI: {args.browser} {browser.version}, pass", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
