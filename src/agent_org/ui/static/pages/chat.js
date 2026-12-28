// 對話：與執行長交代工作。首次使用時先帶使用者完成登入與登記專案。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post, viewId } from "../lib/api.js";
import { attachmentChips } from "../lib/attachments.js";
import { composer, readDraft, saveDraft } from "../lib/composer.js";
import { cls, h, icon } from "../lib/dom.js";
import { full, STATES, STATE_LABEL } from "../lib/format.js";
import { maskedText, renderMarkdown } from "../lib/markdown.js";
import { publicText } from "../lib/public-text.js";
import { cancelAction, shownState, unfinished } from "../lib/requests.js";
import { monogram, stateIcon } from "../lib/ui.js";
import { installControl, loginControl } from "./accounts.js";
import { projectForm, projectList } from "./projects.js";
import { roleName } from "../lib/roles.js";

const PROVIDER_LABELS = { codex: "Codex", claude: "Claude", agy: "Antigravity" };
const PROVIDER_NOTES = { codex: "OpenAI", claude: "Anthropic 的 Claude Code", agy: "Google" };
const NO_REPLY = "這輪已停止或沒有完成";
const STARTERS = ["盤點目前的工作，建議下一步", "我有一個新功能想做，先幫我拆成任務", "哪些任務卡住了？原因是什麼？"];
const NEAR_BOTTOM = 32;
const PAGE_TURNS = 50;
const SIDE_CARDS = 8;
const FAR_FROM_BOTTOM = 160;

function providersFrom(data) {
  const names = new Set([
    ...Object.keys(data?.available_models ?? {}),
    ...(data?.profiles ?? []).map((row) => row.provider),
    ...(data?.adapters ?? []).map((row) => row.provider),
  ]);
  return Object.keys(PROVIDER_LABELS).filter((name) => names.has(name));
}

function modelLabel(route) {
  return [route?.model, route?.effort ? `effort ${route.effort}` : null].filter(Boolean).join(" · ");
}

function cardLink(card) {
  const state = STATES.includes(card.state) ? shownState(card) : "queued";
  return h("a", { class: "work", href: "#/history/" + encodeURIComponent(card.id) },
    stateIcon(state),
    h("span", { class: "work-title" }, publicText(card.title) || publicText(card.id)),
    h("span", { class: "work-meta" }, h("span", { class: "mono" }, publicText(card.id)), STATES.includes(card.state) ? STATE_LABEL[state] : "未知"),
  );
}

const dayFormat = new Intl.DateTimeFormat("zh-TW", { month: "long", day: "numeric", weekday: "short" });
const timeFormat = new Intl.DateTimeFormat("zh-TW", { hour: "2-digit", minute: "2-digit", hour12: false });

function dayLabel(at) {
  const day = new Date(at * 1000);
  const today = new Date();
  if (day.toDateString() === today.toDateString()) return "今天";
  today.setDate(today.getDate() - 1);
  return day.toDateString() === today.toDateString() ? "昨天" : dayFormat.format(day);
}

// ---------- 首次使用 ----------

function onboarding() {
  const list = projectList();
  let projects = [];
  const form = projectForm((project) => {
    projects = [...projects.filter((item) => item.id !== project.id), project];
    list.update(projects);
  }, { create: true, guided: true });
  const login = h("div", { class: "guide-body" });
  const registered = h("div", { class: "guide-registered" }, list.root);
  const bodies = {
    login,
    project: h("div", { class: "guide-body" },
      h("p", null, "建立空白專案，系統會啟用本機版本控制。AI 員工會在獨立的工作目錄處理任務。"),
      form,
      h("a", { class: "link", href: "#/settings/projects?import=1" }, "匯入現有專案")),
    chat: h("div", { class: "guide-body" },
      h("p", null, "告訴執行長你想達成什麼，它會拆成任務並派給合適的職位。"),
      h("a", { class: "btn btn-primary guide-start", href: "#/chat" }, "開始對話")),
  };
  const titles = { login: "登入 AI 帳號", project: "建立專案", chat: "開始對話" };
  const steps = new Map(Object.keys(titles).map((id, index) => {
    const mark = h("span", { class: "guide-mark" });
    const note = h("span", { class: "sr-only" });
    const node = h("li", { class: "guide-step" }, mark, h("div", { class: "guide-main" }, h("h2", null, titles[id], note), bodies[id]));
    return [id, { node, mark, note, index }];
  }));
  steps.get("project").node.querySelector(".guide-main").append(registered);
  const done = h("p", { class: "guide-done" }, "三個步驟都完成了。", h("a", { class: "link", href: "#/chat" }, "回到對話"));
  const root = h("section", { class: "guide", hidden: true },
    h("h1", null, "三個步驟開始使用"),
    h("p", { class: "guide-lead" }, "設定一次就好，之後只要交代工作。"),
    h("ol", { class: "guide-steps" }, [...steps.values()].map(({ node }) => node)),
    done,
  );
  let providerKey;
  return {
    root,
    // 回傳是否要顯示引導、蓋過對話。
    update(data, showCompleted) {
      const current = data.steps.find((step) => !step.done)?.id;
      for (const step of data.steps) {
        const entry = steps.get(step.id);
        if (!entry) continue;
        const state = step.done ? "is-done" : step.id === current ? "is-current" : "is-next";
        if (entry.node.dataset.state === state) continue;
        entry.node.dataset.state = state;
        entry.node.className = cls("guide-step", state);
        if (state === "is-current") entry.node.setAttribute("aria-current", "step");
        else entry.node.removeAttribute("aria-current");
        entry.mark.replaceChildren(step.done ? icon("check", 14) : String(entry.index + 1));
        entry.note.textContent = step.done ? "（已完成）" : "";
        bodies[step.id].hidden = state !== "is-current";
      }
      const names = data.providers.length ? data.providers : ["codex"];
      const key = JSON.stringify([names, data.missing]);
      if (current === "login" && providerKey !== key) {
        providerKey = key;
        login.replaceChildren(
          h("p", null, names.every((name) => data.missing.includes(name))
            ? "這台電腦還沒有 AI 工具。先安裝你有帳號的那一個，再登入；一個就夠了。"
            : "選擇要登入的 AI 服務，再依畫面指示完成登入。登入後會自動進到下一步。"),
          h("div", { class: "guide-providers" }, names.map((name) => h("div", { class: "guide-provider" },
            h("div", null, h("strong", null, PROVIDER_LABELS[name]), h("span", null, PROVIDER_NOTES[name])),
            data.missing.includes(name) ? installControl(name, false) : loginControl(name, "default", "unknown", PROVIDER_LABELS[name]),
          ))),
        );
      }
      projects = data.projects;
      list.update(projects);
      registered.hidden = !projects.length || current === "login";
      done.hidden = Boolean(current);
      const visible = current === "login" || current === "project" || showCompleted;
      root.hidden = !visible;
      return visible;
    },
  };
}

// ---------- 訊息 ----------

function copyButton(getText) {
  const label = h("span", null, "複製");
  return h("button", {
    type: "button", class: "msg-tool", "aria-label": "複製這則回覆",
    onclick: async () => {
      try {
        await navigator.clipboard.writeText(getText());
        label.textContent = "已複製";
      } catch {
        label.textContent = "請手動選取";
      }
      setTimeout(() => (label.textContent = "複製"), 1600);
    },
  }, icon("copy", 13), label);
}

function userRow(message, onRestore, onRetry) {
  const mark = icon("alert", 14);
  const note = h("span", null);
  const retry = h("button", { type: "button", class: "msg-tool", onclick: () => onRetry(message.turn) }, icon("undo", 13), h("span", null, "再試一次"));
  const restore = h("button", { type: "button", class: "msg-tool", onclick: () => onRestore(message.text, message.attachments ?? []) }, icon("edit", 13), h("span", null, "放回輸入框修改"));
  const opened = h("div", { class: "msg-opened" });
  const failed = h("div", { class: "msg-failed", hidden: true, role: "status" }, mark, note, retry, restore);
  let cardKey;
  return {
    root: h("article", { class: "msg is-user", "aria-label": message.author ?? "你" },
      h("p", { class: "msg-bubble" }, publicText(message.text)),
      attachmentChips(message.attachments),
      failed, opened,
      h("div", { class: "msg-foot" },
        message.author ? h("span", { class: "msg-author" }, h("span", { class: "mono" }, message.author), " 透過 API 送出") : null,
        h("time", { datetime: new Date(message.at * 1000).toISOString(), "data-tip": full(message.at) }, timeFormat.format(message.at * 1000))),
    ),
    update() {},
    // reason 為 null 表示這輪有回覆或仍在進行。
    // 有原因的是失敗，用錯誤色標示；自己停止的不是。
    setFailed(reason, canRestore, isError, value, isLast) {
      failed.hidden = !reason;
      failed.classList.toggle("is-error", isError);
      restore.hidden = !canRestore;
      retry.hidden = !isLast;
      // 停下來之前已經開的任務不會自己停，讓人就地一起取消。
      const cards = reason && value.request ? value.cards.filter((card) => unfinished(card)) : [];
      const key = cards.map((card) => card.id).join();
      if (key !== cardKey) {
        cardKey = key;
        opened.replaceChildren(cards.length ? cancelAction({
          text: `已開的 ${cards.length} 個任務仍會執行，全部取消`, title: "取消已開的任務？", okText: "取消任務",
          path: "/requests/cancel", body: { id: value.request }, cards: () => cards,
        }) : "");
      }
      if (reason && note.textContent !== reason) note.textContent = reason;
    },
  };
}

// 串流到一半的內容：藏起還沒寫完的符號與表格列，補上未閉合的粗體與程式碼，畫面才不會閃過原始標記。
function settle(text) {
  let value = text
    .replace(/(^|\n)\|[^\n]*(?:\n[|:\- ]*)?$/, "$1")
    .replace(/(^|\n) *(?:#{1,6}|[-*+>]|\d{1,3}[.)]?|`{1,2}) *$/, "$1");
  const line = value.slice(value.lastIndexOf("\n") + 1);
  if (line.trimStart().startsWith("```")) return value;
  for (const mark of ["`", "**"]) {
    if (line.split(mark).length % 2) continue;
    value = line.endsWith(mark) ? value.slice(0, -mark.length) : value + mark;
    break;
  }
  return value;
}

function assistantRow(message, pending = false) {
  const body = h("div", { class: "md" });
  const cards = h("div", { class: "works", hidden: true });
  const route = h("span", { class: "msg-route" });
  const time = h("time", { datetime: new Date(message.at * 1000).toISOString(), "data-tip": full(message.at) }, timeFormat.format(message.at * 1000));
  let latest = message;
  const copy = copyButton(() => maskedText(latest.text));
  const partial = message.partial ? h("span", { class: "msg-partial" }, "未完成") : null;
  const foot = h("div", { class: "msg-foot" }, partial, route, time, copy);
  const waiting = pending
    ? h("div", { class: "msg-waiting", role: "status" }, h("span", { class: "live-dot" }), "正在準備回覆", h("span", { class: "mono", "data-started": Math.round(message.at) }, "0s"))
    : null;
  const root = h("article", { class: cls("msg", pending && "is-streaming"), "aria-label": "執行長" }, waiting, body, cards, foot);
  let textKey;
  let cardKey;
  const update = (value) => {
    latest = value;
    const routeText = value.provider ? [value.provider, modelLabel(value), value.profile].filter(Boolean).join(" · ") : "";
    if (route.textContent !== routeText) route.textContent = routeText;
    if (value.text !== textKey) {
      textKey = value.text;
      body.replaceChildren(renderMarkdown(pending ? settle(value.text) : value.text));
    }
    body.hidden = !body.childElementCount;
    if (waiting) waiting.hidden = !body.hidden;
    copy.hidden = time.hidden = pending;
    const nextCards = JSON.stringify([value.cards, value.request]);
    if (nextCards !== cardKey) {
      cardKey = nextCards;
      cards.replaceChildren(...value.cards.filter((card) => card.id).map(cardLink));
      cards.hidden = !cards.childElementCount;
      if (value.request && !cards.hidden) cards.append(h("a", { class: "work-all", href: `#/work/${encodeURIComponent(value.request)}` }, "看這件工作的進度與成果", icon("chevron", 14)));
    }
  };
  update(message);
  return { root, update };
}

// 只載入最近的對話，按「顯示更早的訊息」再往前。離開頁面後回到預設。
let turnLimit = PAGE_TURNS;

export default {
  title: () => "對話",
  updateOnPoll: true,
  async load() {
    const [guide, projects, providerData, board, history, roles] = await Promise.all([
      get("/onboarding"),
      get("/projects"),
      get("/providers").catch(() => null),
      get("/board").catch(() => null),
      get(`/chat?limit=${turnLimit}`),
      get("/roles").catch(() => []),
    ]);
    const orchestrator = roles.find((role) => role.id === "orchestrator");
    const available = providersFrom(providerData);
    const allowed = orchestrator?.routing?.allowed_cli;
    // Offer only CLIs the orchestrator may use that are also installed or logged in.
    const providers = allowed ? allowed.filter((name) => !providerData || available.includes(name)) : available;
    const drafts = roles.filter((role) => role.status === "draft");
    // 第一次使用時電腦上可能還沒有 AI 工具，要先安裝才能登入。
    const missing = (providerData?.adapters ?? []).filter((row) => row.capability === "version" && !row.cli_version).map((row) => row.provider);
    return { steps: guide.steps, projects, providers, missing, orchestrator, drafts, board, history };
  },
  mount(view, route) {
    const guide = onboarding();
    const messages = h("div", { class: "chat-scroll", role: "region", "aria-label": "對話紀錄", tabindex: 0 });
    const column = h("div", { class: "chat-column" });
    const welcome = h("div", { class: "welcome" },
      monogram("orchestrator", { size: 44 }),
      h("h2", null, "今天要完成什麼？"),
      h("p", null, "用平常說話的方式描述就好，例如「幫登入頁加上忘記密碼」。執行長會安排其餘的事。"),
      h("ol", { class: "flow" }, [["你說需求", "不用寫規格"], ["AI 分工執行", "拆成任務，交給合適的職位"], ["檢查後交付", "通過檢查才算完成"]].map(([title, note], i) =>
        h("li", null, h("span", { class: "flow-mark" }, String(i + 1)), h("strong", null, title), h("span", null, note)))),
      h("div", { class: "starters" }, STARTERS.map((text) => h("button", { type: "button", class: "starter", onclick: () => box.fill(text) }, text, icon("arrow", 15)))),
    );
    const earlier = h("div", { class: "chat-earlier", hidden: true }, button("顯示更早的訊息", {
      tone: "ghost",
      onclick: () => {
        turnLimit += 100;
        requestRefresh();
      },
    }));
    column.append(welcome, earlier);
    messages.append(column);
    const latestButton = h("button", { type: "button", class: "to-latest", hidden: true, onclick: () => scrollToEnd(true) }, icon("down", 15), "跳到最新");

    const box = composer({
      key: "chat", label: "訊息", placeholder: "描述你想完成的事", onChange: () => controls(), onError: (error) => setFeedback(error),
    });
    const { area, picker } = box;
    area.setAttribute("aria-describedby", "chat-keyboard");
    const provider = h("select", { class: "composer-select", "aria-label": "使用的服務" }, h("option", { value: "" }, "自動選擇"));
    const routePreview = h("span", { class: "composer-route", "aria-live": "polite" });
    const send = h("button", { type: "submit", class: "composer-send", "aria-label": "送出", "data-tip": "送出（Enter）", disabled: true }, icon("send", 18));
    const stop = h("button", { type: "button", class: "composer-send is-stop", "aria-label": "停止這輪回覆", "data-tip": "停止這輪回覆", onclick: stopTurn }, icon("stop", 15));
    const feedback = h("div", { class: "chat-feedback", hidden: true });
    const draftBar = h("div", { class: "drafts-bar", role: "region", "aria-label": "待核准職位草稿", hidden: true });
    const keepDraft = keeper();
    const create = h("fieldset", { class: "chat-new", hidden: true },
      action({
        text: "開新對話", iconName: "plus", tone: "ghost",
        floating: true,
        confirm: { title: "開啟新對話？", body: "下一則訊息會開啟新的工作階段，並帶入近期對話摘要。", okText: "開新對話" },
        async run() {
          try {
            return await post("/chat/new");
          } catch (error) {
            requestRefresh();
            throw error;
          }
        },
        success: () => "下一則訊息將開啟新對話。",
      }),
    );
    const form = h("form", { class: "composer", onsubmit: sendMessage },
      picker.bar,
      area,
      picker.input,
      h("div", { class: "composer-tools" },
        picker.button, provider, routePreview,
        h("span", { class: "composer-keys", id: "chat-keyboard" }, "Shift + Enter 換行"),
        stop, send,
      ),
    );
    picker.accept(form);
    form.addEventListener("click", (event) => {
      if (event.target === form) area.focus();
    });
    const waiting = h("div", { class: "msg-queue", "aria-label": "排隊中的訊息" });

    const status = h("span", { class: "chat-status", role: "status" });
    const sideCards = h("div", { class: "works is-plain" });
    const side = h("aside", { class: "chat-side", id: "chat-side", "aria-labelledby": "chat-side-title" },
      h("header", null, h("h2", { id: "chat-side-title" }, "未完成的任務"), h("a", { class: "link small", href: "#/board" }, "查看看板")),
      sideCards,
    );
    const sideToggle = h("button", { type: "button", class: "btn btn-ghost chat-side-toggle", "aria-label": "未完成的任務", "aria-expanded": "false", "aria-controls": "chat-side", onclick: () => toggleSide() },
      icon("panel", 16), h("span", null, "未完成的任務"));
    const layout = h("div", { class: "chat", hidden: true },
      h("header", { class: "chat-bar" }, h("h1", null, "執行長"), status, h("div", { class: "chat-bar-tools" }, create, sideToggle)),
      h("section", { class: "chat-main", "aria-label": "與執行長對話" },
        messages,
        h("div", { class: "chat-dock" }, latestButton, feedback, draftBar, form)),
      side,
    );
    view.append(guide.root, layout);

    const rows = new Map();
    const days = new Map();
    const stoppedTurns = new Set();
    let data;
    let history = [];
    let queue = [];
    let queueKey;
    let stream = null;
    let busy = false;
    let sending = false;
    let stopping = false;
    let disposed = false;
    let follow = true;
    let sideKey;
    let providerKey;
    let draftKey;

    function toggleSide(next = !side.classList.contains("is-open")) {
      side.classList.toggle("is-open", next);
      sideToggle.setAttribute("aria-expanded", String(next));
    }
    layout.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && side.classList.contains("is-open")) {
        toggleSide(false);
        sideToggle.focus();
      }
    });
    messages.addEventListener("pointerdown", () => toggleSide(false));

    // ---- 捲動：只有使用者停在底部時才跟著新內容走 ----

    const distance = () => messages.scrollHeight - messages.clientHeight - messages.scrollTop;

    function scrollToEnd(smooth = false) {
      follow = true;
      messages.scrollTo({ top: messages.scrollHeight, behavior: smooth ? "smooth" : "instant" });
      latestButton.hidden = true;
    }

    function keepPlace(change) {
      const first = history[0]?.turn;
      const gap = distance();
      change();
      // 上方多出更早的訊息時，正在看的那一則要留在原位。
      if (!follow && history[0]?.turn < first) messages.scrollTop = messages.scrollHeight - messages.clientHeight - gap;
      if (follow && !layout.hidden && history.length) messages.scrollTop = messages.scrollHeight;
      latestButton.hidden = follow || distance() < FAR_FROM_BOTTOM;
    }

    let lastTop = 0;
    messages.addEventListener("scroll", () => {
      const gap = distance();
      // 往上捲就停止跟隨；回到底部才恢復。內容變長造成的距離不算。
      if (messages.scrollTop < lastTop - 1 && gap > NEAR_BOTTOM) follow = false;
      else if (gap <= NEAR_BOTTOM) follow = true;
      lastTop = messages.scrollTop;
      layout.classList.toggle("is-scrolled", lastTop > 4);
      latestButton.hidden = follow || gap < FAR_FROM_BOTTOM;
    }, { passive: true });
    const resize = new ResizeObserver(() => {
      if (follow && history.length) messages.scrollTop = messages.scrollHeight;
    });
    resize.observe(messages);

    // ---- 輸入區 ----

    function setFeedback(error) {
      feedback.hidden = !error;
      feedback.replaceChildren(...(error ? [errorBlock(error)] : []));
    }

    function controls() {
      create.hidden = !history.length;
      create.disabled = busy || sending;
      area.disabled = provider.disabled = sending;
      // 回覆中也能先寫下一則，送出後會排隊。
      send.hidden = busy && !box.text;
      send.disabled = sending || !box.ready;
      send.dataset.tip = busy ? "排在這輪之後（Enter）" : "送出（Enter）";
      stop.hidden = !busy;
      stop.disabled = stopping;
      const label = stopping ? "停止中" : busy ? "回覆中" : sending ? "送出中" : "待命";
      if (status.textContent !== label) status.replaceChildren(h("span", { class: busy || sending ? "live-dot" : "dot st-idle" }), label);
      drawFailures();
    }

    function drawQueue() {
      const key = JSON.stringify(queue);
      if (key === queueKey) return;
      queueKey = key;
      waiting.replaceChildren(...queue.map((item) => h("article", { class: "msg is-user is-queued", "aria-label": "排隊中的訊息" },
        h("p", { class: "msg-bubble" }, publicText(item.text)),
        attachmentChips(item.attachments),
        h("div", { class: "msg-foot" }, h("span", null, "排隊中，這輪回覆完就送出"),
          h("button", { type: "button", class: "msg-tool", onclick: () => takeBack(item) }, icon("undo", 13), h("span", null, "收回"))))));
    }

    async function takeBack(item) {
      try {
        await post("/chat/unqueue", { id: item.id });
        // 輸入框已經有別的內容時不蓋掉，接在後面。
        const join = (text) => [text, item.text].filter(Boolean).join("\n\n");
        if (!area.isConnected) { // 等待時已經換頁，下次開啟對話時要在。
          const draft = readDraft("chat");
          saveDraft("chat", { text: join(draft.text), files: [...(draft.files ?? []), ...(item.attachments ?? [])] });
          return;
        }
        queue = queue.filter((other) => other.id !== item.id);
        box.fill(join(area.value), item.attachments);
        drawQueue();
      } catch (error) {
        setFeedback(error);
        requestRefresh();
      }
    }

    let retrying = false;
    async function retry(turn) {
      if (retrying) return;
      retrying = true;
      try {
        setFeedback(null);
        const { queued } = await post("/chat/retry", { turn });
        if (queued) toast("排在下一則送出。");
        scrollToEnd();
      } catch (error) {
        setFeedback(error);
      } finally {
        retrying = false;
        requestRefresh();
      }
    }

    // ---- 訊息 ----

    function drawFailures() {
      for (const [index, message] of history.entries()) {
        const row = rows.get(message.turn);
        if (!row?.setFailed) continue;
        const reply = history[index + 1];
        const isLast = !history.slice(index + 1).some((later) => later.role === "user");
        const unanswered = !(isLast && (busy || sending)) && (reply?.role !== "orchestrator" || reply.partial);
        row.setFailed(unanswered ? message.error ?? (stoppedTurns.has(message.turn) ? "已停止" : NO_REPLY) : null, !area.value.trim(), Boolean(message.error),
          message, isLast);
      }
    }

    function drawHistory() {
      const pendingUser = stream?.turn;
      const visible = pendingUser == null ? history : history.filter((message) => message.turn <= pendingUser);
      const turns = new Set(visible.map((message) => message.turn));
      // 前面多出更早的訊息時整段重排，其餘情況只在尾端增加。
      const oldest = rows.keys().next().value;
      if (visible[0]?.turn < oldest) {
        turns.clear();
        for (const node of days.values()) node.remove();
        days.clear();
        stream?.row.root.remove();
      }
      for (const [turn, row] of rows) {
        if (turns.has(turn)) continue;
        row.root.remove();
        rows.delete(turn);
      }
      const seen = new Set();
      for (const message of visible) {
        const day = new Date(message.at * 1000).toDateString();
        const value = message.turn === pendingUser ? { ...message, cards: [] } : message;
        const row = rows.get(message.turn);
        if (!seen.has(day)) {
          seen.add(day);
          if (!days.has(day)) days.set(day, h("div", { class: "day" }, h("span", null)));
          const node = days.get(day);
          const label = dayLabel(message.at);
          if (node.firstChild.textContent !== label) node.firstChild.textContent = label;
          if (row ? node.nextElementSibling !== row.root : !node.isConnected) row ? column.insertBefore(node, row.root) : column.append(node);
        }
        if (row) row.update(value);
        else {
          const next = message.role === "user" ? userRow(value, box.fill, retry) : assistantRow(value);
          rows.set(message.turn, next);
          column.append(next.root);
        }
      }
      for (const [day, node] of days) {
        if (seen.has(day)) continue;
        node.remove();
        days.delete(day);
      }
      welcome.hidden = Boolean(history.length);
      if (stream && !stream.row.root.isConnected) column.append(stream.row.root);
      if (column.lastElementChild !== waiting) column.append(waiting);
    }

    function disconnect() {
      stream?.source.close();
      cancelAnimationFrame(stream?.frame);
      stream?.row.root.remove();
      stream = null;
    }

    function connect(user, selectedRoute) {
      if (stream?.turn === user.turn) return;
      disconnect();
      const source = new EventSource("api/chat/stream?turn=" + user.turn + (viewId ? "&view=" + viewId : ""));
      const value = { ...selectedRoute, role: "orchestrator", at: user.at, text: "", cards: user.cards };
      const row = assistantRow(value, true);
      const active = { turn: user.turn, source, row, interrupted: false, frame: null };
      stream = active;
      let replay = "";
      let cost = 0;
      let painted = 0;

      // 每一格畫面最多重畫一次；內容很長時再放慢，讓捲動保持順暢。
      const paint = () => {
        active.frame ??= requestAnimationFrame(function draw(now) {
          if (stream !== active) return;
          if (now - painted < cost * 6) {
            active.frame = requestAnimationFrame(draw);
            return;
          }
          active.frame = null;
          painted = now;
          const from = performance.now();
          keepPlace(() => row.update(value));
          cost = performance.now() - from;
        });
      };

      source.addEventListener("open", () => {
        if (stream !== active) return;
        replay = "";
        if (active.interrupted) setFeedback(null);
        active.interrupted = false;
      });
      source.addEventListener("delta", (event) => {
        if (stream !== active) return;
        replay += JSON.parse(event.data).text;
        // 重連會重播完整串流，等重播趕上目前顯示的字數再繼續更新。
        if (replay.length < value.text.length) return;
        value.text = replay;
        paint();
      });
      source.addEventListener("route", (event) => {
        if (stream !== active) return;
        Object.assign(value, JSON.parse(event.data));
        paint();
      });
      source.addEventListener("card", (event) => {
        if (stream !== active) return;
        const card = JSON.parse(event.data);
        value.cards = [...value.cards.filter((item) => item.id !== card.id), card];
        paint();
        requestRefresh();
      });
      source.addEventListener("error", (event) => {
        if (stream !== active) return;
        // 有內容的 error 是這輪失敗，原因會留在訊息下方；沒有內容的是連線中斷。
        if (event instanceof MessageEvent) return;
        active.interrupted = true;
        setFeedback({ message: "串流連線中斷，正在同步對話紀錄。" });
        requestRefresh();
      });
      source.addEventListener("done", (event) => {
        if (stream !== active) return;
        source.close();
        active.finished = true;
        const result = JSON.parse(event.data).status;
        if (result === "stopped") {
          stoppedTurns.add(user.turn);
          setFeedback(null);
        }
        requestRefresh();
      });
    }

    async function sendMessage(event) {
      event.preventDefault();
      if (sending || !box.ready) return;
      const restoreFocus = form.contains(document.activeElement);
      const message = { role: "user", at: Date.now() / 1000, text: area.value, attachments: picker.items(), cards: [] };
      sending = true;
      setFeedback(null);
      controls();
      try {
        const { turn, queued } = await post("/chat", { ...box.body(), ...(provider.value ? { provider: provider.value } : {}) });
        box.clear();
        if (disposed) return;
        if (queued) {
          queue = [...queue, { ...message, id: queued }];
          drawQueue();
        } else {
          const user = { ...message, turn };
          history = [...history.filter((row) => row.turn < turn), user];
          busy = true;
          connect(user);
          drawHistory();
        }
        controls();
        scrollToEnd();
      } catch (error) {
        if (!disposed) setFeedback(error);
      } finally {
        sending = false;
        if (!disposed) {
          controls();
          if (restoreFocus) area.focus({ preventScroll: true });
          requestRefresh();
        }
      }
    }

    async function stopTurn() {
      if (!busy || stopping) return;
      stopping = true;
      setFeedback(null);
      controls();
      try {
        const result = await post("/chat/stop");
        if (!result.stopping) stopping = false;
      } catch (error) {
        stopping = false;
        if (!disposed) setFeedback(error);
      } finally {
        if (!disposed) {
          controls();
          requestRefresh();
        }
      }
    }

    provider.addEventListener("change", previewRoute);

    function drawGuide() {
      if (!data) return;
      layout.hidden = guide.update(data, route.query.has("setup"));
    }

    // Approving a draft is the one step left to a person; keep it next to the conversation.
    function drawDrafts(drafts = []) {
      const key = drafts.map((role) => `${role.id}:${role.version}:${roleName(role.id)}`).join(",");
      if (key === draftKey) return;
      draftKey = key;
      draftBar.hidden = !drafts.length;
      draftBar.replaceChildren(...drafts.map((role) => h("div", { class: "draft-line" },
        monogram(role.id, { size: 26 }),
        h("div", { class: "draft-text" },
          h("span", null, "新職位「", h("strong", null, roleName(role.id)), "」等你核准"),
          h("a", { class: "link small", href: "#/roles" }, "檢視定義")),
        keepDraft(`approve:${role.id}:${role.version}:${roleName(role.id)}`, () => action({
          text: "核准", iconName: "check", tone: "quiet",
          confirm: {
            title: `核准「${roleName(role.id)}」？`,
            body: "核准前會先檢查設定，沒有通過就不會寫入。核准後這個職位就能接任務。",
            okText: "確認核准", tone: "warn",
          },
          run: () => post(`/roles/${encodeURIComponent(role.id)}/approve`),
          success: () => `已核准「${roleName(role.id)}」，現在可以被派工。`,
        })),
      )));
    }

    function previewRoute() {
      const role = data?.orchestrator;
      let preview = "";
      if (role?.routing) {
        if (provider.value) {
          preview = modelLabel(role.resolved[provider.value]);
        } else {
          const { preferred_cli, fallback_cli } = role.routing;
          const model = modelLabel(role.resolved[preferred_cli]);
          preview = `偏好 ${preferred_cli}${model ? `（${model}）` : ""}`;
          if (fallback_cli !== preferred_cli) preview += `，備援 ${fallback_cli}`;
        }
      }
      if (routePreview.textContent !== preview) {
        routePreview.textContent = preview;
        routePreview.dataset.tip = preview;
      }
      routePreview.hidden = !preview;
    }

    function renderSnapshot(next) {
      data = next;
      const wasHidden = layout.hidden;
      drawGuide();
      const available = next.providers.join(",");
      if (available !== providerKey) {
        providerKey = available;
        const selected = provider.value;
        provider.replaceChildren(h("option", { value: "" }, "自動選擇"),
          ...next.providers.map((name) => h("option", { value: name }, PROVIDER_LABELS[name])),
        );
        if (next.providers.includes(selected)) provider.value = selected;
      }
      previewRoute();
      drawDrafts(next.drafts);
      let cards = null;
      if (next.board) {
        const open = ["claimed", "in_review", "queued", "blocked"]
          .flatMap((state) => next.board.cards[state] ?? []).filter((card) => card.id && !card.id.startsWith("provider-login-"));
        const byId = new Map(open.map((card) => [card.id, card]));
        const recent = next.history.messages.flatMap((message) => message.cards).reverse();
        const ordered = new Set([...recent.map((card) => card.id), ...byId.keys()]);
        cards = [...ordered].filter((id) => byId.has(id)).map((id) => byId.get(id));
      }
      const key = JSON.stringify(cards);
      if (key !== sideKey) {
        sideKey = key;
        const rest = (cards?.length ?? 0) - SIDE_CARDS;
        sideCards.replaceChildren(...(cards?.length ? [...cards.slice(0, SIDE_CARDS).map(cardLink),
          ...(rest > 0 ? [h("a", { class: "link small chat-side-more", href: "#/board" }, `另有 ${rest} 件`)] : [])] : [
          h("p", { class: "chat-side-empty" }, cards ? "目前沒有未完成的任務。交辦工作後，任務會列在這裡。" : "暫時讀不到看板。"),
        ]));
      }
      const snapshot = next.history;
      const user = snapshot.messages.findLast((message) => message.role === "user");
      // POST 回來前開始的輪詢可能還沒有這則使用者訊息。
      if (stream && (user?.turn ?? 0) < stream.turn) return;
      if (stream && (user?.turn !== stream.turn || (!snapshot.busy && (stream.finished || stream.interrupted)))) {
        if (stream.interrupted) setFeedback(null);
        disconnect();
      }
      const focusStop = document.activeElement === stop;
      history = snapshot.messages;
      earlier.hidden = !snapshot.earlier;
      if (snapshot.busy && user) connect(user, snapshot.provider);
      busy = snapshot.busy || Boolean(stream);
      if (!busy) stopping = false;
      queue = snapshot.queued ?? [];
      drawHistory();
      drawQueue();
      controls();
      if (focusStop && !busy) area.focus({ preventScroll: true });
      if (wasHidden && !layout.hidden) requestAnimationFrame(() => scrollToEnd());
    }

    function update(next) {
      keepPlace(() => renderSnapshot(next));
    }

    update.route = (next) => {
      route = next;
      keepPlace(drawGuide);
    };
    update.dispose = () => {
      disposed = true;
      resize.disconnect();
      disconnect();
      turnLimit = PAGE_TURNS;
    };
    return update;
  },
};
