// 設定包含派工、專案管理、外部 agent、執行資料與操作紀錄。

import { workspace } from "./workspace.js";
import { get, post, viewId } from "../lib/api.js";
import { button, errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { cls, empty, h } from "../lib/dom.js";
import { clock, full } from "../lib/format.js";
import { attachmentHref } from "../lib/attachments.js";
import { pageHead } from "../lib/ui.js";
import projects from "./projects.js";
import { agentAccess } from "./settings-agents.js";
import { roleName, roleNames } from "../lib/roles.js";

const ACTION_LABEL = {
  approve_role: "核准職位",
  set_role_routing: "調整職位的模型",
  edit_role: "修改工作說明",
  unblock_card: "重新開始任務",
  accept_card: "通過審查沒把握的成果",
  set_max_concurrency: "調整同時執行的任務上限",
  set_review: "切換獨立審查",
  login: "啟動登入",
  install_cli: "安裝或更新服務工具",
  add_project: "登記專案",
  update_project: "更新專案設定",
  remove_project: "刪除專案",
  set_project_remote: "設定遠端伺服器",
  create_schedule: "建立排程",
  edit_schedule: "修改排程",
  pause_schedule: "暫停排程",
  resume_schedule: "恢復排程",
  end_schedule: "結束排程",
  propose_role: "提出職位草稿",
  restore_role: "改用附的職位版本",
  propose_skill: "儲存技能或工具",
  assign_skill: "調整技能路徑",
  pause_skill: "暫停技能或工具",
  resume_skill: "恢復技能或工具",
  withdraw_skill: "還原技能版本",
  allow_skill: "允許工具權限",
  deny_skill: "拒絕工具權限",
  accept_request: "接受成果",
  cancel_card: "取消任務",
  cancel_request: "取消工作",
  chat_send: "送出訊息",
  chat_stop: "停止回覆",
  chat_unqueue: "收回排隊的訊息",
  chat_new: "開新對話",
  create_card: "建立任務",
  resolve: "標為已處理",
  set_dispatch: "切換派工",
  token_create: "建立存取權杖",
  token_revoke: "撤銷存取權杖",
  runtime_create: "建立空白執行資料",
  runtime_switch: "切換執行資料",
  runtime_delete: "永久刪除執行資料",
  upload_attachment: "上傳附件",
  promote_artifact: "將產出轉為附件",
  pin_attachment: "切換附件釘選",
  cleanup_artifacts: "清理過期附件與產出",
};

function targetLink({ target, name }) {
  if (!target) return h("span", { class: "muted" }, "—");
  const [kind, id] = [target.slice(0, target.indexOf(":")), target.slice(target.indexOf(":") + 1)];
  if (kind === "card") return [h("a", { class: "link", href: `#/history/${encodeURIComponent(id)}` }, name ?? id), name ? h("span", { class: "mono cell-sub" }, ` ${id}`) : null];
  if (kind === "request") return h("a", { class: "link", href: `#/work/${encodeURIComponent(id)}` }, name ?? "工作");
  if (kind === "role") return h("a", { class: "link", href: `#/roles/${encodeURIComponent(id)}` }, roleName(id));
  if (kind === "skill") return h("a", { class: "mono link", href: `#/tools/${encodeURIComponent(id)}` }, id);
  if (kind === "project") return h("a", { class: "mono link", href: "#/settings/projects" }, id);
  if (kind === "attachment") return h("span", null, name ?? "已刪除的檔案");
  if (kind === "schedule") return `排程 ${id}`;
  if (["profile", "token", "provider"].includes(kind)) return h("span", { class: "mono" }, id);
  if (kind === "chat") return h("a", { class: "link", href: "#/chat" }, /^\d+$/.test(id) ? `對話第 ${id} 則` : "對話");
  return h("span", { class: "muted" }, target === "runner:runtime" ? "執行資料" : kind === "runner" ? "派工設定" : kind === "board" ? "看板設定" : target);
}

const WHO_LABEL = { "human-ui": "你", "human-cli": "你（命令列）", orchestrator: "執行長" };

function auditWho(who) {
  if (who?.startsWith("agent:")) return h("span", { class: "mono" }, who.slice(6));
  return WHO_LABEL[who] ?? (roleNames().some(([id]) => id === who) ? roleName(who) : "—");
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

function auditTable(rows) {
  if (!rows.length) return empty("history", "還沒有任何操作", "核准職位、重新開始任務、調整設定、送出訊息或由 agent 建立任務後，會記錄在這裡。");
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
            h("td", { class: "audit-target" }, targetLink(row)),
            h("td", { class: "muted" }, auditDetail(row)),
          ),
        ),
      ),
    ),
  );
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

  const create = button("建立空白執行資料", { tone: "primary", onclick: () => send("create", field.value.trim()) });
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
        class: "act-confirm tone-bad", role: "group", "aria-label": "確認永久刪除執行資料",
        onkeydown: (event) => { if (event.key === "Escape") { confirming = null; render(); remove.focus(); } },
      },
      h("div", { class: "act-title" }, "永久刪除這份執行資料？"),
      h("code", { class: "runtime-path" }, confirming),
      h("div", { class: "act-body" }, "這會刪除看板、對話、執行紀錄，以及工作資料夾裡尚未存入版本紀錄的變更。刪除目前的執行資料後，系統會建立一份空白資料。"),
      h("div", { class: "act-buttons" },
        button("永久刪除", { tone: "danger", onclick: () => send("delete", confirming) }),
        button("取消", { tone: "ghost", onclick: () => { confirming = null; error = null; render(); remove.focus(); } }),
      ));
    } else if (!runtime?.available) {
      status = h("div", { class: "muted small" }, "目前無法從網頁管理執行資料。");
    } else if (!error && runtime.result) {
      status = runtime.result.ok
        ? h("div", { class: "muted small", role: "status" }, `${ACTION_LABEL[`runtime_${runtime.result.action}`]}完成。`)
        : errorBlock(new Error(runtime.result.error));
    }
    feedback.replaceChildren(...[status, error && errorBlock(error)].filter(Boolean));
  }

  const element = h("div", { class: "settings" },
    h("div", { class: "setting" },
      h("div", { class: "setting-text" }, h("div", { class: "setting-title" }, "目前使用的資料夾"),
        h("div", { class: "setting-desc" }, "存放看板、對話與執行紀錄。")),
      h("div", { class: "setting-control" }, currentPath)),
    h("div", { class: "runtime-form" },
      h("div", { class: "field" },
        h("label", { class: "field-label", for: "runtime-path" }, "要操作的目錄"), field,
        h("div", { class: "runtime-picks" }, selectCurrent, selectPrevious)),
      h("p", { class: "form-hint" }, "建議貼上資料夾的完整路徑。操作前，請先關閉從其他視窗開啟的派工服務或命令列對話。"),
      h("div", { class: "runtime-choices" },
        h("div", null, h("strong", null, "建立或切換"), h("p", null, "建立空白資料，或改用現有的目錄。原本的資料會保留。"), h("div", { class: "act-buttons" }, create, use)),
        h("div", null, h("strong", null, "永久刪除"), h("p", null, "刪掉整個目錄和其中尚未存入版本紀錄的工作成果，無法復原。"), h("div", { class: "act-buttons" }, remove))),
      feedback),
  );
  return { element, update(next) { runtime = next; render(); } };
}

function attachmentsManagement() {
  const list = h("div");
  const feedback = h("div", { "aria-live": "polite" });
  let busy = false;
  let items = [];
  let truncated = false;
  const cleanupBtn = button("清理過期檔案", {
    tone: "quiet",
    onclick: async () => {
      if (busy) return;
      busy = true;
      cleanupBtn.disabled = true;
      feedback.replaceChildren();
      try {
        const res = await post("/artifacts/cleanup", {});
        toast(`已清理 ${res.removed_attachments} 個附件，以及 ${res.removed_artifact_runs} 次舊執行留下的產出。`);
        requestRefresh();
      } catch (error) {
        feedback.replaceChildren(errorBlock(error));
      } finally {
        busy = false;
        cleanupBtn.disabled = false;
      }
    },
  });

  async function togglePin(item, btn) {
    btn.disabled = true;
    try {
      await post(`/attachments/${encodeURIComponent(item.id)}/pin`, { pinned: !item.pinned });
      toast(item.pinned ? "已取消釘選。" : "已釘選，清理時將保留。");
      requestRefresh();
    } catch (error) {
      feedback.replaceChildren(errorBlock(error));
      btn.disabled = false;
    }
  }

  function render() {
    list.replaceChildren(
      items.length
        ? h("div", { class: "table-wrap" }, h("table", { class: "table is-lines" },
            h("thead", null, h("tr", null, h("th", null, "檔名"), h("th", null, "大小"), h("th", null, "建立時間"), h("th", null, "狀態"), h("th", null, "操作"))),
            h("tbody", null, ...items.map((item) => h("tr", null,
              h("td", null, h("a", { class: "link mono", href: attachmentHref(item.id), download: item.name }, item.name)),
              h("td", { class: "mono nowrap" }, `${Math.max(1, Math.round(item.size / 1024))} KB`),
              h("td", { class: "nowrap" }, clock(item.created_at)),
              h("td", { class: "muted" }, item.pinned ? "已釘選" : item.referenced_at ? "已使用" : "未引用"),
              h("td", null, button(item.pinned ? "取消釘選" : "釘選", { tone: "ghost", onclick: (event) => togglePin(item, event.currentTarget) })),
            )))))
        : h("p", { class: "muted small" }, "目前沒有已儲存的附件。"),
      ...(truncated ? [h("p", { class: "muted small" }, `只列出 ${items.length} 個檔案，釘選的在前，其他由新到舊。更早的檔案沒有列出。`)] : []),
    );
  }

  const element = h("div", { class: "settings" },
    h("div", { class: "setting" },
      h("div", { class: "setting-text" },
        h("div", { class: "setting-title" }, "附件與產出儲存"),
        h("div", { class: "setting-desc" }, "未引用的附件超過 24 小時、一般附件超過 30 天會清理，釘選的永久保留。每張任務最後一次交回的產出不會自動刪除；重做前的舊版和已取消任務的產出，30 天後清理。")),
      h("div", { class: "setting-control" }, cleanupBtn)),
    list,
    feedback,
  );
  return {
    element,
    update(next) {
      items = next.attachments;
      truncated = next.truncated;
      render();
    },
  };
}

// 每個分頁只處理一件事。沒有列在這裡的網址一律顯示任務執行。
const TABS = {
  ...(viewId && { workspace: ["工作區與能力", "管理帳號與 Agent 可使用的服務。模型訂閱請到「帳號與額度」登入。"] }),
  run: ["任務執行", "決定 AI 何時開工、同時做幾件事，以及要不要再審查一次。"],
  agents: ["外部工具", "讓其他 AI 工具替你交辦工作、查看進度。"],
  data: ["資料", "看板、對話與執行紀錄存放的位置。平常不需要調整。"],
  audit: ["操作紀錄", "最近的設定變更與操作，來自你、執行長與外部工具。"],
};
const tabOf = (route) => (Object.hasOwn(TABS, route.param ?? "") ? route.param : "run");

export default {
  title: (route) => route.param === "projects" ? projects.title() : TABS[tabOf(route)][0],
  load: async (route) => {
    if (route.param === "projects") return projects.load();
    if (tabOf(route) === "workspace") {
      const [user, links] = await Promise.all([get("/workspace"), get("/cortex")]);
      return { user, links };
    }
    if (viewId && tabOf(route) === "agents") {
      const user = await get("/workspace");
      if (!user.capabilities.agent_api.enabled) return { unavailable: true };
    }
    if (tabOf(route) === "data") {
      const [settings, att] = await Promise.all([get("/settings"), get("/attachments").catch(() => ({ attachments: [] }))]);
      return { settings, attachments: att };
    }
    return tabOf(route) === "audit" ? { audit: await get("/audit") } : { settings: await get("/settings") };
  },
  mount(root, route) {
    if (route.param === "projects") return projects.mount(root, route);
    const body = h("div", { class: "page-body settings-page" });
    const tab = tabOf(route);
    root.append(pageHead(...TABS[tab]), body);
    if (tab === "workspace") body.classList.add("workspace-settings");
    if (tab === "workspace") return ({ user, links }) => workspace(body, user, links);
    if (tab === "audit") {
      return ({ audit }) => body.replaceChildren(auditTable(audit));
    }
    if (tab !== "run") {
      const panel = tab === "agents" ? agentAccess() : runtimeManagement();
      const attPanel = tab === "data" ? attachmentsManagement() : null;
      body.append(panel.element, ...(attPanel ? [attPanel.element] : []));
      return ({ settings, attachments: attList, unavailable }) => {
        if (unavailable) {
          body.replaceChildren(h("a", { class: "link", href: "#/settings/workspace" }, "外部工具 API 尚未開啟，請查看工作區與能力。"));
          return;
        }
        if (!body.contains(panel.element)) body.replaceChildren(panel.element, ...(attPanel ? [attPanel.element] : []));
        panel.update(tab === "agents" ? settings.tokens : settings.runtime);
        attPanel?.update(attList);
      };
    }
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
        return h("span", { class: "muted small" }, "目前無法從網頁調整");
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
          { class: "stepper", role: "group", "aria-label": "同時執行的任務上限" },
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
              button(busy ? "儲存中…" : "儲存", { tone: "primary", disabled: busy, onclick: () => send("concurrency", "/settings/concurrency", { max_concurrency: draft }, `下次派工起，最多同時執行 ${draft} 個任務。`) }),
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
      return switchControl("派工", !s.stopped, s.stopped ? "已暫停" : "運作中", saving === "dispatch", () =>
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
        h("div", { class: "act-body" }, "之後完成的任務只經過自動檢查，會標記為「未審查」。正在審查中的任務不受影響。"),
        errors.review ? errorBlock(errors.review) : null,
        h(
          "div",
          { class: "act-buttons" },
          button(busy ? "處理中…" : "關閉審查", { tone: "danger", disabled: busy, onclick: () => send("review", "/settings/review", { enabled: false }, "獨立審查已關閉。") }),
          button("取消", { tone: "ghost", disabled: busy, onclick: () => ((confirmOff = false), (errors = { ...errors, review: null }), draw()) }),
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
      body.replaceChildren(
        h(
          "div",
          { class: "settings" },
          settingRow(
            "自動派工",
            "暫停後不再開始新的任務，進行中的工作會做完。重新啟動後仍會維持這個設定。",
            dispatchControl(s),
            errors.dispatch ? errorBlock(errors.dispatch) : null,
          ),
          settingRow(
            "同時執行的任務上限",
            "系統會在下一次派工時套用。進行中的任務會繼續執行。",
            concurrencyControl(s),
            errors.concurrency ? errorBlock(errors.concurrency) : null,
          ),
          settingRow(
            "獨立審查",
            "通過自動檢查後，再交給另一個 AI 審查。立即生效，只影響之後進入檢查的任務。",
            reviewControl(s),
            reviewConfirm(),
          ),
        ),
      );
      if (focused) body.querySelector(focused)?.focus({ preventScroll: true });
    }

    return (next) => {
      data = next;
      if (draft != null && draft === next.settings.max_concurrency) draft = null;
      draw();
    };
  },
};
