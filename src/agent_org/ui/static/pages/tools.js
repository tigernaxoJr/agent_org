// 工具箱：員工自己做的技能與工具。平常不需要人處理，只有要求額外權限時才問。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon, swap } from "../lib/dom.js";
import { compact } from "../lib/format.js";
import { renderMarkdown } from "../lib/markdown.js";
import { roleName, roleNames } from "../lib/roles.js";
import { keyValues, pageHead, rel, section, tag } from "../lib/ui.js";

const RESULT = {
  ok: ["正常", "ok"], needs_ai: ["交給 AI", "info"], needs_person: ["需要人處理", "warn"],
  failed: ["失敗，改用 AI", "bad"], unavailable: ["未執行，改用 AI", "muted"], pending: ["執行中", "info"],
};
// 員工在任務中使用時，結果直接交給該員工。
const CALL_RESULT = { needs_ai: ["由員工判斷", "info"], needs_person: ["由員工轉告", "warn"], failed: ["失敗", "bad"] };
export const toolResult = (status) => RESULT[status] ?? [status, "muted"];
const pathOf = (id) => `/library/${encodeURIComponent(id)}`;
const permissionText = (name) => (name === "board" ? "讀取專案的任務卡" : `讀取網頁 ${name.slice(4)}`);

// org/每日檢查 → 全公司 / 每日檢查
function placeText(path) {
  const [kind, ...rest] = path.split("/");
  const names = kind === "org-skills" ? ["內建技能"] : kind === "org" ? ["全公司", ...rest]
    : [kind === "roles" ? roleName(rest[0]) : `專案 ${rest[0]}`, ...rest.slice(1)];
  return names.join(" / ");
}

function state(item) {
  if (item.built_in) return null;
  if (item.paused) return tag(item.paused === "failures" ? "連續失敗，已暫停" : "已暫停", "warn");
  if (item.version == null) return tag("等待權限", "warn");
  return item.version !== item.newest ? tag(`使用第 ${item.version} 版`, "muted") : null;
}

function usageText(item) {
  const used = item.usage;
  if (item.built_in) return item.roles.length ? `使用：${item.roles.map(roleName).join("、")}` : "目前沒有職位使用";
  if (item.kind !== "tool") return "文字技能";
  if (!used) return item.schedules.length ? "已排程，還沒執行過" : "還沒有使用過";
  return [used.runs ? `排程執行 ${used.runs} 次（${used.without_ai} 次不用 AI）` : null,
    used.calls ? `任務中使用 ${used.calls} 次` : null,
    used.saved_tokens ? `約省 ${compact(used.saved_tokens)} token` : null,
    used.failures ? `失敗 ${used.failures} 次` : null].filter(Boolean).join("，");
}

function permissionCard(item, keep) {
  const answer = (name, text, tone, message) => keep(`${name}:${item.id}:${item.asked.join()}`, () => action({
    text, tone, run: () => post(`${pathOf(item.id)}/${name}`, { permissions: item.asked }), success: () => message,
  }));
  return h("div", { class: "draft" },
    h("span", { class: "chip is-to_review" }, icon("key", 18)),
    h("div", { class: "draft-main" },
      h("strong", null, `允許「${item.title}」：`),
      h("ul", { class: "permission-list" }, item.asked.map((name) => h("li", null, permissionText(name)))),
      h("span", null, `${roleName(item.role_id)}原本沒有這項權限。不允許時，工作仍由 AI 照原本的方式做。`)),
    answer("deny", "不允許", "ghost", "已拒絕，不會再問。"), answer("allow", "允許", "primary", `「${item.title}」可以使用了。`));
}

function itemRow(item) {
  return h("li", null, h("a", { class: "req", href: `#/tools/${encodeURIComponent(item.id)}`, "data-key": `tool:${item.id}` },
    h("span", { class: "chip is-brand" }, icon(item.kind === "tool" ? "gear" : "book", 18)),
    h("span", { class: "req-main" }, h("strong", null, item.title), h("span", null, item.description),
      h("span", { class: "tool-use" }, usageText(item))),
    state(item), h("span", { class: "req-go" }, icon("chevron", 14))));
}

function list(view) {
  const keep = keeper();
  const body = h("div", { class: "page-body" });
  view.append(pageHead("工具箱", "員工把重複的做法存成技能或工具，之後直接沿用。工具由程式執行，不用 AI。"), body);
  return (items) => {
    const asking = items.filter((item) => item.asked.length);
    const places = new Map();
    const rank = { org: 0, projects: 1, roles: 2, "org-skills": 3 };
    for (const item of [...items].sort((a, b) => rank[a.path.split("/")[0]] - rank[b.path.split("/")[0]] || a.path.localeCompare(b.path))) {
      places.set(item.path, [...(places.get(item.path) ?? []), item]);
    }
    swap(body,
      items.some((item) => !item.built_in) ? null : empty("flask", "員工還沒有做出技能或工具",
        "排程完成兩次後，系統會請員工判斷步驟是否固定。也可以在對話請執行長安排。"),
      asking.length ? section("要求額外權限", null, h("div", { class: "drafts" }, asking.map((item) => permissionCard(item, keep)))) : null,
      [...places].map(([path, rows]) => section(placeText(path), h("span", { class: "mono", "data-tip": "路徑決定誰能使用" }, path),
        h("ul", { class: "tool-list panel" }, rows.map(itemRow)))));
  };
}

function pathEditor(item, places) {
  const [kind, name] = item.path.split("/");
  const scope = kind === "org" ? "org" : `${kind}/${name}`;
  const folder = item.path.slice(scope.length + 1);
  const options = new Map([["org", "全公司"], ...places, [scope, placeText(scope)]]);
  const select = h("select", { class: "form-input", "aria-label": "誰能使用" },
    [...options].map(([value, text]) => h("option", { value, selected: value === scope }, text)));
  const input = h("input", { class: "form-input", value: folder, maxlength: 129, spellcheck: false, placeholder: "例如 daily-checks" });
  const error = h("div");
  const save = button("儲存路徑", { onclick: async () => {
    save.disabled = true;
    error.replaceChildren();
    try {
      await post(`${pathOf(item.id)}/assign`, { path: [select.value, input.value.trim()].filter(Boolean).join("/") });
      toast("已更新路徑");
      requestRefresh();
    } catch (failure) {
      error.replaceChildren(errorBlock(failure));
    } finally {
      save.disabled = false;
    }
  } });
  return h("div", { class: "tool-path" },
    h("label", { class: "field" }, h("span", { class: "field-label" }, "誰能使用"), select),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "資料夾（選填，英文小寫）"), input), save, error);
}

function detail(view, id) {
  let keep = keeper();
  let shown;
  const body = h("div", { class: "page-body tool-page" });
  view.append(h("a", { class: "back", href: "#/tools" }, icon("arrow", 15), "工具箱"), body);
  const update = ({ item, places }) => {
    if (item.built_in) {
      swap(body, pageHead(item.title, item.description),
        section("內建技能", h("span", { class: "mono" }, item.id), h("div", { class: "panel pad" }, h("p", { class: "muted" }, `${usageText(item)}。隨 Agent Org 提供，只能查看。`))),
        section("說明", null, h("div", { class: "panel pad" }, renderMarkdown(item.text))));
      return;
    }
    const version = `${item.version}:${item.newest}:${item.paused}:${item.path}`;
    if (version !== shown) keep = keeper();
    shown = version;
    const control = (name, text, message, extra = {}) => keep(name, () => action({
      text, run: () => post(`${pathOf(id)}/${name}`, extra.body), success: () => message, ...extra,
    }));
    const held = item.permissions.filter((name) => !item.asked.includes(name) && !item.denied.includes(name));
    swap(body,
      pageHead(item.title, item.description,
        item.can_withdraw ? control("withdraw", "還原上一版", "已還原上一版", {
          body: { version: item.version },
          confirm: { title: `停用第 ${item.version} 版？`, body: "會改用前一版。", okText: "還原" },
        }) : null,
        item.paused ? control("resume", "恢復使用", "已恢復使用") : control("pause", "暫停", "已暫停", {
          confirm: { title: "暫停使用？", body: "用到它的排程會改由 AI 執行。", okText: "暫停" },
        })),
      item.asked.length ? h("div", { class: "drafts" }, permissionCard(item, keep)) : null,
      section("概況", state(item), h("div", { class: "panel pad" }, keyValues([
        ["負責", h("a", { class: "link", href: `#/roles/${encodeURIComponent(item.role_id)}` }, roleName(item.role_id))],
        ["代號", h("span", { class: "mono" }, `${item.id} · v${item.version ?? item.newest}`)],
        ["使用", usageText(item)],
        item.kind === "tool" ? ["權限", item.permissions.length ? h("ul", { class: "permission-list" },
          held.map((name) => h("li", null, permissionText(name))),
          item.denied.map((name) => h("li", null, permissionText(name), " ", tag("不允許", "bad")))) : "只使用排程給的資料，不能連網或讀取檔案"] : null,
        item.schedules.length ? ["排程", item.schedules.map((row) => h("div", null,
          h("a", { class: "link", href: `#/schedules/${encodeURIComponent(row.project)}` }, row.title)))] : null,
        item.requested_path ? ["申請中", [`想放到「${placeText(item.requested_path)}」，執行長會在下次對話時決定。`]] : null,
      ]))),
      section("路徑", h("span", { class: "mono" }, item.path), keep("path", () => h("div", { class: "panel pad" }, pathEditor(item, places)))),
      item.kind === "tool" ? section("最近執行", null, item.runs.length
        ? h("div", { class: "table-wrap" }, h("table", { class: "table is-stack" },
          h("thead", null, h("tr", null, ["時間", "使用者", "結果", "說明", "任務"].map((text) => h("th", null, text)))),
          h("tbody", null, item.runs.map((run) => {
            const [text, tone] = run.role_id && CALL_RESULT[run.status] || toolResult(run.status);
            return h("tr", null, h("td", { "data-label": "時間" }, rel(run.finished_at)), h("td", { "data-label": "使用者" }, run.role_id ? roleName(run.role_id) : "排程"),
              h("td", { "data-label": "結果" }, tag(text, tone)),
              h("td", { "data-label": "說明" }, run.summary ?? "—"),
              h("td", { "data-label": "任務" }, run.card_id ? h("a", { class: "mono link", href: `#/history/${encodeURIComponent(run.card_id)}` }, run.card_id) : "—"));
          }))))
        : h("div", { class: "panel pad muted" }, "還沒有執行紀錄。")) : null,
      section("說明", null, h("div", { class: "panel pad" }, renderMarkdown(item.text))),
      item.code ? keep("code", () => h("details", { class: "run" },
        h("summary", null, icon("chevron", 14), h("span", { class: "run-name" }, "程式"), h("span", { class: "run-who" }, `通過 ${item.cases} 個測試案例`)),
        h("pre", { class: "tool-code" }, item.code))) : null,
      section("版本", null, h("div", { class: "panel pad" }, h("ul", { class: "tool-versions" }, item.versions.map((row) => h("li", null,
        h("strong", null, `第 ${row.version} 版`), rel(row.created_at), h("span", { class: "muted" }, roleName(row.who)),
        row.version === item.version ? tag("使用中", "ok") : row.withdrawn ? tag("已還原", "muted") : null))))),
    );
  };
  update.notFound = () => body.replaceChildren(empty("flask", "找不到這個技能或工具"));
  return update;
}

export default {
  title: () => "工具箱",
  load: async (route) => {
    if (!route.param) return get("/library");
    const [item, projects] = await Promise.all([get(pathOf(route.param)), get("/projects")]);
    return { item, places: [...projects.map(({ id }) => [`projects/${id}`, `專案 ${id}`]), ...roleNames().map(([id, name]) => [`roles/${id}`, name])] };
  },
  mount: (view, route) => (route.param ? detail(view, route.param) : list(view)),
};
