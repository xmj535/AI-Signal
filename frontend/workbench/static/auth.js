const screen = document.getElementById("as-auth");
const content = screen.querySelector("main");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const checkmark = "m5 12 4 4L19 6";
let username = "";
let busy = false;

if (new URLSearchParams(location.search).get("logout") === "1") {
  if (typeof BroadcastChannel === "function") {
    const channel = new BroadcastChannel("aisignal.auth");
    channel.postMessage("logout");
    channel.close();
  }
  try {
    localStorage.setItem("aisignal.auth.logout", String(Date.now()));
  } catch {
    // Other tabs also check their session when they become visible.
  }
}

function updateMotion() {
  screen.classList.toggle("as-paused", document.hidden);
}
document.addEventListener("visibilitychange", updateMotion);
window.addEventListener("pagehide", () => {
  screen.classList.add("as-paused");
  content.querySelectorAll("#as-password, #as-code").forEach(input => { input.value = ""; });
});
window.addEventListener("pageshow", event => {
  updateMotion();
  if (event.persisted) location.reload();
});
updateMotion();

function digits(value) {
  return value.replace(/[０-９]/g, digit => String(digit.charCodeAt(0) - 0xff10))
    .replace(/[^0-9]/g, "").slice(0, 6);
}

function enhanceCode(code) {
  const wrap = code.closest(".as-code-wrap");
  const cells = Array.from(wrap.querySelectorAll("span"));
  wrap.classList.add("as-code-enhanced");
  const paint = () => {
    if (!code.isConnected) return;
    const index = Math.min(code.selectionStart ?? code.value.length, 5);
    cells.forEach((cell, offset) => {
      cell.textContent = code.value[offset] || "";
      cell.classList.toggle("filled", offset < code.value.length);
      cell.classList.toggle("current", index === offset);
    });
  };
  const normalize = () => {
    const value = digits(code.value);
    if (value !== code.value) {
      const start = digits(code.value.slice(0, code.selectionStart)).length;
      const end = digits(code.value.slice(0, code.selectionEnd)).length;
      code.value = value;
      code.setSelectionRange(start, end);
    }
    paint();
  };
  code.addEventListener("input", event => { if (!event.isComposing) normalize(); });
  code.addEventListener("compositionend", normalize);
  for (const event of ["keyup", "focus", "select"]) code.addEventListener(event, paint);
  code.addEventListener("click", event => {
    if (!event.detail) return;
    const index = cells.findIndex(cell => event.clientX <= cell.getBoundingClientRect().right + 2);
    const cursor = index < 0 ? code.value.length : Math.min(index, code.value.length);
    event.preventDefault();
    code.focus();
    code.setSelectionRange(cursor, cursor);
    paint();
  });
  normalize();
}

function enhance() {
  const form = content.querySelector("form");
  const user = form.elements.username;
  if (user && !user.value) user.value = username;
  const pass = form.elements.password;
  const eye = form.querySelector("#as-eye");
  form.querySelectorAll(".as-inputbox").forEach(box => {
    box.addEventListener("click", event => {
      if (!event.target.closest("input, button, label")) box.querySelector("input").focus();
    });
  });
  if (eye) {
    eye.hidden = false;
    eye.addEventListener("click", () => {
      const visible = pass.type === "password";
      pass.type = visible ? "text" : "password";
      eye.setAttribute("aria-pressed", String(visible));
      eye.setAttribute("aria-label", visible ? "隐藏密码" : "显示密码");
      eye.querySelector(".as-eye-slash").toggleAttribute("hidden", !visible);
    });
  }
  const code = form.elements.code;
  if (code) enhanceCode(code);
  const error = form.querySelector(".as-error");
  const inputs = [user, pass, code].filter(Boolean);
  function showError(message, ids = [], select = false) {
    error.hidden = !message;
    error.querySelector("span").textContent = message;
    inputs.forEach(input => {
      if (ids.includes(input.id)) input.setAttribute("aria-invalid", "true");
      else input.removeAttribute("aria-invalid");
    });
    const target = document.getElementById(ids[0]);
    target?.focus();
    if (select) target?.select();
  }
  form.noValidate = true;
  inputs.forEach(input => input.addEventListener("input", () => showError("")));
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy) return;
    const back = event.submitter?.id === "as-back";
    const submit = form.querySelector(".as-submit");
    if (!back && user && (!user.value.trim() || !pass.value)) {
      const invalid = [!user.value.trim() && user.id, !pass.value && pass.id].filter(Boolean);
      return showError("请输入账号和密码。", invalid);
    }
    if (!back && code && !/^\d{6}$/.test(code.value)) {
      return showError("请输入完整的 6 位动态码。", [code.id]);
    }
    showError("");
    if (user) username = user.value;
    const payload = new URLSearchParams(new FormData(form));
    if (back) payload.delete("code");
    const label = submit.querySelector("span");
    const initialLabel = label.textContent;
    const controls = Array.from(form.querySelectorAll("button"));
    busy = true;
    form.setAttribute("aria-busy", "true");
    controls.forEach(control => { control.disabled = true; });
    inputs.forEach(input => { input.readOnly = true; });
    if (!back) {
      submit.classList.add("as-busy");
      label.textContent = "正在验证";
    }
    let navigating = false;
    try {
      const response = await fetch(event.submitter?.getAttribute("formaction") || form.action, {
        method: "POST", body: payload, credentials: "same-origin",
        headers: {"X-AISignal-Request": "login"},
      });
      const result = await response.json();
      if (!response.ok) {
        inputs.forEach(input => { input.readOnly = false; });
        const invalid = result.focus ? [result.focus] : [];
        if (result.invalid_account && user) invalid.push(user.id);
        return showError(result.error || "暂时无法验证，请稍后再试。", invalid, Boolean(code));
      }
      const destination = new URL(result.location, location.href);
      if (destination.origin !== location.origin || !result.location.startsWith("/")) throw new Error();
      if (result.completed) {
        submit.classList.replace("as-busy", "as-done");
        label.textContent = "登录成功";
        submit.querySelector("path").setAttribute("d", checkmark);
        navigating = true;
        if (!reduced.matches && !document.hidden) {
          await new Promise(resolve => setTimeout(resolve, 220));
          code.value = "";
          code.dispatchEvent(new Event("input"));
          screen.classList.add("as-leaving", "as-paused");
          await new Promise(resolve => setTimeout(resolve, 260));
        }
        code.value = "";
        location.replace(destination.href);
        return;
      }
      // Render the next form through Flask while keeping the ambient animation running.
      if (pass) pass.value = "";
      if (code) code.value = "";
      await showStep(destination.href);
    } catch {
      showError("暂时无法确认验证结果，请刷新后重试。");
    } finally {
      if (!navigating) {
        busy = false;
        submit.classList.remove("as-busy");
        form.removeAttribute("aria-busy");
        inputs.forEach(input => { input.readOnly = false; });
        controls.forEach(control => { control.disabled = false; });
        label.textContent = initialLabel;
      }
    }
  });
  const focus = document.getElementById(screen.dataset.focus);
  focus?.focus({preventScroll: true});
}

async function showStep(url) {
  try {
    const response = await fetch(url, {cache: "no-store"});
    const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
    const next = parsed.getElementById(screen.id);
    if (!next) throw new Error();
    const children = next.querySelector("main").childNodes;
    content.replaceChildren(...children);
    screen.dataset.focus = next.dataset.focus;
    history.replaceState(null, "", response.url);
    document.title = parsed.title;
    content.querySelectorAll(".as-welcome, .as-form").forEach(el => el.classList.add("as-step-in"));
    enhance();
  } catch {
    location.replace(url);
  }
}

enhance();
