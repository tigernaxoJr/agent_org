// 外殼：導覽、徽章、當班名單、手機分頁列與主題。資料與各頁讀同一組 API。

import { post } from "./api.js";
import { attentionItems } from "./attention.js";
import { cls, h, icon, swap } from "./dom.js";
import { roughDuration } from "./format.js";
import { monogram } from "./ui.js";

// [頁名, 文字, 圖示, 手機分頁列的短名]；null 是分隔線。
const NAV = [
  ["chat", "對話", "chat", "對話"],
  ["board", "看板", "board", "看板"],
  ["history", "任務歷史", "history", "歷史"],
  null,
  ["roles", "職位", "roles"],
  ["accounts", "帳號與額度", "accounts", "帳號"],
  ["usage", "用量", "usage"],
  ["settings", "設定", "settings"],
];
export const PAGE_LIST = NAV.filter(Boolean);
const TABS = PAGE_LIST.filter(([, , , tab]) => tab);
const REST = PAGE_LIST.filter(([, , , tab]) => !tab);
const CREW_LIMIT = 8;

const THEMES = [
  ["auto", "跟隨系統", "auto"],
  ["light", "淺色", "sun"],
  ["dark", "深色", "moon"],
];

function savedTheme() {
  try {
    return localStorage.getItem("agent-org-theme") || "auto";
  } catch {
    return "auto";
  }
}

export function setTheme(value) {
  if (value === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.dataset.theme = value;
  try {
    localStorage.setItem("agent-org-theme", value);
  } catch {
    // 無法保存偏好時只影響這次瀏覽。
  }
  for (const button of document.querySelectorAll(".theme-btn")) button.setAttribute("aria-pressed", String(button.dataset.value === value));
}

function themeButtons() {
  return THEMES.map(([value, text, name]) => h("button", {
    type: "button", class: "theme-btn", "data-value": value, "data-tip": text, "aria-label": text, onclick: () => setTheme(value),
  }, icon(name, 16)));
}

function logoutButton() {
  return h("button", {
    type: "button", class: "btn btn-ghost logout-btn",
    onclick: async (event) => {
      event.currentTarget.disabled = true;
      try {
        await post("/auth/logout");
      } finally {
        location.reload();
      }
    },
  }, "登出");
}

function badge(items) {
  if (!items.length) return null;
  const tone = items.some((item) => item.tone === "bad") ? "bad" : "warn";
  return h("span", { class: `badge tone-${tone}`, "aria-label": `${items.length} 件需要處理` }, String(items.length));
}

// 每個進行中的 run 一列，沒有工作的啟用職位排在後面。
function crewRows(board, roles) {
  const cards = new Map(Object.values(board?.cards ?? {}).flat().map((card) => [card.id, card]));
  const rank = { claimed: 0, in_review: 1 };
  const runs = [...(board?.active_runs ?? [])].sort((a, b) => (rank[a.state] ?? 2) - (rank[b.state] ?? 2) || a.started_at - b.started_at);
  const working = runs.map((run) => {
    const task = cards.get(run.card_id)?.title ?? run.card_id;
    const prefix = run.phase === "review" ? "審查：" : run.state === "in_review" ? "檢查中：" : "";
    return { role: run.role_id ?? "—", state: run.state, card: run.card_id, task: prefix + task, started: Math.round(run.started_at) };
  });
  const busy = new Set(working.map((row) => row.role));
  const idle = (roles ?? []).filter((role) => role.status === "active" && !busy.has(role.id)).map((role) => ({ role: role.id }));
  return [...working, ...idle];
}

function crewRow(row) {
  const face = monogram(row.role, { state: row.state ?? "idle" });
  if (!row.card) {
    return h("div", { class: "crew is-idle" }, face,
      h("div", { class: "crew-line" }, h("span", { class: "crew-name" }, row.role), h("span", { class: "crew-time" }, "待命")));
  }
  return h("a", { class: "crew", href: `#/history/${encodeURIComponent(row.card)}`, "data-key": `crew:${row.card}`, "data-tip": row.task },
    face,
    h("div", null,
      h("div", { class: "crew-line" }, h("span", { class: "crew-name" }, row.role),
        h("span", { class: "crew-time", "data-started": row.started, "data-unit": "minute" }, roughDuration(Date.now() / 1000 - row.started))),
      h("div", { class: "crew-task" }, row.task)),
  );
}

function roster(rows) {
  const working = rows.filter((row) => row.card).length;
  const hidden = rows.length - CREW_LIMIT;
  return [
    h("div", { class: "roster-head" }, h("strong", null, "當班"), h("span", null, working ? `${working} 個在工作` : "目前都在待命")),
    h("div", { class: "roster-list" },
      ...rows.slice(0, CREW_LIMIT).map(crewRow),
      hidden > 0 ? h("a", { class: "roster-more", href: "#/roles" }, `另有 ${hidden} 個職位`) : null),
  ];
}

export function createShell({ openPalette }) {
  const nav = document.getElementById("nav");
  const tabbar = document.getElementById("tabbar");
  const side = document.getElementById("roster");
  const sheetNav = h("div", { class: "nav-links" });
  const sheetRoster = h("section", { class: "roster", "aria-label": "當班" });
  const authEnabled = document.querySelector('meta[name="org-auth"]')?.content === "1";
  const sheet = h("dialog", { class: "sheet", "aria-label": "更多" },
    h("div", { class: "sheet-head" }, "更多",
      h("button", { type: "button", class: "icon-btn", "aria-label": "關閉", onclick: () => sheet.close() }, icon("close", 18))),
    sheetNav, sheetRoster, h("div", { class: "theme", role: "group", "aria-label": "主題" }, themeButtons()),
    authEnabled ? logoutButton() : null,
  );
  // 點背景或任何連結都會收起。
  sheet.addEventListener("click", (event) => {
    if (event.target === sheet || event.target.closest("a")) sheet.close();
  });
  document.body.append(sheet);
  document.querySelector(".nav-foot .theme").append(...themeButtons());
  if (authEnabled) document.querySelector(".nav-foot").append(logoutButton());
  setTheme(savedTheme());

  const jump = document.getElementById("jump");
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  jump.append(icon("search", 15), h("span", null, "搜尋或跳到"), h("kbd", null, mac ? "⌘ K" : "Ctrl K"));
  jump.addEventListener("click", openPalette);
  const topJump = document.getElementById("topbar-jump");
  topJump.append(icon("search", 19));
  topJump.addEventListener("click", openPalette);

  let data = { board: null, roles: null, providers: null };
  let route = null;
  let navKey;
  let crewKey;

  function draw() {
    const items = attentionItems(data);
    const byPage = (page) => items.filter((item) => item.page === page);
    const live = data.board?.active_runs?.length ?? 0;
    const key = JSON.stringify([route?.name, items.map((item) => [item.page, item.tone]), Boolean(live)]);
    if (key !== navKey) {
      navKey = key;
      const mark = (name) => badge(byPage(name)) ?? (name === "board" && live ? h("span", { class: "live-dot", "aria-label": "有工作進行中" }) : null);
      const link = ([name, text, iconName]) => h("a", {
        class: "nav-link", href: `#/${name}`, "data-key": `nav:${name}`, "aria-current": route?.name === name ? "page" : null,
      }, icon(iconName, 17), h("span", { class: "nav-text" }, text), mark(name));
      swap(nav, NAV.map((item) => (item ? link(item) : h("div", { class: "nav-sep", role: "presentation" }))));
      swap(sheetNav, REST.map(link));
      const rest = REST.flatMap(([name]) => byPage(name));
      swap(tabbar,
        TABS.map(([name, , iconName, text]) => h("a", {
          class: "tab", href: `#/${name}`, "data-key": `tab:${name}`, "aria-current": route?.name === name ? "page" : null,
        }, icon(iconName, 20), text, mark(name))),
        h("button", {
          type: "button", class: "tab", "data-key": "tab:more", "aria-haspopup": "dialog",
          "aria-current": REST.some(([name]) => name === route?.name) ? "page" : null, onclick: () => sheet.showModal(),
        }, icon("more", 20), "更多", badge(rest)),
      );
    }
    const rows = crewRows(data.board, data.roles);
    const nextCrew = JSON.stringify(rows);
    if (nextCrew !== crewKey) {
      crewKey = nextCrew;
      side.hidden = sheetRoster.hidden = !rows.length;
      const top = side.querySelector(".roster-list")?.scrollTop ?? 0;
      swap(side, roster(rows));
      swap(sheetRoster, roster(rows));
      side.querySelector(".roster-list").scrollTop = top;
    }
  }

  return {
    get data() {
      return data;
    },
    setRoute(next) {
      route = next;
      document.body.dataset.page = next.name;
      const title = next.name === "settings" && next.param === "projects" ? "專案管理"
        : next.name === "schedules" ? "排程" : PAGE_LIST.find(([name]) => name === next.name)?.[1];
      document.getElementById("topbar-title").textContent = title ?? "Agent Org";
      draw();
    },
    // 某個端點暫時讀不到時，保留上一次的結果。
    update(next) {
      data = Object.fromEntries(Object.keys(data).map((key) => [key, next[key] ?? data[key]]));
      draw();
    },
    setSync(state, text) {
      const dot = cls("sync-dot", state === "off" && "is-off", state === "wait" && "is-wait");
      document.getElementById("topbar-sync").className = dot;
      const sync = document.getElementById("sync");
      if (sync.dataset.state !== state || !sync.childElementCount) {
        sync.dataset.state = state;
        sync.replaceChildren(h("span", { class: dot }), h("span"));
      }
      if (sync.lastChild.textContent !== text) sync.lastChild.textContent = text;
    },
  };
}
