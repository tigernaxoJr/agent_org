import { button, requestRefresh, toast } from "../lib/actions.js";
import { post } from "../lib/api.js";
import { h } from "../lib/dom.js";
import { roleName } from "../lib/roles.js";

const modes = { off: "不提供", optional: "可選", default: "預設開啟" };

function row(title, desc, control, extra) {
  return h("div", { class: "setting" },
    h("div", { class: "setting-text" }, h("div", { class: "setting-title" }, title),
      h("div", { class: "setting-desc" }, desc)),
    control && h("div", { class: "act-buttons" }, control),
    extra && h("div", { class: "setting-extra" }, extra));
}

function save(text, body, message, { path = "/workspace", tone = "quiet", done } = {}) {
  return button(text, { tone, onclick: async (event) => {
    const target = event.currentTarget;
    target.disabled = true;
    try {
      await post(path, body());
      done?.();
      toast(message);
      requestRefresh();
    } catch (error) {
      toast(error.message, "bad");
    } finally {
      target.disabled = false;
    }
  } });
}

const abilities = { cortex: "Cortex", agent_api: "外部工具 API" };

function policy(key, mode, name) {
  const select = h("select", { class: "form-input", "aria-label": (name || "新帳號") + " 的 " + abilities[key] },
    ...Object.entries(modes).map(([value, text]) => h("option", { value, selected: value === mode }, text)));
  return h("div", { class: "act-buttons" }, h("span", { class: "field-label" }, abilities[key]), select,
    save("儲存", () => ({ action: name ? "policy" : "default", key, name, mode: select.value }), "已更新能力設定。"));
}

function policies(settings, name) {
  return h("div", { class: "capability-list" },
    ...Object.keys(abilities).map((key) => policy(key, settings[key].mode, name)));
}

function input(label, type = "password", autocomplete = "off") {
  return h("input", { class: "form-input", type, placeholder: label, "aria-label": label,
    autocomplete, autocapitalize: "none", spellcheck: false });
}

function approvals(user) {
  return h("section", { class: "settings", "aria-label": "核准登入申請" },
    row("待核准申請", user.pending.length ? "核准僅開放個人工作區。" : "目前沒有待核准的申請。"),
    ...user.pending.map((u) => {
      const account = input("指定新帳號名稱", "text");
      return row("待核准 · " + (u.email || "無已驗證信箱"),
        u.issuer + " · " + u.subject + "。請核對身分，核准後套用新帳號的能力。", null,
        h("div", { class: "act-buttons" }, account,
          save("核准並建立帳號", () => ({ action: "approve", id: u.id, name: account.value.trim() }),
            "已核准，使用者可重新登入。", { tone: "primary" })));
    }));
}

function management(user) {
  const name = input("帳號，如 alice", "text");
  const password = input("初始密碼，至少 12 個字元", "password", "new-password");
  return h("section", { class: "settings", "aria-label": "使用者管理" },
    row("新帳號的能力", "只套用到之後建立的帳號。可選由本人開啟，預設開啟仍需本人授權。", policies(user.defaults)),
    row("建立使用者", "每位使用者有自己的訂閱、職位、專案與對話。", null,
      h("div", { class: "act-buttons" }, name, password,
        save("建立帳號", () => ({ action: "create", name: name.value.trim(), password: password.value }), "帳號已建立。",
          { tone: "primary", done: () => { name.value = ""; password.value = ""; } }))),
    ...user.accounts.map((u) => row(u.issuer ? [u.name, u.email, u.issuer, u.subject].filter(Boolean).join(" · ") : u.name,
      u.active ? u.problem || "變更模式會解除該能力的連線。停用帳號會中斷全部連線。" : "帳號已停用",
      policies(u.capabilities, u.name),
      [save(u.is_admin ? "解除 admin" : "設為 admin", () => ({ action: "admin", name: u.name, enabled: !u.is_admin }),
        "管理員權限已更新。"), save(u.active ? "停用帳號" : "恢復帳號", () => ({ action: "active", name: u.name, active: !u.active }),
        u.active ? "帳號已停用。" : "帳號已恢復。", { tone: u.active ? "danger" : "quiet" })])));
}

function roleLink({ role, tools }, company) {
  const token = input(company ? "企業專案授權碼" : "個人授權碼");
  const path = "/cortex";
  const connect = button(tools.length ? "重新授權" : "連接 Cortex", {
    tone: "primary", onclick: async (event) => {
      const target = event.currentTarget;
      target.disabled = true;
      try {
        const { url } = await post("/cortex/start", { role });
        location.assign(url);
      } catch (error) {
        toast(error.message, "bad");
        target.disabled = false;
      }
    },
  });
  return row(roleName(role), tools.length ? tools.join("、") : "未連接",
    [connect, tools.length ? save("中斷連線", () => ({ action: "disconnect", role }),
      "已移除本機連線，請在 Cortex 撤銷原授權。", { path }) : null],
    h("details", null, h("summary", { class: "link" }, "手動輸入授權碼"),
      h("div", { class: "act-buttons" }, token,
        save("使用授權碼", () => ({ action: "connect", role, token: token.value }), "已連接，下次執行時生效。",
          { path, done: () => { token.value = ""; } }))));
}

export function workspace(body, user, links) {
  const result = new URLSearchParams(location.hash.split("?")[1]).get("cortex");
  if (result) {
    history.replaceState(null, "", "#/settings/workspace");
    if (result === "connected") toast("已連接 Cortex，下次執行時生效。");
    else if (result === "cancelled") toast("已取消授權。");
    else toast("連接未完成。請確認 Cortex 的有效授權，撤銷未使用的授權後再試。", "bad");
  }
  const company = Boolean(user.accounts);
  const { cortex, agent_api } = user.capabilities;
  function toggle(key, state) {
    if (company || state.mode === "off") return null;
    return save(state.enabled ? "關閉並解除連線" : "開啟 " + abilities[key],
      () => ({ action: "choose", key, enabled: !state.enabled }),
      state.enabled ? (key === "cortex" ? "已關閉，請到 Cortex 撤銷原授權。" : "已關閉，舊權杖已失效。") : "已開啟。");
  }
  const old = input("目前密碼", "password", "current-password");
  const password = input("新密碼，至少 12 個字元", "password", "new-password");
  body.replaceChildren(
    h("section", { class: "settings" },
      row(user.name, company ? "企業工作區 · Superadmin" : user.pending ? "個人工作區 · Admin" : "個人工作區",
        h("a", { class: "btn btn-quiet", href: "#/accounts" }, "管理模型訂閱")),
      !company && !user.oidc && row("變更密碼", "儲存後需要重新登入。", null,
        h("div", { class: "act-buttons" }, old, password,
          save("變更密碼", () => ({ action: "password", old: old.value, password: password.value }),
            "已更新密碼。", { done: () => location.reload() })))),
    ...(user.pending ? [approvals(user)] : []),
    ...(company ? [management(user)] : []),
    h("section", { class: "settings", "aria-label": "我的能力" },
      row("Cortex", cortex.mode === "off" ? "管理員尚未提供此能力。"
        : !user.configured ? "管理員尚未設定服務網址。"
        : cortex.enabled ? "選擇職位後，前往 Cortex 確認工具與範圍。重新授權前請先在 Cortex 撤銷舊授權。"
        : "管理員已提供此能力，開啟後可為個別職位連接。",
        toggle("cortex", cortex)),
      ...(cortex.enabled && user.configured ? links.map((link) => roleLink(link, company)) : []),
      row("外部工具 API", agent_api.mode === "off" ? "管理員尚未提供此能力。"
        : agent_api.enabled ? h("a", { class: "link", href: "#/settings/agents" }, "管理外部工具權杖")
        : "讓其他 AI 工具替你交辦工作、查看進度。", toggle("agent_api", agent_api))));
}
