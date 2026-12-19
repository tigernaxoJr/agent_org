// 職位：registry、版本與 draft / active 狀態，附上各職位目前的工作量。

import { get } from "../lib/api.js";
import { empty, h } from "../lib/dom.js";
import { label, STATES, TIER_LABEL } from "../lib/format.js";
import { mono, pageHead, stat, tag } from "../lib/ui.js";

const STATUS = { active: ["啟用", "ok"], draft: ["草稿・待核准", "warn"], unregistered: ["未登記", "bad"] };

export default {
  title: () => "職位",
  load: async () => {
    const [roles, board] = await Promise.all([get("/roles"), get("/board")]);
    const load = {};
    for (const state of STATES) {
      for (const card of board.cards[state] ?? []) {
        const row = (load[card.role_id] ??= { open: 0, done: 0, active: 0 });
        if (state === "done") row.done += 1;
        else if (state !== "blocked") row.open += 1;
      }
    }
    for (const run of board.active_runs ?? []) (load[run.role_id] ??= { open: 0, done: 0, active: 0 }).active += 1;
    return { roles, load };
  },
  mount(root) {
    const body = h("div", { class: "page-body" });
    root.append(pageHead("職位", "職位總表（roles/registry.yaml）。新職位先登記為草稿，經人核准改為啟用後才會被派工。"), body);
    return ({ roles, load }) => {
      if (!roles.length) {
        body.replaceChildren(h("div", { class: "panel" }, empty("roles", "registry 裡還沒有職位", "在 roles/registry.yaml 登記職位後會出現在這裡。")));
        return;
      }
      const known = new Set(roles.map((r) => r.id));
      const unregistered = Object.keys(load).filter((id) => id !== "undefined" && id !== "null" && !known.has(id));
      roles = [...roles, ...unregistered.map((id) => ({ id, status: "unregistered" }))];
      const active = roles.filter((r) => r.status === "active").length;
      const drafts = roles.filter((r) => r.status === "draft").length;
      body.replaceChildren(
        h(
          "div",
          { class: "stats" },
          stat("登記職位", String(roles.length - unregistered.length)),
          stat("啟用", String(active)),
          stat("待核准草稿", String(drafts), drafts ? "核准後才能派工" : "沒有待處理的草稿", drafts ? "warn" : null),
          unregistered.length ? stat("未登記", String(unregistered.length), "看板上有卡，但 registry 沒有這個職位", "bad") : null,
        ),
        h(
          "div",
          { class: "panel table-wrap" },
          h(
            "table",
            { class: "table" },
            h("thead", null, h("tr", null, h("th", null, "職位"), h("th", null, "版本"), h("th", null, "狀態"), h("th", { class: "hide-sm" }, "預設等級"), h("th", { class: "hide-sm" }, "偏好 CLI"), h("th", { class: "num" }, "執行中"), h("th", { class: "num" }, "未完成"), h("th", { class: "num hide-sm" }, "已完成"))),
            h(
              "tbody",
              null,
              ...roles.map((role) => {
                const [text, tone] = STATUS[role.status] ?? [role.status ?? "未知", "muted"];
                const work = load[role.id] ?? { open: 0, done: 0, active: 0 };
                return h(
                  "tr",
                  null,
                  h("td", null, mono(role.id ?? "—")),
                  h("td", null, role.version != null ? `v${role.version}` : "—"),
                  h("td", null, tag(text, tone)),
                  h("td", { class: "hide-sm" }, label(TIER_LABEL, role.model_tier)),
                  h("td", { class: "hide-sm" }, role.preferred_cli ?? "—"),
                  h("td", { class: "num" }, work.active ? h("span", { class: "live-count" }, h("span", { class: "live-dot" }), String(work.active)) : "—"),
                  h("td", { class: "num" }, work.open ? String(work.open) : "—"),
                  h("td", { class: "num hide-sm" }, work.done ? String(work.done) : "—"),
                );
              }),
            ),
          ),
        ),
      );
    };
  },
};
