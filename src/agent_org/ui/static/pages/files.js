// 成果：各任務交回並保存的檔案。查找、下載、刪除與空間上限。

import { action, button } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { artifactLinks, artifactName, bytes, GB, zipHref } from "../lib/artifacts.js";
import { cls, empty, h, swap } from "../lib/dom.js";
import { projectFilter } from "../lib/project-filter.js";
import { roleName } from "../lib/roles.js";
import { pageHead, rel, roleCell, segmented, tag } from "../lib/ui.js";

const GROUP_PAGE = 40;
const DELETE_BATCH = 200;
const STATUS = {
  accepted: ["已通過", "ok"],
  pending: ["尚未通過", "warn", "這張任務還沒通過驗收"],
  superseded: ["舊版", "muted", "重做前的版本，30 天後自動清理"],
  cancelled: ["已取消", "muted", "已取消任務的檔案，30 天後自動清理"],
};
const OLD = new Set(["superseded", "cancelled"]);

const keyOf = (item) => `${item.run_id}/${item.path}`;

const read = (route) => ({
  text: route.query.get("q") ?? "",
  project: route.query.get("project") ?? "",
  role: route.query.get("role") ?? "",
  sort: route.query.get("sort") === "size" ? "size" : "new",
  old: route.query.get("old") === "1",
});

// 同一次交件的檔案放在一起。
function group(items, sort) {
  const groups = new Map();
  for (const item of items) {
    let found = groups.get(item.run_id);
    if (!found) groups.set(item.run_id, (found = { id: item.run_id, head: item, files: [], size: 0 }));
    found.files.push(item);
    found.size += item.size;
  }
  const list = [...groups.values()];
  if (sort !== "size") return list.sort((a, b) => b.head.created_at - a.head.created_at);
  for (const each of list) each.files.sort((a, b) => b.size - a.size);
  return list.sort((a, b) => b.size - a.size);
}

function mount(root, route) {
  let data = null;
  let filters = read(route);
  let limitGroups = GROUP_PAGE;
  let chosen = []; // 目前畫面上被勾選的檔案。
  const picked = new Set();

  const search = h("input", { class: "search", type: "search", value: filters.text, placeholder: "搜尋檔名或任務", "aria-label": "搜尋成果" });
  const projects = projectFilter((project) => change({ project }));
  const roles = h("select", { class: "form-input project-filter", "aria-label": "依職位篩選", "data-kept": "", onchange: () => change({ role: roles.value }) });
  let roleKey;

  const used = h("strong");
  const quota = h("span", { class: "muted" });
  const fill = h("span");
  const meter = h("div", { class: "meter", role: "meter", "aria-label": "成果空間用量", "aria-valuemin": "0", "aria-valuemax": "100" }, fill);
  const note = h("p", { class: "small", hidden: true });
  const resize = action({
    text: "調整上限",
    tone: "ghost",
    floating: true,
    confirm: { title: "成果空間上限", body: "滿了以後，有產出的任務會停在驗收中。不會自動刪除任何檔案。", okText: "儲存" },
    fields: () => {
      const input = h("input", { class: "form-input", type: "number", min: "0.1", step: "0.1", value: String(Math.round((data.quota_bytes / GB) * 10) / 10), "data-kept": "" });
      input.wrapper = h("label", { class: "field" }, h("span", { class: "field-label" }, "上限（GB）"), input);
      return { gb: input };
    },
    run: ({ gb }) => post("/artifacts/quota", { bytes: Math.round(Number(gb) * GB) }),
    success: () => "已更新上限。",
  });
  const usage = h("div", { class: "files-usage", hidden: true },
    h("div", { class: "files-usage-line" }, h("span", null, "已使用 ", used, " ", quota), resize), meter, note);

  const controls = h("div", { class: "history-filters" });
  const list = h("div", { class: "files-list" });

  const summary = h("span");
  const remove = action({
    text: "刪除",
    floating: true,
    confirm: {
      title: "刪除勾選的檔案？",
      body: () => `刪除後無法復原。${chosen.some((item) => item.needed) ? "其中有後面任務還要用的檔案。" : ""}`,
      okText: "刪除",
      tone: "bad",
    },
    run: async () => {
      const files = chosen.map(({ run_id, path }) => ({ run_id, path }));
      const total = { removed: 0, freed_bytes: 0 };
      for (let i = 0; i < files.length; i += DELETE_BATCH) {
        const result = await post("/artifacts/delete", { files: files.slice(i, i + DELETE_BATCH) });
        total.removed += result.removed;
        total.freed_bytes += result.freed_bytes;
      }
      picked.clear();
      return total;
    },
    success: (result) => `已刪除 ${result.removed} 個檔案，空出 ${bytes(result.freed_bytes)}。`,
  });
  const bulk = h("div", { class: "files-bulk", hidden: true }, summary,
    button("取消勾選", { tone: "ghost", onclick: () => { picked.clear(); paint(); } }), remove);

  root.append(pageHead("成果", "各職位交回並保存的檔案。", projects.element, roles, search), usage, controls, list, bulk);

  function change(next) {
    filters = { ...filters, ...next };
    limitGroups = GROUP_PAGE;
    const query = new URLSearchParams();
    if (filters.text.trim()) query.set("q", filters.text.trim());
    if (filters.project) query.set("project", filters.project);
    if (filters.role) query.set("role", filters.role);
    if (filters.sort !== "new") query.set("sort", filters.sort);
    if (filters.old) query.set("old", "1");
    window.history.replaceState(null, "", `#/files${query.size ? `?${query}` : ""}`);
    paint();
  }

  function visible() {
    const needle = filters.text.trim().toLowerCase();
    return data.items.filter((item) =>
      (filters.old || !OLD.has(item.status))
      && (!filters.project || item.project === filters.project)
      && (!filters.role || item.role_id === filters.role)
      && (!needle || [artifactName(item.path), item.card_title, item.card_id].some((text) => text?.toLowerCase().includes(needle))));
  }

  function checkbox(key, labelText, files) {
    const count = files.filter((item) => picked.has(keyOf(item))).length;
    const box = h("input", {
      type: "checkbox", "data-kept": "", "data-key": key, "aria-label": labelText, checked: count === files.length,
      onchange: () => {
        for (const item of files) picked[box.checked ? "add" : "delete"](keyOf(item));
        paint();
      },
    });
    box.indeterminate = count > 0 && count < files.length;
    return box;
  }

  function fileRow(item) {
    return h("li", null,
      checkbox(`pick:${keyOf(item)}`, `勾選 ${artifactName(item.path)}`, [item]),
      h("span", { class: "mono files-name" }, artifactName(item.path)),
      h("span", { class: "files-size" }, bytes(item.size)),
      h("span", { class: "files-links" }, ...artifactLinks(item.run_id, item.path)));
  }

  function groupView({ id, head, files, size }) {
    const [text, tone, tip] = STATUS[head.status] ?? STATUS.pending;
    const title = head.card_title || head.card_id;
    return h("section", { class: cls("files-group", OLD.has(head.status) && "is-old") },
      h("header", { class: "files-head" },
        checkbox(`all:${id}`, `勾選「${title}」列出的檔案`, files),
        h("div", { class: "files-title" },
          h("h2", null, h("a", { href: `#/history/${encodeURIComponent(head.card_id)}`, "data-key": `card:${id}` }, title)),
          h("div", { class: "files-meta" },
            roleCell(head.role_id, 18),
            head.project ? h("span", null, head.project) : null,
            rel(head.created_at),
            head.version > 1 ? h("span", null, `第 ${head.version} 版`) : null)),
        tag(text, tone, tip),
        h("span", { class: "files-size" }, bytes(size)),
        // 佔住和檔案列連結一樣的寬度，大小欄才會對齊。
        h("span", { class: "files-links" },
          OLD.has(head.status) ? null : h("a", { class: "link small", href: zipHref(head.card_id), download: "", "data-key": `zip:${id}`, "aria-label": `下載「${title}」的全部檔案` }, "全部下載"))),
      h("ul", null, files.map(fileRow)));
  }

  function paintUsage() {
    const share = data.quota_bytes ? data.total_bytes / data.quota_bytes : 0;
    const tone = share >= 1 ? "bad" : share >= 0.8 ? "warn" : null;
    usage.hidden = false;
    usage.className = cls("files-usage", tone && `tone-${tone}`);
    used.textContent = bytes(data.total_bytes);
    quota.textContent = `／上限 ${bytes(data.quota_bytes)}`;
    fill.style.width = `${Math.min(100, share * 100)}%`;
    meter.setAttribute("aria-valuenow", String(Math.min(100, Math.round(share * 100))));
    note.hidden = !tone;
    note.className = cls("small", tone === "bad" ? "bad-text" : "warn-text");
    note.textContent = tone === "bad"
      ? "空間已滿，有產出的任務會停在驗收中。刪除檔案或調高上限後會自動繼續。"
      : "空間快滿了。";
  }

  function paint() {
    if (!data) return;
    paintUsage();
    projects.update(data.projects, data.items, filters.project);
    const roleIds = [...new Set([filters.role, ...data.items.map((item) => item.role_id)].filter(Boolean))].sort();
    const nextKey = JSON.stringify(roleIds.map((id) => [id, roleName(id)]));
    if (nextKey !== roleKey) {
      roleKey = nextKey;
      roles.replaceChildren(h("option", { value: "" }, "全部職位"), ...roleIds.map((id) => h("option", { value: id }, roleName(id))));
    }
    roles.value = filters.role;
    swap(controls,
      segmented("排序", [["new", "最新"], ["size", "最大"]], filters.sort, (sort) => change({ sort })),
      h("label", { class: "files-toggle" },
        h("input", { type: "checkbox", "data-kept": "", "data-key": "old", checked: filters.old, onchange: (event) => change({ old: event.target.checked }) }),
        "顯示舊版與已取消"));

    const items = visible();
    const groups = group(items, filters.sort);
    const shown = groups.slice(0, limitGroups);
    // 看不到的檔案不保留勾選，避免刪到沒看見的東西。
    const onScreen = new Map(shown.flatMap((each) => each.files).map((item) => [keyOf(item), item]));
    for (const key of picked) if (!onScreen.has(key)) picked.delete(key);
    chosen = [...picked].map((key) => onScreen.get(key));

    swap(list,
      shown.length
        ? shown.map(groupView)
        : data.items.length
          ? empty("search", "沒有符合條件的檔案", "換個關鍵字，或勾選「顯示舊版與已取消」。")
          : empty("file", "還沒有成果", "職位交回檔案後會出現在這裡。"),
      groups.length > shown.length
        ? button(`顯示更多（還有 ${groups.length - shown.length} 批）`, { onclick: () => { limitGroups += GROUP_PAGE; paint(); } })
        : null,
      data.truncated ? h("p", { class: "muted small" }, "檔案太多，只讀取最新的一部分。") : null);

    bulk.hidden = !chosen.length;
    summary.textContent = `已勾選 ${chosen.length} 個檔案，共 ${bytes(chosen.reduce((sum, item) => sum + item.size, 0))}`;
  }

  search.addEventListener("input", () => change({ text: search.value }));
  const update = (next) => {
    data = next;
    paint();
  };
  update.route = (next) => {
    filters = read(next);
    if (search.value.trim() !== filters.text) search.value = filters.text;
    paint();
  };
  return update;
}

export default {
  title: () => "成果",
  async load() {
    const [files, projects] = await Promise.all([get("/artifacts"), get("/projects").catch(() => [])]);
    return { ...files, projects };
  },
  mount,
};
