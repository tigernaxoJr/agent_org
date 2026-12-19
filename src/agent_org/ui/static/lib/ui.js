// 各頁共用的小元件。

import { cls, h } from "./dom.js";
import { full, relative, STATE_LABEL } from "./format.js";

export function pageHead(title, subtitle, ...extra) {
  return h(
    "header",
    { class: "page-head" },
    h("div", { class: "page-titles" }, h("h1", null, title), subtitle ? h("p", { class: "page-sub" }, subtitle) : null),
    extra.length ? h("div", { class: "page-actions" }, ...extra) : null,
  );
}

export function section(title, meta, ...children) {
  return h(
    "section",
    { class: "section" },
    h("div", { class: "section-head" }, h("h2", null, title), meta ? h("div", { class: "section-meta" }, meta) : null),
    ...children,
  );
}

export function statePill(state, text) {
  return h("span", { class: cls("pill", `st-${state}`) }, h("span", { class: "dot" }), text ?? STATE_LABEL[state] ?? state);
}

// tone: ok | warn | bad | muted | info
export function tag(text, tone = "muted", tip) {
  return h("span", { class: cls("tag", `tone-${tone}`), "data-tip": tip, tabindex: tip ? 0 : null }, text);
}

export function mono(text, tip) {
  return h("span", { class: "mono", "data-tip": tip }, text ?? "—");
}

// 會被外殼每秒更新的相對時間。
export function rel(ts, prefix = "") {
  if (ts == null) return h("span", { class: "muted" }, "—");
  return h("time", { "data-tip": `${prefix}${full(ts)}`, tabindex: 0 }, h("span", { "data-rel": ts }, relative(ts)));
}

export function stat(labelText, value, note, tone) {
  return h(
    "div",
    { class: cls("stat", tone && `tone-${tone}`) },
    h("div", { class: "stat-label" }, labelText),
    h("div", { class: "stat-value" }, value),
    note ? h("div", { class: "stat-note" }, note) : null,
  );
}

export function keyValues(rows) {
  return h(
    "dl",
    { class: "kv" },
    ...rows.filter(Boolean).map(([k, v]) => [h("dt", null, k), h("dd", null, v ?? "—")]),
  );
}

export function segmented(name, options, value, onChange) {
  return h(
    "div",
    { class: "seg", role: "radiogroup", "aria-label": name },
    ...options.map(([key, text]) =>
      h(
        "button",
        {
          type: "button",
          role: "radio",
          class: "seg-btn",
          "aria-checked": String(key === value),
          onclick: () => onChange(key),
        },
        text,
      ),
    ),
  );
}
