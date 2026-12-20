// 看板：各狀態欄與「誰正在做」。

import { get } from "../lib/api.js";
import { cls, empty, h, icon } from "../lib/dom.js";
import { HOLD_LABEL, label, shortId, STATE_LABEL, STATES, TIER_LABEL } from "../lib/format.js";
import { mono, pageHead, rel, section, statePill, tag } from "../lib/ui.js";

const COLUMN_LIMIT = { done: 12, blocked: 20 };

function runLine(run) {
  const provider = run.provider ?? "未知 provider";
  return [h("span", { class: "strong" }, provider), run.model ? h("span", { class: "muted" }, ` / ${run.model}`) : null];
}

function elapsed(run) {
  return h("span", { class: "mono tabular", "data-started": run.started });
}

// 把「已執行秒數」換成開始時間（取整秒），輪詢結果才會在沒變化時保持相同。
async function load() {
  const data = await get("/board");
  const now = Date.now() / 1000;
  data.active_runs = (data.active_runs ?? []).map(({ elapsed_seconds, ...run }) => ({
    ...run,
    started: Math.round(now - (elapsed_seconds ?? 0)),
  }));
  return data;
}

function distribution(counts, total) {
  return h(
    "div",
    { class: "dist", role: "img", "aria-label": STATES.map((s) => `${STATE_LABEL[s]} ${counts[s] ?? 0}`).join("，") },
    ...STATES.filter((s) => counts[s]).map((s) =>
      h("span", { class: cls("dist-seg", `st-${s}`), style: { "flex-grow": counts[s] }, "data-tip": `${STATE_LABEL[s]}：${counts[s]} 張（${Math.round((counts[s] / total) * 100)}%）` }),
    ),
  );
}

function summary(data) {
  const total = STATES.reduce((sum, s) => sum + (data.counts[s] ?? 0), 0);
  return h(
    "div",
    { class: "summary panel" },
    h(
      "div",
      { class: "summary-counts" },
      ...STATES.map((s) =>
        h(
          "div",
          { class: "summary-item" },
          h("div", { class: "summary-label" }, h("span", { class: cls("dot", `st-${s}`) }), STATE_LABEL[s]),
          h("div", { class: cls("summary-value", !data.counts[s] && "is-zero") }, String(data.counts[s] ?? 0)),
        ),
      ),
    ),
    total ? distribution(data.counts, total) : null,
  );
}

function cardCell(id, title) {
  const href = `#/history/${encodeURIComponent(id)}`;
  return h("a", { class: "card-cell", href }, h("span", { class: "card-cell-title" }, title ?? id ?? "—"), title ? h("span", { class: "mono card-cell-id" }, id) : null);
}

function activeTable(runs, titles) {
  if (!runs.length) {
    return h("div", { class: "panel quiet" }, h("div", { class: "quiet-line" }, icon("pulse", 16), "目前沒有執行中的工作。新卡被領取後會出現在這裡。"));
  }
  return h(
    "div",
    { class: "panel table-wrap" },
    h(
      "table",
      { class: "table" },
      h(
        "thead",
        null,
        h("tr", null, h("th", null, "卡片"), h("th", null, "狀態"), h("th", null, "職位"), h("th", null, "Provider / 模型"), h("th", { class: "hide-sm" }, "Profile"), h("th", { class: "hide-sm" }, "Run"), h("th", { class: "num" }, "已執行")),
      ),
      h(
        "tbody",
        null,
        ...runs.map((run) =>
          h(
            "tr",
            { class: "row-link", onclick: () => (location.hash = `#/history/${encodeURIComponent(run.card_id)}`) },
            h("td", null, cardCell(run.card_id, titles.get(run.card_id))),
            h("td", null, statePill(run.state)),
            h("td", null, run.role_id ?? "—"),
            h("td", null, runLine(run)),
            h("td", { class: "hide-sm" }, run.profile ?? "—"),
            h("td", { class: "hide-sm" }, mono(shortId(run.run_id), run.run_id ?? undefined)),
            h("td", { class: "num" }, elapsed(run)),
          ),
        ),
      ),
    ),
  );
}

function cardItem(card, run) {
  const badges = [];
  if (card.review_skipped) badges.push(tag("未審查", "muted"));
  if (card.kind === "role_request") badges.push(tag("職位申請", "info"));
  if (card.kind === "human_action") badges.push(tag("需要人類", "warn"));
  if (card.rejection_count) badges.push(tag(`打回 ${card.rejection_count}`, "warn", `已被驗收打回 ${card.rejection_count} 次`));
  else if (card.retry_count) badges.push(tag(`重試 ${card.retry_count}`, "warn"));
  if (card.dispatch_hold) badges.push(tag(label(HOLD_LABEL, card.dispatch_hold), "warn", "token 預算不足，暫不派工"));
  if (card.waiting_capacity) {
    badges.push(tag("等待額度", "warn", card.capacity_reset_at ? "provider 額度重置後再派工" : "等待 provider 額度恢復"));
  }
  if (card.has_lesson) badges.push(tag("有教訓", "muted", "這張卡附有上次打回留下的教訓"));
  const href = `#/history/${encodeURIComponent(card.id)}`;
  return h(
    "a",
    { class: cls("kcard", `st-${card.state}`, run && "is-live"), href },
    h(
      "div",
      { class: "kcard-top" },
      h("span", { class: "mono kcard-id" }, card.id ?? "（無法顯示的 ID）"),
      card.model_tier ? h("span", { class: "tier", "data-tip": "路由等級" }, label(TIER_LABEL, card.model_tier)) : null,
    ),
    card.title ? h("div", { class: "kcard-title" }, card.title) : null,
    h("div", { class: "kcard-meta" }, card.project ?? "—", h("span", { class: "sep" }, "·"), card.role_id ?? "—"),
    run
      ? h(
          "div",
          { class: "kcard-run" },
          h("span", { class: "live-dot" }),
          h("span", { class: "kcard-run-who" }, runLine(run)),
          elapsed(run),
        )
      : null,
    card.waiting_capacity && card.capacity_reset_at ? h("div", { class: "kcard-note" }, "額度重置：", rel(card.capacity_reset_at)) : null,
    card.state === "claimed" && card.lease_expires_at ? h("div", { class: "kcard-note" }, "租約到期：", rel(card.lease_expires_at)) : null,
    badges.length ? h("div", { class: "kcard-badges" }, ...badges) : null,
  );
}

function column(state, cards, runs) {
  const limit = COLUMN_LIMIT[state];
  const shown = limit ? cards.slice(-limit).reverse() : cards;
  return h(
    "section",
    { class: cls("column", `st-${state}`), "aria-label": STATE_LABEL[state] },
    h("header", { class: "column-head" }, h("span", { class: cls("dot", `st-${state}`) }), h("span", { class: "column-title" }, STATE_LABEL[state]), h("span", { class: "column-count" }, String(cards.length))),
    h(
      "div",
      { class: "column-body" },
      shown.length ? shown.map((card) => cardItem(card, runs.get(card.id))) : h("div", { class: "column-empty" }, "沒有卡片"),
      limit && cards.length > limit ? h("a", { class: "column-more", href: "#/history" }, `另有 ${cards.length - limit} 張，到任務歷史查看`) : null,
    ),
  );
}

export default {
  title: () => "看板",
  load,
  mount(root) {
    const status = h("div", { class: "head-status" });
    const banner = h("div");
    const body = h("div", { class: "page-body" });
    root.append(pageHead("看板", "看板是唯一真實來源：卡片狀態、誰在做、做了多久。", status), banner, body);
    return (data) => {
      status.replaceChildren(
        data.stopped ? tag("已暫停派工", "bad") : tag("派工中", "ok"),
        h("a", { class: "tag-link", href: "#/settings", "data-tip": "到設定切換" }, data.review_enabled ? tag("獨立審查開啟", "ok") : tag("獨立審查關閉", "muted")),
      );
      banner.replaceChildren(
        data.stopped
          ? h("div", { class: "banner tone-bad" }, icon("alert", 16), h("span", null, "派工已暫停：進行中的工作會做完，但不會再領新卡。恢復請執行 ", h("code", null, "org resume-dispatch"), "。"))
          : "",
      );
      const total = STATES.reduce((sum, s) => sum + (data.counts[s] ?? 0), 0);
      const runs = new Map((data.active_runs ?? []).map((run) => [run.card_id, run]));
      if (!total) {
        body.replaceChildren(
          summary(data),
          h("div", { class: "panel" }, empty("inbox", "看板上還沒有卡片", "orchestrator 開卡後會出現在這裡；也可以用 org chat 和 orchestrator 對話開卡。")),
        );
        return;
      }
      body.replaceChildren(
        summary(data),
        section("正在進行", `${runs.size} 個 run`, activeTable(data.active_runs ?? [], new Map(STATES.flatMap((s) => data.cards[s] ?? []).map((c) => [c.id, c.title])))),
        section(
          "各狀態",
          null,
          h("div", { class: "columns" }, ...STATES.map((s) => column(s, data.cards[s] ?? [], runs))),
        ),
      );
    };
  },
};
