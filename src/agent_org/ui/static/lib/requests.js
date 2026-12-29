// 一件工作（需求）在各頁的共同呈現：狀態、進度、卡住時的回覆。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "./actions.js";
import { get, post } from "./api.js";
import { keepDraft } from "./composer.js";
import { cls, h, icon } from "./dom.js";
import { HOLD_LABEL, label, STATE_LABEL } from "./format.js";
import { renderMarkdown } from "./markdown.js";
import { publicText } from "./public-text.js";
import { monogram, rel, stateIcon } from "./ui.js";
import { roleName } from "./roles.js";

export const STATUS = {
  needs_you: { text: "等你回覆", dot: "st-blocked", icon: "reply" },
  running: { text: "進行中", dot: "st-claimed", icon: "gear" },
  to_review: { text: "等你驗收", dot: "st-in_review", icon: "review" },
  accepted: { text: "已完成", dot: "st-done", icon: "done" },
  cancelled: { text: "已取消", dot: "st-cancelled", icon: "cancel" },
};
export const STATUS_ORDER = ["needs_you", "to_review", "running", "accepted", "cancelled"];
const ASKS = new Set(["human_action", "role_request"]);
const NOTE_LIMIT = 500;

// 標題多半是使用者的原話，和對話頁用同一套遮蔽。
export const requestTitle = (request) => publicText(request.title) || "（沒有標題的工作）";
export const workHref = (request) => `#/work/${encodeURIComponent(request.id)}`;
export const cardHref = (card) => `#/history/${encodeURIComponent(card.id)}`;

// 成果庫滿了，要人刪檔或調高上限才會繼續。
const isFull = (card) => card.state === "in_review" && card.dispatch_hold === "artifact_quota";

export function needsPerson(card) {
  return isFull(card) || card.state === "blocked" || (card.state === "queued" && ASKS.has(card.kind) && !card.waiting_for?.length);
}

// 看板把它排在等待中，但沒有人處理就不會動，所以每一頁都顯示成需要協助。
export const shownState = (card) => (needsPerson(card) ? "blocked" : card.state);

export const unfinished = (card) => !["done", "cancelled"].includes(card.state);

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
  const cards = request.cards.filter((card) => card.state !== "cancelled").sort((a, b) => (place[a.state] ?? 4) - (place[b.state] ?? 4));
  return h("span", { class: "steps", role: "img", "aria-label": `${request.total} 個任務完成 ${request.done} 個` },
    cards.map((card) => h("i", { class: `st-${shownState(card)}` })));
}

// cards 是同一件工作的任務，用來把編號換成標題。
export function waitReason(card, cards = []) {
  if (card.waiting_for?.length) {
    const [first, ...others] = card.waiting_for.map((id) => cards.find((other) => other.id === id)?.title ?? id);
    return `等「${first}」${others.length ? `和另外 ${others.length} 個任務` : ""}完成後開始`;
  }
  if (card.dispatch_hold) return label(HOLD_LABEL, card.dispatch_hold);
  if (card.waiting_capacity) return "等 AI 帳號的額度恢復";
  return null;
}

// 一句話說明現在發生什麼事，不需要懂看板欄位。
export function nowText(request) {
  const cards = request.cards;
  if (request.status === "needs_you") {
    const count = cards.filter(needsPerson).length;
    if (cards.some(isFull)) return "成果庫滿了，等你整理";
    if (!count) return request.reply?.failed ? "這次安排沒有完成" : "執行長在等你回答";
    return count > 1 ? `${count} 個任務停下來等你` : "停下來等你回覆";
  }
  const dropped = cards.filter((card) => card.state === "cancelled").length;
  if (request.status === "to_review" && dropped) return `完成 ${request.total} 個、取消 ${dropped} 個，等你看成果`;
  if (request.status === "to_review") return request.total > 1 ? `${request.total} 個任務都完成了` : "完成了，等你看成果";
  if (request.status === "accepted") return request.total > 1 ? `${request.total} 個任務` : null;
  if (request.status === "cancelled") return cards.length > 1 ? `${cards.length} 個任務都取消了` : null;
  const active = cards.find((card) => card.state === "claimed") ?? cards.find((card) => card.state === "in_review");
  if (active?.dispatch_hold) return label(HOLD_LABEL, active.dispatch_hold);
  if (active) return `${active.role_id ? roleName(active.role_id) : "AI 員工"}${active.state === "in_review" ? "的成果正在檢查" : "正在處理"}${request.total > 1 ? `：${active.title ?? active.id}` : ""}`;
  const waiting = cards.find((card) => card.state === "queued" && !card.waiting_for?.length) ?? cards.find((card) => card.state === "queued");
  if (waiting) return waitReason(waiting, cards) ?? "排隊中，等 AI 員工接手";
  if (request.awaits_role) return "等你核准新職位，核准後就會開始";
  return cards.length ? "執行長正在安排修改" : "執行長正在安排任務";
}

export function requestRow(request, { showProject = false } = {}) {
  const at = ["to_review", "accepted", "cancelled"].includes(request.status) ? request.finished_at : request.updated_at;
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
const siblings = new Map(); // 面板留著，但取消時要列出的是最新的任務。
export function askPanel(card, { showTitle = true, cards = [], href = cardHref(card) } = {}) {
  siblings.set(card.id, cards);
  return keepPanel(`${card.id}|${card.updated_at}|${card.dispatch_hold}|${showTitle}`, () => buildPanel(card, showTitle, href));
}

function buildPanel(card, showTitle, href) {
  const head = [
    showTitle ? h("a", { class: "ask-title", href: cardHref(card) }, card.title ?? card.id) : null,
  ];
  const cancel = cancelTask(card, () => siblings.get(card.id), "不做了");
  if (isFull(card)) {
    return h("div", { class: "ask" }, head,
      h("p", { class: "ask-why" }, "成果庫滿了，這個任務的檔案還沒保存。刪掉不需要的成果或調高上限後，會自動繼續。"),
      h("div", { class: "ask-foot" }, cancel, h("a", { class: "btn btn-primary", href: "#/files?sort=size&old=1" }, "整理成果")));
  }
  if (ASKS.has(card.kind)) {
    const role = card.kind === "role_request";
    const answer = role ? null : keepDraft(h("textarea", {
      class: "note-input", rows: 2, maxlength: NOTE_LIMIT, "aria-label": `給「${card.title ?? card.id}」的回覆`, "data-key": `ask:${card.id}`,
      placeholder: "結果或回覆，會交給 AI（選填，不要填密碼）",
    }), `ask:${card.id}`);
    return h("div", { class: "ask" }, head,
      h("p", { class: "ask-why" }, card.description || (role ? "這件工作缺少合適的職位，需要你決定要不要新增。" : "這一步只有你能做。完成後回來按下方按鈕。")),
      answer,
      h("div", { class: "ask-foot" }, cancel,
        role ? h("a", { class: "btn btn-quiet", href: "#/roles" }, icon("roles", 15), "查看職位") : null,
        action({
          text: role ? "已經決定了，結案" : "我處理好了", iconName: "check", tone: "primary",
          run: async () => {
            const result = await post(`/cards/${encodeURIComponent(card.id)}/resolve`, answer ? { note: answer.value.trim() } : {});
            if (answer) answer.value = "";
            answer?.saveDraft();
            return result;
          },
          success: ({ waiting, continued }) => (waiting ? `已完成，接著開始等它的 ${waiting} 個任務。` : continued ? "已完成，執行長會接著安排。" : "已結案，謝謝。"),
        })));
  }
  const area = keepDraft(h("textarea", {
    class: "note-input", rows: 2, maxlength: NOTE_LIMIT, "aria-label": `給「${card.title ?? card.id}」的指示`, "data-key": `ask:${card.id}`,
    placeholder: card.can_accept ? "要修改就寫下怎麼改" : "接下來怎麼做？例如：改用測試環境的資料（選填）",
  }), `ask:${card.id}`);
  const error = h("div", { hidden: true });
  // 成果做完了、只是審查沒有把握時，不寫指示就再審查一次，不會重做。
  const [plain, written] = card.can_accept ? ["再審查一次", "照這樣修改"] : ["重新開始", "回覆並重新開始"];
  const send = button(plain, { tone: card.can_accept ? "quiet" : "primary", iconName: "undo", onclick: async () => {
    send.disabled = area.disabled = true;
    error.hidden = true;
    try {
      const result = await post(`/cards/${encodeURIComponent(card.id)}/unblock`, { note: area.value.trim() });
      toast(result.state === "in_review" ? "正在重新檢查成果。" : "已交代，任務會重新開始。");
      area.value = "";
      area.saveDraft();
      requestRefresh();
    } catch (failure) {
      error.replaceChildren(errorBlock(failure));
      error.hidden = false;
    } finally {
      send.disabled = area.disabled = false;
    }
  } });
  const label = send.querySelector("span");
  const name = () => (label.textContent = area.value.trim() ? written : plain);
  area.addEventListener("input", name);
  name();
  return h("div", { class: "ask" }, head,
    h("p", { class: "ask-why" }, card.blocked_reason || "沒有記錄原因，可以打開任務看最後一次執行。"),
    area, error,
    h("div", { class: "ask-foot" }, cancel, h("a", { class: "link small", href: card.can_accept ? href : cardHref(card) }, card.can_accept && href !== cardHref(card) ? "看成果" : "看執行經過"), send, card.can_accept ? passAction(card) : null));
}

// 執行長問了問題，或這次安排沒有完成：同樣就地回答，不必去找是哪一段對話。
export function replyPanel(request) {
  const { turn, failed, text } = request.reply;
  return keepPanel(`${request.id}|reply|${turn}`, () => {
    const dismiss = action({
      text: failed ? "不用了" : "不用回答", tone: "ghost",
      run: () => post("/requests/accept", { ids: [request.id] }),
      success: () => "好，這件不再提醒你。",
    });
    if (failed) {
      return h("div", { class: "ask" },
        h("p", { class: "ask-why" }, text ?? "執行長這次沒有完成，請再試一次。"),
        h("div", { class: "ask-foot" }, dismiss, h("a", { class: "link small", href: "#/chat" }, "看對話"),
          action({ text: "再試一次", iconName: "undo", tone: "primary", run: () => post("/chat/retry", { turn }), success: () => "已重新交給執行長。" })));
    }
    const area = keepDraft(h("textarea", { class: "note-input", rows: 2, maxlength: 12000, "aria-label": "回答執行長", "data-key": `reply:${request.id}`, placeholder: "你的回答" }), `reply:${request.id}:${turn}`);
    const send = action({
      text: "回答", iconName: "send", tone: "primary",
      async run() {
        if (!area.value.trim()) {
          area.focus();
          throw new Error("先寫下你的回答。");
        }
        const result = await post("/chat", { text: area.value, request: request.id });
        area.value = "";
        area.saveDraft();
        return result;
      },
      success: ({ queued }) => (queued ? "執行長正在回覆另一則訊息，你的回答排在下一個。" : "已交給執行長。"),
    });
    return h("div", { class: "ask" },
      h("div", { class: "ask-why is-talk md" }, renderMarkdown(text ?? "")),
      area, h("div", { class: "ask-foot" }, dismiss, h("a", { class: "link small", href: "#/chat" }, "看完整對話"), send));
  });
}

export function passAction(card) {
  return action({
    text: "成果沒問題，通過", iconName: "check", tone: "primary",
    run: () => post(`/cards/${encodeURIComponent(card.id)}/accept`),
    success: () => "已通過，接著做最後的檢查並套用成果。",
  });
}

// 取消是停止還沒完成的部分：已完成的成果留著，取消的任務也能再開始。
// 等這些任務完成的任務會一起取消，先列給人看。它們可能屬於別件工作，看板上才有全部。
export function cancelAction({ text, title, okText, path, body = {}, cards, others = () => [] }) {
  const affected = (known) => {
    const found = [...cards()];
    for (const one of found) found.push(...known.filter((other) => other.waiting_for?.includes(one.id) && !found.some(({ id }) => id === other.id)));
    return found.map((one) => publicText(one.title) || one.id);
  };
  return action({
    text, iconName: "cancel", tone: "ghost", floating: true,
    confirm: {
      title, okText, tone: "bad", cancelText: "先不要",
      body: () => {
        const box = h("div");
        const show = (list) => box.replaceChildren(...[
          h("p", null, list.length > 1 ? `會取消這 ${list.length} 個任務，執行中的會停下來：` : list.length ? "執行中的工作會停下來，已經存下的進度會保留。" : "執行長會停止這次安排。"),
          list.length > 1 ? h("ul", { class: "act-list" }, list.slice(0, 6).map((name) => h("li", null, name)), list.length > 6 ? h("li", null, `還有 ${list.length - 6} 個`) : null) : null,
          h("p", null, "已完成的成果不受影響，之後也可以重新開始。"),
        ].filter(Boolean));
        show(affected(others()));
        // 看完整份清單才能按下確認。
        box.ready = get("/board").then((board) => show(affected(Object.values(board.cards).flat())),
          () => box.append(h("p", null, "現在讀不到看板。如果還有其他任務在等它，也會一起取消。")));
        return box;
      },
    },
    run: () => post(path, body),
    success: ({ cancelled }) => (cancelled.length ? `已取消 ${cancelled.length} 個任務。` : "已停止安排。"),
  });
}

export function cancelTask(card, cards, text = "取消任務") {
  return cancelAction({
    text, title: `取消「${card.title ?? card.id}」？`, okText: "取消任務", path: `/cards/${encodeURIComponent(card.id)}/cancel`,
    cards: () => [card], others: cards,
  });
}

export function restoreAction(card) {
  return action({
    text: "重新開始這個任務", iconName: "undo",
    run: () => post(`/cards/${encodeURIComponent(card.id)}/unblock`),
    success: () => "任務會重新開始。",
  });
}

export async function acceptRequests(ids) {
  let accepted = 0;
  for (let i = 0; i < ids.length; i += 50) accepted += (await post("/requests/accept", { ids: ids.slice(i, i + 50) })).accepted.length;
  return accepted;
}

export function taskWho(card) {
  return h("span", { class: "task-who" }, card.role_id ? [monogram(card.role_id, { size: 22 }), roleName(card.role_id)] : null,
    h("span", { class: `task-state st-${shownState(card)}` }, stateIcon(shownState(card), 15), isFull(card) ? "等你整理" : needsPerson(card) ? "等你回覆" : STATE_LABEL[card.state]));
}
