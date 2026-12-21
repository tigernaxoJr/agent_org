import { action, button, errorBlock, keeper, requestRefresh } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon } from "../lib/dom.js";
import { clock, full, STATES, STATE_LABEL } from "../lib/format.js";
import { publicText } from "../lib/public-text.js";
import { mono, pageHead, statePill } from "../lib/ui.js";
import { loginControl } from "./accounts.js";
import { projectForm, projectList } from "./projects.js";

const STEP_LABELS = { login: "登入", project: "登記專案", chat: "開始對話" };
const PROVIDER_LABELS = { codex: "Codex", claude: "Claude", agy: "Antigravity" };
const TURN_ERROR = "這輪對話未能完成，請再試一次。";
const NO_REPLY = "這輪沒有回覆（已停止或未完成）";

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

function chatError(error) {
  if (error.status === 409) return { message: "已有一輪對話進行中，請等候完成或停止這輪。" };
  if (error.status === 400) return { message: "對話請求無法送出，請檢查訊息或改用自動選擇服務。" };
  if (error.status === 403) return { message: "操作驗證失敗，請重新整理頁面。" };
  if (error.status === 0) return error;
  return { message: "操作失敗，請稍後再試。" };
}

function cardLink(card) {
  return h("a", { class: "chat-card", href: "#/history/" + encodeURIComponent(card.id) },
    icon("board", 14),
    h("span", { class: "chat-card-title" }, publicText(card.title) || publicText(card.id)),
    statePill(STATES.includes(card.state) ? card.state : "queued", STATE_LABEL[card.state] ?? "未知"),
  );
}

function onboarding() {
  const root = h("section", { class: "panel setup", "aria-labelledby": "setup-title", hidden: true });
  const heading = h("h2", { id: "setup-title" }, "首次使用引導");
  const steps = h("ol", { class: "setup-steps" });
  const login = h("div", { class: "setup-content" });
  const list = projectList();
  let projects = [];
  const form = projectForm((project) => {
    projects = [...projects.filter((item) => item.id !== project.id), project];
    list.update(projects);
  });
  const register = h("div", { class: "setup-content" }, form);
  const registered = h("details", { class: "setup-registered" },
    h("summary", null, "已登記專案"), list.root,
  );
  const start = h("p", { class: "setup-content setup-start" }, "在下方輸入第一則訊息，即可開始與調度助理對話。");
  const complete = h("p", { class: "setup-content setup-start" }, "設定已完成。", " ",
    h("a", { class: "link strong", href: "#/chat" }, "返回對話"),
  );
  root.append(heading, steps, login, register, registered, start, complete);
  let previousSteps;
  let previousProviders;
  return {
    root,
    update(data, showCompleted) {
      const current = data.steps.find((step) => !step.done)?.id;
      const stepKey = JSON.stringify(data.steps);
      if (stepKey !== previousSteps) {
        previousSteps = stepKey;
        steps.replaceChildren(...data.steps.map(({ id, done }, index) =>
          h("li", { class: done ? "is-done" : "", "aria-current": id === current ? "step" : null },
            h("span", { class: "setup-step-mark", "aria-hidden": "true" }, done ? icon("check", 14) : index + 1),
            h("span", null, STEP_LABELS[id], done ? h("span", { class: "sr-only" }, "已完成") : null),
          ),
        ));
      }
      const loginProviders = data.providers.length ? data.providers : ["codex"];
      const providerKey = loginProviders.join(",");
      if (current === "login" && previousProviders !== providerKey) {
        previousProviders = providerKey;
        login.replaceChildren(
          h("p", null, "選擇服務並依終端機提示登入。完成後，引導會自動更新。"),
          h("div", { class: "setup-login" },
            loginProviders.map((provider) => loginControl(provider, "default", "unknown", PROVIDER_LABELS[provider])),
            h("a", { class: "btn btn-ghost", href: "#/accounts" }, "帳號與額度"),
          ),
        );
      }
      const hasPrerequisite = current === "login" || current === "project";
      projects = data.projects;
      list.update(projects);
      root.hidden = !current && !showCompleted;
      root.classList.toggle("is-compact", !hasPrerequisite);
      heading.classList.toggle("sr-only", !hasPrerequisite);
      login.hidden = current !== "login";
      register.hidden = current !== "project";
      registered.hidden = !projects.length || current === "login" || current === "chat";
      start.hidden = current !== "chat";
      complete.hidden = Boolean(current);
      return hasPrerequisite;
    },
  };
}

function messageRow(message, pending = false) {
  const isUser = message.role === "user";
  const body = h("p", { class: "chat-text" });
  const routeLabel = isUser ? null : h("p", { class: "chat-route", hidden: true });
  const cards = h("div", { class: "chat-message-cards", hidden: true });
  const note = isUser ? h("p", { class: "chat-turn-note", hidden: true }) : null;
  const root = h("article", { class: isUser ? "chat-message is-user" : "chat-message" },
    h("div", { class: "chat-avatar" }, icon(isUser ? "accounts" : "chat", 17)),
    h("div", { class: "chat-message-main" },
      h("header", { class: "chat-message-meta" },
        h("strong", null, isUser ? "你" : "調度助理"),
        h("time", { datetime: new Date(message.at * 1000).toISOString(), title: full(message.at) }, clock(message.at)),
      ),
      routeLabel, body, cards, note,
    ),
  );
  let cardKey;
  const update = (value) => {
    if (routeLabel) {
      const routeText = value.provider
        ? [value.provider, modelLabel(value), value.profile].filter(Boolean).join(" · ") : "";
      if (routeLabel.textContent !== routeText) routeLabel.textContent = routeText;
      routeLabel.hidden = !routeText;
    }
    const safeText = publicText(value.text);
    const text = safeText || (pending && !value.cards.length ? "正在準備回覆…" : "");
    if (body.textContent !== text) body.textContent = text;
    body.classList.toggle("is-waiting", !safeText && Boolean(text));
    body.hidden = !text;
    const nextCards = JSON.stringify(value.cards);
    if (nextCards !== cardKey) {
      cardKey = nextCards;
      cards.replaceChildren(...value.cards.filter((card) => card.id).map(cardLink));
      cards.hidden = !cards.childElementCount;
    }
  };
  update(message);
  return { root, update, note };
}

export default {
  title: () => "對話",
  updateOnPoll: true,
  async load() {
    const [guide, projects, providerData, board, history, roles] = await Promise.all([
      get("/onboarding"),
      get("/projects"),
      get("/providers").catch(() => null),
      get("/board").catch(() => null),
      get("/chat"),
      get("/roles").catch(() => []),
    ]);
    const orchestrator = roles.find((role) => role.id === "orchestrator");
    const available = providersFrom(providerData);
    const allowed = orchestrator?.routing?.allowed_cli;
    // Offer only CLIs the orchestrator may use that are also installed or logged in.
    const providers = allowed ? allowed.filter((name) => !providerData || available.includes(name)) : available;
    const drafts = roles.filter((role) => role.status === "draft");
    return { steps: guide.steps, projects, providers, orchestrator, drafts, board, history };
  },
  mount(view, route) {
    const guide = onboarding();
    const layout = h("div", { class: "chat-layout", hidden: true });
    const sidebarCards = h("div", { class: "chat-side-cards" });
    const sidebar = h("aside", { class: "panel chat-side", "aria-labelledby": "chat-side-title" },
      h("header", null, h("h2", { id: "chat-side-title" }, "進行中卡片"), h("a", { class: "link small", href: "#/board" }, "查看看板")),
      sidebarCards,
    );
    const messages = h("div", { class: "chat-transcript", role: "region", "aria-label": "對話紀錄", tabindex: 0 });
    const welcome = empty("chat", "從一則訊息開始", "告訴調度助理你想達成什麼，或請它盤點目前的工作。");
    messages.append(welcome);
    const area = h("textarea", {
      class: "form-input chat-input", rows: 2, maxlength: 12000,
      "aria-label": "訊息", "aria-describedby": "chat-keyboard", placeholder: "輸入要交給調度助理的工作…",
    });
    const provider = h("select", { class: "form-input" }, h("option", { value: "" }, "自動"));
    const routePreview = h("span", { class: "chat-route-preview", "aria-live": "polite" });
    const send = button("送出", { tone: "primary", iconName: "send", disabled: true });
    send.type = "submit";
    const stop = button("停止", { iconName: "stop", onclick: stopTurn });
    const status = h("span", { class: "chat-status", role: "status" });
    const feedback = h("div", { class: "chat-feedback", hidden: true });
    const draftBar = h("div", { class: "chat-drafts", role: "region", "aria-label": "待核准職位草稿", hidden: true });
    const keepDraft = keeper();
    let draftKey;
    const create = h("fieldset", { class: "chat-new", hidden: true },
      action({
        text: "開新對話", iconName: "plus",
        floating: true,
        confirm: { title: "開啟新對話？", body: "下一則訊息會開啟新的工作階段，並帶入近期對話摘要。", okText: "開新對話" },
        async run() {
          try {
            return await post("/chat/new");
          } catch (error) {
            requestRefresh();
            throw chatError(error);
          }
        },
        success: () => "下一則訊息將開啟新對話。",
      }),
    );
    const form = h("form", { class: "chat-composer", onsubmit: sendMessage },
      area,
      h("div", { class: "chat-composer-tools" },
        h("label", { class: "chat-provider" }, "服務", provider),
        routePreview,
        h("span", { class: "chat-keys", id: "chat-keyboard" }, "Enter 送出 · Shift+Enter 換行"),
        h("div", { class: "chat-send" }, status, stop, send),
      ),
    );
    layout.append(h("section", { class: "panel chat-panel", "aria-label": "與調度助理對話" }, messages, feedback, draftBar, form), sidebar);
    view.append(h("div", { class: "chat-page" },
      pageHead("對話", "與調度助理協作，並追蹤對話建立的任務。", create),
      h("div", { class: "page-body" }, guide.root, layout),
    ));

    const rows = new Map();
    const stoppedTurns = new Set();
    let data;
    let history = [];
    let stream = null;
    let busy = false;
    let sending = false;
    let stopping = false;
    let disposed = false;
    let sideKey;
    let providerKey;

    function followBottom(change) {
      const atBottom = layout.hidden || !history.length ||
        messages.scrollHeight - messages.clientHeight - messages.scrollTop <= 16;
      change();
      if (atBottom && !layout.hidden && history.length) messages.scrollTop = messages.scrollHeight;
    }

    function setFeedback(error) {
      feedback.hidden = !error;
      feedback.replaceChildren(...(error ? [errorBlock(error)] : []));
    }

    function controls() {
      const locked = busy || sending;
      create.hidden = layout.hidden || !history.length;
      area.disabled = provider.disabled = create.disabled = locked;
      send.hidden = locked;
      send.disabled = locked || !area.value.trim();
      stop.hidden = !busy;
      stop.disabled = stopping;
      const label = stopping ? "停止中…" : busy ? "進行中" : sending ? "送出中…" : "";
      if (status.textContent !== label) status.textContent = label;
      status.classList.toggle("is-busy", busy || sending);
    }

    function drawHistory() {
      const pendingUser = stream?.turn;
      const visible = pendingUser == null ? history : history.filter((message) => message.turn <= pendingUser);
      const currentTurns = new Set(visible.map((message) => message.turn));
      for (const [turn, row] of rows) {
        if (currentTurns.has(turn)) continue;
        row.root.remove();
        rows.delete(turn);
      }
      for (const [index, message] of visible.entries()) {
        const value = message.turn === pendingUser ? { ...message, cards: [] } : message;
        let row = rows.get(message.turn);
        if (row) {
          row.update(value);
        } else {
          row = messageRow(value);
          rows.set(message.turn, row);
          messages.append(row.root);
        }
        if (row.note) {
          const unanswered = !busy && visible[index + 1]?.role !== "orchestrator";
          row.note.hidden = !unanswered;
          if (unanswered) {
            const label = stoppedTurns.has(message.turn) ? "已停止" : NO_REPLY;
            if (row.note.textContent !== label) row.note.textContent = label;
          }
        }
      }
      welcome.hidden = Boolean(history.length);
      if (stream && !stream.row.root.isConnected) messages.append(stream.row.root);
    }

    function disconnect() {
      stream?.source.close();
      stream?.row.root.remove();
      stream = null;
    }

    function connect(user, selectedRoute) {
      if (stream?.turn === user.turn) return;
      disconnect();
      const source = new EventSource("api/chat/stream?turn=" + user.turn);
      const value = { ...selectedRoute, role: "orchestrator", at: Date.now() / 1000, text: "", cards: user.cards };
      const row = messageRow(value, true);
      const active = { turn: user.turn, source, row, interrupted: false };
      stream = active;
      let replay = "";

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
        followBottom(() => row.update(value));
      });
      source.addEventListener("route", (event) => {
        if (stream !== active) return;
        Object.assign(value, JSON.parse(event.data));
        followBottom(() => row.update(value));
      });
      source.addEventListener("card", (event) => {
        if (stream !== active) return;
        const card = JSON.parse(event.data);
        value.cards = [...value.cards.filter((item) => item.id !== card.id), card];
        followBottom(() => row.update(value));
        requestRefresh();
      });
      source.addEventListener("error", (event) => {
        if (stream !== active) return;
        if (event instanceof MessageEvent) {
          setFeedback({ message: TURN_ERROR });
        } else {
          active.interrupted = true;
          setFeedback({ message: "串流連線中斷，正在同步對話紀錄。" });
          requestRefresh();
        }
      });
      source.addEventListener("done", (event) => {
        if (stream !== active) return;
        source.close();
        active.finished = true;
        const result = JSON.parse(event.data).status;
        if (result === "error") setFeedback({ message: TURN_ERROR });
        if (result === "stopped") {
          stoppedTurns.add(user.turn);
          setFeedback(null);
        }
        requestRefresh();
      });
    }

    async function sendMessage(event) {
      event.preventDefault();
      if (busy || sending || !area.value.trim()) return;
      const restoreFocus = form.contains(document.activeElement);
      const text = area.value;
      sending = true;
      setFeedback(null);
      controls();
      try {
        const { turn } = await post("/chat", { text, ...(provider.value ? { provider: provider.value } : {}) });
        if (disposed) return;
        area.value = "";
        const user = { turn, role: "user", at: Date.now() / 1000, text, cards: [] };
        followBottom(() => {
          history = [...history.filter((message) => message.turn < turn), user];
          busy = true;
          connect(user);
          drawHistory();
          controls();
        });
      } catch (error) {
        if (!disposed) setFeedback(chatError(error));
      } finally {
        sending = false;
        if (!disposed) {
          controls();
          if (!busy && restoreFocus) area.focus({ preventScroll: true });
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
        if (!disposed) setFeedback(chatError(error));
      } finally {
        if (!disposed) {
          controls();
          requestRefresh();
        }
      }
    }

    area.addEventListener("input", controls);
    provider.addEventListener("change", previewRoute);
    area.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      form.requestSubmit();
    });
    controls();

    function drawGuide() {
      if (!data) return;
      layout.hidden = guide.update(data, route.query.has("setup"));
    }

    // Approving a draft is the one step left to a person; keep it next to the conversation.
    function drawDrafts(drafts = []) {
      const key = drafts.map((role) => `${role.id}:${role.version}`).join(",");
      if (key === draftKey) return;
      draftKey = key;
      draftBar.hidden = !drafts.length;
      draftBar.replaceChildren(...(drafts.length ? [
        h("div", { class: "chat-drafts-head" },
          h("strong", null, `${drafts.length} 個職位草稿待核准`),
          h("a", { class: "link small", href: "#/roles" }, "到職位頁檢視定義"),
        ),
        ...drafts.map((role) => h("div", { class: "chat-draft" },
          h("span", { class: "chat-draft-name" }, mono(role.id), role.version != null ? ` v${role.version}` : ""),
          keepDraft(`approve:${role.id}:${role.version}`, () => action({
            text: "核准", iconName: "check", tone: "quiet",
            confirm: {
              title: `核准 ${role.id} v${role.version ?? "?"}？`,
              body: "會先跑一次 org validate，沒通過就不寫入。啟用後這個職位就會被派工。",
              okText: "確認核准", tone: "warn",
            },
            run: () => post(`/roles/${encodeURIComponent(role.id)}/approve`),
            success: () => `已核准 ${role.id}，現在可以被派工。`,
          })),
        )),
      ] : []));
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
          preview = `自動：偏好 ${preferred_cli}${model ? `（${model}）` : ""}`;
          if (fallback_cli !== preferred_cli) preview += ` → 備援 ${fallback_cli}`;
        }
      }
      if (routePreview.textContent !== preview) routePreview.textContent = preview;
      routePreview.hidden = !preview;
    }

    function renderSnapshot(next) {
      data = next;
      drawGuide();
      const available = next.providers.join(",");
      if (available !== providerKey) {
        providerKey = available;
        const selected = provider.value;
        provider.replaceChildren(h("option", { value: "" }, "自動"),
          ...next.providers.map((name) => h("option", { value: name }, PROVIDER_LABELS[name])),
        );
        if (next.providers.includes(selected)) provider.value = selected;
      }
      previewRoute();
      drawDrafts(next.drafts);
      let cards = null;
      if (next.board) {
        const open = ["claimed", "in_review", "queued", "blocked"]
          .flatMap((state) => next.board.cards[state] ?? []).filter((card) => card.id);
        const byId = new Map(open.map((card) => [card.id, card]));
        const recent = next.history.messages.flatMap((message) => message.cards).reverse();
        const ordered = new Set([...recent.map((card) => card.id), ...byId.keys()]);
        cards = [...ordered].filter((id) => byId.has(id)).slice(0, 4).map((id) => byId.get(id));
      }
      const key = JSON.stringify(cards);
      if (key !== sideKey) {
        sideKey = key;
        sidebarCards.replaceChildren(...(cards?.length ? cards.map(cardLink) : [
          h("p", { class: "chat-side-empty" }, cards ? "目前沒有進行中的卡片。" : "暫時讀不到看板。"),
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
      history = snapshot.messages;
      if (snapshot.busy && user) connect(user, snapshot.provider);
      busy = snapshot.busy || Boolean(stream);
      if (!busy) stopping = false;
      drawHistory();
      controls();
    }

    function update(next) {
      followBottom(() => renderSnapshot(next));
    }

    update.route = (next) => {
      route = next;
      followBottom(drawGuide);
    };
    update.dispose = () => {
      disposed = true;
      disconnect();
    };
    return update;
  },
};
