import {workbenchFetch} from "./session.js";
import {openCalendar, resetActionModel} from "./calendar.js";
import {initializeIssue, openStage, toggleStage} from "./issue.js";
import {initializeSchedule} from "./schedule.js";
import {initializeConfigSettings, toggleModelDisclosure} from "./config_settings.js";

const main = document.getElementById("main");
const stage = main.querySelector(".page-stage");
const shell = document.getElementById("shell");
const sidebar = document.getElementById("sidebar");
const overlay = document.getElementById("mobileOverlay");
const menu = document.getElementById("menuBtn");
const collapse = document.getElementById("collapseBtn");
const breadcrumb = document.getElementById("breadcrumbCurrent");
const toast = document.getElementById("toast");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const compact = matchMedia("(max-width: 760px)");
const view = () => stage.querySelector(".page-layer:not(.is-exiting)");
let currentPage = new URL(location.href);
let navigation;
let transition;
let cleanupIssue;
let cleanupSchedule;
let cleanupConfig;
let filterAnimation;
const filterSize = new ResizeObserver(() => positionSlider(true));
sidebar.addEventListener("transitionend", event => {
  if (event.target === sidebar && event.propertyName === "width") positionSlider(true);
});
document.fonts.ready.then(() => positionSlider(true));
let toastTimer;

function notify(message) {
  clearTimeout(toastTimer);
  toast.querySelector("span").textContent = message;
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4500);
}

function setDrawer(open, returnFocus = false) {
  sidebar.classList.toggle("mobile-open", open);
  overlay.classList.toggle("open", open);
  menu.setAttribute("aria-expanded", String(open));
  menu.setAttribute("aria-label", open ? "关闭导航菜单" : "打开导航菜单");
  sidebar.inert = compact.matches && !open;
  if (open) (sidebar.querySelector(".nav-link.active") || sidebar.querySelector(".nav-link")).focus({preventScroll: true});
  if (returnFocus) menu.focus({preventScroll: true});
}

menu.addEventListener("click", () => setDrawer(!sidebar.classList.contains("mobile-open")));
overlay.addEventListener("click", () => setDrawer(false, true));
let focusedToggle = null;
document.addEventListener("focusin", ({target}) => {
  focusedToggle = target === collapse || target === menu ? target : null;
});
document.addEventListener("focusout", ({target}) => {
  // A toggle that is still visible lost focus without being hidden by the breakpoint.
  if (target === focusedToggle && target.getClientRects().length) focusedToggle = null;
});
compact.addEventListener("change", () => {
  // CSS can hide the toggle before the media query change event is delivered.
  const active = document.activeElement;
  const focused = active === document.body ? focusedToggle : active;
  setDrawer(false, compact.matches && sidebar.contains(focused));
  if (!compact.matches && focused === menu) collapse.focus({preventScroll: true});
});
collapse.addEventListener("click", () => {
  const collapsed = shell.classList.toggle("sidebar-collapsed");
  const label = collapsed ? "展开侧边栏" : "折叠侧边栏";
  collapse.setAttribute("aria-expanded", String(!collapsed));
  collapse.setAttribute("aria-label", label);
  collapse.title = label;
});
setDrawer(false);

function positionSlider(instant = false) {
  const rail = view().querySelector(".filters");
  const target = rail?.querySelector(".filter.active");
  if (!target) return;
  const slider = rail.querySelector(".filter-slider");
  if (instant) slider.style.transition = "none";
  slider.style.width = target.offsetWidth + "px";
  slider.style.transform = "translate3d(" + target.offsetLeft + "px,0,0)";
  rail.classList.add("has-slider");
  if (instant) {
    slider.getBoundingClientRect();
    slider.style.removeProperty("transition");
  }
  const gap = 10;
  const left = target.offsetLeft;
  const right = left + target.offsetWidth;
  if (rail.scrollWidth <= rail.clientWidth + 1) return;
  if (right > rail.scrollLeft + rail.clientWidth - gap) {
    rail.scrollTo({left: right - rail.clientWidth + gap, behavior: instant || reduced.matches ? "instant" : "smooth"});
  } else if (left < rail.scrollLeft + gap) {
    rail.scrollTo({left: left - gap, behavior: instant || reduced.matches ? "instant" : "smooth"});
  }
}

function withSearch(href, query) {
  const url = new URL(href);
  if (query) url.searchParams.set("q", query);
  else url.searchParams.delete("q");
  return url;
}

function applyFilter(key, updateHistory = false, animate = false) {
  const layer = view();
  const selected = Array.from(layer.querySelectorAll(".filter")).find(filter => filter.dataset.filter === key);
  if (!selected) return;
  const search = layer.querySelector("#issueSearch");
  const query = search.value.trim().slice(0, 10);
  search.form.elements.status.value = key;
  const createForm = layer.querySelector(".create-dialog form");
  createForm.action = withSearch(createForm.action, query);
  for (const filter of layer.querySelectorAll(".filter")) {
    const active = filter === selected;
    filter.href = withSearch(filter.href, query);
    filter.classList.toggle("active", active);
    if (active) filter.setAttribute("aria-current", "true");
    else filter.removeAttribute("aria-current");
  }
  let last;
  for (const row of layer.querySelectorAll(".edition-row")) {
    const destination = withSearch(row.href, query);
    if (key === "all") destination.searchParams.delete("status");
    else destination.searchParams.set("status", key);
    row.href = destination;
    row.hidden = (key !== "all" && row.dataset.bucket !== key) || !row.dataset.date.includes(query);
    row.classList.remove("last-visible");
    if (!row.hidden) last = row;
  }
  last?.classList.add("last-visible");
  layer.querySelector(".list-card").hidden = !last;
  layer.querySelector(".empty-state").hidden = Boolean(last);
  layer.querySelector("h1").textContent = selected.dataset.title;
  updateTitle(selected.dataset.title);
  for (const link of sidebar.querySelectorAll("[data-nav-key]")) {
    if (link.querySelector(".nav-count")) link.href = withSearch(link.href, query);
    const active = link.dataset.navKey === (["ready", "published"].includes(key) ? key : "all");
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  positionSlider(!animate);
  if (updateHistory) {
    const url = new URL(selected.href);
    history[updateHistory === "replace" ? "replaceState" : "pushState"](null, "", url);
    currentPage = url;
  }
  if (animate && !reduced.matches) {
    filterAnimation?.cancel();
    filterAnimation = layer.querySelector("#issueList").animate([{opacity: .64}, {opacity: 1}],
      {duration: 180, easing: "ease-out"});
  }
}

function updateTitle(title) {
  breadcrumb.textContent = title;
  document.title = title + " · AISignal 工作台";
}

function updateModelSettings(form) {
  if (!form) return;
  const saving = form.dataset.saving === "true";
  const changed = form.elements.model.value !== form.dataset.savedModel;
  form.querySelector("button[type=submit]").disabled = saving || !changed;
  form.querySelector("[data-settings-feedback]").textContent = saving ? "正在保存设置…" : changed ? "有未保存的更改" : "";
  const reset = form.querySelector("[data-model-reset]");
  reset.hidden = !changed;
  reset.disabled = saving;
  form.querySelector("[data-settings-feedback]").classList.toggle("is-dirty", changed && !saving);
  const notice = form.querySelector(".settings-saved");
  if (notice && changed) notice.hidden = true;
}

function initializeLayer(layer, animate = true) {
  const rail = layer.querySelector(".filters");
  filterSize.disconnect();
  if (rail) {
    filterSize.observe(rail);
    applyFilter(rail.querySelector(".filter.active").dataset.filter);
  }
  cleanupIssue?.();
  cleanupIssue = initializeIssue(layer, next => updateNavigation(next, true));
  cleanupSchedule?.();
  cleanupSchedule = initializeSchedule(layer);
  cleanupConfig?.();
  cleanupConfig = initializeConfigSettings(layer);
  updateModelSettings(layer.querySelector("[data-saved-model]"));
  const switchForm = layer.querySelector("[data-require-model]");
  if (switchForm) {
    const selected = Array.from(switchForm.elements).some(field => field.name === "model" && field.checked);
    switchForm.querySelector("button[type=submit]").disabled = !selected;
  }
  for (const bar of layer.querySelectorAll(".track > i")) {
    bar.style.width = bar.dataset.percent + "%";
    if (animate && !reduced.matches) bar.classList.add("is-animated");
  }
  if (!animate || reduced.matches) return;
  for (const item of layer.querySelectorAll(".metric-value")) {
    const goal = Number(item.textContent);
    if (!goal) continue;
    const start = performance.now();
    const tick = now => {
      if (!item.isConnected || layer.inert) return;
      const progress = reduced.matches ? 1 : Math.min(1, (now - start) / 450);
      item.textContent = String(Math.round(goal * (1 - Math.pow(1 - progress, 3))));
      if (progress < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }
}

function finishTransition() {
  if (!transition) return;
  const {previous, animations} = transition;
  transition = null;
  for (const animation of animations) animation.cancel();
  previous.remove();
}

function crossfade(incoming) {
  finishTransition();
  const previous = view();
  if (reduced.matches) {
    previous.replaceWith(incoming);
    return;
  }
  stage.append(incoming);
  previous.classList.add("is-exiting");
  previous.setAttribute("aria-hidden", "true");
  previous.inert = true;
  for (const node of previous.querySelectorAll("[id]")) node.removeAttribute("id");
  const motion = getComputedStyle(stage);
  const duration = name => parseFloat(motion.getPropertyValue(name));
  const enter = incoming.animate([{opacity: 0}, {opacity: 1}],
    {duration: duration("--motion-enter"), easing: "ease-out", fill: "both"});
  const exit = previous.animate([{opacity: 1}, {opacity: 0}],
    {duration: duration("--motion-exit"), easing: "ease-in", fill: "both"});
  const active = transition = {previous, animations: [enter, exit]};
  enter.onfinish = () => {
    if (transition === active) finishTransition();
  };
}

function updateNavigation(next, countsOnly = false) {
  for (const link of sidebar.querySelectorAll("[data-nav-key]")) {
    const replacement = next.querySelector('[data-nav-key="' + link.dataset.navKey + '"]');
    if (!replacement) continue;
    if (!countsOnly) {
      link.setAttribute("href", replacement.getAttribute("href"));
      link.classList.toggle("active", replacement.classList.contains("active"));
      if (replacement.hasAttribute("aria-current")) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const count = link.querySelector(".nav-count");
    const value = replacement.querySelector(".nav-count")?.textContent;
    if (count && value !== undefined && count.textContent !== value) count.textContent = value;
  }
}

async function navigate(url, push = true) {
  navigation?.abort();
  const request = navigation = new AbortController();
  setDrawer(false);
  if (url.href === currentPage.href) {
    window.scrollTo({top: 0, behavior: "instant"});
    return;
  }
  try {
    const response = await workbenchFetch(url, {signal: request.signal, cache: "no-store"}, "navigate");
    const responseText = await response.text();
    if (request.signal.aborted) return;
    const next = new DOMParser().parseFromString(responseText, "text/html");
    const layer = next.querySelector(".page-layer");
    if (!layer) throw new Error("Workbench content unavailable");
    updateNavigation(next);
    updateTitle(next.getElementById("breadcrumbCurrent").textContent);
    if (push) history.pushState(null, "", url);
    currentPage = url;
    window.scrollTo({top: 0, left: 0, behavior: "instant"});
    crossfade(layer);
    initializeLayer(layer);
    const target = url.hash ? document.getElementById(url.hash.slice(1)) : layer.querySelector("h1");
    if (target) {
      if (!target.hasAttribute("tabindex")) target.tabIndex = -1;
      target.focus({preventScroll: true});
      if (url.hash) target.scrollIntoView({block: "start", behavior: "instant"});
    } else main.focus({preventScroll: true});
  } catch {
    if (!request.signal.aborted) {
      if (push) location.assign(url);
      else location.reload();
    }
  } finally {
    if (navigation === request) navigation = null;
  }
}

function ordinaryClick(event, link) {
  return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey
    && !link.target && link.origin === location.origin;
}

async function showCalendar(dialog, opener) {
  try {
    const opened = await openCalendar(dialog, reduced, async href => {
      const url = withSearch(new URL(href, location.origin), new URL(location.href).searchParams.get("q"));
      await navigate(url);
      if (location.pathname === url.pathname) notify("该期已有记录，已打开期次详情。");
    });
    if (opened) dialog.addEventListener("close", () => opener.focus({preventScroll: true}), {once: true});
  } catch {
    if (dialog.isConnected && !dialog.closest("[inert]")) notify("无法读取期次日期，请重试。");
  }
}

document.addEventListener("click", event => {
  const link = event.target.closest("a[data-nav], a[data-filter]");
  if (link && ordinaryClick(event, link)) {
    event.preventDefault();
    const url = new URL(link.href);
    const list = view().dataset.page === "list";
    if (list && url.pathname === currentPage.pathname && (link.dataset.filter || link.dataset.navKey)) {
      navigation?.abort();
      setDrawer(false);
      const key = link.dataset.filter || url.searchParams.get("status") || "all";
      if (view().querySelector(".filter.active")?.dataset.filter !== key) applyFilter(key, true, true);
      if (link.dataset.navKey) view().querySelector(".filter.active").focus({preventScroll: true});
    } else {
      navigate(url);
    }
    return;
  }
  const reset = event.target.closest("[data-model-reset]");
  if (reset) {
    reset.form.reset();
    updateModelSettings(reset.form);
    (reset.form.querySelector("input[name=model]:checked") || reset.form.querySelector("input[name=model]")).focus();
    return;
  }
  const opener = event.target.closest("[data-open-dialog]");
  if (opener) {
    if (opener.matches("a")) {
      if (!ordinaryClick(event, opener)) return;
      event.preventDefault();
    }
    const dialog = document.getElementById(opener.dataset.openDialog);
    if (dialog.matches(".create-dialog")) {
      showCalendar(dialog, opener);
    } else {
      const model = dialog.querySelector("[data-action-model]");
      if (model) resetActionModel(model);
      const switchForm = dialog.querySelector("[data-require-model]");
      if (switchForm) {
        switchForm.reset();
        switchForm.querySelector("button[type=submit]").disabled = true;
      }
      if (dialog.open) return;
      dialog.showModal();
      dialog.addEventListener("close", () => opener.focus({preventScroll: true}), {once: true});
    }
    return;
  }
  const modelSummary = event.target.closest(".action-model details > summary");
  if (modelSummary) {
    event.preventDefault();
    toggleModelDisclosure(modelSummary);
    return;
  }
  const close = event.target.closest("[data-close-dialog]");
  if (close) close.closest("dialog").close();
  const stageToggle = event.target.closest("[data-toggle-stage]");
  if (stageToggle) toggleStage(stageToggle);
  const stageJump = event.target.closest("[data-open-stage]");
  if (stageJump) {
    event.preventDefault();
    openStage(document.getElementById(stageJump.dataset.openStage));
  }
});

document.addEventListener("input", event => {
  if (event.target.id === "issueSearch") applyFilter(view().querySelector(".filter.active").dataset.filter, "replace");
  if (event.target.name === "model" && event.target.form?.matches("[data-saved-model]")) {
    updateModelSettings(event.target.form);
  }
  if (event.target.name === "model") {
    if (event.target.form?.matches("[data-require-model]")) {
      event.target.form.querySelector("button[type=submit]").disabled = false;
    }
    const control = event.target.closest("[data-action-model]");
    if (control) {
      const label = event.target.value ? event.target.labels[0].querySelector("strong").textContent : control.dataset.defaultLabel;
      control.querySelector("[data-action-model-label]").textContent = label;
    }
  }
});
function resetDeletion(form) {
  form.removeAttribute("aria-busy");
  const button = form.querySelector("button[type=submit]");
  button.disabled = false;
  button.textContent = button.dataset.deleteLabel;
}

async function submitDeletion(form) {
  if (form.getAttribute("aria-busy") === "true") return;
  const feedback = form.closest("[data-deletion-confirmation]").querySelector("[data-deletion-feedback]");
  const button = form.querySelector("button[type=submit]");
  form.setAttribute("aria-busy", "true");
  feedback.textContent = "";
  button.disabled = true;
  button.textContent = "正在删除…";
  let navigating = false;
  try {
    const response = await workbenchFetch(form.action, {
      method: "POST", body: new URLSearchParams(new FormData(form)),
      headers: {Accept: "application/json"}, cache: "no-store", redirect: "manual",
    }, "action");
    if (response.type === "opaqueredirect") {
      navigating = true;
      location.assign(form.dataset.returnUrl);
      return;
    }
    const result = await response.json().catch(() => ({}));
    feedback.textContent = (result.error || "暂时无法确认删除结果。") + " 请刷新期次后再操作。";
  } catch (error) {
    if (error.name !== "AbortError") feedback.textContent = "暂时无法确认删除结果，请刷新期次后再操作。";
  } finally {
    if (!navigating) resetDeletion(form);
  }
}

document.addEventListener("submit", event => {
  const form = event.target;
  if (form.matches("[data-issue-delete]")) {
    event.preventDefault();
    submitDeletion(form);
    return;
  }
  if (!form.matches("[data-saved-model]")) return;
  if (form.dataset.saving === "true" || form.elements.model.value === form.dataset.savedModel) {
    event.preventDefault();
    return;
  }
  form.dataset.saving = "true";
  updateModelSettings(form);
});
window.addEventListener("pageshow", () => {
  for (const form of document.querySelectorAll('[data-issue-delete][aria-busy="true"]')) {
    resetDeletion(form);
  }
  const form = view().querySelector("[data-saved-model]");
  if (!form) return;
  delete form.dataset.saving;
  updateModelSettings(form);
});
document.addEventListener("keydown", event => {
  if (!sidebar.classList.contains("mobile-open")) return;
  if (event.key === "Escape") setDrawer(false, true);
  if (event.key === "Tab") {
    const links = Array.from(sidebar.querySelectorAll("a, .workbench-logout"));
    const boundary = event.shiftKey ? links.at(0) : links.at(-1);
    if (document.activeElement === boundary) {
      event.preventDefault();
      (event.shiftKey ? links.at(-1) : links.at(0)).focus();
    }
  }
});
window.addEventListener("popstate", () => {
  const url = new URL(location.href);
  if (url.pathname !== currentPage.pathname || url.search !== currentPage.search) navigate(url, false);
  else {
    navigation?.abort();
    currentPage = url;
  }
});
window.addEventListener("resize", () => positionSlider(true), {passive: true});
reduced.addEventListener("change", () => {
  if (reduced.matches) {
    finishTransition();
    filterAnimation?.cancel();
  }
});
initializeLayer(view());

document.addEventListener("aisignal:auth-expired", () => {
  navigation?.abort();
  cleanupIssue?.();
  cleanupSchedule?.();
  cleanupConfig?.();
  finishTransition();
});
