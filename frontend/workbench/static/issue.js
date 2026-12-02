import {workbenchFetch} from "./session.js";
export function toggleStage(button, open = button.getAttribute("aria-expanded") !== "true") {
  const box = button.closest(".stage-card").querySelector(".stage-extra");
  button.setAttribute("aria-expanded", String(open));
  button.querySelector("span").textContent = open ? "收起阶段记录" : "查看阶段记录";
  box.closest(".stage-card").dataset.open = String(open);
  box.setAttribute("aria-hidden", String(!open));
  box.inert = !open;
}

export function openStage(button) {
  if (!button) return;
  toggleStage(button, true);
  button.focus({preventScroll: true});
  button.scrollIntoView({block: "center", behavior: "instant"});
}

function initializeReading(layer, signal) {
  const reading = layer.querySelector("[data-reading]");
  if (!reading) return;
  const links = Array.from(reading.querySelectorAll("[data-chapter]"));
  const chapters = Array.from(reading.querySelectorAll("[data-reading-section]"));
  const rail = reading.querySelector(".tab-rail");
  function select(hash) {
    const target = links.find(link => link.hash === hash) || links.find(link => {
      const element = hash && document.getElementById(hash.slice(1));
      return element && element.closest("[data-reading-section]")?.id === link.dataset.chapter;
    }) || links[0];
    if (!target) return null;
    for (const link of links) {
      link.classList.toggle("active", link === target);
      if (link === target) link.setAttribute("aria-current", "true");
      else link.removeAttribute("aria-current");
    }
    for (const chapter of chapters) chapter.hidden = chapter.id !== target.dataset.chapter;
    const edge = target.getBoundingClientRect();
    const bounds = rail.getBoundingClientRect();
    if (edge.right > bounds.right) rail.scrollLeft += edge.right - bounds.right + 4;
    else if (edge.left < bounds.left) rail.scrollLeft += edge.left - bounds.left - 4;
    return target;
  }
  select(location.hash);
  rail.addEventListener("click", event => {
    const link = event.target.closest("[data-chapter]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (link.classList.contains("active")) return;
    history.pushState(null, "", link.hash);
    select(link.hash);
    window.scrollTo({top: 0, behavior: "instant"});
    link.focus({preventScroll: true});
  }, {signal});
  window.addEventListener("hashchange", () => select(location.hash), {signal});
}

const anchors = "[data-scroll-anchor][id]";
const regionSelector = "[data-detail-region]";
const pollDelay = 1800;

function findId(layer, id) {
  return id ? layer.querySelector("#" + CSS.escape(id)) : null;
}

function visible(node) {
  return node?.getClientRects().length && !node.closest("[inert],[hidden]");
}

function viewportTop() {
  return Math.max(0, document.querySelector(".topbar").getBoundingClientRect().bottom);
}

function captureView(layer) {
  const top = viewportTop();
  const active = document.activeElement;
  const positions = Array.from(layer.querySelectorAll(anchors)).filter(visible).map(node => {
    const rect = node.getBoundingClientRect();
    return {id: node.id, top: rect.top, bottom: rect.bottom};
  });
  const distance = rect => {
    const inView = rect.bottom > top && rect.top < innerHeight;
    return Math.abs(rect.top - top) + (inView ? 0 : innerHeight);
  };
  positions.sort((a, b) => distance(a) - distance(b));
  return {scroll: scrollY, positions, active: layer.contains(active) ? active : null};
}

function restoreView(layer, state) {
  const preserved = state.positions.find(item => visible(findId(layer, item.id)));
  const target = state.scroll && preserved
    ? scrollY + findId(layer, preserved.id).getBoundingClientRect().top - preserved.top
    : state.scroll;
  if (Math.abs(scrollY - target) > .5) window.scrollTo({top: target, behavior: "instant"});

  if (!state.active || state.active === document.activeElement) return;
  const counterpart = findId(layer, state.active.id);
  if (visible(counterpart) && !counterpart.disabled) {
    counterpart.focus({preventScroll: true});
    if (document.activeElement === counterpart) return;
  }

  const top = viewportTop();
  const inView = node => {
    if (!visible(node)) return false;
    const rect = node.getBoundingClientRect();
    return rect.top >= top - 1 && rect.top < innerHeight;
  };
  const candidates = state.positions.map(item => findId(layer, item.id));
  const nearby = findId(layer, preserved?.id);
  const stageToggle = nearby?.closest(".stage-card")?.querySelector("[data-toggle-stage]");
  if (stageToggle) candidates.unshift(stageToggle);
  if (!state.scroll || nearby?.id === "issue-heading") {
    candidates.unshift(...layer.querySelectorAll(".detail-actions :is(a,button:not(:disabled))"));
  }
  const anchor = candidates.find(inView) || layer;
  if (!anchor.matches("a[href],button,summary,input,[tabindex]")) {
    anchor.tabIndex = -1;
    anchor.dataset.detailFocus = "";
  }
  anchor.focus({preventScroll: true});
}

function restoreDisclosures(current, incoming) {
  for (const button of incoming.querySelectorAll("[data-toggle-stage]")) {
    if (findId(current, button.id)?.getAttribute("aria-expanded") === "true") toggleStage(button, true);
  }
  for (const details of incoming.querySelectorAll("details[id]")) {
    if (findId(current, details.id)?.open) details.open = true;
  }
}

function comparable(region) {
  const copy = region.cloneNode(true);
  copy.removeAttribute("data-revision");
  for (const timer of copy.querySelectorAll("[data-start]")) timer.textContent = timer.dataset.start;
  for (const target of [copy, ...copy.querySelectorAll("[data-detail-focus]")]) {
    if (!target.hasAttribute("data-detail-focus")) continue;
    target.removeAttribute("tabindex");
    target.removeAttribute("data-detail-focus");
  }
  return copy;
}

export function initializeIssue(layer, syncCounts) {
  const controller = new AbortController();
  const {signal} = controller;
  const heading = () => layer.querySelector("[data-view-edition]");
  initializeReading(layer, signal);
  if (!heading()) return () => controller.abort();

  const url = new URL(location.href);
  url.hash = "";
  const edition = heading().dataset.viewEdition;
  const statusUrl = new URL(url);
  statusUrl.pathname += "/status";
  statusUrl.search = "";
  let timer;
  let pollTimer;
  let reading;
  let pending = false;
  let recovering = false;
  let releaseSubmission;

  const active = () => !signal.aborted && layer.isConnected && !layer.inert && location.pathname === url.pathname;
  const editorOpen = submittedEditor => Array.from(layer.querySelectorAll("dialog[open], .action-model details[open]"))
    .some(editor => visible(editor) && (!submittedEditor || !submittedEditor.contains(editor)));
  const queue = () => {
    clearTimeout(pollTimer);
    if (active() && !pending && (recovering || heading().dataset.statusUrl)) {
      pollTimer = setTimeout(poll, pollDelay);
    }
  };

  function tick() {
    const now = Date.now();
    for (const node of layer.querySelectorAll("[data-start]")) {
      const seconds = Math.max(0, Math.floor((now - Date.parse(node.dataset.start)) / 1000));
      const minutes = Math.floor(seconds / 60);
      const text = minutes ? minutes + " 分 " + seconds % 60 + " 秒" : seconds + " 秒";
      if (node.textContent !== text) node.textContent = text;
    }
  }

  function syncTimers() {
    if (layer.querySelector("[data-start]")) {
      tick();
      timer ??= setInterval(tick, 1000);
    } else {
      clearInterval(timer);
      timer = undefined;
    }
  }

  function feedback(message, form) {
    const dialog = form?.closest("dialog[open]");
    let target = dialog ? dialog.querySelector("[data-detail-feedback]")
      : layer.querySelector(":scope > [data-detail-feedback]");
    if (!target && dialog) {
      target = document.createElement("p");
      target.className = "detail-feedback";
      target.setAttribute("role", "status");
      target.dataset.detailFeedback = "";
      dialog.querySelector(".dialog-body").append(target);
    }
    target.textContent = message;
  }

  function apply(next) {
    const incoming = next.querySelector('.page-layer[data-page="detail"]');
    const revision = incoming?.querySelector("[data-view-edition]")?.dataset.revision;
    if (!revision) throw new Error("Missing detail revision");
    if (layer.querySelector("#confirm-deletion[open]") ||
        incoming.querySelector("[data-view-edition]").dataset.generation !== heading().dataset.generation) return;
    if (revision === heading().dataset.revision) {
      syncCounts(next);
      return;
    }
    const replacements = new Map(Array.from(incoming.querySelectorAll(regionSelector),
      node => [node.dataset.detailRegion, node]));
    const regions = Array.from(layer.querySelectorAll(regionSelector));
    if (regions.some(node => !replacements.has(node.dataset.detailRegion))) {
      throw new Error("Incomplete detail response");
    }
    const previousFailure = layer.querySelector("[data-failure-key]")?.dataset.failureKey;
    restoreDisclosures(layer, incoming);
    const changed = [];
    for (const current of regions) {
      const replacement = replacements.get(current.dataset.detailRegion);
      if (!comparable(current).isEqualNode(comparable(replacement))) changed.push([current, replacement]);
    }

    if (changed.length) {
      const state = captureView(layer);
      for (const [current, replacement] of changed) current.replaceWith(replacement);
      syncTimers();
      restoreView(layer, state);
    }
    heading().dataset.revision = revision;
    syncCounts(next);
    const failure = layer.querySelector("[data-failure-key]");
    if (failure?.dataset.failureKey !== previousFailure) {
      layer.querySelector("[data-detail-announcement]").textContent = failure
        ? failure.querySelector("h2").textContent + "。" + failure.querySelector("p").textContent
        : "";
    }
  }

  function matchesDetail(next, response) {
    const target = new URL(response.url);
    const nextHeading = next.querySelector('.page-layer[data-page="detail"] [data-view-edition]');
    return target.origin === url.origin && target.pathname === url.pathname
      && (target.searchParams.get("q") || "").trim().slice(0, 10) === (url.searchParams.get("q") || "").trim().slice(0, 10)
      && nextHeading?.dataset.viewEdition === edition;
  }

  async function poll() {
    if (!active() || pending) return;
    if (editorOpen() && !recovering) {
      queue();
      return;
    }
    const request = reading = new AbortController();
    try {
      const response = await workbenchFetch(heading().dataset.statusUrl || statusUrl, {cache: "no-store", signal: request.signal});
      if (!response.ok && !(recovering && response.status === 404)) return;
      const revision = response.ok ? (await response.json()).revision : heading().dataset.revision;
      if (!active() || request.signal.aborted) return;
      let updated = false;
      if (revision && revision !== heading().dataset.revision) {
        const detail = await workbenchFetch(url, {cache: "no-store", signal: request.signal});
        if (!detail.ok) return;
        const next = new DOMParser().parseFromString(await detail.text(), "text/html");
        if (!active() || request.signal.aborted || !matchesDetail(next, detail)) return;
        const nextRevision = next.querySelector('.page-layer[data-page="detail"] [data-view-edition]').dataset.revision;
        if (!nextRevision || nextRevision === heading().dataset.revision) return;
        const submittedForm = recovering ? releaseSubmission?.form : null;
        const submittedDialog = submittedForm?.closest("dialog[open]");
        if (editorOpen(submittedDialog || submittedForm)) return;
        submittedDialog?.close();
        apply(next);
        updated = true;
      }
      if (recovering) {
        const form = releaseSubmission?.form;
        releaseSubmission?.unlock();
        recovering = false;
        const message = updated ? "已核对当前期次状态，制作进度已更新。"
          : "已核对当前期次状态。请查看制作进度后决定是否重试。";
        feedback(message, form?.isConnected ? form : null);
      }
    } catch {
      // A failed read leaves the current view intact.
    } finally {
      if (reading === request) reading = undefined;
      queue();
    }
  }

  layer.addEventListener("close", event => {
    if (event.target.matches("dialog")) event.target.querySelector("[data-detail-feedback]")?.remove();
  }, {capture: true, signal});

  layer.addEventListener("submit", async event => {
    const form = event.target;
    if (!form.matches("[data-detail-submit]")) return;
    const action = new URL(form.action);
    if (action.origin !== url.origin) return;
    event.preventDefault();
    if (pending || recovering || !active()) return;
    const button = event.submitter || form.querySelector('[type="submit"]');
    const payload = new URLSearchParams(new FormData(form, event.submitter ?? undefined));
    const unlock = () => {
      button?.removeAttribute("aria-disabled");
      form.removeAttribute("aria-busy");
      releaseSubmission = undefined;
    };

    pending = true;
    reading?.abort();
    clearTimeout(pollTimer);
    button?.setAttribute("aria-disabled", "true");
    form.setAttribute("aria-busy", "true");
    releaseSubmission = {form, unlock};
    feedback("", form);
    try {
      const response = await workbenchFetch(action, {method: "POST", body: payload, signal, cache: "no-store"}, "action");
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      if (!active()) return;
      if (!response.ok) {
        const message = next.querySelector('[data-page="message"] .alert p')?.textContent.trim();
        if (message && response.status < 500) {
          feedback(message, form);
          return;
        }
        throw new Error("Unconfirmed submission");
      }
      if (!response.redirected || !matchesDetail(next, response)) throw new Error("Unexpected detail response");
      feedback("", form);
      unlock();
      form.closest("dialog[open]")?.close();
      apply(next);
    } catch {
      if (active()) {
        recovering = true;
        feedback("暂时无法确认操作结果，正在核对期次状态。", form);
      }
    } finally {
      if (!recovering) releaseSubmission?.unlock();
      pending = false;
      queue();
    }
  }, {signal});
  syncTimers();
  queue();
  return () => {
    controller.abort();
    reading?.abort();
    clearInterval(timer);
    clearTimeout(pollTimer);
  };
}
