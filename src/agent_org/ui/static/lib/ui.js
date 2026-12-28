// 各頁共用的小元件。

import { cls, h, icon } from "./dom.js";
import { full, relative, STATE_LABEL } from "./format.js";
import { roleName } from "./roles.js";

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

// 任務狀態的圖示：看板、清單、對話與工作頁共用，不必讀字也分得出來。
const STATE_ICON = { queued: "queue", claimed: "gear", in_review: "search", done: "done", blocked: "reply", cancelled: "cancel" };

export function stateIcon(state, size = 16) {
  return h("span", { class: `state-icon st-${state}`, "aria-hidden": "true" }, icon(STATE_ICON[state] ?? "queue", size));
}

export function statePill(state, text) {
  return h("span", { class: cls("pill", `st-${state}`) }, stateIcon(state), text ?? STATE_LABEL[state] ?? state);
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

// 一列數字，不裝盒。items：[{ label, value, note, tone }]，空值會略過。
export function figures(...items) {
  return h("div", { class: "figures" }, h("div", { class: "figures-row" },
    ...items.filter(Boolean).map(({ label, value, note, tone }) => stat(label, value, note, tone))));
}

// 職位代號磚：後端工程師 → 後；沒有中文名稱時取代號縮寫，device-engineer → DE。全站用同一個樣子代表同一個職位。
export function monogram(roleId, { state, size } = {}) {
  const name = roleName(roleId);
  const han = /^\p{Script=Han}/u.test(name);
  const parts = String(roleId ?? "").split(/[-_\s]+/).filter(Boolean);
  const letters = han ? [...name][0] : parts.length > 1 ? parts[0][0] + parts[1][0] : (parts[0] ?? "?").slice(0, 2);
  return h("span", { class: han ? "monogram is-han" : "monogram", "aria-hidden": "true", style: size ? { "--size": `${size}px` } : null },
    letters.toUpperCase(), state ? h("span", { class: `dot st-${state}` }) : null);
}

export function roleCell(roleId, size = 24) {
  return roleId ? h("span", { class: "role-cell" }, monogram(roleId, { size }), roleName(roleId)) : "—";
}

export function skeleton(rows = 6) {
  return h("div", { class: "skeleton", role: "status", "aria-label": "讀取中" }, ...Array.from({ length: rows }, () => h("span")));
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
    ...options.map(([key, text, count]) =>
      h(
        "button",
        {
          type: "button",
          role: "radio",
          class: "seg-btn",
          "aria-checked": String(key === value),
          "data-key": `${name}:${key}`,
          onclick: () => onChange(key),
        },
        text,
        count != null ? h("span", { class: "count" }, String(count)) : null,
      ),
    ),
  );
}
