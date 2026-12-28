// 人的寫入操作：安靜的按鈕、行內確認、結果提示。不用瀏覽器的 alert / confirm。

import { post } from "./api.js";
import { cls, h, icon } from "./dom.js";

// 頁面每次輪詢都會重畫；操作元件要跨重畫保留（確認中、輸入到一半的備註、錯誤訊息）。
export function keeper() {
  const kept = new Map();
  return (key, create) => {
    if (!kept.has(key)) kept.set(key, create());
    return kept.get(key);
  };
}

export function requestRefresh() {
  window.dispatchEvent(new Event("org:refresh"));
}

export function toast(message, tone = "ok") {
  const holder = document.getElementById("toasts");
  if (!holder) return;
  const item = h("div", { class: cls("toast", `tone-${tone}`) }, icon(tone === "ok" ? "check" : "alert", 15), h("span", null, message));
  holder.append(item);
  setTimeout(() => item.classList.add("is-leaving"), 3800);
  setTimeout(() => item.remove(), 4200);
}

export function button(text, { tone = "quiet", iconName, onclick, tip, disabled } = {}) {
  return h(
    "button",
    { type: "button", class: cls("btn", `btn-${tone}`), onclick, "data-tip": tip, disabled },
    iconName ? icon(iconName, 14) : null,
    h("span", null, text),
  );
}

export function errorBlock(error) {
  const details = error?.details ?? [];
  return h(
    "div",
    { class: "act-error", role: "alert" },
    icon("alert", 15),
    h("div", null, h("div", null, error?.message ?? "操作失敗"), details.length ? h("ul", { class: "act-details" }, ...details.map((d) => h("li", { class: "mono" }, d))) : null),
  );
}

// 一個需要確認的操作。confirm 為 null 時按下就直接執行；confirm.body 可以是函式，展開時才取內容；內容帶有 ready（Promise）時，完成後才能確認。
// run(values) 送出請求；success(result) 回傳提示文字。
export function action({ text, iconName, tone = "quiet", confirm = null, floating = false, fields = null, run, success }) {
  const root = h("div", { class: cls("act", floating && "act-floating") });
  let state = "idle";
  let error = null;
  let inputs = null;

  const execute = async () => {
    state = "busy";
    error = null;
    draw();
    try {
      const values = inputs ? Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value])) : {};
      const result = await run(values);
      state = "idle";
      inputs = null;
      draw();
      const message = success?.(result);
      if (message) toast(message, "ok");
      requestRefresh();
    } catch (failure) {
      state = confirm ? "confirm" : "idle";
      error = failure;
      draw();
    }
  };

  const cancel = () => {
    state = "idle";
    error = null;
    inputs = null;
    draw();
    root.querySelector("button")?.focus();
  };

  const trigger = button(text, {
    tone,
    iconName,
    onclick: () => {
      if (!confirm) return execute();
      if (state === "confirm") return cancel();
      state = "confirm";
      error = null;
      draw();
      root.querySelector(".act-confirm .btn-primary, .act-confirm .btn-danger")?.focus();
    },
  });
  root.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state === "confirm") {
      event.stopPropagation();
      cancel();
    }
  });

  function draw() {
    if (floating && confirm) {
      trigger.setAttribute("aria-expanded", String(state !== "idle"));
      trigger.disabled = state === "busy";
    }
    if (state === "idle") {
      root.replaceChildren(trigger, error ? errorBlock(error) : "");
      return;
    }
    const busy = state === "busy";
    if (!confirm) {
      root.replaceChildren(button("處理中…", { tone, disabled: true }));
      return;
    }
    inputs ??= fields ? fields() : null;
    const body = typeof confirm.body === "function" ? confirm.body() : confirm.body;
    const ok = button(busy ? "處理中…" : confirm.okText, { tone: confirm.tone === "bad" ? "danger" : "primary", onclick: execute, disabled: busy || Boolean(body?.ready) });
    if (!busy) body?.ready?.then(() => { ok.disabled = false; if ([trigger, document.body].includes(document.activeElement)) ok.focus(); });
    const panel = h(
      "div",
      {
        class: cls("act-confirm", `tone-${confirm.tone ?? "info"}`),
        role: "group",
        "aria-label": confirm.title,
      },
      h("div", { class: "act-title" }, confirm.title),
      body ? h("div", { class: "act-body" }, body) : null,
      inputs ? h("div", { class: "act-fields" }, ...Object.values(inputs).map((el) => el.wrapper ?? el)) : null,
      error ? errorBlock(error) : null,
      h(
        "div",
        { class: "act-buttons" },
        ok,
        button(confirm.cancelText ?? "取消", { tone: "ghost", onclick: cancel, disabled: busy }),
      ),
    );
    if (floating) {
      root.replaceChildren(trigger, panel);
    } else {
      root.replaceChildren(panel);
    }
  }

  draw();
  return root;
}

// 帶標籤的多行輸入，給確認面板使用。
export function noteField(labelText, placeholder, limit = 500) {
  const area = h("textarea", { class: "note-input", rows: 3, maxlength: limit, placeholder });
  const count = h("span", { class: "field-count" }, `0 / ${limit}`);
  area.addEventListener("input", () => (count.textContent = `${area.value.length} / ${limit}`));
  area.wrapper = h("label", { class: "field" }, h("span", { class: "field-label" }, labelText, count), area);
  return area;
}

// 可複製的指令列。
export function commandLine(command) {
  const copy = button("複製", { tone: "ghost", iconName: "copy" });
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(command);
      copy.lastChild.textContent = "已複製";
    } catch {
      copy.lastChild.textContent = "請手動選取";
    }
    setTimeout(() => (copy.lastChild.textContent = "複製"), 1800);
  });
  return h("div", { class: "cmd" }, h("code", { class: "cmd-text" }, command), copy);
}
