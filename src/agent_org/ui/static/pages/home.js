// 工作台：先交辦，再依「該你做什麼」排列。每件工作只出現在一個地方。

import { action, errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { get, post, viewId } from "../lib/api.js";
import { attachmentPicker } from "../lib/attachments.js";
import { art } from "../lib/art.js";
import { attentionItems } from "../lib/attention.js";
import { h, icon } from "../lib/dom.js";
import { keyedList } from "../lib/keyed.js";
import { acceptRequests, askPanel, needsPerson, requestRow, requestTitle, STATUS, workHref } from "../lib/requests.js";
import { rel } from "../lib/ui.js";

const DRAFT = "agent-org-home-draft" + viewId;
const RECENT = 4;
const EXAMPLES = [["edit", "幫登入頁加上忘記密碼"], ["flask", "找出測試變慢的原因並修好"], ["book", "整理 README，讓新人看得懂"]];

function draft(value) {
  try {
    if (value === undefined) return sessionStorage.getItem(DRAFT) ?? "";
    sessionStorage.setItem(DRAFT, value);
  } catch {
    // 沒有儲存空間時只是不保留草稿。
  }
  return "";
}

function group(status, title, hint, extra) {
  const count = h("span", { class: "group-count" });
  const list = h("div", { class: "group-list" });
  const root = h("section", { class: "group", hidden: true },
    h("header", { class: `group-head is-${status}` }, icon(STATUS[status]?.icon ?? "key", 18), h("h2", null, title), count, h("p", null, hint), extra), list);
  return { root, count, list, draw: keyedList(list) };
}

function needsItem(request) {
  const cards = request.cards.filter(needsPerson);
  const single = request.total === 1;
  return h("article", { class: "need" },
    h("header", { class: "need-head" },
      h("a", { class: "need-title", href: workHref(request) }, requestTitle(request)),
      h("span", { class: "req-time" }, rel(request.updated_at ?? request.at))),
    cards.map((card) => askPanel(card, { showTitle: !single, cards: request.cards, href: workHref(request) })));
}

export default {
  title: () => "工作台",
  async load() {
    const [requests, guide, board, roles, providers, library] = await Promise.all([
      get("/requests"), get("/onboarding").catch(() => null), get("/board").catch(() => null), get("/roles").catch(() => null), get("/providers").catch(() => null),
      get("/library").catch(() => null),
    ]);
    return {
      requests: requests.requests,
      setup: guide?.steps.some((step) => !step.done && step.id !== "chat") ?? false,
      stopped: Boolean(board?.stopped),
      // 任務本身的問題已經列在工作裡，這裡只補帳號與職位。
      issues: attentionItems({ board: null, roles, providers, library }),
    };
  },
  mount(view) {
    const area = h("textarea", {
      class: "composer-input", rows: 2, maxlength: 12000, "aria-label": "交辦新工作", "data-key": "home:input",
      placeholder: "用平常說話的方式描述，例如「幫登入頁加上忘記密碼」",
    });
    area.value = draft();
    const send = h("button", { type: "submit", class: "btn btn-primary home-send" }, icon("send", 15), h("span", null, "交辦"));
    const feedback = h("div", { hidden: true });
    const examples = h("div", { class: "examples", hidden: true }, h("span", null, "試試看"), EXAMPLES.map(([name, text]) => h("button", { type: "button", onclick: () => {
      area.value = text;
      changed();
      area.focus();
    } }, icon(name, 15), text)));
    const picker = attachmentPicker({
      onError: (error) => {
        feedback.replaceChildren(errorBlock(error));
        feedback.hidden = false;
      },
    });
    const form = h("form", { class: "composer home-composer", onsubmit: submit }, picker.bar, area, picker.input,
      h("div", { class: "composer-tools" }, picker.button, h("span", { class: "home-note" }, "執行長會拆成任務，交給合適的 AI 員工"), send));
    form.addEventListener("click", (event) => event.target === form && area.focus());
    let sending = false;

    function changed() {
      draft(area.value);
      area.style.setProperty("height", "auto");
      area.style.setProperty("height", `${Math.min(area.scrollHeight, 220)}px`);
      send.disabled = sending || !area.value.trim();
    }

    async function submit(event) {
      event.preventDefault();
      if (sending || !area.value.trim()) return;
      sending = true;
      changed();
      feedback.hidden = true;
      try {
        const attachmentIds = picker.ids();
        await post("/chat", {
          text: area.value,
          ...(attachmentIds.length ? { attachment_ids: attachmentIds } : {}),
        });
        area.value = "";
        picker.clear();
        draft("");
        location.hash = "/chat";
      } catch (error) {
        feedback.replaceChildren(errorBlock(error), error.status === 409 ? h("a", { class: "link small", href: "#/chat" }, "到對話看目前的回覆") : "");
        feedback.hidden = false;
      } finally {
        sending = false;
        changed();
      }
    }

    area.addEventListener("input", changed);
    area.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      form.requestSubmit();
    });

    const paused = h("div", { class: "banner tone-warn", hidden: true }, icon("alert", 16),
      h("span", null, "目前暫停派工：進行中的任務會做完，但不會開始新的任務。"),
      action({ text: "恢復派工", run: () => post("/dispatch", { enabled: true }), success: () => "已恢復派工。" }));
    const setup = h("div", { class: "banner tone-info", hidden: true }, icon("key", 16),
      h("span", null, "還差一點就能開始：登入 AI 帳號並建立專案。"), h("a", { class: "btn btn-quiet", href: "#/chat" }, "繼續設定"));

    let reviewIds = [];
    const all = h("button", { type: "button", class: "btn btn-ghost group-all", onclick: async () => {
      all.disabled = true;
      try {
        toast(`已接受 ${await acceptRequests(reviewIds)} 件工作。`);
        requestRefresh();
      } catch (error) {
        toast(error.message, "bad");
      } finally {
        all.disabled = false;
      }
    } }, "全部接受");
    const needs = group("needs_you", "等你回覆", "回答之後，AI 就會接著做");
    const issues = group("issues", "帳號與職位", "處理後才能正常派工");
    const review = group("to_review", "等你驗收", "看看成果，接受或要求修改", all);
    const running = group("running", "進行中", "不用等在這裡，需要你時會列在最上面");
    const recent = group("accepted", "最近完成", null, h("a", { class: "link small group-all", href: "#/work?status=accepted" }, "全部"));
    const clear = h("div", { class: "home-clear", hidden: true });
    let clearKey;

    view.append(h("div", { class: "home" },
      h("header", { class: "home-head" }, h("h1", null, "今天要完成什麼？")),
      form, feedback, examples, setup, paused,
      needs.root, issues.root, review.root, running.root, clear, recent.root));
    requestAnimationFrame(changed);

    function show(section, items, id, render, total = items.length) {
      section.root.hidden = !items.length;
      section.count.textContent = String(total);
      section.draw(items, id, render);
    }

    return (data) => {
      const by = (status) => data.requests.filter((request) => request.status === status);
      const showProject = new Set(data.requests.flatMap((request) => request.projects ?? [])).size > 1;
      const row = (request) => requestRow(request, { showProject });
      const byId = (request) => request.id;
      // 第一次使用先完成設定，不讓人對著不能用的輸入框。
      if (data.setup && !data.requests.length) return location.replace("#/chat");
      const [asking, reviewing, active, done] = ["needs_you", "to_review", "running", "accepted"].map(by);
      reviewIds = reviewing.map(byId);
      all.hidden = reviewing.length < 2;
      setup.hidden = !data.setup;
      paused.hidden = !data.stopped;
      examples.hidden = data.setup || data.requests.length > 0;
      show(needs, asking, byId, needsItem);
      show(issues, data.setup ? [] : data.issues, (item) => item.key, (item) => h("a", { class: "req", href: item.href, "data-key": item.key },
        h("span", { class: `chip is-${item.tone === "bad" ? "needs_you" : "to_review"}` }, icon(item.page === "roles" ? "roles" : "key", 18)),
        h("span", { class: "req-main" }, h("strong", null, item.title), h("span", null, item.detail)),
        h("span", { class: "req-go" }, item.action, icon("chevron", 14))));
      show(review, reviewing, byId, row);
      show(running, active, byId, row);
      show(recent, done.slice(0, RECENT), byId, row, done.length);
      // 沒有事情要做時說清楚現況，不留一片空白。
      const state = asking.length || reviewing.length || active.length ? null : data.requests.length ? "clear" : "new";
      clear.hidden = !state;
      if (state !== clearKey) {
        clearKey = state;
        if (state === "clear") clear.replaceChildren(art("clear"), h("h2", null, "都處理完了"), h("p", null, "沒有等你的事，也沒有進行中的工作。"));
        if (state === "new") clear.replaceChildren(art("assign"), h("h2", null, "交辦第一件工作"), h("ol", { class: "how" },
          [["edit", "你說需求", "不用寫規格，一句話也可以"], ["roles", "AI 員工執行", "拆成任務、各自完成並檢查"], ["review", "你驗收成果", "接受，或直接說哪裡要改"]].map(([name, title, note]) =>
            h("li", null, h("span", { class: "chip is-brand" }, icon(name, 20)), h("strong", null, title), h("span", null, note)))));
      }
      document.title = `${asking.length + reviewing.length ? `(${asking.length + reviewing.length}) ` : ""}工作台 · Agent Org`;
    };
  },
};
