import {workbenchFetch} from "./session.js";
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

export function initializeConfigSettings(layer) {
  const root = layer.querySelector("[data-config-page]");
  if (!root) return;
  const lifecycle = new AbortController();
  const {signal} = lifecycle;
  let opener;
  let sequence = 0;
  let closingAnimation;

  const dialogFor = kind => root.querySelector(`[data-config-dialog="${kind}"]`);
  const result = (scope, message, tone = "") => {
    const text = scope.querySelector("[data-config-result]");
    text.textContent = message;
    text.dataset.tone = tone;
    text.hidden = !message && text.classList.contains("credential-feedback");
  };
  const focus = target => target?.focus({preventScroll: true});
  const selectorFor = button => `[data-config-act="${button.dataset.configAct}"]`;
  const fragment = html => {
    const container = document.createElement("template");
    container.innerHTML = html;
    return container.content.firstElementChild;
  };
  const post = async (url, data) => {
    try {
      const response = await workbenchFetch(url, {method: "POST", body: new URLSearchParams(data),
        headers: {Accept: "application/json"}, signal}, "action");
      return await response.json();
    } catch {
      return {ok: false, message: "无法完成操作。请刷新页面后重试。"};
    }
  };
  const sourceGroup = row => row.closest("[data-source-category]");
  const replaceSource = (payload, action) => {
    const card = root.querySelector("[data-config-sources]");
    const selector = `[data-source-id="${payload.source_id}"]`;
    const existing = card.querySelector(selector);
    const updated = fragment(payload.html).querySelector(selector);
    const previous = existing && sourceGroup(existing);
    if (updated) {
      const current = card.querySelector(`[data-source-category="${sourceGroup(updated).dataset.sourceCategory}"]`);
      if (current === previous) {
        existing.replaceWith(updated);
      } else {
        existing?.remove();
        const table = current.querySelector(".source-table");
        const after = [...table.querySelectorAll("[data-source-id]")]
          .find(row => Number(row.dataset.sourceId) > payload.source_id);
        table.insertBefore(updated, after || null);
      }
    } else {
      existing?.remove();
    }
    for (const group of card.querySelectorAll("[data-source-category]")) {
      const rows = group.querySelectorAll("[data-source-id]");
      const count = group.querySelector(".config-count");
      count.querySelector("b").textContent = group.querySelectorAll('[data-source-enabled="1"]').length;
      count.lastChild.textContent = ` / ${rows.length} 已启用`;
    }
    return updated?.querySelector(`[data-config-act="${action}"]`) ||
      previous?.querySelector('[data-config-act="edit"]') || card.querySelector('[data-config-act="add"]');
  };

  function selectCategory(value) {
    const dialog = dialogFor("source");
    const input = dialog.querySelector('input[name="category"]');
    const changed = input.value !== value;
    input.value = value;
    for (const option of dialog.querySelectorAll('[role="option"]')) {
      const selected = option.dataset.value === value;
      option.setAttribute("aria-selected", String(selected));
      if (selected) dialog.querySelector("#cfg-cat-value").textContent = option.querySelector("span").textContent;
    }
    if (changed) invalidate(dialog);
  }

  function setCategoryOpen(open, {returnFocus = false, move = 0} = {}) {
    const dialog = dialogFor("source");
    if (!dialog) return;
    const trigger = dialog.querySelector(".cfg-select-trigger");
    const menu = dialog.querySelector(".cfg-select-menu");
    closingAnimation?.cancel();
    trigger.setAttribute("aria-expanded", String(open));
    menu.inert = !open;
    if (open) {
      menu.hidden = false;
      const options = [...menu.children];
      const selected = options.findIndex(option => option.getAttribute("aria-selected") === "true");
      focus(options[Math.max(0, Math.min(options.length - 1, selected + move))]);
    } else {
      if (returnFocus) focus(trigger);
      if (!menu.hidden && !reducedMotion.matches && menu.animate && dialog.open) {
        const animation = menu.animate([{opacity: 1}, {opacity: 0, transform: "translateY(-2px)"}],
          {duration: 110, easing: "ease", fill: "forwards"});
        closingAnimation = animation;
        animation.finished.then(() => { menu.hidden = true; animation.cancel(); }, () => {});
      } else {
        menu.hidden = true;
      }
    }
  }

  function invalidate(dialog) {
    sequence++;
    const form = dialog.querySelector("form");
    if (form.elements.proof) form.elements.proof.value = "";
    const save = form.querySelector("[data-config-save]");
    save.disabled = dialog.dataset.configDialog === "secret";
    form.querySelector("[data-config-test]")?.removeAttribute("aria-disabled");
    for (const input of form.querySelectorAll("[aria-invalid]")) input.removeAttribute("aria-invalid");
    result(dialog, "");
  }

  function openDialog(kind, button, configure) {
    const dialog = dialogFor(kind);
    const form = dialog.querySelector("form");
    form.reset();
    invalidate(dialog);
    opener = button;
    configure(dialog, form);
    dialog.showModal();
  }

  function openSource(button, row) {
    openDialog("source", button, (dialog, form) => {
      dialog.querySelector("h2").textContent = row ? "编辑新闻源" : "新增新闻源";
      form.action = row?.dataset.editUrl ?? form.dataset.addUrl;
      form.elements.source_id.value = row?.dataset.sourceId ?? "";
      form.elements.revision.value = row?.dataset.revision ?? "";
      form.elements.name.value = row?.dataset.sourceName ?? "";
      form.elements.url.value = row?.dataset.sourceUrl ?? "";
      selectCategory(row ? sourceGroup(row).dataset.sourceCategory : "politics");
    });
  }

  function openSecret(button, card) {
    openDialog("secret", button, (dialog, form) => {
      dialog.querySelector("h2").textContent = `${card.dataset.configured === "1" ? "更换" : "填写"} ${card.dataset.label}`;
      form.querySelector("[data-secret-label]").textContent = card.dataset.label;
      form.action = card.dataset.saveUrl;
      form.querySelector("[data-config-test]").dataset.configTest = card.dataset.testUrl;
      form.elements.version.value = card.dataset.version;
    });
  }

  function openConfirmation(button, scope, action) {
    openDialog("confirm", button, (dialog, form) => {
      const remove = action === "remove";
      dialog.querySelector("h2").textContent = remove ? "移除新闻源" : `清除 ${scope.dataset.label}`;
      dialog.querySelector("[data-config-intro]").textContent = remove
        ? `确认移除「${scope.dataset.sourceName}」？已采集内容与引用会保留。`
        : (scope.dataset.configCred === "github" ? "清除后将使用匿名访问。" : "清除后，新发起的 AI 整理需要重新填写 API Key。");
      form.action = remove ? scope.dataset.removeUrl : scope.dataset.clearUrl;
      form.elements.revision.value = scope.dataset.revision ?? "";
      form.elements.version.value = scope.dataset.version ?? "";
      form.querySelector("[data-config-save]").textContent = remove ? "确认移除" : "确认清除";
    });
  }

  async function testCandidate(dialog, button) {
    const form = dialog.querySelector("form");
    if (!form.reportValidity()) return;
    invalidate(dialog);
    const attempt = sequence;
    const save = form.querySelector("[data-config-save]");
    save.disabled = true;
    button.setAttribute("aria-disabled", "true");
    result(dialog, "检查中…", "info");
    const data = await post(button.dataset.configTest, new FormData(form));
    if (signal.aborted || !dialog.open || sequence !== attempt) return;
    button.removeAttribute("aria-disabled");
    const success = data.ok && ["ok", "empty"].includes(data.outcome);
    if (form.elements.proof) form.elements.proof.value = data.proof ?? "";
    if (data.code === "format" || data.outcome === "format") form.elements.url?.setAttribute("aria-invalid", "true");
    save.disabled = !success;
    result(dialog, success || !form.elements.secret ? data.message : `${data.message}。原配置保持不变。`,
      success ? (data.outcome === "empty" ? "warn" : "ok") : "bad");
  }

  async function savedAction(button, scope, action) {
    button.setAttribute("aria-disabled", "true");
    const card = scope.closest("[data-config-sources]") || scope;
    const check = scope.querySelector("[data-credential-check] .config-pill, .source-check .config-pill");
    const previous = check && [check.textContent, check.className];
    if (action !== "toggle" && check) {
      check.className = "config-pill config-pill-info";
      check.textContent = "检查中";
    }
    const data = new URLSearchParams({csrf: root.dataset.csrf, revision: scope.dataset.revision ?? "",
      version: scope.dataset.version ?? "", enabled: scope.dataset.sourceEnabled === "1" ? "0" : "1", mode: "current"});
    const url = action === "toggle" ? scope.dataset.toggleUrl : scope.dataset.testUrl;
    const payload = await post(url, data);
    if (signal.aborted || !scope.isConnected) return;
    const hadFocus = button === document.activeElement;
    button.removeAttribute("aria-disabled");
    if (!payload.ok) {
      if (check) [check.textContent, check.className] = previous;
      result(card, payload.message, "bad");
      return;
    }
    let next;
    if (payload.source_id) {
      next = replaceSource(payload, action);
      result(card, payload.message, "ok");
    } else {
      const replacement = fragment(payload.html);
      scope.replaceWith(replacement);
      next = replacement.querySelector(selectorFor(button));
    }
    if (hadFocus) focus(next);
  }

  root.addEventListener("click", event => {
    const option = event.target.closest(".cfg-select-option");
    const trigger = event.target.closest(".cfg-select-trigger");
    if (option) {
      selectCategory(option.dataset.value);
      setCategoryOpen(false, {returnFocus: true});
      return;
    }
    if (trigger) {
      setCategoryOpen(trigger.getAttribute("aria-expanded") !== "true", {returnFocus: true});
      return;
    }
    if (!event.target.closest(".cfg-select") && dialogFor("source")?.querySelector('[aria-expanded="true"]')) setCategoryOpen(false);
    const test = event.target.closest("[data-config-test]");
    if (test && test.getAttribute("aria-disabled") !== "true") {
      testCandidate(test.closest("dialog"), test);
      return;
    }
    const button = event.target.closest("[data-config-act]");
    if (!button || button.disabled || button.getAttribute("aria-disabled") === "true") return;
    const action = button.dataset.configAct;
    const scope = button.closest("[data-source-id],[data-config-cred]");
    if (action === "add" || action === "edit") openSource(button, scope);
    else if (action === "credential") openSecret(button, scope);
    else if (action === "remove" || action === "clear") openConfirmation(button, scope, action);
    else savedAction(button, scope, action);
  }, {signal});

  root.addEventListener("keydown", event => {
    const select = event.target.closest(".cfg-select");
    if (!select) return;
    const trigger = select.querySelector(".cfg-select-trigger");
    const open = trigger.getAttribute("aria-expanded") === "true";
    const options = [...select.querySelectorAll('[role="option"]')];
    const current = options.indexOf(document.activeElement);
    if (open && (event.key === "Escape" || event.key === "Tab")) {
      if (event.key === "Escape") event.preventDefault();
      setCategoryOpen(false, {returnFocus: true});
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      if (!open) setCategoryOpen(true);
      else if (event.key === "Home") focus(options.at(0));
      else if (event.key === "End") focus(options.at(-1));
      else focus(options[(current + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length]);
      if (!open && event.key === "Home") focus(options.at(0));
      if (!open && event.key === "End") focus(options.at(-1));
    }
  }, {signal});

  for (const dialog of root.querySelectorAll("[data-config-dialog]")) {
    const form = dialog.querySelector("form");
    if (dialog.dataset.configDialog === "source") form.dataset.addUrl = form.getAttribute("action");
    form.addEventListener("input", () => invalidate(dialog), {signal});
    dialog.addEventListener("close", () => {
      sequence++;
      form.reset();
      if (dialog.dataset.configDialog === "source") setCategoryOpen(false);
      if (dialog.dataset.configDialog === "secret") form.elements.secret.value = "";
      if (!signal.aborted) focus(opener);
    }, {signal});
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const save = form.querySelector("[data-config-save]");
      if (save.disabled) return;
      const attempt = ++sequence;
      save.disabled = true;
      result(dialog, "正在保存…", "info");
      const data = await post(form.action, new FormData(form));
      if (signal.aborted || !dialog.open || sequence !== attempt) return;
      if (!data.ok) {
        if (data.code === "proof") form.elements.proof.value = "";
        save.disabled = Boolean(form.elements.proof && !form.elements.proof.value);
        result(dialog, data.message, "bad");
        return;
      }
      if (data.source_id) {
        const card = root.querySelector("[data-config-sources]");
        opener = replaceSource(data, opener.dataset.configAct);
        result(card, data.message, "ok");
      } else {
        const card = opener.closest("[data-config-cred]");
        const replacement = fragment(data.html);
        const selector = selectorFor(opener);
        card.replaceWith(replacement);
        opener = replacement.querySelector(`${selector}:not(:disabled)`) || replacement.querySelector('[data-config-act="credential"]');
      }
      dialog.close();
    }, {signal});
  }

  return () => {
    lifecycle.abort();
    closingAnimation?.cancel();
    for (const dialog of root.querySelectorAll("[data-config-dialog][open]")) {
      const secret = dialog.querySelector('input[type="password"]');
      if (secret) secret.value = "";
      dialog.close();
    }
  };
}

const modelAnimations = new WeakMap();

export function toggleModelDisclosure(summary) {
  const details = summary.parentElement;
  const active = modelAnimations.get(details);
  const open = active ? !active.open : !details.open;
  const height = details.getBoundingClientRect().height;
  active?.animation.cancel();
  const choices = details.querySelector(".model-options");
  if (reducedMotion.matches || !details.animate) {
    details.open = open;
    choices.inert = false;
    delete details.dataset.closing;
    delete details.dataset.animating;
    modelAnimations.delete(details);
    return;
  }
  details.open = true;
  const target = open ? details.getBoundingClientRect().height : summary.getBoundingClientRect().height;
  if (open) delete details.dataset.closing;
  else details.dataset.closing = "";
  details.dataset.animating = "";
  choices.inert = !open;
  const animation = details.animate([{height: height + "px"}, {height: target + "px"}],
    {duration: 220, easing: "cubic-bezier(.22,1,.36,1)"});
  modelAnimations.set(details, {open, animation});
  animation.finished.then(() => {
    if (modelAnimations.get(details)?.animation !== animation) return;
    details.open = open;
    choices.inert = false;
    delete details.dataset.closing;
    delete details.dataset.animating;
    modelAnimations.delete(details);
  }, () => {});
}
