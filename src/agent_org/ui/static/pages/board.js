// 看板：先列出需要人處理的事，再看每張卡在哪、誰在做、做了多久。

import { action } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { attentionItems } from "../lib/attention.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import { arrange } from "../lib/keyed.js";
import { duration, full, HOLD_LABEL, label, relative, STATE_LABEL, TIER_LABEL } from "../lib/format.js";
import { projectFilter } from "../lib/project-filter.js";
import { monogram, pageHead, stateIcon, tag } from "../lib/ui.js";
import { shownState } from "../lib/requests.js";
import { roleName } from "../lib/roles.js";

const COLUMNS = ["queued", "claimed", "in_review", "blocked", "done"];
const FIRST_ON_PHONE = ["claimed", "in_review", "blocked", "queued", "done"];
const COLUMN_LIMIT = { done: 8, blocked: 20 };
const ATTENTION_LIMIT = 4;
const KIND_LABEL = { human_action: "需要你動手", role_request: "職位申請" };
const HINT = {
  queued: "排隊等 AI 接手",
  claimed: "AI 正在處理",
  in_review: "正在檢查成果",
  blocked: "等你處理後才能繼續",
  done: "已通過檢查",
};
const DEFAULT_STATUS = {
  queued: "等待接手",
  claimed: "處理中",
  in_review: "檢查中",
  blocked: "需要協助",
  done: "已完成",
};
const EMPTY_TEXT = {
  queued: "目前沒有任務在排隊",
  claimed: "目前沒有進行中的任務",
  in_review: "目前沒有成果要檢查",
  blocked: "一切順利",
  done: "還沒有完成的任務",
};

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

// 已執行秒數每次讀都不同，拿掉它，卡片才不會每次輪詢都重畫。
const liveRuns = (runs) => new Map((runs ?? []).map(({ elapsed_seconds: _, ...run }) => [run.card_id, { ...run, started: Math.round(run.started_at) }]));

// 每張卡只有一行狀態，最需要知道的排最前面；放不下的部分留在提示裡。
function cardStatus(card, run) {
  if (card.state === "done") {
    // 退回、重試等過程在任務頁看得到，完成後不再提醒。
    const text = card.review_skipped ? "已完成，未審查" : DEFAULT_STATUS.done;
    return { content: [text], text, tone: null };
  }
  const parts = [];
  let tone = null;
  const add = (nextTone, text) => {
    parts.push(text);
    if (nextTone === "bad" || !tone) tone = nextTone;
  };
  if (KIND_LABEL[card.kind]) add(card.kind === "human_action" && !card.waiting_for?.length ? "bad" : null, KIND_LABEL[card.kind]);
  if (card.waiting_capacity && !card.dispatch_hold) add("warn", card.capacity_reset_at ? ["等額度，", h("span", { "data-rel": card.capacity_reset_at }, relative(card.capacity_reset_at))] : "等待額度恢復");
  if (card.dispatch_hold) add("warn", label(HOLD_LABEL, card.dispatch_hold));
  if (card.waiting_for?.length) add(null, `等 ${card.waiting_for.join("、")} 完成`);
  if (card.rejection_count) add("warn", `退回 ${card.rejection_count} 次`);
  else if (card.retry_count) add(null, `重試 ${card.retry_count} 次`);
  if (card.has_lesson) add(null, "附檢討");
  if (card.review_skipped) add(null, "未審查");
  if (run) parts.push([run.phase === "review" ? "審查：" : "", run.provider ?? "未知服務", run.model ? ` ${run.model}` : ""].join(""));
  if (!parts.length) parts.push(DEFAULT_STATUS[card.state]);
  const content = parts.flatMap((part, i) => (i ? ["，", part] : [part]));
  return { content, text: parts.filter((part) => typeof part === "string").join("，"), tone };
}

// 五種狀態共用同一個版型，高度一致，掃過去才容易比較。
function cardItem(card, run, showProject) {
  const title = card.title ?? card.id;
  const status = cardStatus(card, run);
  const reset = card.waiting_capacity && card.capacity_reset_at;
  const tip = [
    status.text || null,
    reset ? `額度重置：${full(reset)}` : null,
    run && card.model_tier ? `${label(TIER_LABEL, card.model_tier)}等級` : null,
    run ? `帳號 ${run.profile ?? "—"}` : null,
    run?.run_id ? `執行編號 ${run.run_id}` : null,
  ].filter(Boolean).join("\n");
  return h("a", { href: `#/history/${encodeURIComponent(card.id)}`, "data-key": `card:${card.id}`, class: cls("card", run && "is-live", card.state === "done" && "is-done-card") },
    h("span", { class: "card-top" },
      h("span", { class: "card-ref", title: [card.id, card.project].filter(Boolean).join(" · ") }, h("span", { class: "mono" }, card.id ?? "（無法顯示的 ID）"), showProject && card.project ? ` · ${card.project}` : null),
      run ? h("span", { class: "card-clock" }, h("span", { class: "live-dot" }), h("span", { class: "mono", "data-started": run.started }, duration(Date.now() / 1000 - run.started))) : null),
    h("span", { class: "card-title", title }, title),
    h("span", { class: "card-foot" },
      card.role_id ? monogram(card.role_id, { size: 28 }) : null,
      h("span", { class: "card-who" },
        h("span", { class: "card-role" }, card.role_id ? roleName(card.role_id) : "尚未指派"),
        h("span", { class: cls("card-status", status.tone && `tone-${status.tone}`), "data-tip": tip }, ...status.content))),
  );
}

function attentionPanel() {
  const list = h("ul", { class: "todo-list" });
  const more = h("button", { type: "button", class: "btn btn-ghost todo-more", onclick: () => ((expanded = !expanded), draw()) });
  const count = h("span", { class: "section-meta" });
  const root = h("section", { class: "todo", hidden: true }, h("div", { class: "section-head" }, h("h2", null, "需要你處理"), count), list, more);
  let items = [];
  let expanded = false;
  let key;
  // 只多出一兩件時直接全部列出，不值得多按一次。
  const folds = () => items.length > ATTENTION_LIMIT + 2;
  function draw() {
    root.hidden = !items.length;
    count.textContent = `${items.length} 件`;
    more.hidden = !folds();
    more.textContent = expanded ? "收起" : `再顯示 ${items.length - ATTENTION_LIMIT} 件`;
    more.setAttribute("aria-expanded", String(expanded));
    swap(list, items.slice(0, expanded || !folds() ? undefined : ATTENTION_LIMIT).map((item) => h("li", null,
      h("a", { class: "todo-item", href: item.href, "data-key": item.key },
        h("span", { class: `dot st-${item.tone === "bad" ? "blocked" : "in_review"}` }),
        h("span", { class: "todo-text" }, h("strong", null, item.title), h("span", null, item.detail)),
        h("span", { class: "todo-action" }, item.action, icon("chevron", 14))))));
  }
  return {
    root,
    update(next) {
      const nextKey = JSON.stringify(next);
      if (nextKey === key) return;
      key = nextKey;
      items = next;
      draw();
    },
  };
}

export default {
  title: () => "看板",
  async load(route) {
    const project = route.query.get("project") ?? "";
    // 先取完整的完成紀錄，避免其他專案的卡擠掉篩選結果。
    const [board, projects, roles, providers] = await Promise.all([
      get(project ? "/board?done=all" : "/board"),
      get("/projects").catch(() => []),
      get("/roles").catch(() => null),
      get("/providers").catch(() => null),
    ]);
    return { board, projects, project, roles, providers };
  },
  mount(root) {
    const status = h("div", { class: "page-actions" });
    const summary = h("span");
    const filter = projectFilter((project) => {
      location.replace(project ? `#/board?${new URLSearchParams({ project })}` : "#/board");
    });
    const banner = h("div", { class: "banner tone-bad board-banner", hidden: true }, icon("alert", 16),
      h("span", null, "已暫停派工：進行中的任務會做完，但不會開始新的任務。"),
      action({
        text: "恢復派工",
        run: () => post("/dispatch", { enabled: true }),
        success: () => "已恢復派工。",
      }));
    const todo = attentionPanel();
    const tabs = h("div", { class: "board-tabs", role: "group", "aria-label": "選擇要看的狀態" });
    const grid = h("div", { class: "board", hidden: true });
    const blank = h("div", { hidden: true }, empty("inbox", "看板上還沒有任務", "到工作台寫下你想完成什麼，拆出來的任務會出現在這裡。"),
      h("div", { class: "board-start" }, h("a", { class: "btn btn-primary", href: "#/home" }, "交辦工作")));
    const projectBlank = h("div", { hidden: true }, empty("inbox", "這個專案還沒有任務", "可以從上方切換專案，或查看全部專案。"));
    root.append(pageHead("看板", summary, filter.element, status), banner, todo.root, tabs, grid, blank, projectBlank);

    const columns = new Map(COLUMNS.map((state) => {
      const count = h("span", { class: "col-count" });
      const body = h("div", { class: "col-body" });
      const none = h("p", { class: "col-empty" }, EMPTY_TEXT[state]);
      const more = h("a", { class: "col-more" });
      const node = h("section", { class: cls("col", `is-${state}`), "aria-label": STATE_LABEL[state] },
        h("header", { class: "col-head" }, stateIcon(state, 17), h("h2", null, STATE_LABEL[state]), count, h("p", { class: "col-hint" }, HINT[state])), body);
      grid.append(node);
      const tabCount = h("span", { class: "col-count" });
      const tab = h("button", { type: "button", class: "board-tab", onclick: () => choose(state, true) }, stateIcon(state, 15), STATE_LABEL[state], tabCount);
      tabs.append(tab);
      return [state, { node, body, count, none, more, tab, tabCount }];
    }));

    const cards = new Map(); // id → { key, node, state }
    let picked = false;
    let latest = null;
    let moving = null;
    let statusKey;

    function choose(state, byUser = false) {
      picked ||= byUser;
      for (const [name, column] of columns) {
        column.node.classList.toggle("is-shown", name === state);
        column.tab.setAttribute("aria-pressed", String(name === state));
      }
    }

    function draw() {
      const { board, project, runs } = latest;
      const all = COLUMNS.flatMap((state) => board.cards[state] ?? []);
      const showProject = new Set(all.map((card) => card.project)).size > 1;
      const focused = grid.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      const alive = new Set();
      grid.hidden = tabs.hidden = !all.length;
      blank.hidden = Boolean(project || all.length);
      projectBlank.hidden = !project || Boolean(all.length);
      if (!picked) choose(FIRST_ON_PHONE.find((state) => board.cards[state]?.length) ?? "queued");
      for (const [state, column] of columns) {
        const list = board.cards[state] ?? [];
        // 只有完成的可能沒有全部送來。
        const total = (state === "done" && board.counts?.done) || list.length;
        const limit = COLUMN_LIMIT[state];
        const shown = limit ? list.slice(-limit).reverse() : list;
        const nodes = shown.map((card) => {
          alive.add(card.id);
          const run = runs.get(card.id);
          const key = JSON.stringify([card, run, showProject, roleName(card.role_id)]);
          const known = cards.get(card.id);
          if (known?.key === key) return known.node;
          const node = cardItem(card, run, showProject);
          if (known?.node.style.viewTransitionName) node.style.setProperty("view-transition-name", known.node.style.viewTransitionName);
          cards.set(card.id, { key, node, state });
          return node;
        });
        if (!nodes.length) nodes.push(column.none);
        if (total > shown.length) {
          const query = new URLSearchParams({ state });
          if (project) query.set("project", project);
          column.more.href = `#/history?${query}`;
          column.more.textContent = `另有 ${total - shown.length} 件`;
          nodes.push(column.more);
        }
        arrange(column.body, nodes);
        column.count.textContent = column.tabCount.textContent = String(total);
      }
      for (const id of cards.keys()) if (!alive.has(id)) cards.delete(id);
      if (focused && !grid.contains(document.activeElement)) grid.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
    }

    // 卡片換欄時讓它真的移動過去；看得到工作往前推進，比突然換位置好理解。
    function commit() {
      const moved = [...cards].filter(([id, { state, node }]) => {
        const next = COLUMNS.find((name) => latest.board.cards[name]?.some((card) => card.id === id));
        return next && next !== state && node.getClientRects().length;
      });
      if (moving || !moved.length || moved.length > 12 || document.hidden || reducedMotion.matches || !document.startViewTransition || document.querySelector("dialog[open]")) {
        draw();
        return;
      }
      moved.forEach(([, { node }], i) => node.style.setProperty("view-transition-name", `card-${i}`));
      document.documentElement.classList.add("is-moving-cards");
      const finish = () => {
        moving = null;
        document.documentElement.classList.remove("is-moving-cards");
        for (const { node } of cards.values()) node.style.removeProperty("view-transition-name");
      };
      // 轉場開始前若又有新資料，draw 會用最新的那份。
      moving = document.startViewTransition(draw);
      moving.finished.then(finish, finish);
    }

    const update = ({ board, projects, project, roles, providers }) => {
      const nextStatus = `${board.stopped}|${board.review_enabled}`;
      if (nextStatus !== statusKey) {
        statusKey = nextStatus;
        status.replaceChildren(
          board.stopped ? tag("已暫停派工", "bad") : tag("自動派工中", "ok", "等待中的任務會自動交給 AI 處理"),
          h("a", { class: "board-review", href: "#/settings", "data-tip": "由另一個 AI 再檢查一次成果。點這裡到設定切換" }, board.review_enabled ? "獨立審查：開啟" : "獨立審查：關閉"),
        );
        banner.hidden = !board.stopped;
      }
      filter.update(projects, COLUMNS.flatMap((state) => board.cards[state] ?? []), project);
      const scoped = project ? { ...board, counts: null, cards: Object.fromEntries(
        COLUMNS.map((state) => [state, (board.cards[state] ?? []).filter((card) => card.project === project)]),
      ) } : board;
      const items = attentionItems({ board: scoped, roles, providers });
      const shown = { ...scoped, cards: Object.groupBy(COLUMNS.flatMap((state) => scoped.cards[state] ?? []), shownState) };
      const size = (state) => shown.cards[state]?.length ?? 0;
      const text = `${size("claimed")} 件進行中，${size("in_review")} 件檢查中，${size("queued")} 件等待中。${items.length ? `有 ${items.length} 件事需要你處理。` : "目前沒有需要你處理的事。"}`;
      if (summary.textContent !== text) summary.textContent = text;
      todo.update(items);
      latest = { board: shown, project, runs: liveRuns(board.active_runs) };
      commit();
    };
    update.route = () => { picked = false; };
    update.dispose = () => moving?.skipTransition();
    return update;
  },
};
