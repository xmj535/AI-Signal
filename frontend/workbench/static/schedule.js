import {workbenchFetch} from "./session.js";
function initializeTimePicker(plan, signal) {
  const field = plan.querySelector(".schedule-time");
  const panel = field.querySelector(".schedule-time-panel");
  const toggle = field.querySelector("[data-time-toggle]");
  const columns = [...panel.querySelectorAll("[data-time-list]")].map(list => ({
    list, input: plan.elements[list.dataset.timeList], options: [...list.querySelectorAll("[role=option]")],
  }));
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let closing;
  signal.addEventListener("abort", () => clearTimeout(closing), {once: true});
  const suggested = ["08", "15"];

  function sync(column, center = false) {
    const {list, input, options} = column;
    const selected = input.validity.valid ? Number(input.value) : -1;
    const current = options[selected] || options[0];
    for (const option of options) {
      option.tabIndex = option === current ? 0 : -1;
      option.setAttribute("aria-selected", String(Number(option.dataset.value) === selected));
    }
    if (center) list.scrollTop = current.offsetTop - (list.clientHeight - current.offsetHeight) / 2;
    return current;
  }

  function close(restoreFocus = false) {
    if (panel.inert || panel.hidden) return;
    toggle.setAttribute("aria-expanded", "false");
    const hadFocus = panel.contains(document.activeElement);
    panel.inert = true;
    if (restoreFocus || hadFocus) toggle.focus({preventScroll: true});
    panel.classList.remove("is-open");
    if (reduced.matches) panel.hidden = true;
    else closing = setTimeout(() => { panel.hidden = true; }, 140);
  }

  function open() {
    clearTimeout(closing);
    panel.hidden = false;
    const topbar = document.querySelector(".topbar").getBoundingClientRect().bottom;
    const bounds = field.getBoundingClientRect();
    const roomAbove = bounds.top - topbar;
    const roomBelow = innerHeight - bounds.bottom;
    const needsRoom = innerWidth > 990 || roomBelow < panel.offsetHeight + 6;
    panel.classList.toggle("opens-up", needsRoom && roomAbove >= panel.offsetHeight + 6);
    panel.inert = false;
    panel.classList.add("is-open");
    toggle.setAttribute("aria-expanded", "true");
    const current = columns.map(column => sync(column, true));
    current[0].focus({preventScroll: true});
  }

  toggle.hidden = false;
  toggle.addEventListener("click", () => panel.hidden || panel.inert ? open() : close(true), {signal});
  field.addEventListener("keydown", event => {
    if (event.key === "Escape" && !panel.hidden && !panel.inert) {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    }
  }, {signal});
  field.addEventListener("focusout", event => {
    if (event.relatedTarget && !field.contains(event.relatedTarget)) close();
  }, {signal});
  document.addEventListener("pointerdown", event => {
    if (!field.contains(event.target)) close();
  }, {signal});

  for (const [index, column] of columns.entries()) {
    const {list, input, options} = column;
    function choose(option, center = false) {
      input.value = option.textContent;
      input.dispatchEvent(new Event("input", {bubbles: true}));
      sync(column, center);
      option.focus({preventScroll: true});
    }
    input.addEventListener("input", () => sync(column, !panel.hidden), {signal});
    input.addEventListener("blur", () => {
      if (input.validity.valid) input.value = input.value.padStart(2, "0");
    }, {signal});
    list.addEventListener("click", event => {
      const option = event.target.closest("[role=option]");
      if (option) choose(option);
    }, {signal});
    list.addEventListener("keydown", event => {
      const current = options.indexOf(event.target);
      const last = options.length - 1;
      const next = {ArrowUp: Math.max(0, current - 1), ArrowDown: Math.min(last, current + 1),
                    Home: 0, End: last}[event.key];
      if (next !== undefined) {
        event.preventDefault();
        choose(options[next], true);
      } else if ((index === 0 && event.key === "ArrowRight") || (index === 1 && event.key === "ArrowLeft")) {
        event.preventDefault();
        sync(columns[1 - index], true).focus({preventScroll: true});
      }
    }, {signal});
  }
  panel.querySelector("[data-time-preset]").addEventListener("click", () => {
    columns.forEach(({input}, index) => { input.value = suggested[index]; });
    plan.dispatchEvent(new Event("input"));
    close(true);
  }, {signal});
  return () => {
    close();
    columns.forEach(column => sync(column));
  };
}

export function initializeSchedule(layer) {
  const form = layer.querySelector("[data-schedule-refresh]");
  if (!form) return;
  const history = form.closest("#schedule-history");
  const feedback = history.querySelector("[data-schedule-refresh-message]");
  let records = history.querySelector("[data-schedule-records]");
  const controller = new AbortController();
  const {signal} = controller;
  let refreshing = false;
  const plan = layer.querySelector("[data-schedule-plan]");
  const resetPicker = initializeTimePicker(plan, signal);
  const reset = plan.querySelector("[data-plan-reset]");
  const planFeedback = plan.querySelector("[data-plan-feedback]");
  const {hour, minute, enabled} = plan.elements;
  const hourHand = plan.querySelector("[data-hour-hand]");
  const minuteHand = plan.querySelector("[data-minute-hand]");
  const save = plan.querySelector("button[type=submit]");
  const next = layer.querySelector(".schedule-next");
  const preview = Object.fromEntries(["label", "time", "date", "planned", "edition", "hour", "minute"]
    .map(name => [name, next.querySelector("[data-preview-" + name + "]")]));
  let previewRequest;
  signal.addEventListener("abort", () => previewRequest?.abort(), {once: true});

  async function updatePlan() {
    previewRequest?.abort();
    const valid = hour.validity.valid && minute.validity.valid;
    const time = [hour, minute].map(input => input.value.padStart(2, "0")).join(":");
    const dirty = !valid || time !== plan.dataset.savedTime || enabled.checked !== (plan.dataset.savedEnabled === "1");
    save.disabled = !dirty;
    reset.hidden = !dirty;
    planFeedback.classList.toggle("is-dirty", dirty);
    const draft = "每日 " + time + (enabled.checked ? "" : " · 停用");
    planFeedback.textContent = dirty ? "待保存 · " + (valid ? draft : "请核对时间") : "设置已保存";
    for (const saved of next.querySelectorAll("[data-next-saved]")) saved.hidden = dirty;
    for (const proposed of next.querySelectorAll("[data-next-draft]")) proposed.hidden = !dirty;

    const [h, m] = (valid ? time : plan.dataset.savedTime).split(":").map(Number);
    const hourAngle = h % 12 * 30 + m / 2;
    const minuteAngle = m * 6;
    hourHand.style.rotate = hourAngle + "deg";
    minuteHand.style.rotate = minuteAngle + "deg";
    preview.hour.setAttribute("transform", "rotate(" + hourAngle + " 28 28)");
    preview.minute.setAttribute("transform", "rotate(" + minuteAngle + " 28 28)");
    if (!dirty) return;

    const shouldPreview = valid && enabled.checked;
    preview.label.textContent = shouldPreview ? "保存后预计触发" : valid ? "保存后停用计划" : "待保存预览";
    preview.time.textContent = valid ? time : "—";
    preview.planned.textContent = valid ? draft : "—";
    preview.edition.textContent = "—";
    preview.date.textContent = shouldPreview ? "正在核对触发日期…" : valid ? "保存后暂停自动制作" : "请输入有效的北京时间";
    if (!shouldPreview) return;

    const request = previewRequest = new AbortController();
    const url = new URL(plan.dataset.previewUrl, location.href);
    url.searchParams.set("time", time);
    try {
      const response = await workbenchFetch(url, {signal: request.signal, cache: "no-store"});
      if (!response.ok) throw new Error("Schedule preview unavailable");
      const result = await response.json();
      if (request.signal.aborted) return;
      preview.date.textContent = result.date;
      preview.edition.textContent = result.edition + " 期";
    } catch {
      if (!request.signal.aborted) preview.date.textContent = "暂时无法核对触发日期";
    }
  }
  reset.addEventListener("click", () => {
    [hour.value, minute.value] = plan.dataset.savedTime.split(":");
    enabled.checked = plan.dataset.savedEnabled === "1";
    for (const input of [hour, minute]) input.removeAttribute("aria-invalid");
    plan.querySelector("#schedule-error")?.setAttribute("hidden", "");
    resetPicker();
    updatePlan();
    hour.focus();
  }, {signal});
  plan.addEventListener("input", updatePlan, {signal});
  updatePlan();

  const filters = history.querySelector(".schedule-filters");
  let selected = "all";
  function applyFilter() {
    const rows = [...records.querySelectorAll("[data-scheduled-at]")];
    let visible = 0;
    for (const row of rows) {
      const status = row.dataset.runStatus;
      row.hidden = selected !== "all" && status !== selected
        && !(selected === "failed" && status === "publish_failed");
      if (!row.hidden) visible++;
    }
    const heading = records.querySelector(".schedule-record-head");
    if (heading) heading.hidden = visible === 0;
    records.querySelector("[data-schedule-empty]").hidden = visible !== 0 || selected === "all";
    const empty = records.querySelector(".empty-state:not([data-schedule-empty])");
    if (empty) empty.hidden = selected !== "all";
  }
  filters.hidden = false;
  filters.addEventListener("click", event => {
    const button = event.target.closest("[data-run-filter]");
    if (!button) return;
    selected = button.dataset.runFilter;
    for (const item of filters.querySelectorAll("button")) item.setAttribute("aria-pressed", String(item === button));
    applyFilter();
  }, {signal});

  const dialog = layer.querySelector(".schedule-record-dialog");
  const dialogBody = dialog.querySelector("[data-run-dialog-body]");
  const dialogActions = dialog.querySelector("[data-run-dialog-actions]");
  let opened;

  function enhanceRecords(container) {
    for (const record of container.querySelectorAll(".schedule-record")) {
      const summary = record.querySelector(":scope > summary");
      const grid = document.createElement("div");
      grid.className = summary.className;
      grid.append(...summary.children);
      const label = grid.querySelector(".schedule-record-open");
      const button = document.createElement("button");
      button.className = "btn btn-quiet schedule-record-open";
      button.type = "button";
      button.dataset.scheduleFocus = "record";
      button.setAttribute("aria-label", summary.getAttribute("aria-label"));
      button.setAttribute("aria-haspopup", "dialog");
      button.setAttribute("aria-controls", dialog.id);
      button.append(...label.childNodes);
      label.replaceWith(button);
      record.before(grid);
      record.hidden = true;
    }
  }

  function unmountRecord() {
    if (!opened) return;
    if (dialogActions.childElementCount) opened.detail.append(dialogActions.firstElementChild);
    opened.row.querySelector(".schedule-record").append(opened.detail);
    opened = null;
  }

  function mountRecord(row) {
    unmountRecord();
    const detail = row.querySelector(".schedule-record-detail");
    opened = {row, detail};
    const actions = detail.querySelector(".schedule-run-actions");
    if (actions) dialogActions.append(actions);
    dialogBody.append(detail);
  }

  enhanceRecords(records);
  history.addEventListener("click", event => {
    const button = event.target.closest('[data-schedule-focus="record"]');
    if (!button || dialog.open) return;
    mountRecord(button.closest("[data-scheduled-at]"));
    dialog.showModal();
  }, {signal});
  dialog.addEventListener("close", () => {
    if (dialog.open || !opened) return;
    const button = opened.row.querySelector('[data-schedule-focus="record"]');
    (button?.isConnected && !opened.row.hidden ? button : history).focus({preventScroll: true});
  }, {signal});

  function refreshRecords(incoming) {
    const rows = [...records.querySelectorAll("[data-scheduled-at]")];
    const nextRows = new Map([...incoming.querySelectorAll("[data-scheduled-at]")].map(row => [row.dataset.scheduledAt, row]));
    const active = document.activeElement;
    const focusedRow = records.contains(active) ? active.closest("[data-scheduled-at]") : null;
    const stickyBottom = document.querySelector(".topbar").getBoundingClientRect().bottom;
    const anchor = focusedRow || rows.find(row => {
      if (row.hidden) return false;
      const bounds = row.getBoundingClientRect();
      return bounds.top <= stickyBottom && bounds.bottom > stickyBottom;
    });
    const offset = anchor?.getBoundingClientRect().top;
    const scroll = window.scrollY;

    const openedKey = dialog.open ? opened?.row.dataset.scheduledAt : null;
    const openAttempts = opened?.detail.querySelector(".schedule-attempts")?.open;
    enhanceRecords(incoming);
    records.replaceWith(incoming);
    records = incoming;
    applyFilter();

    if (openedKey) {
      const next = nextRows.get(openedKey);
      if (!next || next.hidden) dialog.close();
      else {
        mountRecord(next);
        const attempts = opened.detail.querySelector(".schedule-attempts");
        if (attempts && openAttempts) attempts.open = true;
        if (active.dataset.scheduleFocus) {
          const replacement = Array.from(dialog.querySelectorAll("[data-schedule-focus]"))
            .find(item => item.dataset.scheduleFocus === active.dataset.scheduleFocus);
          (replacement || dialog.querySelector("[autofocus]")).focus({preventScroll: true});
        }
      }
    } else {
      unmountRecord();
    }

    if (focusedRow) {
      const updated = nextRows.get(focusedRow.dataset.scheduledAt);
      const row = updated?.hidden ? null : updated;
      const name = active.dataset.scheduleFocus;
      const target = [...(row?.querySelectorAll("[data-schedule-focus]") || [])]
        .find(element => element.dataset.scheduleFocus === name);
      (target || row?.querySelector('[data-schedule-focus="record"]') || history).focus({preventScroll: true});
    }
    const nextAnchor = anchor && nextRows.get(anchor.dataset.scheduledAt);
    const top = nextAnchor && !nextAnchor.hidden ? window.scrollY + nextAnchor.getBoundingClientRect().top - offset : scroll;
    window.scrollTo({top, behavior: "instant"});
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (refreshing) return;
    refreshing = true;
    feedback.classList.add("sr-only");
    form.querySelector("button").setAttribute("aria-disabled", "true");
    feedback.textContent = "正在刷新运行记录。";
    records.setAttribute("aria-busy", "true");
    try {
      const url = new URL(form.action);
      url.hash = "";
      const response = await workbenchFetch(url, {signal, cache: "no-store"});
      if (!response.ok) throw new Error("Schedule history unavailable");
      const document = new DOMParser().parseFromString(await response.text(), "text/html");
      const incoming = document.querySelector("[data-schedule-records]");
      if (!incoming) throw new Error("Schedule history unavailable");
      if (signal.aborted || layer.inert) return;
      refreshRecords(incoming);
      feedback.classList.add("sr-only");
      feedback.textContent = "运行记录已刷新。";
    } catch {
      if (signal.aborted || layer.inert) return;
      feedback.textContent = "刷新记录失败，请再试一次。";
      feedback.classList.remove("sr-only");
    } finally {
      records.removeAttribute("aria-busy");
      form.querySelector("button").removeAttribute("aria-disabled");
      refreshing = false;
    }
  }, {signal});
  history.querySelector("[data-schedule-full-refresh]").hidden = true;
  return () => {
    controller.abort();
    if (dialog.open) dialog.close();
  };
}
