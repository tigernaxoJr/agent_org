// 狀態 UI 的外殼：路由、導覽、主題、輪詢與每秒更新的時間文字。

import { ApiError } from "./lib/api.js";
import { empty, h, icon, installTooltip } from "./lib/dom.js";
import { relative, shortDuration, timeOfDay } from "./lib/format.js";
import accounts from "./pages/accounts.js";
import board from "./pages/board.js";
import chat from "./pages/chat.js";
import history from "./pages/history.js";
import projects from "./pages/projects.js";
import roles from "./pages/roles.js";
import settings from "./pages/settings.js";
import usage from "./pages/usage.js";

const POLL_MS = 5000;
const PAGES = { chat, projects, board, history, accounts, roles, usage, settings };
const NAV = [
  ["chat", "對話", "chat"],
  ["board", "看板", "board"],
  ["history", "任務歷史", "history"],
  ["projects", "專案", "projects"],
  ["accounts", "帳號與額度", "accounts"],
  ["roles", "職位", "roles"],
  ["usage", "用量", "usage"],
  ["settings", "設定", "settings"],
];

const view = document.getElementById("view");
const nav = document.getElementById("nav");
const sync = document.getElementById("sync");
const offline = document.getElementById("offline");
const main = document.getElementById("main");

let current = null; // { key, route, page, update, lastJson }
let timer = null;
let lastSync = null;
let sequence = 0;

export function parseRoute(hash = location.hash) {
  const raw = hash.replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  const [name, ...rest] = path.split("/").map(decodeURIComponent);
  return {
    name: Object.hasOwn(PAGES, name) ? name : "chat",
    param: rest.join("/") || null,
    query: new URLSearchParams(query),
  };
}

export function navigate(hash) {
  if (location.hash !== hash) location.hash = hash;
}

function renderNav(route) {
  nav.replaceChildren(
    ...NAV.map(([name, text, iconName]) =>
      h(
        "a",
        {
          class: "nav-link",
          href: `#/${name}`,
          "aria-current": route.name === name ? "page" : null,
        },
        icon(iconName, 17),
        h("span", null, text),
      ),
    ),
  );
}

function routeKey(route) {
  return `${route.name}/${route.param ?? ""}?${route.query.toString()}`;
}

async function refresh({ remount = false } = {}) {
  const route = parseRoute();
  const key = routeKey(route);
  if (remount || !current || current.key !== key) {
    const sameView = current && current.route.name === route.name && current.route.param === route.param;
    const page = PAGES[route.name];
    if (!sameView || !current.update) {
      current?.update.dispose?.();
      renderNav(route);
      document.title = `${page.title(route)} · Agent Org`;
      view.replaceChildren();
      current = { key, route, page, update: page.mount(view, route), lastJson: null };
      main.scrollTo?.(0, 0);
      window.scrollTo(0, 0);
    } else {
      current = { ...current, key, route, lastJson: null };
      current.update.route?.(route);
    }
  }
  const mine = ++sequence;
  const target = current;
  try {
    const data = await target.page.load(target.route);
    if (mine !== sequence || target !== current) return;
    const json = JSON.stringify(data);
    if (json !== target.lastJson || target.page.updateOnPoll) {
      target.lastJson = json;
      target.update(data);
    }
    lastSync = new Date();
    offline.hidden = true;
  } catch (error) {
    if (mine !== sequence || target !== current) return;
    if (error instanceof ApiError && error.status === 404 && target.update.notFound) {
      target.lastJson = null;
      target.update.notFound();
      lastSync = new Date();
      offline.hidden = true;
    } else {
      offline.hidden = false;
      offline.replaceChildren(
        icon("alert", 16),
        h("span", null, error instanceof ApiError && error.status === 0 ? "無法連線到 Runner 的讀取 API，畫面停在最後一次成功的資料。" : "讀取失敗，稍後會自動重試。"),
      );
      if (target.lastJson == null && !view.querySelector(".page-body > *")) {
        view.replaceChildren(empty("alert", "目前讀不到資料", "確認 `org ui` 仍在執行，稍後會自動重試。"));
        current = null;
      }
    }
  }
  tick();
}

function tick() {
  const now = Date.now() / 1000;
  for (const el of document.querySelectorAll("[data-started]")) {
    el.textContent = shortDuration(now - Number(el.dataset.started));
  }
  for (const el of document.querySelectorAll("[data-rel]")) {
    el.textContent = relative(Number(el.dataset.rel), now);
  }
  sync.replaceChildren(
    h("span", { class: offline.hidden ? "sync-dot" : "sync-dot is-off" }),
    h("span", null, lastSync ? `更新於 ${timeOfDay(lastSync)}` : "連線中…"),
    h("span", { class: "sync-every" }, `每 ${POLL_MS / 1000} 秒`),
  );
}

function schedule() {
  clearInterval(timer);
  timer = setInterval(() => {
    if (!document.hidden) refresh();
  }, POLL_MS);
}

function setupTheme() {
  const root = document.documentElement;
  const holder = document.getElementById("theme");
  const options = [
    ["auto", "跟隨系統", "auto"],
    ["light", "淺色", "sun"],
    ["dark", "深色", "moon"],
  ];
  const apply = (value) => {
    if (value === "auto") root.removeAttribute("data-theme");
    else root.dataset.theme = value;
    try {
      localStorage.setItem("agent-org-theme", value);
    } catch {
      // 無法保存偏好時只影響這次瀏覽。
    }
    for (const button of holder.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.value === value));
    }
  };
  holder.replaceChildren(
    ...options.map(([value, text, iconName]) =>
      h("button", { type: "button", class: "theme-btn", "data-value": value, "data-tip": text, "aria-label": text, onclick: () => apply(value) }, icon(iconName, 15)),
    ),
  );
  let saved = "auto";
  try {
    saved = localStorage.getItem("agent-org-theme") || "auto";
  } catch {
    // 忽略
  }
  apply(saved);
}

setupTheme();
installTooltip(document.getElementById("tooltip"));
window.addEventListener("hashchange", () => refresh());
// 寫入操作成功後立即重讀，不等下一次輪詢。
window.addEventListener("org:refresh", () => refresh());
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(tick, 1000);
schedule();
refresh();
