// 任務歷史：卡片索引，以及單張卡的時間軸（領單、每次執行、驗收、打回、token 成本）。

import { action, keeper, noteField } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { cls, empty, h, icon } from "../lib/dom.js";
import {
  cacheRate,
  clock,
  compact,
  duration,
  ERROR_LABEL,
  full,
  label,
  num,
  pct,
  shortId,
  STATE_LABEL,
  STATES,
  TIER_LABEL,
  totalTokens,
} from "../lib/format.js";
import { keyValues, mono, pageHead, section, segmented, stat, statePill, tag } from "../lib/ui.js";

// ---------- 索引 ----------

function indexRows(cards, filter, state, unreviewedOnly) {
  const needle = filter.trim().toLowerCase();
  return cards.filter(
    (card) =>
      (state === "all" || card.state === state) &&
      (!unreviewedOnly || card.review_skipped) &&
      (!needle || [card.id, card.title, card.project, card.role_id].some((v) => v && v.toLowerCase().includes(needle))),
  );
}

function mountIndex(root) {
  let cards = [];
  let state = "all";
  let unreviewedOnly = false;
  const input = h("input", { class: "search", type: "search", placeholder: "搜尋標題、卡片 ID、專案或職位", "aria-label": "搜尋卡片" });
  const filters = h("div");
  const list = h("div", { class: "page-body" });
  const draw = () => {
    filters.replaceChildren(
      segmented(
        "依狀態篩選",
        [["all", "全部"], ...STATES.map((s) => [s, STATE_LABEL[s]])],
        state,
        (value) => {
          state = value;
          draw();
        },
      ),
      segmented(
        "依審查標記篩選",
        [["all", "全部審查標記"], ["skipped", "未審查"]],
        unreviewedOnly ? "skipped" : "all",
        (value) => {
          unreviewedOnly = value === "skipped";
          draw();
        },
      ),
    );
    if (!cards.length) {
      list.replaceChildren(h("div", { class: "panel" }, empty("history", "還沒有任何卡片", "卡片建立後，每張卡的完整經過都會記錄在這裡。")));
      return;
    }
    const rows = indexRows(cards, input.value, state, unreviewedOnly);
    list.replaceChildren(
      rows.length
        ? h(
            "div",
            { class: "panel table-wrap" },
            h(
              "table",
              { class: "table" },
              h("thead", null, h("tr", null, h("th", null, "卡片"), h("th", null, "狀態"), h("th", null, "專案"), h("th", null, "職位"), h("th", { class: "hide-sm" }, "等級"), h("th", { class: "num" }, "打回"))),
              h(
                "tbody",
                null,
                ...rows.map((card) => {
                  const href = `#/history/${encodeURIComponent(card.id)}`;
                  return h(
                    "tr",
                    { class: "row-link", onclick: () => (location.hash = href) },
                    h(
                      "td",
                      { class: "card-col" },
                      h("a", { class: "card-cell", href }, h("span", { class: "card-cell-title" }, card.title ?? card.id ?? "—", card.kind === "role_request" ? [" ", tag("職位申請", "info")] : null), card.title ? h("span", { class: "mono card-cell-id" }, card.id) : null),
                    ),
                    h("td", null, statePill(card.state), card.review_skipped ? [" ", tag("未審查", "muted")] : null),
                    h("td", null, card.project ?? "—"),
                    h("td", null, card.role_id ?? "—"),
                    h("td", { class: "hide-sm" }, label(TIER_LABEL, card.model_tier)),
                    h("td", { class: cls("num", card.rejection_count && "warn-text") }, card.rejection_count ? String(card.rejection_count) : "—"),
                  );
                }),
              ),
            ),
          )
        : h("div", { class: "panel" }, empty("inbox", "沒有符合條件的卡片", "換個關鍵字或狀態試試。")),
    );
  };
  input.addEventListener("input", draw);
  root.append(pageHead("任務歷史", "選一張卡，看它從開卡到完成的每一步。", input), filters, list);
  return (data) => {
    const order = Object.fromEntries(STATES.map((s, i) => [s, i]));
    cards = STATES.flatMap((s) => data.cards[s] ?? []).sort((a, b) => order[a.state] - order[b.state] || String(b.id).localeCompare(String(a.id)));
    draw();
  };
}

// ---------- 單卡時間軸 ----------

const TRANSITIONS = {
  "null>queued": ["開卡", "進入佇列，等待領取", "neutral"],
  "queued>claimed": ["領單", null, "info"],
  "claimed>in_review": ["提交結果", "執行完成，交給 Runner 檢查", "review"],
  "in_review>done": ["檢查通過", "卡片完成", "ok"],
  "in_review>queued": ["打回", "重新排隊，下次執行會帶上教訓", "warn"],
  "in_review>blocked": ["封鎖", "需要人處理", "bad"],
  "claimed>queued": ["退回佇列", "租約逾期或暫時性失敗，不計入打回", "neutral"],
  "claimed>blocked": ["封鎖", "需要人處理", "bad"],
  "queued>blocked": ["封鎖", "需要人處理", "bad"],
  "blocked>queued": ["解除封鎖", "重新排隊", "info"],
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

function runBlock(run, index, live) {
  const total = totalTokens(run);
  const rate = cacheRate(run);
  const seconds = run.recorded_at != null && run.claimed_at != null ? run.recorded_at - run.claimed_at : null;
  const flags = [];
  if (run.phase === "review") flags.push(tag("獨立審查", "info"));
  if (live) flags.push(tag("執行中", "info"));
  if (run.exit_code != null) flags.push(run.exit_code === 0 ? tag("結束碼 0", "ok") : tag(`結束碼 ${run.exit_code}`, "bad"));
  if (run.error_kind) flags.push(tag(label(ERROR_LABEL, run.error_kind), "bad"));
  if (run.submitted) flags.push(tag("已提交結果", "ok"));
  if (run.resumed) flags.push(tag("續接 session", "muted"));
  if (run.forked) flags.push(tag("分岔 session", "muted"));
  const exploration = usageBreakdown(run.explore_tokens ?? run.exploration_usage);
  const modification = usageBreakdown(run.modify_tokens ?? run.modification_usage);
  return h(
    "div",
    { class: "run" },
    h(
      "div",
      { class: "run-head" },
      h("span", { class: "run-title" }, `執行 #${index}`),
      h("span", { class: "run-who" }, h("strong", null, run.provider ?? "未知 provider"), run.model ? ` / ${run.model}` : ""),
      flags.length ? h("span", { class: "run-flags" }, ...flags) : null,
    ),
    h(
      "div",
      { class: "run-grid" },
      keyValues([
        ["Run", mono(shortId(run.run_id, 12), run.run_id ?? undefined)],
        ["Profile", run.profile],
        ["等級", label(TIER_LABEL, run.model_tier)],
        ["職位版本", run.role_version],
        ["CLI 版本", run.cli_version ? mono(run.cli_version) : null],
        ["耗時", seconds != null ? duration(seconds) : live ? h("span", { "data-started": Math.round(run.claimed_at) }) : "未記錄"],
        run.retrieval_count ? ["檢索", `${run.retrieval_count} 筆`] : null,
      ]),
      h(
        "div",
        { class: "run-cost" },
        h("div", { class: "run-cost-head" }, h("span", { class: "run-cost-total" }, total != null ? compact(total) : "—"), h("span", { class: "muted" }, total != null ? " tokens" : " 未回報用量")),
        tokenBar(run),
        h(
          "div",
          { class: "run-cost-legend" },
          h("span", null, h("i", { class: "sw tok-cached" }), `快取 ${compact(run.cached_input_tokens)}`),
          h("span", null, h("i", { class: "sw tok-uncached" }), `未快取 ${compact(run.uncached_input_tokens)}`),
          h("span", null, h("i", { class: "sw tok-output" }), `輸出 ${compact(run.output_tokens)}`),
        ),
        h("div", { class: "muted small" }, `快取命中率 ${pct(rate)}`, exploration ? ` · 探索 ${exploration}` : "", modification ? ` · 修改 ${modification}` : ""),
      ),
    ),
  );
}

function timeline(data) {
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
    const reason = t.from_state === "in_review" && t.has_reason ? takeReason(t) : null;
    const humanNote = key === "blocked>queued" ? t.note : null;
    if (t.has_reason && !reason && !humanNote) extras.push(tag("已記錄原因", "muted", "原因內容不經讀取 API 公開"));
    if (t.has_lesson) extras.push(tag("附教訓", "muted", "下次執行會帶上這則教訓"));
    if (run) placed.add(run.run_id);
    events.push({ at: t.occurred_at, title, note, tone, extras, run, reason, humanNote });
  }
  for (const run of runs) {
    if (!placed.has(run.run_id)) events.push({ at: run.claimed_at, title: "執行", tone: "info", extras: [], run });
  }
  events.sort((a, b) => (a.at ?? 0) - (b.at ?? 0));
  if (!events.length) return h("div", { class: "panel" }, empty("history", "這張卡還沒有任何紀錄"));
  return h(
    "ol",
    { class: "timeline" },
    ...events.map((event) =>
      h(
        "li",
        { class: cls("tl-item", `tone-${event.tone}`) },
        h("div", { class: "tl-time" }, h("time", { "data-tip": full(event.at), tabindex: 0 }, clock(event.at))),
        h("div", { class: "tl-dot", "aria-hidden": "true" }),
        h(
          "div",
          { class: "tl-body" },
          h("div", { class: "tl-title" }, event.title, ...event.extras.map((x) => [" ", x])),
          event.note ? h("div", { class: "tl-note" }, event.note) : null,
          event.reason ? h("blockquote", { class: "reason" }, h("div", { class: "reason-label" }, "打回原因"), h("div", { class: "reason-text" }, event.reason)) : null,
          event.humanNote ? h("blockquote", { class: "reason is-note" }, h("div", { class: "reason-label" }, "解除時的備註"), h("div", { class: "reason-text" }, event.humanNote)) : null,
          event.run ? runBlock(event.run, runIndex.get(event.run.run_id), event.run.recorded_at == null && (data.card.run_id === event.run.run_id || (event.run.phase === "review" && data.card.state === "in_review"))) : null,
        ),
      ),
    ),
  );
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
  return h(
    "div",
    { class: "stats" },
    stat("執行次數", String(runs.length)),
    stat("打回", String(card.rejection_count ?? 0), card.retry_count ? `重試 ${card.retry_count} 次` : null, card.rejection_count ? "warn" : null),
    stat("Token 成本", total != null ? compact(total) : "—", total != null ? `${num(total)} tokens` : "尚無用量回報"),
    stat("快取命中率", pct(cacheRate(totals)), totals.cached_input_tokens != null ? `快取 ${compact(totals.cached_input_tokens)} tokens` : null),
    stat("累計執行時間", totals.seconds ? duration(totals.seconds) : "—"),
  );
}

function cardContent(card) {
  const acceptance = (card.acceptance ?? []).filter(Boolean);
  if (!card.description && !acceptance.length) return null;
  return h(
    "div",
    { class: "panel pad content" },
    card.description ? [h("div", { class: "content-label" }, "描述"), h("p", { class: "content-text" }, card.description)] : null,
    acceptance.length
      ? [
          h("div", { class: "content-label" }, `驗收標準（${acceptance.length}）`),
          h("ul", { class: "checklist" }, ...acceptance.map((item) => h("li", { class: card.state === "done" ? "is-done" : null }, h("span", { class: "check", "aria-hidden": "true" }), h("span", null, item)))),
        ]
      : null,
  );
}

function unblockPanel(card, keep) {
  const control = keep(`unblock:${card.id}`, () =>
    action({
      text: "放回佇列",
      iconName: "unlock",
      tone: "quiet",
      confirm: {
        title: "把這張卡放回佇列？",
        body: `Runner 會重新派工。打回次數不歸零（目前 ${card.retry_count ?? 0} 次），再被打回超過上限仍會封鎖。`,
        okText: "放回佇列",
        tone: "warn",
      },
      fields: () => ({ note: noteField("備註（選填，記在時間軸與操作紀錄）", "例如：已補上測試資料，可以重跑") }),
      run: ({ note }) => post(`/cards/${encodeURIComponent(card.id)}/unblock`, { note }),
      success: () => `${card.id} 已放回佇列。`,
    }),
  );
  return h(
    "div",
    { class: "panel blocked-panel" },
    h("div", { class: "blocked-text" }, h("div", { class: "blocked-title" }, icon("alert", 16), "這張卡已封鎖，需要人處理"), h("div", { class: "blocked-desc" }, "看過時間軸的原因並處理好後，再放回佇列。")),
    control,
  );
}

function mountCard(root, route) {
  const keep = keeper();
  const head = h("div");
  const body = h("div", { class: "page-body" });
  const back = h("a", { class: "back", href: "#/history" }, icon("arrow", 15), "任務歷史");
  root.append(back, head, body);
  const update = (data) => {
    const card = data.card;
    const meta = [card.project, card.role_id, card.kind === "role_request" ? "職位申請" : "任務", card.model_tier ? `${label(TIER_LABEL, card.model_tier)}等級` : null].filter(Boolean).join(" · ");
    head.replaceChildren(pageHead(card.title ?? h("span", { class: "mono" }, card.id ?? route.param), h("span", null, card.title ? [h("span", { class: "mono id-chip" }, card.id), " "] : null, meta), statePill(card.state)));
    document.title = `${card.title ?? card.id} · 任務歷史 · Agent Org`;
    const notes = [];
    if (card.review_skipped) notes.push(tag("未審查", "muted"));
    if (card.dispatch_hold) notes.push(tag("暫停派工：token 預算不足", "warn"));
    if (card.waiting_capacity) notes.push(tag("等待 provider 額度", "warn"));
    if (card.has_lesson) notes.push(tag("附有教訓", "muted"));
    const content = cardContent(card);
    const flow = section("時間軸", `${(data.transitions ?? []).length} 次狀態變更 · ${(data.runs ?? []).length} 次執行`, h("div", { class: "panel pad" }, timeline(data)));
    body.replaceChildren(
      ...[
        card.state === "blocked" ? unblockPanel(card, keep) : null,
        cardSummary(data),
        notes.length ? h("div", { class: "note-row" }, ...notes) : null,
        content ? h("div", { class: "card-layout" }, flow, h("aside", { class: "card-aside" }, section("卡片內容", null, content))) : flow,
        h("p", { class: "footnote" }, "文字內容經讀取 API 過濾，疑似憑證的字串會顯示為 [redacted]。"),
      ].filter(Boolean),
    );
  };
  update.notFound = () => {
    head.replaceChildren(pageHead(h("span", { class: "mono" }, route.param), "找不到這張卡"));
    body.replaceChildren(h("div", { class: "panel" }, empty("inbox", "找不到這張卡", "ID 可能打錯，或這張卡不在目前的看板上。")));
  };
  return update;
}

export default {
  title: (route) => (route.param ? `${route.param} · 任務歷史` : "任務歷史"),
  load: (route) => (route.param ? get(`/card_history/${encodeURIComponent(route.param)}`) : get("/board")),
  mount: (root, route) => (route.param ? mountCard(root, route) : mountIndex(root)),
};
