// 設定：只有本來就該由人決定的派工設定，以及 UI 寫入的操作紀錄。

import { get, post } from "../lib/api.js";
import { button, errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { cls, empty, h } from "../lib/dom.js";
import { clock, full } from "../lib/format.js";
import { pageHead, section, tag } from "../lib/ui.js";

const ACTION_LABEL = {
  approve_role: "核准職位",
  set_role_routing: "調整職位路由",
  unblock_card: "解除封鎖",
  set_max_concurrency: "調整並發上限",
  set_review: "切換獨立審查",
  login: "啟動登入",
};

function targetLink(target) {
  if (!target) return h("span", { class: "muted" }, "—");
  const [kind, id] = [target.slice(0, target.indexOf(":")), target.slice(target.indexOf(":") + 1)];
  if (kind === "card") return h("a", { class: "mono link", href: `#/history/${encodeURIComponent(id)}` }, id);
  if (kind === "role") return h("a", { class: "mono link", href: "#/roles" }, id);
  if (kind === "profile") return h("span", { class: "mono" }, id);
  return h("span", { class: "muted" }, kind === "runner" ? "Runner 設定" : kind === "board" ? "看板設定" : target);
}

function auditDetail(row) {
  const d = row.detail ?? {};
  if (row.action === "set_max_concurrency" && d.after != null) return `${d.before ?? "?"} → ${d.after}`;
  if (row.action === "set_review" && d.after != null) return d.after ? "開啟" : "關閉";
  if (row.action === "login") return d.launched ? "已開新視窗" : "顯示指令";
  if (row.action === "unblock_card") return row.has_note ? "附備註" : "";
  return "";
}

function settingRow(title, description, control, extra) {
  return h(
    "div",
    { class: "setting" },
    h("div", { class: "setting-text" }, h("div", { class: "setting-title" }, title), h("div", { class: "setting-desc" }, description)),
    h("div", { class: "setting-control" }, control),
    extra ? h("div", { class: "setting-extra" }, extra) : null,
  );
}

export default {
  title: () => "設定",
  load: async () => {
    const [settings, audit] = await Promise.all([get("/settings"), get("/audit")]);
    return { settings, audit };
  },
  mount(root) {
    const body = h("div", { class: "page-body" });
    root.append(pageHead("設定", "只放本來就該由人決定的事。每次變更都會寫進 runtime 的操作紀錄。"), body);
    let data = null;
    let draft = null; // 尚未儲存的並發上限
    let saving = null; // "concurrency" | "review"
    let confirmOff = false;
    let errors = {};

    const send = async (key, path, payload, message) => {
      saving = key;
      errors = { ...errors, [key]: null };
      draw();
      try {
        await post(path, payload);
        toast(message, "ok");
        if (key === "concurrency") draft = null;
        if (key === "review") confirmOff = false;
        requestRefresh();
      } catch (error) {
        errors = { ...errors, [key]: error };
      } finally {
        saving = null;
        draw();
      }
    };

    function concurrencyControl(s) {
      if (!s.config_writable || s.max_concurrency == null) {
        return h("span", { class: "muted small" }, "目前無法從 UI 調整");
      }
      const value = draft ?? s.max_concurrency;
      const set = (next) => {
        const clamped = Math.max(1, Math.min(s.max_concurrency_limit ?? 32, next));
        draft = clamped === s.max_concurrency ? null : clamped;
        draw();
        body.querySelector(".stepper-value")?.focus();
      };
      const busy = saving === "concurrency";
      return h(
        "div",
        { class: "stepper-row" },
        h(
          "div",
          { class: "stepper", role: "group", "aria-label": "最大並發" },
          h("button", { type: "button", class: "stepper-btn", "aria-label": "減少", disabled: value <= 1 || busy, onclick: () => set(value - 1) }, "−"),
          h(
            "output",
            {
              class: cls("stepper-value", draft != null && "is-dirty"),
              tabindex: 0,
              "aria-live": "polite",
              onkeydown: (event) => {
                if (event.key === "ArrowUp" || event.key === "ArrowRight") set(value + 1);
                else if (event.key === "ArrowDown" || event.key === "ArrowLeft") set(value - 1);
                else return;
                event.preventDefault();
              },
            },
            String(value),
          ),
          h("button", { type: "button", class: "stepper-btn", "aria-label": "增加", disabled: value >= (s.max_concurrency_limit ?? 32) || busy, onclick: () => set(value + 1) }, "+"),
        ),
        draft != null
          ? h(
              "div",
              { class: "act-buttons" },
              button(busy ? "儲存中…" : "儲存", { tone: "primary", disabled: busy, onclick: () => send("concurrency", "/settings/concurrency", { max_concurrency: draft }, `最大並發改為 ${draft}，下輪派工生效。`) }),
              button("還原", { tone: "ghost", disabled: busy, onclick: () => ((draft = null), draw()) }),
            )
          : null,
      );
    }

    function reviewControl(s) {
      const busy = saving === "review";
      return h(
        "button",
        {
          type: "button",
          role: "switch",
          class: "switch",
          "aria-checked": String(s.review_enabled),
          "aria-label": "獨立審查",
          disabled: busy || confirmOff,
          onclick: () => {
            if (s.review_enabled) {
              confirmOff = true;
              draw();
              body.querySelector(".act-confirm .btn-danger")?.focus();
            } else {
              send("review", "/settings/review", { enabled: true }, "獨立審查已開啟。");
            }
          },
        },
        h("span", { class: "switch-knob" }),
      );
    }

    function reviewConfirm() {
      if (!confirmOff) return errors.review ? errorBlock(errors.review) : null;
      const busy = saving === "review";
      return h(
        "div",
        {
          class: "act-confirm tone-bad",
          role: "group",
          "aria-label": "確認關閉獨立審查",
          onkeydown: (event) => {
            if (event.key === "Escape" && !busy) {
              confirmOff = false;
              draw();
            }
          },
        },
        h("div", { class: "act-title" }, "關閉獨立審查？"),
        h("div", { class: "act-body" }, "之後完成的卡只經過自動檢查，會標記為「未審查」。正在審查中的卡不受影響。"),
        errors.review ? errorBlock(errors.review) : null,
        h(
          "div",
          { class: "act-buttons" },
          button(busy ? "處理中…" : "關閉審查", { tone: "danger", disabled: busy, onclick: () => send("review", "/settings/review", { enabled: false }, "獨立審查已關閉。") }),
          button("取消", { tone: "ghost", disabled: busy, onclick: () => ((confirmOff = false), (errors = { ...errors, review: null }), draw()) }),
        ),
      );
    }

    function auditTable(rows) {
      if (!rows.length) return h("div", { class: "panel" }, empty("history", "還沒有任何操作", "從 UI 核准職位、解除封鎖、調整設定或啟動登入後，會記錄在這裡。"));
      return h(
        "div",
        { class: "panel table-wrap" },
        h(
          "table",
          { class: "table" },
          h("thead", null, h("tr", null, h("th", null, "時間"), h("th", null, "操作"), h("th", null, "對象"), h("th", { class: "hide-sm" }, "內容"))),
          h(
            "tbody",
            null,
            ...rows.map((row) =>
              h(
                "tr",
                null,
                h("td", { class: "nowrap" }, row.time != null ? h("time", { "data-tip": full(row.time), tabindex: 0 }, clock(row.time)) : "—"),
                h("td", null, ACTION_LABEL[row.action] ?? "未知操作"),
                h("td", null, targetLink(row.target)),
                h("td", { class: "hide-sm muted" }, auditDetail(row) || "—"),
              ),
            ),
          ),
        ),
      );
    }

    function draw() {
      if (!data) return;
      const s = data.settings;
      const focused = document.activeElement?.classList.contains("stepper-value");
      body.replaceChildren(
        section(
          "派工",
          null,
          h(
            "div",
            { class: "panel settings" },
            settingRow(
              "最大並發",
              ["同時執行的卡片上限，寫入 ", h("code", null, "runner/config.yaml"), "。Runner 每輪派工重新讀取，已開始的工作會繼續執行。"],
              concurrencyControl(s),
              errors.concurrency ? errorBlock(errors.concurrency) : null,
            ),
            settingRow(
              "獨立審查",
              "通過自動檢查後，再交給另一個 AI 審查。立即生效，只影響之後進入驗收的卡。",
              h("div", { class: "switch-row" }, h("span", { class: "switch-text" }, s.review_enabled ? "開啟" : "關閉"), reviewControl(s)),
              reviewConfirm(),
            ),
            settingRow(
              "派工狀態",
              ["暫停或恢復派工請用 ", h("code", null, "org stop"), " / ", h("code", null, "org resume-dispatch"), "。"],
              s.stopped ? tag("已暫停", "bad") : tag("派工中", "ok"),
            ),
          ),
        ),
        section("操作紀錄", data.audit.length ? `最近 ${data.audit.length} 筆 · 只記錄 UI 的寫入` : null, auditTable(data.audit)),
      );
      if (focused) body.querySelector(".stepper-value")?.focus();
    }

    return (next) => {
      data = next;
      if (draft != null && draft === next.settings.max_concurrency) draft = null;
      draw();
    };
  },
};
