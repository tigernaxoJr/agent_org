// 設定頁的「外部 agent」：建立與撤銷存取權杖。權杖只在建立當下顯示一次，伺服器只存雜湊。

import { action, button, errorBlock, requestRefresh } from "../lib/actions.js";
import { post } from "../lib/api.js";
import { h } from "../lib/dom.js";
import { full, relative } from "../lib/format.js";

function handover(token) {
  const specUrl = new URL("api/v1/openapi.json", location.href).href;
  return `請透過 HTTP API 操作我的 Agent Org。
先讀 ${specUrl} 了解用法，每個請求都要帶這個標頭：
Authorization: Bearer ${token}`;
}

function copyControl(text, value, tone) {
  const control = button(text, {
    tone,
    onclick: async () => {
      const label = control.querySelector("span");
      try {
        await navigator.clipboard.writeText(value);
        label.textContent = "已複製";
      } catch {
        label.textContent = "請手動選取";
      }
      setTimeout(() => (label.textContent = text), 1600);
    },
  });
  return control;
}

function tokenRow(token) {
  const used = token.last_used_at;
  return h("li", { class: "token" },
    h("div", null,
      h("div", { class: "mono token-name" }, token.name),
      h("div", { class: "setting-desc" },
        used ? ["上次使用 ", h("time", { "data-rel": used, "data-tip": full(used), tabindex: 0 }, relative(used))] : "還沒用過")),
    action({
      text: "撤銷", tone: "ghost", floating: true,
      confirm: {
        title: `撤銷 ${token.name}？`,
        body: "用這個權杖的 agent 會立刻無法存取。它已經建立的任務不受影響。",
        okText: "撤銷", tone: "bad",
      },
      run: () => post(`/tokens/${encodeURIComponent(token.name)}/revoke`),
      success: () => `已撤銷 ${token.name}。`,
    }));
}

export function agentAccess() {
  const list = h("ul", { class: "tokens", hidden: true });
  const panel = h("div", { class: "setting-extra", hidden: true });
  const open = button("建立權杖", { onclick: () => show("form") });
  const rows = new Map();
  const name = h("input", {
    class: "form-input mono", type: "text", id: "token-name", maxlength: 32, placeholder: "claude-code",
    spellcheck: "false", autocomplete: "off", autocapitalize: "none",
  });
  const problem = h("div", { "aria-live": "polite" });
  const create = h("button", { type: "submit", class: "btn btn-primary" }, h("span", null, "建立"));
  const form = h("form", { class: "token-form", onsubmit: submit },
    h("div", { class: "field" },
      h("label", { class: "field-label", for: "token-name" }, "給哪個 agent 用"),
      name,
      h("p", { class: "form-hint" }, "用小寫英文、數字和連字號。操作紀錄會用這個名稱標示。")),
    problem,
    h("div", { class: "act-buttons" }, create, button("取消", { tone: "ghost", onclick: () => show(null) })));

  function show(view, token) {
    panel.hidden = !view;
    open.hidden = Boolean(view);
    problem.replaceChildren();
    if (view === "form") {
      name.value = "";
      panel.replaceChildren(form);
      name.focus();
    } else if (view === "token") {
      const text = handover(token.token);
      panel.replaceChildren(h("div", { class: "token-new", role: "status" },
        h("strong", null, `把這段貼給 ${token.name}`),
        h("p", { class: "setting-desc" }, "權杖只會顯示這一次。離開這頁後就看不到了，遺失時撤銷再建一個就好。"),
        h("pre", { class: "token-text", tabindex: 0 }, text),
        h("div", { class: "act-buttons" },
          copyControl("複製整段", text, "primary"),
          copyControl("只複製權杖", token.token),
          button("完成", { tone: "ghost", onclick: () => show(null) }))));
      panel.querySelector(".btn-primary").focus();
    } else {
      panel.replaceChildren();
      open.focus();
    }
  }

  async function submit(event) {
    event.preventDefault();
    create.disabled = true;
    problem.replaceChildren();
    try {
      show("token", await post("/tokens", { name: name.value.trim() }));
      requestRefresh();
    } catch (error) {
      problem.replaceChildren(errorBlock(error));
      name.focus();
    } finally {
      create.disabled = false;
    }
  }

  const element = h("div", { class: "settings" },
    h("div", { class: "setting" },
      h("div", { class: "setting-text" },
        h("div", { class: "setting-title" }, "用 API 操作 Agent Org"),
        h("div", { class: "setting-desc" },
          "Claude Code、Codex 或你的腳本可以建立任務、看進度、處理卡住的任務。它們能透過任務與專案設定在這台電腦執行指令，所以只交給你信任的 agent。用法見 ",
          h("a", { class: "link", href: "api/v1/openapi.json", target: "_blank", rel: "noreferrer" }, "OpenAPI 說明"), "。")),
      h("div", { class: "setting-control" }, open),
      panel),
    list);

  return {
    element,
    update(tokens = []) {
      const names = new Set(tokens.map((token) => token.name));
      for (const key of rows.keys()) if (!names.has(key)) rows.delete(key);
      // 使用時間變了才重建那一列，確認中的撤銷不會被輪詢打斷。
      for (const token of tokens) {
        const kept = rows.get(token.name);
        const confirming = kept?.node.querySelector(".act-confirm");
        if (!kept || (kept.used !== token.last_used_at && !confirming)) rows.set(token.name, { used: token.last_used_at, node: tokenRow(token) });
      }
      list.hidden = !tokens.length;
      const nodes = tokens.map((token) => rows.get(token.name).node);
      if (nodes.some((node, i) => list.children[i] !== node) || list.children.length !== nodes.length) list.replaceChildren(...nodes);
    },
  };
}
