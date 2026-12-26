// 看板：先列出需要人處理的事，再看每張卡在哪、誰在做、做了多久。

import { action } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { attentionItems } from "../lib/attention.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import { HOLD_LABEL, label, shortDuration, STATE_LABEL, TIER_LABEL } from "../lib/format.js";
import { projectFilter } from "../lib/project-filter.js";
import { monogram, pageHead, rel, tag } from "../lib/ui.js";

const COLUMNS = ["queued", "claimed", "in_review", "blocked", "done"];
const FIRST_ON_PHONE = ["claimed", "in_review", "blocked", "queued", "done"];
const COLUMN_LIMIT = { done: 14, blocked: 20 };
const ATTENTION_LIMIT = 4;
const KIND_LABEL = { human_action: "需要你動手", role_request: "職位申請" };
const EMPTY_TEXT = {
  queued: "沒有等待中的卡",
  claimed: "目前沒有人在做",
  in_review: "沒有等待驗收的卡",
  blocked: "沒有卡住的事",
  done: "還沒有完成的卡",
};

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

// 已執行秒數每次讀都不同，拿掉它，卡片才不會每次輪詢都重畫。
const liveRuns = (runs) => new Map((runs ?? []).map(({ elapsed_seconds: _, ...run }) => [run.card_id, { ...run, started: Math.round(run.started_at) }]));

function noteLines(card) {
  const lines = [];
  const add = (tone, ...content) => lines.push(h("div", { class: cls("card-note", tone && `tone-${tone}`) }, ...content));
  if (KIND_LABEL[card.kind]) add(card.kind === "human_action" ? "bad" : null, KIND_LABEL[card.kind]);
  if (card.waiting_capacity) add("warn", "等待額度", card.capacity_reset_at ? ["，", rel(card.capacity_reset_at, "額度重置："), "重置"] : "恢復");
  if (card.dispatch_hold) add("warn", label(HOLD_LABEL, card.dispatch_hold));
  const history = [
    card.rejection_count ? `打回 ${card.rejection_count} 次` : card.retry_count ? `重試 ${card.retry_count} 次` : null,
    card.has_lesson ? "附教訓" : null,
    card.review_skipped ? "未審查" : null,
  ].filter(Boolean);
  if (history.length) add(card.rejection_count ? "warn" : null, history.join("，"));
  return lines;
}

function cardItem(card, run, showProject) {
  const id = h("span", { class: "mono" }, card.id ?? "（無法顯示的 ID）");
  const props = { href: `#/history/${encodeURIComponent(card.id)}`, "data-key": `card:${card.id}` };
  if (card.state === "done") {
    return h("a", { ...props, class: "done-card" },
      h("span", { class: "done-title" }, card.title ?? card.id),
      h("span", { class: "card-top" }, id, card.review_skipped ? "未審查" : null),
    );
  }
  return h("a", { ...props, class: cls("card", run && "is-live") },
    h("span", { class: "card-top" }, id,
      run ? h("span", { class: "card-clock" }, h("span", { class: "live-dot" }), h("span", { class: "mono", "data-started": run.started }, shortDuration(Date.now() / 1000 - run.started)))
        : card.model_tier ? h("span", { "data-tip": "路由等級" }, `${label(TIER_LABEL, card.model_tier)}等級`) : null),
    h("span", { class: "card-title" }, card.title ?? card.id),
    h("span", { class: "card-who" },
      card.role_id ? [monogram(card.role_id, { size: 22 }), h("span", { class: "card-role" }, card.role_id)] : null,
      showProject && card.project ? h("span", { class: "card-project" }, card.project) : null),
    run ? h("span", {
      class: "card-run",
      "data-tip": [
        card.model_tier ? `${label(TIER_LABEL, card.model_tier)}等級` : null,
        `帳號 ${run.profile ?? "—"}`,
        run.run_id ? `Run ${run.run_id}` : null,
      ].filter(Boolean).join("\n"),
    },
    run.phase === "review" ? "審查：" : null, h("strong", null, run.provider ?? "未知服務"), run.model ? ` ${run.model}` : "",
    ) : null,
    noteLines(card),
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

// 只搬動位置不對的節點，已經就位的卡片不碰，焦點與懸停狀態才不會中斷。
function arrange(parent, nodes) {
  const keep = new Set(nodes);
  for (const child of [...parent.children]) if (!keep.has(child)) child.remove();
  nodes.forEach((node, i) => {
    if (parent.children[i] !== node) parent.insertBefore(node, parent.children[i] ?? null);
  });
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
    const filter = projectFilter((project) => {
      location.hash = project ? `/board?${new URLSearchParams({ project })}` : "/board";
    });
    const banner = h("div", { class: "banner tone-bad board-banner", hidden: true }, icon("alert", 16),
      h("span", null, "派工已暫停：進行中的工作會做完，但不會再領新卡。"),
      action({
        text: "恢復派工",
        run: () => post("/dispatch", { enabled: true }),
        success: () => "已恢復派工。",
      }));
    const todo = attentionPanel();
    const tabs = h("div", { class: "board-tabs", role: "group", "aria-label": "選擇要看的狀態" });
    const grid = h("div", { class: "board", hidden: true });
    const blank = h("div", { hidden: true }, empty("inbox", "看板上還沒有卡片", "到對話告訴調度助理你想完成什麼，它開的卡會出現在這裡。"),
      h("div", { class: "board-start" }, h("a", { class: "btn btn-primary", href: "#/chat" }, "開始對話")));
    const projectBlank = h("div", { hidden: true }, empty("inbox", "這個專案還沒有卡片", "可以從上方切換專案，或查看全部專案。"));
    root.append(pageHead("看板", null, filter.element, status), banner, todo.root, tabs, grid, blank, projectBlank);

    const columns = new Map(COLUMNS.map((state) => {
      const count = h("span", { class: "col-count" });
      const body = h("div", { class: "col-body" });
      const none = h("p", { class: "col-empty" }, EMPTY_TEXT[state]);
      const more = h("a", { class: "col-more" });
      const node = h("section", { class: cls("col", `is-${state}`), "aria-label": STATE_LABEL[state] },
        h("header", { class: "col-head" }, h("span", { class: `dot st-${state}` }), h("h2", null, STATE_LABEL[state]), count), body);
      grid.append(node);
      const tabCount = h("span", { class: "col-count" });
      const tab = h("button", { type: "button", class: "board-tab", onclick: () => choose(state, true) }, h("span", { class: `dot st-${state}` }), STATE_LABEL[state], tabCount);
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
        const total = board.counts?.[state] ?? list.length;
        const limit = COLUMN_LIMIT[state];
        const shown = limit ? list.slice(-limit).reverse() : list;
        const nodes = shown.map((card) => {
          alive.add(card.id);
          const run = runs.get(card.id);
          const key = JSON.stringify([card, run, showProject]);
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
          column.more.textContent = `另有 ${total - shown.length} 張`;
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
          board.stopped ? tag("已暫停派工", "bad") : tag("派工中", "ok"),
          h("a", { class: "board-review", href: "#/settings", "data-tip": "到設定切換" }, board.review_enabled ? "獨立審查已開啟" : "獨立審查已關閉"),
        );
        banner.hidden = !board.stopped;
      }
      filter.update(projects, COLUMNS.flatMap((state) => board.cards[state] ?? []), project);
      const scoped = project ? { ...board, counts: null, cards: Object.fromEntries(
        COLUMNS.map((state) => [state, (board.cards[state] ?? []).filter((card) => card.project === project)]),
      ) } : board;
      todo.update(attentionItems({ board: scoped, roles, providers }));
      latest = { board: scoped, project, runs: liveRuns(board.active_runs) };
      commit();
    };
    update.route = () => { picked = false; };
    update.dispose = () => moving?.skipTransition();
    return update;
  },
};
