// 一件工作（需求）在各頁的共同呈現：狀態、進度、卡住時的回覆。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "./actions.js";
import { post } from "./api.js";
import { cls, h, icon } from "./dom.js";
import { HOLD_LABEL, STATE_LABEL } from "./format.js";
import { publicText } from "./public-text.js";
import { monogram, rel, stateIcon } from "./ui.js";
import { roleName } from "./roles.js";

export const STATUS = {
  needs_you: { text: "等你回覆", dot: "st-blocked", icon: "reply" },
  running: { text: "進行中", dot: "st-claimed", icon: "gear" },
  to_review: { text: "等你驗收", dot: "st-in_review", icon: "review" },
  accepted: { text: "已完成", dot: "st-done", icon: "done" },
};
export const STATUS_ORDER = ["needs_you", "to_review", "running", "accepted"];
const ASKS = new Set(["human_action", "role_request"]);
const NOTE_LIMIT = 500;

// 標題多半是使用者的原話，和對話頁用同一套遮蔽。
export const requestTitle = (request) => publicText(request.title) || "（沒有標題的工作）";
export const workHref = (request) => `#/work/${encodeURIComponent(request.id)}`;
export const cardHref = (card) => `#/history/${encodeURIComponent(card.id)}`;

export function needsPerson(card) {
  return card.state === "blocked" || (card.state === "queued" && ASKS.has(card.kind));
}

export function statusMark(status) {
  const { text, icon: name } = STATUS[status] ?? STATUS.running;
  return h("span", { class: cls("work-status", `is-${status}`) }, icon(name, 16), text);
}

// 同一種狀態在每一頁都是同一個圖示與底色，掃過去就知道輪到誰。
export function statusChip(status, size = 18) {
  return h("span", { class: `chip is-${status}`, "aria-hidden": "true" }, icon(STATUS[status]?.icon ?? "gear", size));
}


// 每個任務一格，填滿的就是做完的；一眼看得出還剩多少。
export function progress(request) {
  if (request.total < 2) return null;
  const place = { done: 0, in_review: 1, claimed: 2, blocked: 3, queued: 4 };
  const cards = [...request.cards].sort((a, b) => (place[a.state] ?? 4) - (place[b.state] ?? 4));
  return h("span", { class: "steps", role: "img", "aria-label": `${request.total} 個任務完成 ${request.done} 個` },
    cards.map((card) => h("i", { class: `st-${needsPerson(card) ? "blocked" : card.state}` })));
}

export function waitReason(card) {
  if (card.dispatch_hold) return HOLD_LABEL[card.dispatch_hold] ?? "暫時不會派工";
  if (card.waiting_capacity) return "等 AI 帳號的額度恢復";
  return null;
}

// 一句話說明現在發生什麼事，不需要懂看板欄位。
export function nowText(request) {
  const cards = request.cards;
  if (request.status === "needs_you") {
    const count = cards.filter(needsPerson).length;
    return count > 1 ? `${count} 個任務停下來等你` : "停下來等你回覆";
  }
  if (request.status === "to_review") return request.total > 1 ? `${request.total} 個任務都完成了` : "完成了，等你看成果";
  if (request.status === "accepted") return request.total > 1 ? `${request.total} 個任務` : null;
  const active = cards.find((card) => card.state === "claimed") ?? cards.find((card) => card.state === "in_review");
  if (active) return `${active.role_id ? roleName(active.role_id) : "AI 員工"}${active.state === "in_review" ? "的成果正在檢查" : "正在處理"}${request.total > 1 ? `：${active.title ?? active.id}` : ""}`;
  const waiting = cards.find((card) => card.state === "queued");
  if (waiting) return waitReason(waiting) ?? "排隊中，等 AI 員工接手";
  return "調度助理正在安排修改";
}

export function requestRow(request, { showProject = false } = {}) {
  const at = request.status === "to_review" || request.status === "accepted" ? request.finished_at : request.updated_at;
  return h("a", { class: cls("req", `is-${request.status}`), href: workHref(request), "data-key": `req:${request.id}` },
    statusChip(request.status),
    h("span", { class: "req-main" },
      h("strong", null, requestTitle(request)),
      h("span", null, [nowText(request), showProject && request.projects?.length ? request.projects.join("、") : null].filter(Boolean).join(" · "))),
    progress(request),
    h("span", { class: "req-time" }, rel(at ?? request.at)),
    request.status === "to_review" ? h("span", { class: "req-go" }, "看成果", icon("chevron", 14)) : h("span", { class: "req-go is-plain" }, icon("chevron", 14)));
}

// 卡住的任務就地處理：說明原因、寫下指示、繼續。不必換頁找按鈕。
// 同一次卡住只建立一個面板：其他任務有進展而重畫時，打到一半的回覆會留著。
const keepPanel = keeper();
export function askPanel(card, { showTitle = true } = {}) {
  return keepPanel(`${card.id}|${card.updated_at}|${showTitle}`, () => buildPanel(card, showTitle));
}

function buildPanel(card, showTitle) {
  const head = [
    showTitle ? h("a", { class: "ask-title", href: cardHref(card) }, card.title ?? card.id) : null,
  ];
  if (ASKS.has(card.kind)) {
    const role = card.kind === "role_request";
    return h("div", { class: "ask" }, head,
      h("p", { class: "ask-why" }, card.description || (role ? "這件工作缺少合適的職位，需要你決定要不要新增。" : "這一步只有你能做。完成後回來按下方按鈕。")),
      h("div", { class: "ask-foot" },
        role ? h("a", { class: "btn btn-quiet", href: "#/roles" }, icon("roles", 15), "查看職位") : null,
        action({
          text: role ? "已經決定了，結案" : "我處理好了", iconName: "check", tone: "primary",
          run: () => post(`/cards/${encodeURIComponent(card.id)}/resolve`),
          success: () => "已結案，謝謝。",
        })));
  }
  const area = h("textarea", {
    class: "note-input", rows: 2, maxlength: NOTE_LIMIT, "aria-label": `給「${card.title ?? card.id}」的指示`, "data-key": `ask:${card.id}`,
    placeholder: "告訴 AI 接下來怎麼做，例如：改用測試環境的資料。已經排除問題的話可以留空。",
  });
  const error = h("div", { hidden: true });
  const send = button("重新開始", { tone: "primary", iconName: "undo", onclick: async () => {
    send.disabled = area.disabled = true;
    error.hidden = true;
    try {
      const result = await post(`/cards/${encodeURIComponent(card.id)}/unblock`, { note: area.value.trim() });
      toast(result.state === "in_review" ? "正在重新檢查成果。" : "已交代，任務會重新開始。");
      area.value = "";
      requestRefresh();
    } catch (failure) {
      error.replaceChildren(errorBlock(failure));
      error.hidden = false;
    } finally {
      send.disabled = area.disabled = false;
    }
  } });
  const label = send.querySelector("span");
  area.addEventListener("input", () => (label.textContent = area.value.trim() ? "回覆並重新開始" : "重新開始"));
  return h("div", { class: "ask" }, head,
    h("p", { class: "ask-why" }, card.blocked_reason || "沒有記錄原因，可以打開任務看最後一次執行。"),
    area, error,
    h("div", { class: "ask-foot" }, h("a", { class: "link small", href: cardHref(card) }, "看執行經過"), send));
}

export async function acceptRequests(ids) {
  let accepted = 0;
  for (let i = 0; i < ids.length; i += 50) accepted += (await post("/requests/accept", { ids: ids.slice(i, i + 50) })).accepted.length;
  return accepted;
}

export function taskWho(card) {
  return h("span", { class: "task-who" }, card.role_id ? [monogram(card.role_id, { size: 22 }), roleName(card.role_id)] : null,
    h("span", { class: `task-state st-${needsPerson(card) ? "blocked" : card.state}` }, stateIcon(needsPerson(card) ? "blocked" : card.state, 15), needsPerson(card) ? "等你回覆" : STATE_LABEL[card.state]));
}
