// 設定包含派工、專案管理、外部 agent、執行資料與操作紀錄。

import { get, post } from "../lib/api.js";
import { button, errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { cls, empty, h } from "../lib/dom.js";
import { clock, full } from "../lib/format.js";
import { pageHead, section } from "../lib/ui.js";
import projects from "./projects.js";
import { agentAccess } from "./settings-agents.js";

const ACTION_LABEL = {
  approve_role: "核准職位",
  set_role_routing: "調整職位路由",
  unblock_card: "解除封鎖",
  set_max_concurrency: "調整並發上限",
  set_review: "切換獨立審查",
  login: "啟動登入",
  install_cli: "安裝或更新 CLI",
  add_project: "登記專案",
  remove_project: "刪除專案",
  set_project_remote: "設定遠端伺服器",
  propose_role: "提出職位草稿",
  chat_send: "送出訊息",
  chat_stop: "停止回覆",
  chat_new: "開新對話",
  create_card: "開卡",
  resolve: "標為已處理",
  set_dispatch: "切換派工",
  token_create: "建立存取權杖",
  token_revoke: "撤銷存取權杖",
  runtime_create: "建立空白 runtime",
  runtime_switch: "切換 runtime",
  runtime_delete: "永久刪除 runtime",
};

function targetLink(target) {
  if (!target) return h("span", { class: "muted" }, "—");
  const [kind, id] = [target.slice(0, target.indexOf(":")), target.slice(target.indexOf(":") + 1)];
  if (kind === "card") return h("a", { class: "mono link", href: `#/history/${encodeURIComponent(id)}` }, id);
  if (kind === "role") return h("a", { class: "mono link", href: "#/roles" }, id);
  if (kind === "project") return h("a", { class: "mono link", href: "#/settings/projects" }, id);
  if (kind === "profile" || kind === "token") return h("span", { class: "mono" }, id);
  if (kind === "chat") return h("a", { class: "link", href: "#/chat" }, /^\d+$/.test(id) ? `對話第 ${id} 則` : "對話");
  return h("span", { class: "muted" }, target === "runner:runtime" ? "執行資料" : kind === "runner" ? "Runner 設定" : kind === "board" ? "看板設定" : target);
}

const WHO_LABEL = { "human-ui": "你", "human-cli": "你（命令列）", orchestrator: "調度助理" };

function auditWho(who) {
  if (who?.startsWith("agent:")) return h("span", { class: "mono" }, who.slice(6));
  return WHO_LABEL[who] ?? "—";
}

function auditDetail(row) {
  const d = row.detail ?? {};
  if (row.action === "set_dispatch" && d.after != null) return d.after ? "恢復" : "暫停";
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

function runtimeManagement() {
  const currentPath = h("code", { class: "runtime-path" });
  const feedback = h("div", { "aria-live": "polite" });
  const field = h("input", {
    class: "form-input mono", type: "text", id: "runtime-path", spellcheck: "false", autocomplete: "off",
    oninput: () => { confirming = null; error = null; render(); },
  });
  let runtime = null;
  let confirming = null;
  let submitting = false;
  let sent = false;
  let error = null;

  async function send(action, path) {
    submitting = true;
    error = null;
    render();
    try {
      await post("/settings/runtime", { action, path, ...(action === "delete" ? { confirm: path } : {}) });
      sent = true;
      confirming = null;
      requestRefresh();
    } catch (failure) {
      error = failure;
    } finally {
      submitting = false;
      render();
    }
  }

  const create = button("建立空白 runtime", { tone: "primary", onclick: () => send("create", field.value.trim()) });
  const use = button("切換", { onclick: () => send("switch", field.value.trim()) });
  const remove = button("永久刪除", {
    tone: "danger", onclick: () => {
      confirming = field.value.trim();
      render();
      feedback.querySelector(".btn-ghost")?.focus();
    },
  });
  const selectCurrent = button("使用目前路徑", {
    tone: "ghost", onclick: () => { field.value = runtime.current; confirming = null; error = null; render(); field.focus(); },
  });
  const selectPrevious = button("使用上個路徑", {
    tone: "ghost", onclick: () => { field.value = runtime.previous; confirming = null; error = null; render(); field.focus(); },
  });

  function render() {
    const busy = submitting || sent || runtime?.pending;
    const available = runtime?.available && !busy;
    field.disabled = !available;
    selectCurrent.disabled = !available || !runtime.current;
    selectPrevious.hidden = !runtime?.previous;
    selectPrevious.disabled = !available;
    for (const control of [create, use, remove]) control.disabled = !available || !field.value.trim() || !!confirming;
    currentPath.textContent = runtime?.current ?? "—";

    let status = null;
    if (busy) {
      status = h("div", { class: "muted small", role: "status" }, "正在處理，Agent Org 會等已開始的工作完成並重新連線。");
    } else if (confirming) {
      status = h("div", {
        class: "act-confirm tone-bad", role: "group", "aria-label": "確認永久刪除 runtime",
        onkeydown: (event) => { if (event.key === "Escape") { confirming = null; render(); remove.focus(); } },
      },
      h("div", { class: "act-title" }, "永久刪除這個 runtime？"),
      h("code", { class: "runtime-path" }, confirming),
      h("div", { class: "act-body" }, "這會刪除看板、對話、紀錄及尚未提交的 worktree 變更。刪除目前的 runtime 會切到新的空白 runtime。"),
      h("div", { class: "act-buttons" },
        button("永久刪除", { tone: "danger", onclick: () => send("delete", confirming) }),
        button("取消", { tone: "ghost", onclick: () => { confirming = null; error = null; render(); remove.focus(); } }),
      ));
    } else if (!runtime?.available) {
      status = h("div", { class: "muted small" }, "目前無法從這個網頁管理 runtime。");
    } else if (!error && runtime.result) {
      status = runtime.result.ok
        ? h("div", { class: "muted small", role: "status" }, `${ACTION_LABEL[`runtime_${runtime.result.action}`]}完成。`)
        : errorBlock(new Error(runtime.result.error));
    }
    feedback.replaceChildren(...[status, error && errorBlock(error)].filter(Boolean));
  }

  const element = h("div", { class: "settings" },
    h("div", { class: "setting" },
      h("div", { class: "setting-text" }, h("div", { class: "setting-title" }, "目前的 runtime"),
        h("div", { class: "setting-desc" }, "看板、對話、執行紀錄與知識索引都存在這個目錄。")),
      h("div", { class: "setting-control" }, currentPath)),
    h("div", { class: "runtime-form" },
      h("div", { class: "field" },
        h("label", { class: "field-label", for: "runtime-path" }, "要操作的目錄"), field,
        h("div", { class: "runtime-picks" }, selectCurrent, selectPrevious)),
      h("p", { class: "form-hint" }, "相對路徑以 Runner 設定檔所在目錄為準。操作前請先關閉另開的 Runner 或 CLI 對話。"),
      h("div", { class: "runtime-choices" },
        h("div", null, h("strong", null, "建立或切換"), h("p", null, "建立空白資料，或改用現有的目錄。原本的資料會保留。"), h("div", { class: "act-buttons" }, create, use)),
        h("div", null, h("strong", null, "永久刪除"), h("p", null, "刪掉整個目錄，包含尚未提交的 worktree 變更，無法復原。"), h("div", { class: "act-buttons" }, remove))),
      feedback),
  );
  return { element, update(next) { runtime = next; render(); } };
}

export default {
  title: (route) => route.param === "projects" ? projects.title() : "設定",
  load: async (route) => {
    if (route.param === "projects") return projects.load();
    const [settings, audit] = await Promise.all([get("/settings"), get("/audit")]);
    return { settings, audit };
  },
  mount(root, route) {
    if (route.param === "projects") return projects.mount(root, route);
    const body = h("div", { class: "page-body" });
    const runtime = runtimeManagement();
    const agents = agentAccess();
    root.append(pageHead("設定"), body);
    let data = null;
    let draft = null; // 尚未儲存的並發上限
    let saving = null; // "concurrency" | "review" | "dispatch"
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

    // 儲存中只擋重複按下而不停用，停用會讓鍵盤焦點掉到頁面頂端。
    function switchControl(name, on, text, busy, onclick) {
      return h("div", { class: "switch-row" },
        h("span", { class: "switch-text" }, text),
        h("button", {
          type: "button", role: "switch", class: "switch", "data-switch": name,
          "aria-checked": String(on), "aria-label": name, "aria-disabled": busy ? "true" : null, onclick: () => busy || onclick(),
        }, h("span", { class: "switch-knob" })));
    }

    function reviewControl(s) {
      return switchControl("獨立審查", s.review_enabled, s.review_enabled ? "開啟" : "關閉", saving === "review" || confirmOff, () => {
        if (s.review_enabled) {
          confirmOff = true;
          draw();
          body.querySelector(".act-confirm .btn-danger")?.focus();
        } else {
          send("review", "/settings/review", { enabled: true }, "獨立審查已開啟。");
        }
      });
    }

    function dispatchControl(s) {
      return switchControl("派工", !s.stopped, s.stopped ? "已暫停" : "派工中", saving === "dispatch", () =>
        send("dispatch", "/dispatch", { enabled: s.stopped }, s.stopped ? "已恢復派工。" : "已暫停派工，進行中的工作會做完。"));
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
      if (!rows.length) return empty("history", "還沒有任何操作", "核准職位、解除封鎖、調整設定、送出訊息或由 agent 開卡後，會記錄在這裡。");
      return h(
        "div",
        { class: "table-wrap" },
        h(
          "table",
          { class: "table is-lines" },
          h("thead", null, h("tr", null, h("th", null, "時間"), h("th", null, "誰"), h("th", null, "操作"), h("th", null, "對象"), h("th", null, "內容"))),
          h(
            "tbody",
            null,
            ...rows.map((row) =>
              h(
                "tr",
                null,
                h("td", { class: "nowrap" }, row.time != null ? h("time", { "data-tip": full(row.time), tabindex: 0 }, clock(row.time)) : "—"),
                h("td", { class: "nowrap" }, auditWho(row.who)),
                h("td", { class: "stack-title" }, ACTION_LABEL[row.action] ?? h("span", { class: "mono" }, row.action ?? "—")),
                h("td", null, targetLink(row.target)),
                h("td", { class: "muted" }, auditDetail(row)),
              ),
            ),
          ),
        ),
      );
    }

    function draw() {
      if (!data) return;
      const s = data.settings;
      // 重畫會讓焦點掉到頁面頂端，所以記下原本停在哪個控制項。
      const active = document.activeElement;
      const focused = active?.classList.contains("stepper-value") ? ".stepper-value"
        : active?.dataset.switch ? `[data-switch="${active.dataset.switch}"]` : null;
      const kept = [runtime.element, agents.element].some((element) => element.contains(active)) ? active : null;
      body.replaceChildren(
        section(
          "派工",
          null,
          h(
            "div",
            { class: "settings" },
            settingRow(
              "派工",
              "暫停後不再開始新的卡片，進行中的工作會做完。關閉再開啟 Agent Org 不會改變這個設定。",
              dispatchControl(s),
              errors.dispatch ? errorBlock(errors.dispatch) : null,
            ),
            settingRow(
              "最大並發",
              ["同時執行的卡片上限，寫入 ", h("code", null, "runner/config.yaml"), "。Runner 每輪派工重新讀取，已開始的工作會繼續執行。"],
              concurrencyControl(s),
              errors.concurrency ? errorBlock(errors.concurrency) : null,
            ),
            settingRow(
              "獨立審查",
              "通過自動檢查後，再交給另一個 AI 審查。立即生效，只影響之後進入驗收的卡。",
              reviewControl(s),
              reviewConfirm(),
            ),
          ),
        ),
        section("專案管理", null,
          h("a", { class: "btn btn-quiet", href: "#/settings/projects" }, "建立或管理專案")),
        section("外部 agent", null, agents.element),
        section("執行資料", null, runtime.element),
        section("操作紀錄", data.audit.length ? `最近 ${data.audit.length} 筆，來自這個介面、調度助理與外部 agent` : null, auditTable(data.audit)),
      );
      if (focused) body.querySelector(focused)?.focus({ preventScroll: true });
      else kept?.focus({ preventScroll: true });
    }

    return (next) => {
      data = next;
      runtime.update(next.settings.runtime);
      agents.update(next.settings.tokens);
      if (draft != null && draft === next.settings.max_concurrency) draft = null;
      draw();
    };
  },
};
