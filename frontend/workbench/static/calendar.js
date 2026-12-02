import {workbenchFetch} from "./session.js";
const weekdays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
const headings = ["一", "二", "三", "四", "五", "六", "日"];
const pad = number => String(number).padStart(2, "0");
const fromDate = value => new Date(value + "T00:00:00Z");
const isoDate = value => value.toISOString().slice(0, 10);
const dateLabel = value => {
  const day = fromDate(value);
  return day.getUTCFullYear() + "年" + (day.getUTCMonth() + 1) + "月" + day.getUTCDate() + "日";
};
const calendars = new WeakMap();

export function resetActionModel(control) {
  control.querySelector('input[name="model"][value=""]').checked = true;
  control.querySelector("details").open = false;
  control.querySelector("[data-action-model-label]").textContent = control.dataset.defaultLabel;
}

export async function openCalendar(dialog, reduced, openIssue) {
  if (dialog.open || !dialog.isConnected || dialog.closest("[inert]")) return false;
  let calendar = calendars.get(dialog);
  if (!calendar) {
    calendar = {show: configure(dialog, reduced, openIssue), request: null};
    calendars.set(dialog, calendar);
  }
  if (!calendar.request) {
    calendar.request = workbenchFetch(dialog.dataset.datesUrl, {cache: "no-store"}).then(response => {
      if (!response.ok) throw new Error("Calendar dates unavailable");
      return response.json();
    }).finally(() => { calendar.request = null; });
  }
  const data = await calendar.request;
  if (!dialog.isConnected || dialog.closest("[inert]") || dialog.open) return false;
  calendar.show(data);
  return true;
}

function configure(dialog, reduced, openIssue) {
  const get = id => dialog.querySelector("#" + id);
  const field = get("newDate");
  const model = get("create-model");
  const displayed = model.querySelector('input[name="displayed_default"]');
  const grid = get("calendarGrid");
  const previous = get("calendarPrev");
  const next = get("calendarNext");
  const todayButton = dialog.querySelector('[data-calendar="today"]');
  const submit = get("createSubmit");
  const form = field.form;
  let today;
  let closed;
  let latest;
  let dates;
  let generations, cleaning;
  let minimum;
  let maximum;
  const eligible = iso => dates.has(iso) || (!cleaning.has(iso) && iso <= closed && (!latest || iso > latest));
  let month;
  let focusDate;
  let animation;

  function monthMove(delta) {
    const anchor = fromDate(month + "-01");
    anchor.setUTCMonth(anchor.getUTCMonth() + delta);
    return isoDate(anchor).slice(0, 7);
  }

  function updateDetails(iso) {
    const day = fromDate(iso);
    const yesterday = new Date(day);
    yesterday.setUTCDate(day.getUTCDate() - 1);
    const exists = dates.has(iso);
    const valid = eligible(iso);
    field.value = iso;
    form.elements.generation.value = generations[iso] || "";
    get("newDateDisplay").textContent = iso.slice(0, 4) === today.slice(0, 4)
      ? (day.getUTCMonth() + 1) + " 月 " + day.getUTCDate() + " 日" : dateLabel(iso);
    get("newDateMeta").textContent = [weekdays[day.getUTCDay()], iso === today ? "今天" : "",
      exists ? "已有记录" : valid ? "可新建" : "暂不可制作"].filter(Boolean).join(" · ");
    const start = isoDate(yesterday);
    const sameYear = start.slice(0, 4) === iso.slice(0, 4);
    for (const [id, value] of [["windowStart", start], ["windowEnd", iso]]) {
      const time = get(id);
      time.dateTime = value + "T08:00:00+08:00";
      time.textContent = (sameYear ? value.slice(5).replace("-", "/") : dateLabel(value)) + " 08:00";
    }
    const reason = get("createReason");
    reason.hidden = valid;
    reason.textContent = valid ? "" : cleaning.has(iso) ? "该期私有产物待清理。"
      : iso > closed ? "该期尚未到北京时间 08:00 截止点。"
      : "新建期次须晚于最新已发布期次。";
    submit.textContent = exists ? "查看期次" : "开始制作";
    submit.disabled = !valid || (!exists && !displayed.value);
    model.hidden = model.disabled = exists || !valid;
  }

  function render(direction = 0, focus = false) {
    const [year, number] = month.split("-").map(Number);
    const start = fromDate(month + "-01");
    const offset = (start.getUTCDay() + 6) % 7;
    const end = new Date(Date.UTC(year, number, 0)).getUTCDate();
    const chosen = field.value;
    const header = headings.map(label => '<th scope="col"><abbr title="星期' + label + '">' + label + '</abbr></th>').join("");
    const rows = [];
    for (let row = 0; row < 6; row++) {
      const week = [];
      for (let column = 0; column < 7; column++) {
        const day = row * 7 + column - offset + 1;
        if (day < 1 || day > end) {
          week.push('<td aria-hidden="true"><span class="calendar-day is-empty"></span></td>');
          continue;
        }
        const iso = month + "-" + pad(day);
        const exists = dates.has(iso);
        const valid = eligible(iso);
        const selected = iso === chosen;
        const label = dateLabel(iso) + (iso === today ? "，今天" : "")
          + (exists ? "，已有期次" : valid ? "，可创建新期次" : "，不可选择");
        const classes = ["calendar-day", selected && "is-selected", iso === today && "is-today",
          exists && "is-existing"].filter(Boolean).join(" ");
        week.push('<td aria-selected="' + selected + '" aria-disabled="' + !valid + '"><button type="button" class="'
          + classes + '" data-calendar="select" data-date="' + iso + '" aria-label="' + label + '" tabindex="'
          + (valid && iso === focusDate ? "0" : "-1") + '"' + (valid ? "" : " disabled") + ">" + day + "</button></td>");
      }
      rows.push("<tr>" + week.join("") + "</tr>");
    }
    get("calendarMonthLabel").textContent = year + " 年 " + number + " 月";
    grid.innerHTML = "<thead><tr>" + header + "</tr></thead><tbody>" + rows.join("") + "</tbody>";
    previous.disabled = monthMove(-1) < minimum.slice(0, 7);
    next.disabled = monthMove(1) > maximum;
    animation?.cancel();
    if (direction && !reduced.matches) {
      animation = grid.animate([{opacity: .45, transform: "translateX(" + direction * 8 + "px)"},
        {opacity: 1, transform: "translateX(0)"}], {duration: 190, easing: "cubic-bezier(.2,.8,.2,1)"});
    }
    const target = grid.querySelector('button[tabindex="0"], button.is-selected:not(:disabled)')
      || grid.querySelector("button:not(:disabled)");
    if (target) target.tabIndex = 0;
    if (focus) {
      const fallback = [previous, next, todayButton].find(button => !button.disabled);
      (target || fallback).focus();
    }
  }

  function select(iso, focus) {
    month = iso.slice(0, 7);
    focusDate = iso;
    updateDetails(iso);
    render(0, focus);
  }

  dialog.addEventListener("click", event => {
    const button = event.target.closest("[data-calendar]");
    if (!button) return;
    const action = button.dataset.calendar;
    if (action === "select" && eligible(button.dataset.date)) select(button.dataset.date, true);
    if (action === "today") {
      select(today, eligible(today));
    }
    if (action === "prev" || action === "next") {
      const direction = action === "prev" ? -1 : 1;
      month = monthMove(direction);
      focusDate = Array.from(dates.keys()).find(iso => iso.startsWith(month)) || month + "-01";
      render(direction, true);
    }
  });

  dialog.addEventListener("keydown", event => {
    const button = event.target.closest(".calendar-day[data-date]");
    if (!button) return;
    const target = fromDate(button.dataset.date);
    const days = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7};
    if (event.key in days) target.setUTCDate(target.getUTCDate() + days[event.key]);
    else if (event.key === "Home" || event.key === "End") {
      const index = (target.getUTCDay() + 6) % 7;
      target.setUTCDate(target.getUTCDate() + (event.key === "Home" ? -index : 6 - index));
    } else if (event.key === "PageUp" || event.key === "PageDown") {
      const monthNumber = target.getUTCMonth() + (event.key === "PageUp" ? -1 : 1) * (event.shiftKey ? 12 : 1);
      const last = new Date(Date.UTC(target.getUTCFullYear(), monthNumber + 1, 0)).getUTCDate();
      target.setUTCMonth(monthNumber, Math.min(target.getUTCDate(), last));
    } else return;
    event.preventDefault();
    const iso = isoDate(target);
    if (iso < minimum || iso.slice(0, 7) > maximum || !eligible(iso)) return;
    const newMonth = iso.slice(0, 7);
    const direction = newMonth === month ? 0 : newMonth > month ? 1 : -1;
    month = newMonth;
    focusDate = iso;
    render(direction, true);
  });

  form.addEventListener("submit", event => {
    const url = dates.get(field.value);
    if (url) {
      event.preventDefault();
      dialog.close();
      openIssue(url);
    } else if (!eligible(field.value) || !displayed.value) {
      event.preventDefault();
    }
  });

  return data => {
    ({today, closed, latest} = data);
    dates = new Map(data.dates);
    generations = data.generations || {};
    cleaning = new Set(data.cleaning || []);
    const {label, error} = data.model || {label: "未知", error: "无法读取默认模型。"};
    displayed.value = data.model?.model || "";
    model.querySelector("[data-creation-label]").textContent = label;
    model.querySelector("[data-creation-error]").textContent = error || "";
    model.querySelector("[data-creation-problem]").hidden = !error;
    minimum = Array.from(dates.keys()).reduce((min, iso) => iso < min ? iso : min, "1900-01-01");
    maximum = Array.from(dates.keys()).reduce((max, iso) => iso > max ? iso : max, today).slice(0, 7);
    select(closed, false);
    dialog.showModal();
    dialog.querySelector(".create-body").scrollTop = 0;
    get("create-title").focus({preventScroll: true});
  };
}
