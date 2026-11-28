const shell = document.getElementById("shell");
const enabled = shell?.hasAttribute("data-workbench-auth");
const storageKey = "aisignal.auth.return";
const logoutKey = "aisignal.auth.logout";
const requests = new AbortController();
const anchors = "#main, [data-scroll-anchor], [id^=attempt-toggle-]";
let leaving = false;
let probe;

function hidePrivate() {
  shell.inert = true;
  document.body.classList.add("session-checking");
  for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
  for (const input of document.querySelectorAll("input[type=password], input[data-private-input]")) input.value = "";
}

function loginAgain(serverUrl) {
  if (leaving) return;
  leaving = true;
  const hash = location.hash.slice(1);
  const anchor = document.getElementById(hash);
  const target = location.pathname + location.search;
  const y = window.scrollY;
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({
      target, y, time: Date.now(),
      anchor: anchor?.matches(anchors) ? anchor.id : null,
      offset: anchor?.matches(anchors) ? anchor.getBoundingClientRect().top : null,
    }));
  } catch {
    // Browser policy can disable storage. The login URL still preserves the target.
  }
  hidePrivate();
  requests.abort();
  document.dispatchEvent(new Event("aisignal:auth-expired"));
  const url = new URL(serverUrl, location.origin);
  url.searchParams.set("next", target);
  url.searchParams.set("expired", "1");
  location.replace(url.href);
}

async function protectedFetch(url, options, kind) {
  const headers = new Headers(options.headers);
  headers.set("X-AISignal-Request", kind);
  const signal = options.signal ? AbortSignal.any([options.signal, requests.signal]) : requests.signal;
  const response = await fetch(url, {...options, headers, signal});
  if (response.status === 401) {
    const payload = await response.clone().json().catch(() => null);
    if (payload?.error === "auth_required") {
      loginAgain(payload.login_url);
      throw new DOMException("Session expired", "AbortError");
    }
  }
  return response;
}

export function workbenchFetch(url, options = {}, kind = "background") {
  return enabled ? protectedFetch(url, options, kind) : fetch(url, options);
}

function restorePosition() {
  let saved;
  try {
    saved = JSON.parse(sessionStorage.getItem(storageKey));
    sessionStorage.removeItem(storageKey);
  } catch {
    return;
  }
  if (!saved || saved.target !== location.pathname + location.search || Date.now() - saved.time > 900000) return;
  requestAnimationFrame(() => {
    const anchor = document.getElementById(saved.anchor);
    if (anchor?.matches(anchors) && Number.isFinite(saved.offset)) {
      history.replaceState(history.state, "", "#" + anchor.id);
      window.scrollBy({top: anchor.getBoundingClientRect().top - saved.offset, behavior: "instant"});
    } else if (Number.isFinite(saved.y)) {
      window.scrollTo({top: saved.y, behavior: "instant"});
    }
  });
}

function confirmSession() {
  if (leaving || probe) return;
  probe = workbenchFetch(shell.dataset.workbenchAuth, {cache: "no-store"})
    .then(response => {
      if (response.status === 204) {
        shell.inert = false;
        document.body.classList.remove("session-checking");
      }
    })
    .catch(() => {})
    .finally(() => { probe = null; });
}

if (enabled) {
  restorePosition();
  window.addEventListener("pagehide", hidePrivate);
  window.addEventListener("pageshow", event => {
    if (event.persisted) confirmSession();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) confirmSession();
  });
  window.addEventListener("focus", confirmSession);
  if (typeof BroadcastChannel === "function") {
    const channel = new BroadcastChannel("aisignal.auth");
    channel.addEventListener("message", event => {
      if (event.data === "logout") confirmSession();
    });
  }
  window.addEventListener("storage", event => {
    if (event.key === logoutKey && event.newValue) confirmSession();
  });
}
