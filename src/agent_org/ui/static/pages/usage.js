// 用量：依日期、職位、provider、階段統計 token 與快取命中率。

import { get } from "../lib/api.js";
import { cls, empty, h } from "../lib/dom.js";
import { cacheRate, compact, num, pct, totalTokens } from "../lib/format.js";
import { figures, pageHead, roleCell, section, segmented } from "../lib/ui.js";

const GROUPS = [
  ["date", "日期"],
  ["role", "職位"],
  ["provider", "服務"],
  ["phase", "階段"],
];
const PHASE_NAMES = { explore: "探索", modify: "修改", unavailable: "無法區分" };
const RANGES = [
  ["7", "7 天"],
  ["30", "30 天"],
  ["90", "90 天"],
  ["all", "全部"],
];
const SERIES = [
  ["cached_input_tokens", "cached", "快取輸入"],
  ["uncached_input_tokens", "uncached", "未快取輸入"],
  ["output_tokens", "output", "輸出"],
];

function options(route) {
  const group = route.query.get("group");
  const range = route.query.get("range");
  return {
    group: GROUPS.some(([k]) => k === group) ? group : "date",
    range: RANGES.some(([k]) => k === range) ? range : "30",
  };
}

const TIME_ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone;

// 本機日期（YYYY-MM-DD）；用量 API 以同一個時區分組。
function isoDay(date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function sinceDay(range) {
  if (range === "all") return null;
  const day = new Date();
  day.setHours(0, 0, 0, 0);
  day.setDate(day.getDate() - Number(range) + 1);
  return isoDay(day);
}

function tip(row) {
  const total = totalTokens(row);
  return [
    row.group,
    `合計 ${num(total)} tokens · ${row.runs} 次執行`,
    ...SERIES.map(([key, , text]) => `${text} ${num(row[key])}`),
    `快取命中率 ${pct(row.cache_hit_rate)}`,
  ].join("\n");
}

function stack(row, scale, vertical) {
  const total = totalTokens(row) ?? 0;
  const size = scale ? (total / scale) * 100 : 0;
  return h(
    "div",
    { class: cls("stack", total === 0 && "is-zero"), style: { [vertical ? "height" : "width"]: `${size}%` } },
    ...SERIES.filter(([key]) => row[key]).map(([key, slug]) => h("span", { class: `tok-${slug}`, style: { "flex-grow": row[key] } })),
  );
}

function niceMax(value) {
  if (!value) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  const step = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((s) => s * power >= value);
  return step * power;
}

function legend() {
  return h("div", { class: "legend" }, ...SERIES.map(([, slug, text]) => h("span", null, h("i", { class: `sw tok-${slug}` }), text)));
}

// 圖對報讀軟體就是一句話，每一筆的數字在下方表格。
function described(name, rows) {
  const total = (row) => totalTokens(row) ?? 0;
  const top = rows.reduce((best, row) => (total(row) > total(best) ? row : best), rows[0]);
  return { role: "img", "aria-label": `${name}，合計 ${compact(rows.reduce((sum, row) => sum + total(row), 0))} token，最多的是 ${top.group}（${compact(total(top))}）。詳細數字在下方表格。` };
}

function dateChart(rows, range) {
  const byDay = new Map(rows.map((r) => [r.group, r]));
  let days = rows.map((r) => r.group);
  if (range !== "all") {
    days = [];
    const start = new Date(`${sinceDay(range)}T00:00:00`);
    for (let i = 0; i < Number(range); i += 1) {
      const day = new Date(start);
      day.setDate(start.getDate() + i);
      days.push(isoDay(day));
    }
  }
  const data = days.map((day) => byDay.get(day) ?? { group: day, runs: 0 });
  const max = niceMax(Math.max(0, ...data.map((r) => totalTokens(r) ?? 0)));
  const every = Math.ceil(data.length / 10);
  return h(
    "div",
    { class: "vchart", ...described("每日用量長條圖", data) },
    h(
      "div",
      { class: "vchart-plot" },
      h("div", { class: "vchart-grid" }, ...[1, 0.5, 0].map((f) => h("div", { class: "gridline" }, h("span", null, compact(max * f))))),
      h(
        "div",
        { class: "vchart-bars" },
        ...data.map((row) => h("div", { class: "vbar", "data-tip": row.runs ? tip(row) : `${row.group}\n沒有執行` }, stack(row, max, true))),
      ),
    ),
    h(
      "div",
      { class: "vchart-x" },
      // 從最新的一天往回標，間隔固定；手機上再隱藏一半。
      ...data.map((row, i) => {
        const back = data.length - 1 - i;
        return h("span", { class: (back / every) % 2 ? "is-minor" : null }, back % every === 0 ? h("i", null, row.group.slice(5).replace("-", "/")) : null);
      }),
    ),
  );
}

function barList(rows) {
  const sorted = [...rows].sort((a, b) => (totalTokens(b) ?? 0) - (totalTokens(a) ?? 0));
  const max = Math.max(0, ...sorted.map((r) => totalTokens(r) ?? 0));
  return h(
    "div",
    { class: "hbars", ...described("用量比較長條圖", sorted) },
    ...sorted.map((row) =>
      h(
        "div",
        { class: "hbar", "data-tip": tip(row) },
        h("div", { class: "hbar-label" }, row.group),
        h("div", { class: "hbar-track" }, stack(row, max, false)),
        h("div", { class: "hbar-value" }, compact(totalTokens(row))),
      ),
    ),
  );
}

function table(rows, group) {
  const name = GROUPS.find(([k]) => k === group)[1];
  const sorted = group === "date" ? [...rows].reverse() : [...rows].sort((a, b) => (totalTokens(b) ?? 0) - (totalTokens(a) ?? 0));
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: "table usage-table" },
      h("thead", null, h("tr", null, h("th", null, name), h("th", { class: "num is-extra" }, "執行"), h("th", { class: "num is-extra" }, "快取輸入"), h("th", { class: "num is-extra" }, "未快取輸入"), h("th", { class: "num is-extra" }, "輸出"), h("th", { class: "num" }, "合計"), h("th", { class: "rate-col", "data-tip": "快取輸入 ÷（快取輸入 + 未快取輸入）" }, "快取命中率"))),
      h(
        "tbody",
        null,
        ...sorted.map((row) => {
          const unmeasured = Math.max(0, row.runs - Math.min(...Object.values(row.measured_runs ?? { x: row.runs })));
          return h(
            "tr",
            null,
            h("td", { class: "stack-title" }, group === "role" ? roleCell(row.group) : row.group),
            h("td", { class: "num is-extra" }, String(row.runs), unmeasured ? h("span", { class: "muted small", "data-tip": `${unmeasured} 次執行沒有完整的用量回報` }, `（${unmeasured} 次缺）`) : null),
            h("td", { class: "num is-extra" }, num(row.cached_input_tokens)),
            h("td", { class: "num is-extra" }, num(row.uncached_input_tokens)),
            h("td", { class: "num is-extra" }, num(row.output_tokens)),
            h("td", { class: "num strong" }, num(totalTokens(row))),
            h(
              "td",
              { class: "rate-col" },
              h("div", { class: "rate" }, h("div", { class: "rate-track" }, row.cache_hit_rate != null ? h("span", { style: { width: `${row.cache_hit_rate * 100}%` } }) : null), h("span", { class: "rate-value" }, pct(row.cache_hit_rate))),
            ),
          );
        }),
      ),
    ),
  );
}

export default {
  title: () => "用量",
  async load(route) {
    const { group, range } = options(route);
    const since = sinceDay(range);
    const params = new URLSearchParams({ group_by: group });
    if (since) params.set("since", since);
    if (["date", "phase"].includes(group) && TIME_ZONE) params.set("tz", TIME_ZONE);
    let data;
    try {
      data = await get(`/usage?${params}`);
    } catch (error) {
      // 伺服器不認得瀏覽器的時區名稱時，改用伺服器的本機時區。
      if (error.status !== 400 || !params.has("tz")) throw error;
      params.delete("tz");
      data = await get(`/usage?${params}`);
    }
    return { ...data, range };
  },
  mount(root, route) {
    const controls = h("div", { class: "controls" });
    const body = h("div", { class: "page-body" });
    let current = options(route);
    const go = (next) => location.replace(`#/usage?group=${next.group}&range=${next.range}`);
    const drawControls = () =>
      controls.replaceChildren(
        segmented("分組方式", GROUPS, current.group, (group) => go({ ...current, group })),
        segmented("時間範圍", RANGES, current.range, (range) => go({ ...current, range })),
      );
    drawControls();
    root.append(pageHead("用量", "AI 處理工作時用掉的 token，也就是服務計算用量的單位。"), controls, body);
    const update = (data) => {
      const byPhase = data.group_by === "phase";
      const raw = data.rows ?? [];
      const rows = byPhase ? raw.map((row) => ({ ...row, group: PHASE_NAMES[row.group] ?? row.group })) : raw;
      const rangeText = RANGES.find(([k]) => k === data.range)?.[1];
      if (!rows.length) {
        body.replaceChildren(empty("usage", data.range === "all" ? "還沒有用量紀錄" : `最近 ${rangeText}沒有用量紀錄`, "任務執行後會在這裡顯示模型用量。"));
        return;
      }
      const totals = { runs: 0 };
      for (const row of rows) {
        totals.runs += row.runs;
        for (const [key] of SERIES) if (row[key] != null) totals[key] = (totals[key] ?? 0) + row[key];
      }
      const input = (totals.cached_input_tokens ?? 0) + (totals.uncached_input_tokens ?? 0);
      const groupName = GROUPS.find(([k]) => k === data.group_by)?.[1] ?? "";
      const chartRows = ["explore", "modify"].map((phase) => ({
        ...(raw.find((row) => row.group === phase) ?? {
          runs: 0, cached_input_tokens: 0, uncached_input_tokens: 0, output_tokens: 0,
        }),
        group: PHASE_NAMES[phase],
      }));
      const classified = chartRows.reduce((sum, row) => sum + (totalTokens(row) ?? 0), 0);
      const phaseRows = chartRows.map((row) => ({
        ...row,
        group: classified ? `${row.group} ${pct((totalTokens(row) ?? 0) / classified, 1)}` : row.group,
      }));
      body.replaceChildren(
        figures(
          { label: "合計 token", value: compact(totalTokens(totals)) },
          { label: "輸入", value: compact(input), note: `其中快取 ${compact(totals.cached_input_tokens)}` },
          { label: "輸出", value: compact(totals.output_tokens) },
          { label: "快取命中率", value: pct(cacheRate(totals), 1) },
          byPhase ? null : { label: "執行次數", value: num(totals.runs) },
        ),
        byPhase
          ? section("探索／修改比例", "依可區分的 token 計算，含估算值。", legend(),
              h("div", { class: "chart" }, classified ? barList(phaseRows) : h("p", { class: "muted" }, "這段期間沒有可區分階段的用量。")))
          : section(`每${groupName === "日期" ? "日" : `個${groupName}的`}用量`, legend(), h("div", { class: "chart" }, data.group_by === "date" ? dateChart(rows, data.range) : barList(rows))),
        section("明細", rangeText === "全部" ? "全部期間" : `最近 ${rangeText}`, table(rows, data.group_by)),
      );
    };
    update.route = (next) => {
      current = options(next);
      drawControls();
    };
    return update;
  },
};
