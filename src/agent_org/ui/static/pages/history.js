// 任務歷史：卡片索引，以及單張卡的時間軸（領單、每次執行、驗收、打回、token 成本）。

import { action, keeper, noteField } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import {
  cacheRate,
  compact,
  duration,
  ERROR_LABEL,
  full,
  HOLD_LABEL,
  label,
  num,
  pct,
  shortId,
  STATE_LABEL,
  STATES,
  TIER_LABEL,
  totalTokens,
} from "../lib/format.js";
import { projectFilter } from "../lib/project-filter.js";
import { cancelTask, cardHref, needsPerson, passAction, requestTitle, shownState, unfinished, waitReason, workHref } from "../lib/requests.js";
import { figures, keyValues, mono, pageHead, roleCell, section, segmented, stateIcon, statePill, tag } from "../lib/ui.js";
import { roleName } from "../lib/roles.js";

const dayFormat = new Intl.DateTimeFormat("zh-TW", { month: "numeric", day: "numeric" });
const hourFormat = new Intl.DateTimeFormat("zh-TW", { hour: "2-digit", minute: "2-digit", hour12: false });

// ---------- 索引 ----------

const PLACE = Object.fromEntries(["claimed", "in_review", "blocked", "queued", "done", "cancelled"].map((state, i) => [state, i]));

function readFilters(route) {
  const state = route.query.get("state");
  return {
    state: STATES.includes(state) ? state : "all",
    project: route.query.get("project") ?? "",
    unreviewed: route.query.get("review") === "skipped",
    text: route.query.get("q") ?? "",
  };
}

function mountIndex(root, route) {
  let cards = null;
  let projects = [];
  let filters = readFilters(route);
  const input = h("input", { class: "search", type: "search", value: filters.text, placeholder: "搜尋標題、ID、專案或職位", "aria-label": "搜尋任務" });
  const projectPicker = projectFilter((project) => change({ project }));
  const controls = h("div", { class: "history-filters" });
  const list = h("div", { class: "page-body" });

  const matches = (card, state = filters.state) => {
    const needle = filters.text.trim().toLowerCase();
    return (state === "all" || shownState(card) === state) &&
      (!filters.project || card.project === filters.project) &&
      (!filters.unreviewed || card.review_skipped) &&
      (!needle || [card.id, card.title, card.project, card.role_id, roleName(card.role_id)].some((value) => value?.toLowerCase().includes(needle)));
  };

  // 篩選寫進網址，從單卡返回時才會保留；只換網址，不重掛頁面。
  function change(next) {
    filters = { ...filters, ...next };
    const query = new URLSearchParams();
    if (filters.state !== "all") query.set("state", filters.state);
    if (filters.project) query.set("project", filters.project);
    if (filters.unreviewed) query.set("review", "skipped");
    if (filters.text.trim()) query.set("q", filters.text.trim());
    window.history.replaceState(null, "", `#/history${query.size ? `?${query}` : ""}`);
    draw();
  }

  function row(card) {
    const href = `#/history/${encodeURIComponent(card.id)}`;
    return h("tr", { class: "row-link", onclick: (event) => !event.target.closest("a") && (location.hash = href) },
      h("td", { class: "stack-title" },
        h("a", { class: "cell-title", href, "data-key": `row:${card.id}` }, card.title ?? card.id ?? "—"),
        h("span", { class: "mono cell-sub" }, card.id), card.kind === "role_request" ? h("span", { class: "cell-sub" }, "，職位申請") : null),
      h("td", null, statePill(shownState(card))),
      h("td", null, roleCell(card.role_id)),
      h("td", { class: "is-extra is-wide" }, card.project ?? "—"),
      h("td", { class: "is-extra is-wide" }, label(TIER_LABEL, card.model_tier)),
      h("td", { class: "history-review" }, card.rejection_count ? h("span", { class: "warn-text" }, `退回 ${card.rejection_count} 次`) : card.review_skipped ? h("span", { class: "muted" }, "未審查") : null),
    );
  }

  function draw() {
    if (!cards) return;
    projectPicker.update(projects, cards, filters.project);
    const count = (state) => cards.filter((card) => matches(card, state)).length;
    const states = ["queued", "claimed", "in_review", "blocked", "done", "cancelled"]
      .filter((state) => state !== "cancelled" || filters.state === state || cards.some((card) => card.state === state));
    swap(controls,
      segmented("依狀態篩選", [["all", "全部", count("all")], ...states.map((state) => [state, STATE_LABEL[state], count(state)])], filters.state, (state) => change({ state })),
      h("label", { class: "history-check" },
        h("input", { type: "checkbox", checked: filters.unreviewed, "data-key": "unreviewed", onchange: (event) => change({ unreviewed: event.target.checked }) }), "只看未審查"),
    );
    if (!cards.length) {
      list.replaceChildren(empty("history", "還沒有任何任務", "從建立到完成的每一步都會記錄在這裡。"));
      return;
    }
    const rows = cards.filter((card) => matches(card));
    swap(list, rows.length
      ? h("div", { class: "table-wrap" }, h("table", { class: "table is-lines history-table" },
          h("thead", null, h("tr", null, ["任務", "狀態", "職位", "專案", "模型等級", "檢查結果"].map((text) => h("th", { class: ["專案", "模型等級"].includes(text) ? "is-wide" : null }, text)))),
          h("tbody", null, rows.map(row))))
      : [empty("search", "沒有符合條件的任務", "換個關鍵字，或清除篩選再試一次。"),
         h("div", { class: "history-clear" }, h("button", { type: "button", class: "btn btn-quiet", onclick: () => ((input.value = ""), change({ state: "all", project: "", unreviewed: false, text: "" })) }, "清除篩選"))]);
  }

  input.addEventListener("input", () => change({ text: input.value }));
  root.append(pageHead("任務清單", "工作拆成的每個任務，以及它們的執行與檢查過程。", projectPicker.element, input), controls, list);
  const update = ({ board, projects: registered }) => {
    projects = registered;
    cards = STATES.flatMap((state) => board.cards[state] ?? []).sort((x, y) => PLACE[shownState(x)] - PLACE[shownState(y)] || String(y.id).localeCompare(String(x.id), undefined, { numeric: true }));
    draw();
  };
  update.route = (next) => {
    filters = readFilters(next);
    if (input.value.trim() !== filters.text) input.value = filters.text;
    draw();
  };
  return update;
}

// ---------- 單卡時間軸 ----------

const TRANSITIONS = {
  "null>queued": ["建立任務", "開始排隊，等 AI 接手", "neutral"],
  "queued>claimed": ["開始處理", null, "info"],
  "claimed>in_review": ["交付成果", "執行完成，等待檢查", "review"],
  "in_review>done": ["檢查通過", "任務完成", "ok"],
  "in_review>queued": ["退回重做", "重新排隊，下次會參考這次的檢討", "warn"],
  "in_review>blocked": ["卡住了", "需要人處理", "bad"],
  "claimed>queued": ["重新排隊", "執行中斷或暫時失敗，不計入退回次數", "neutral"],
  "claimed>blocked": ["卡住了", "需要人處理", "bad"],
  "queued>blocked": ["卡住了", "需要人處理", "bad"],
  "blocked>queued": ["重新開始", "重新排隊", "info"],
  "blocked>in_review": ["重新開始", "重新檢查已完成的成果，通過後更新專案", "info"],
  "queued>done": ["已處理", "由人結案", "ok"],
  "blocked>done": ["已處理", "由人結案", "ok"],
  "done>queued": ["重新開啟", "同樣的事又需要處理", "warn"],
  "queued>cancelled": ["已取消", "還沒開始就取消了", "neutral"],
  "claimed>cancelled": ["已取消", "執行中的工作已停止，存下的進度會保留", "neutral"],
  "in_review>cancelled": ["已取消", "成果沒有套用到專案", "neutral"],
  "blocked>cancelled": ["已取消", "不再等待處理", "neutral"],
  "cancelled>queued": ["重新開始", "重新排隊", "info"],
  "cancelled>in_review": ["重新開始", "重新檢查已完成的成果，通過後更新專案", "info"],
};

function tokenBar(run) {
  const parts = [
    ["cached", "快取輸入", run.cached_input_tokens],
    ["uncached", "未快取輸入", run.uncached_input_tokens],
    ["output", "輸出", run.output_tokens],
  ];
  const total = totalTokens(run);
  if (!total) return null;
  return h(
    "div",
    { class: "tokbar", role: "img", "aria-label": parts.map(([, t, v]) => `${t} ${num(v)}`).join("，") },
    ...parts.filter(([, , v]) => v).map(([key, text, v]) => h("span", { class: `tok-${key}`, style: { "flex-grow": v }, "data-tip": `${text}：${num(v)} tokens（${pct(v / total)}）` })),
  );
}

function usageBreakdown(value) {
  if (!value || typeof value !== "object") return null;
  const sum = Object.values(value).reduce((acc, v) => acc + (typeof v === "number" ? v : 0), 0);
  return sum ? `${compact(sum)} tokens` : null;
}

function runBlock(run, index, live, isOpen, onToggle) {
  const total = totalTokens(run);
  const seconds = run.recorded_at != null && run.claimed_at != null ? run.recorded_at - run.claimed_at : null;
  const failed = Boolean(run.error_kind) || (run.exit_code != null && run.exit_code !== 0);
  const exploration = usageBreakdown(run.explore_tokens ?? run.exploration_usage);
  const modification = usageBreakdown(run.modify_tokens ?? run.modification_usage);
  const elapsed = live ? h("span", { class: "mono", "data-started": Math.round(run.claimed_at) }, "—") : seconds != null ? duration(seconds) : null;
  const outcome = live ? h("span", { class: "run-state" }, h("span", { class: "live-dot" }), "執行中")
    : failed ? tag(run.error_kind ? label(ERROR_LABEL, run.error_kind) : `執行失敗（代碼 ${run.exit_code}）`, "bad")
    : run.exit_code === 0 ? h("span", { class: "run-state" }, h("span", { class: "dot st-done" }), run.submitted ? "已交付" : "正常結束") : null;
  const details = h("details", { class: "run", open: isOpen },
    h("summary", { "data-key": `run:${run.run_id}`, onclick: () => onToggle(!details.open) },
      icon("chevron", 14),
      h("span", { class: "run-name" }, `執行 #${index}`),
      h("span", { class: "run-who" }, h("strong", null, run.provider ?? "未知服務"), run.model ? ` ${run.model}` : ""),
      h("span", { class: "run-facts" }, elapsed, total != null ? h("span", null, `${compact(total)} tokens`) : null, outcome)),
    h("div", { class: "run-grid" },
      keyValues([
        ["執行編號", mono(shortId(run.run_id, 12), run.run_id ?? undefined)],
        ["帳號", run.profile],
        ["等級", label(TIER_LABEL, run.model_tier)],
        ["職位版本", run.role_version],
        ["工具版本", run.cli_version ? mono(run.cli_version) : null],
        run.exit_code != null ? ["執行結果代碼", String(run.exit_code)] : null,
        run.resumed || run.forked ? ["執行方式", run.resumed ? "延續上次工作" : "從上次工作另開一輪"] : null,
        run.retrieval_count ? ["參考資料", `${run.retrieval_count} 筆`] : null,
      ]),
      h("div", { class: "run-cost" },
        total == null ? h("p", { class: "muted" }, "這次執行還沒有回報用量。") : [
          tokenBar(run),
          h("div", { class: "legend is-values" },
            h("span", null, h("i", { class: "sw tok-cached" }), "快取輸入", h("b", null, compact(run.cached_input_tokens))),
            h("span", null, h("i", { class: "sw tok-uncached" }), "未快取輸入", h("b", null, compact(run.uncached_input_tokens))),
            h("span", null, h("i", { class: "sw tok-output" }), "輸出", h("b", null, compact(run.output_tokens)))),
          h("p", { class: "muted small" }, [`快取命中率 ${pct(cacheRate(run))}`, exploration ? `探索 ${exploration}` : null, modification ? `修改 ${modification}` : null].filter(Boolean).join("，")),
        ]),
    ),
  );
  return details;
}

function timeline(data, opened) {
  const runs = data.runs ?? [];
  const runIndex = new Map(runs.map((run, i) => [run.run_id, i + 1]));
  const placed = new Set();
  const events = [];
  const reasons = [...(data.rejections ?? [])];
  const takeReason = (t) => {
    const index = reasons.findIndex((r) => r.run_id === t.run_id && (r.occurred_at == null || Math.abs(r.occurred_at - t.occurred_at) < 1));
    return index < 0 ? null : reasons.splice(index, 1)[0].reason;
  };
  for (const t of data.transitions ?? []) {
    const key = `${t.from_state ?? "null"}>${t.to_state}`;
    const [title, note, tone] = TRANSITIONS[key] ?? [`${label(STATE_LABEL, t.from_state, "（無）")} → ${label(STATE_LABEL, t.to_state)}`, null, "neutral"];
    const run = key === "queued>claimed" ? runs.find((r) => r.run_id === t.run_id) : null;
    const extras = [];
    const reason = (t.from_state === "in_review" && t.has_reason ? takeReason(t) : null) ?? t.reason;
    const humanNote = t.note;
    if (t.has_lesson) extras.push(tag("附檢討", "muted", "下次執行會參考這則檢討"));
    if (run) placed.add(run.run_id);
    events.push({ at: t.occurred_at, title, note, tone, extras, run, reason, reasonTitle: t.to_state === "blocked" ? "卡住原因" : "退回原因", humanNote });
  }
  for (const run of runs) {
    if (!placed.has(run.run_id)) events.push({ at: run.claimed_at, title: run.phase === "review" ? "獨立審查" : "執行", tone: "info", extras: [], run });
  }
  events.sort((a, b) => (a.at ?? 0) - (b.at ?? 0));
  if (!events.length) return empty("history", "這個任務還沒有任何紀錄");
  const isLive = (run) => run.recorded_at == null && (data.card.run_id === run.run_id || (run.phase === "review" && data.card.state === "in_review"));
  const last = runs.at(-1)?.run_id;
  // 預設只展開最後一次與失敗的執行；使用者開合過的以使用者為準。
  const openByDefault = (run) => run.run_id === last || Boolean(run.error_kind) || (run.exit_code ?? 0) !== 0;
  let day;
  return h("ol", { class: "timeline" }, events.map((event) => {
    const date = event.at == null ? "" : dayFormat.format(event.at * 1000);
    const newDay = date !== day;
    day = date;
    return h("li", { class: cls("tl-item", `tone-${event.tone}`) },
      h("time", { class: "tl-time", "data-tip": full(event.at) }, newDay ? h("span", null, date) : null, event.at == null ? "—" : hourFormat.format(event.at * 1000)),
      h("span", { class: "tl-dot", "aria-hidden": "true" }),
      h("div", { class: "tl-body" },
        h("div", { class: "tl-title" }, event.title, event.note ? h("span", { class: "tl-note" }, event.note) : null, event.extras),
        event.reason ? h("blockquote", { class: "reason" }, h("strong", null, event.reasonTitle), h("p", null, event.reason)) : null,
        event.humanNote ? h("blockquote", { class: "reason is-note" }, h("strong", null, "你的回覆"), h("p", null, event.humanNote)) : null,
        event.run ? runBlock(event.run, runIndex.get(event.run.run_id), isLive(event.run), opened.get(event.run.run_id) ?? openByDefault(event.run), (open) => opened.set(event.run.run_id, open)) : null),
    );
  }));
}

function cardSummary(data) {
  const runs = data.runs ?? [];
  const totals = runs.reduce(
    (acc, run) => {
      for (const k of ["cached_input_tokens", "uncached_input_tokens", "output_tokens"]) if (run[k] != null) acc[k] = (acc[k] ?? 0) + run[k];
      if (run.recorded_at != null && run.claimed_at != null) acc.seconds += run.recorded_at - run.claimed_at;
      return acc;
    },
    { seconds: 0 },
  );
  const total = totalTokens(totals);
  const card = data.card;
  return figures(
    { label: "執行次數", value: String(runs.length) },
    { label: "退回重做", value: String(card.rejection_count ?? 0), note: card.retry_count ? `重試 ${card.retry_count} 次` : null, tone: card.rejection_count ? "warn" : null },
    { label: "累計執行時間", value: totals.seconds ? duration(totals.seconds) : "—" },
    { label: "Token", value: compact(total), note: total != null ? null : "尚無用量回報" },
    { label: "快取命中率", value: pct(cacheRate(totals)) },
  );
}

function cardContent(card, others) {
  const acceptance = (card.acceptance ?? []).filter(Boolean);
  const linked = (title, list) => list.length ? h("section", null, h("h2", null, title), h("ul", { class: "card-links" }, list.map((other) =>
    h("li", null, h("a", { href: cardHref(other) }, stateIcon(other.state ?? "queued"), h("span", null, other.title ?? other.id)))))) : null;
  const before = (card.depends_on ?? []).map((id) => others.find((other) => other.id === id) ?? { id });
  const after = others.filter((other) => other.waiting_for?.includes(card.id));
  if (!card.description && !acceptance.length && !before.length && !after.length) return null;
  return h("aside", { class: "card-aside" },
    linked("要先完成的任務", before), linked("等這個任務完成的", after),
    card.description ? h("section", null, h("h2", null, "描述"), h("p", { class: "card-text" }, card.description)) : null,
    acceptance.length
      ? h("section", null, h("h2", null, "驗收標準"), h("ul", { class: "checklist" }, acceptance.map((item) =>
          h("li", null, h("span", { class: "bullet", "aria-hidden": "true" }), h("span", null, item)))))
      : null,
  );
}

const restart = (card, title, body, okText) => action({
  text: title, iconName: "undo", tone: "quiet",
  confirm: { title: "重新開始這個任務？", body, okText, tone: "warn" },
  fields: () => ({ note: noteField("備註（選填，會交給 AI，也記在時間軸）", "例如：已補上測試資料，可以重跑") }),
  run: ({ note }) => post(`/cards/${encodeURIComponent(card.id)}/unblock`, { note }),
  success: (result) => result.state === "in_review" ? `${card.id} 正在重新檢查成果。` : `${card.id} 已重新排隊。`,
});

function cancelledPanel(card, keep) {
  return h("div", { class: "blocked is-plain" },
    h("div", null, h("strong", null, icon("cancel", 16), "這個任務已取消"), h("p", null, "不會再執行。改變主意的話可以重新開始，會從存下的進度繼續。")),
    keep(`restore:${card.id}`, () => restart(card, "重新開始", "系統會重新派工。原本等它完成的任務不會一起恢復，需要的話請分別重新開始。", "重新開始")));
}

function unblockPanel(card, keep) {
  if (card.can_accept) return h("div", { class: "blocked" },
    h("div", null, h("strong", null, icon("alert", 16), "成果做好了，但審查沒有把握，由你決定"),
      h("p", { class: "blocked-reason" }, card.blocked_reason ?? "看過成果後，再決定是否通過。"),
      h("p", null, "不寫備註時會再審查一次，不會重做；寫下備註就照你的意思修改。")),
    h("div", { class: "blocked-acts" }, keep(`pass:${card.id}`, () => passAction(card)),
      keep(`unblock:${card.id}`, () => restart(card, "再審查或修改", "不寫備註：保留成果，再審查一次。寫了備註：AI 會照備註修改。", "確定"))));
  const control = keep(`unblock:${card.id}`, () =>
    restart(card, "處理好了，重新開始",
      `系統會重新派工。若工作已完成，只是無法更新專案，系統會直接重新檢查成果。退回次數會累計（目前 ${card.retry_count ?? 0} 次），超過上限會再停下來等你處理。`, "重新開始"));
  return h("div", { class: "blocked" },
    h("div", null, h("strong", null, icon("alert", 16), "這個任務卡住了，需要你處理"),
      h("p", { class: "blocked-reason" }, card.blocked_reason ?? "沒有記錄原因，請看時間軸裡最後一次執行。"),
      h("p", null, "排除原因後按「重新開始」，也可以附上備註，告訴 AI 這次該怎麼做。")),
    control);
}

// 請人處理的卡沒有執行者，由人做完後結案。
function requestPanel(card, keep) {
  const asks = card.kind === "human_action";
  const control = keep(`resolve:${card.id}`, () => action({
    text: "標為已處理",
    iconName: "check",
    tone: "quiet",
    confirm: asks ? { title: "這一步處理好了？", body: "等它的任務會接著開始，並讀到你的回覆。", okText: "標為已處理" } : null,
    fields: asks ? () => ({ note: noteField("要告訴 AI 的結果（選填，不要填密碼）", "例如：測試帳號開好了，用 staging 環境") }) : null,
    run: ({ note }) => post(`/cards/${encodeURIComponent(card.id)}/resolve`, note ? { note } : {}),
    success: () => `${card.id} 已結案。`,
  }));
  return h("div", { class: "blocked" },
    h("div", null, h("strong", null, icon("alert", 16), card.kind === "human_action" ? "這個任務在等你動手" : "這是新職位的申請"),
      h("p", null, card.kind === "human_action" ? "照描述處理好之後，把它標為已處理。" : "可以在對話裡請執行長設計這個職位，或直接結案。")),
    control);
}

function mountCard(root, route) {
  const keep = keeper();
  const opened = new Map(); // run_id → 使用者選擇的開合狀態
  const head = h("div");
  const body = h("div", { class: "page-body card-page" });
  root.append(h("a", { class: "back", href: "#/history", onclick: goBack }, icon("arrow", 15), "任務清單"), head, body);

  // 從索引點進來的，返回時保留原本的篩選。
  function goBack(event) {
    if (route.from?.name !== "history" || route.from.param) return;
    event.preventDefault();
    window.history.back();
  }

  let others = [];

  const update = (data) => {
    others = data.others;
    const card = data.card;
    document.title = `${card.title ?? card.id} · 任務 · Agent Org`;
    const facts = [
      h("span", { class: "mono" }, card.id),
      card.role_id ? roleCell(card.role_id, 22) : null,
      card.project ? h("span", null, card.project) : null,
      card.kind === "role_request" ? h("span", null, "職位申請") : null,
      card.model_tier ? h("span", null, `${label(TIER_LABEL, card.model_tier)}等級`) : null,
      card.review_skipped ? h("span", null, "未審查") : null,
      card.has_lesson ? h("span", null, "附有檢討") : null,
    ];
    head.replaceChildren(h("header", { class: "card-head" },
      data.request ? h("a", { class: "card-parent", href: workHref(data.request) }, "屬於工作：", h("strong", null, requestTitle(data.request))) : null,
      h("div", { class: "work-title-row" }, h("h1", null, card.title ?? card.id ?? route.param), unfinished(card) ? keep("cancel", () => cancelTask(card, () => others)) : null),
      h("div", { class: "card-facts" }, statePill(shownState(card)), facts)));
    const holds = [
      card.dispatch_hold ? `${card.state === "in_review" ? "還沒審查" : "暫不派工"}：${label(HOLD_LABEL, card.dispatch_hold)}。` : null,
      card.waiting_capacity && !card.dispatch_hold ? "正在等待額度恢復，恢復後會自動派工。" : null,
    ].filter(Boolean);
    const content = cardContent(card, data.others);
    swap(body,
      needsPerson(card) && ["human_action", "role_request"].includes(card.kind) ? requestPanel(card, keep)
        : card.state === "blocked" ? unblockPanel(card, keep) : card.state === "cancelled" ? cancelledPanel(card, keep) : null,
      card.waiting_for?.length ? h("div", { class: "banner tone-info" }, icon("queue", 16), h("span", null, `${waitReason(card, data.others)}。`)) : null,
      holds.length ? h("div", { class: "banner tone-warn" }, icon("alert", 16), h("span", null, holds.join(""))) : null,
      card.kind === "task" || data.runs?.length ? cardSummary(data) : null,
      h("div", { class: cls("card-layout", !content && "is-single") },
        section("時間軸", `${(data.transitions ?? []).length} 次狀態變更，${(data.runs ?? []).length} 次執行`, timeline(data, opened)),
        content),
      JSON.stringify(data).includes("[redacted]") ? h("p", { class: "footnote" }, "疑似憑證的字串與本機路徑會顯示為 [redacted]。") : null,
    );
  };
  update.notFound = () => {
    head.replaceChildren(pageHead(h("span", { class: "mono" }, route.param)));
    body.replaceChildren(empty("inbox", "找不到這個任務", "ID 可能打錯，或這個任務不在目前的看板上。"));
  };
  return update;
}

export default {
  title: (route) => (route.param ? `${route.param} · 任務` : "任務清單"),
  async load(route) {
    if (route.param) {
      const [card, requests] = await Promise.all([get(`/card_history/${encodeURIComponent(route.param)}`), get("/requests?all=1").catch(() => null)]);
      const parent = requests?.requests.find((request) => request.cards.some((item) => item.id === route.param));
      const others = (requests?.requests ?? []).flatMap((request) => request.cards)
        .filter((item) => card.card.depends_on?.includes(item.id) || item.waiting_for?.length)
        .map(({ id, title, state, waiting_for }) => ({ id, title, state, waiting_for }));
      return { ...card, others, request: parent ? { id: parent.id, title: parent.title } : null };
    }
    const [board, projects] = await Promise.all([get("/board?done=all"), get("/projects").catch(() => [])]);
    return { board, projects };
  },
  mount: (root, route) => (route.param ? mountCard(root, route) : mountIndex(root, route)),
};
