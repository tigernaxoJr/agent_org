// 外殼：導覽、徽章、當班名單、手機分頁列與主題。資料與各頁讀同一組 API。

import { post, viewId } from "./api.js";
import { attentionItems } from "./attention.js";
import { cls, h, icon, swap } from "./dom.js";
import { roughDuration } from "./format.js";
import { monogram } from "./ui.js";
import { roleName } from "./roles.js";

// 主導覽只放每天會用的四件事；[頁名, 文字, 圖示]。
const NAV = [
  ["home", "工作台", "home"],
  ["work", "所有工作", "work"],
  ["files", "成果", "file"],
  ["chat", "對話", "chat"],
];
const MANAGE = ["settings", "設定", "settings"];
const SETTINGS_PAGES = ["projects", "agents", "data", "audit"];
// 同一區塊的頁面以分頁切換，不佔主導覽。
const SECTIONS = {
  work: [["work", "依工作", "work"], ["board", "看板", "board"], ["history", "依任務", "history"]],
  settings: [
    ["settings", "任務執行", "settings"], ["settings/projects", "專案", "projects"], ["roles", "職位", "roles"], ["tools", "工具箱", "flask"],
    ["accounts", "帳號與額度", "accounts"], ["usage", "用量", "usage"], ["settings/agents", "外部工具", "key"],
    ["settings/data", "資料", "inbox"], ["settings/audit", "操作紀錄", "history"],
  ],
};
if (viewId) {
  SETTINGS_PAGES.push("workspace");
  SECTIONS.settings.splice(1, 0, ["settings/workspace", "工作區與能力", "key"]);
}
export const PAGE_LIST = [
  ...NAV, ["board", "看板", "board"], ["history", "任務清單", "history"],
  ["roles", "職位", "roles"], ["tools", "工具箱", "flask"], ["accounts", "帳號與額度", "accounts"], ["usage", "用量", "usage"], MANAGE,
];
const sectionOf = (name) => (["work", "board", "history"].includes(name) ? "work"
  : ["settings", "roles", "tools", "accounts", "usage", "schedules"].includes(name) ? "settings" : name);
const CREW_LIMIT = 8;

const THEMES = [
  ["light", "淺色", "sun"],
  ["dark", "深色", "moon"],
  ["auto", "跟隨系統", "auto"],
];

function savedTheme() {
  try {
    return localStorage.getItem("agent-org-theme") || "light";
  } catch {
    return "light";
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
  }, icon("login", 15), "登出");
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
    return { role: run.role_id, state: run.state, href: `#/history/${encodeURIComponent(run.card_id)}`, task: prefix + task, started: Math.round(run.started_at) };
  });
  if (board?.chat_since) working.unshift({ role: "orchestrator", state: "claimed", href: "#/chat", task: "回覆你的訊息", started: Math.round(board.chat_since) });
  const busy = new Set(working.map((row) => row.role));
  const idle = (roles ?? []).filter((role) => role.status === "active" && !busy.has(role.id)).map((role) => ({ role: role.id }));
  return [...working, ...idle];
}

// 點員工進他的設定；正在做的任務另有自己的連結。
function crewRow(row) {
  const name = roleName(row.role);
  return h("div", { class: cls("crew", !row.href && "is-idle") },
    monogram(row.role, { state: row.state ?? "idle" }),
    h("div", null,
      h("div", { class: "crew-line" },
        h("a", { class: "crew-name", href: `#/roles/${encodeURIComponent(row.role)}`, "data-key": `crew-role:${row.href ?? row.role}`, "aria-label": `${name}的設定` }, name),
        row.href
          ? h("span", { class: "crew-time", "data-started": row.started, "data-unit": "minute" }, roughDuration(Date.now() / 1000 - row.started))
          : h("span", { class: "crew-time" }, "待命")),
      row.href ? h("a", { class: "crew-task", href: row.href, "data-key": `crew:${row.href}`, "data-tip": row.task }, row.task) : null),
  );
}

function roster(rows) {
  const working = rows.filter((row) => row.href).length;
  const hidden = rows.length - CREW_LIMIT;
  return [
    h("div", { class: "roster-head" }, h("strong", null, "AI 員工"), h("span", null, working ? `${working} 件進行中` : "目前都在待命")),
    h("div", { class: "roster-list" },
      ...rows.slice(0, CREW_LIMIT).map(crewRow),
      hidden > 0 ? h("a", { class: "roster-more", href: "#/roles" }, `另有 ${hidden} 個職位`) : null),
  ];
}

export function createShell({ openPalette }) {
  const nav = document.getElementById("nav");
  const tabbar = document.getElementById("tabbar");
  const side = document.getElementById("roster");
  const manage = document.getElementById("nav-manage");
  const subnav = document.getElementById("subnav");
  const sheetNav = h("div", { class: "nav-links" });
  const sheetRoster = h("section", { class: "roster", "aria-label": "AI 員工" });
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

  const assign = document.getElementById("assign");
  assign.append(icon("plus", 16), "交辦新工作");
  // 已經在工作台時網址不變，仍要把游標放進輸入框。
  assign.addEventListener("click", () => setTimeout(() => document.querySelector(".composer-input")?.focus(), 250));

  const jump = document.getElementById("jump");
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  jump.append(icon("search", 15), h("span", null, "搜尋或跳到"), h("kbd", null, mac ? "⌘ K" : "Ctrl K"));
  jump.addEventListener("click", openPalette);
  const topJump = document.getElementById("topbar-jump");
  topJump.append(icon("search", 19));
  topJump.addEventListener("click", openPalette);

  let data = { board: null, roles: null, providers: null, requests: null, library: null };
  let route = null;
  let navKey;
  let crewKey;
  let scrolledFor;

  function draw() {
    // 任務本身的問題算在工作台；帳號與職位的問題算在設定。
    const issues = attentionItems({ ...data, cards: false });
    const counts = data.requests?.counts ?? {};
    const mine = [...Array(counts.needs_you ?? 0).fill({ tone: "bad" }), ...Array(counts.to_review ?? 0).fill({ tone: "warn" })];
    const live = counts.running > 0;
    const here = sectionOf(route?.name);
    const page = route?.name === "schedules" ? "settings/projects"
      : route?.name === "settings" && SETTINGS_PAGES.includes(route.param) ? `settings/${route.param}` : route?.name;
    const key = JSON.stringify([route?.name, route?.param, counts, issues.map((item) => [item.page, item.tone])]);
    if (key !== navKey) {
      navKey = key;
      const mark = (name) => (name === "home" ? badge(mine) : name === "settings" ? badge(issues)
        : name === "work" && live ? h("span", { class: "live-dot", "aria-label": "有工作進行中" }) : null);
      const link = ([name, text, iconName]) => h("a", {
        class: "nav-link", href: `#/${name}`, "data-key": `nav:${name}`, "aria-current": here === name ? "page" : null,
      }, icon(iconName, 17), h("span", { class: "nav-text" }, text), mark(name));
      swap(nav, NAV.map(link));
      swap(manage, link(MANAGE));
      swap(sheetNav, SECTIONS.settings.map(([name, text, iconName]) => h("a", { class: "nav-link", href: `#/${name}`, "aria-current": page === name ? "page" : null },
          icon(iconName, 17), h("span", { class: "nav-text" }, text), badge(issues.filter((item) => item.page === name)))));
      swap(tabbar,
        NAV.map(([name, text, iconName]) => h("a", {
          class: "tab", href: `#/${name}`, "data-key": `tab:${name}`, "aria-current": here === name ? "page" : null,
        }, icon(iconName, 20), text, mark(name))),
        h("button", {
          type: "button", class: "tab", "data-key": "tab:more", "aria-haspopup": "dialog",
          "aria-current": here === "settings" ? "page" : null, onclick: () => sheet.showModal(),
        }, icon("more", 20), "更多", badge(issues)),
      );
      // 看單一工作或任務時只留返回，不顯示分頁。
      const tabs = route && !(here === "work" && route.param) ? SECTIONS[here] : null;
      subnav.hidden = !tabs;
      swap(subnav, (tabs ?? []).map(([name, text, iconName]) => h("a", {
        href: `#/${name}`, "data-key": `sub:${name}`, "aria-current": page === name ? "page" : null,
      }, icon(iconName, 16), text, badge(issues.filter((item) => item.page === name)))));
      // 窄畫面分頁會超出寬度，把目前這頁捲進來。
      const active = subnav.querySelector("[aria-current]");
      const place = `${route?.name}/${route?.param}`;
      if (active && place !== scrolledFor) subnav.scrollLeft = active.offsetLeft - (subnav.clientWidth - active.offsetWidth) / 2;
      scrolledFor = place;
    }
    const rows = crewRows(data.board, data.roles);
    const nextCrew = JSON.stringify([rows, rows.map((row) => roleName(row.role))]);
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
      const title = next.name === "work" && next.param ? "工作" : next.name === "settings" && SETTINGS_PAGES.includes(next.param) ? SECTIONS.settings.find(([name]) => name === `settings/${next.param}`)[1]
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
