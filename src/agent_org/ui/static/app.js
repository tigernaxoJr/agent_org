// 進入點：路由、輪詢、離線狀態，以及每秒更新的時間文字。

import { ApiError, forgetInflight, get } from "./lib/api.js";
import { empty, h, icon, installTooltip } from "./lib/dom.js";
import { duration, relative, roughDuration, timeOfDay } from "./lib/format.js";
import { announce } from "./lib/notify.js";
import { createPalette } from "./lib/palette.js";
import { roleNames, setRoles } from "./lib/roles.js";
import { createShell } from "./lib/shell.js";
import { skeleton } from "./lib/ui.js";
import accounts from "./pages/accounts.js";
import board from "./pages/board.js";
import chat from "./pages/chat.js";
import files from "./pages/files.js";
import history from "./pages/history.js";
import home from "./pages/home.js";
import roles from "./pages/roles.js";
import schedules from "./pages/schedules.js";
import settings from "./pages/settings.js";
import tools from "./pages/tools.js";
import usage from "./pages/usage.js";
import work from "./pages/work.js";

const POLL_MS = 5000;
const HIDDEN_POLL_MS = 30000; // 在背景的分頁只看有沒有事要通知。
const PAGES = { home, work, files, chat, board, history, accounts, roles, schedules, tools, usage, settings };

const main = document.getElementById("main");
const view = document.getElementById("view");
const offline = document.getElementById("offline");
const openPalette = createPalette(() => shell.data);
const shell = createShell({ openPalette });

let current = null; // { key, route, page, update, lastJson }
let lastSync = null;
let sequence = 0;
let named = null;
let waiting = 0; // 等人處理的工作數，寫在分頁標題上。
let shellAt = 0;
let renewed = false; // 服務重新啟動過，但畫面上還有沒存的欄位。

function parseRoute(hash = location.hash) {
  const raw = hash.replace(/^#\/?/, "");
  const [path, query = ""] = raw.split("?");
  let parts;
  try {
    parts = path.split("/").map(decodeURIComponent);
  } catch {
    parts = []; // 網址編碼不完整時回到首頁。
  }
  const [name, ...rest] = parts;
  // 舊的專案連結仍可開啟設定中的專案管理。
  if (name === "projects") return { name: "settings", param: "projects", query: new URLSearchParams(query) };
  return {
    name: Object.hasOwn(PAGES, name) ? name : "home",
    param: rest.join("/") || null,
    query: new URLSearchParams(query),
  };
}

function routeKey(route) {
  return `${route.name}/${route.param ?? ""}?${route.query.toString()}`;
}

function open(route, key) {
  const page = PAGES[route.name];
  // 從清單打開一項再回來時，停在原本捲到的地方。篩選條件在網址裡，所以只比對是不是同一頁。
  const place = `${route.name}/${route.param ?? ""}`;
  const back = current?.before?.view === place ? current.before : null;
  const before = back ? back.before : current && { view: `${current.route.name}/${current.route.param ?? ""}`, y: window.scrollY, before: current.before };
  current?.update.dispose?.();
  shell.setRoute(route);
  document.title = `${page.title(route)} · Agent Org`;
  main.setAttribute("aria-label", page.title(route));
  view.replaceChildren();
  const target = { key, route, page, update: page.mount(view, { ...route, from: current?.route }), lastJson: null, waiting: null, before, y: back?.y };
  const first = !current;
  current = target;
  // 換頁後從新的內容開始讀，焦點不會留在選單或已經不見的連結上。
  if (!first && !view.contains(document.activeElement)) main.focus({ preventScroll: true });
  window.scrollTo(0, 0);
  // 本機讀取通常很快，超過 200ms 才顯示佔位，避免閃爍。
  setTimeout(() => {
    if (current === target && target.lastJson == null && !target.failed) view.append((target.waiting = skeleton()));
  }, 200);
}

function setOffline(message) {
  offline.hidden = !message && !renewed;
  if (message) offline.replaceChildren(h("div", null, icon("alert", 16), h("span", null, message)));
  else if (renewed && !offline.querySelector("button")) offline.replaceChildren(h("div", { class: "is-info" }, icon("alert", 16),
    h("span", null, "Agent Org 已重新啟動。寫到一半的內容還在，存好後請重新載入。"),
    h("button", { type: "button", class: "link", onclick: () => location.reload() }, "重新載入")));
}

async function refreshShell() {
  shellAt = Date.now();
  const [boardData, rolesData, providersData, requestsData, libraryData] = await Promise.all(["/board", "/roles", "/providers", "/requests", "/library"].map((path) => get(path).catch(() => null)));
  shell.update({ board: boardData, roles: rolesData, providers: providersData, requests: requestsData, library: libraryData });
  if (requestsData) waiting = announce(requestsData.requests);
  tick();
}

async function refresh() {
  const route = parseRoute();
  const key = routeKey(route);
  if (!current || current.key !== key) {
    const sameView = current && current.route.name === route.name && current.route.param === route.param;
    if (sameView && current.update.route) {
      current = { ...current, key, route, lastJson: null };
      current.update.route(route);
    } else open(route, key);
  }
  const mine = ++sequence;
  const target = current;
  refreshShell();
  try {
    // 第一次先等職位名稱，畫面才不會先閃過代號。
    const names = get("/roles").then(setRoles, () => {});
    named ??= Promise.race([names, new Promise((done) => setTimeout(done, 1000))]);
    const [data] = await Promise.all([target.page.load(target.route), named]);
    if (mine !== sequence || target !== current) return;
    const json = JSON.stringify([data, roleNames()]);
    if (json !== target.lastJson || target.page.updateOnPoll) {
      target.lastJson = json;
      target.waiting?.remove();
      target.update(data);
      if (target.y) window.scrollTo(0, target.y);
      target.y = 0;
    }
    lastSync = new Date();
    setOffline(null);
  } catch (error) {
    if (mine !== sequence || target !== current) return;
    target.failed = true; // 比佔位先回來的失敗，不能再補上佔位。
    target.waiting?.remove();
    if (error instanceof ApiError && error.status === 404 && target.update.notFound) {
      target.lastJson = null;
      target.update.notFound();
      lastSync = new Date();
      setOffline(null);
    } else {
      const lost = error instanceof ApiError && error.status === 0;
      setOffline(lost ? "無法連線到 Agent Org，畫面停在最後一次讀到的資料" : "讀取失敗，稍後會自動重試");
      if (target.lastJson == null) {
        target.update.dispose?.();
        view.replaceChildren(empty("alert", "目前讀不到資料", "請確認 Agent Org 仍在執行。恢復後會自動更新。"));
        current = null;
      }
    }
  }
  tick();
}

function tick() {
  const now = Date.now() / 1000;
  const set = (el, text) => el.textContent !== text && (el.textContent = text);
  const title = (waiting ? `(${waiting}) ` : "") + document.title.replace(/^\(\d+\) /, "");
  if (document.title !== title) document.title = title;
  for (const el of document.querySelectorAll("[data-started]")) set(el, (el.dataset.unit === "minute" ? roughDuration : duration)(now - Number(el.dataset.started)));
  for (const el of document.querySelectorAll("[data-rel]")) set(el, relative(Number(el.dataset.rel), now));
  if (!offline.hidden && !offline.querySelector("button")) shell.setSync("off", lastSync ? `停在 ${timeOfDay(lastSync)}` : "未連線");
  else shell.setSync(lastSync ? "ok" : "wait", lastSync ? `${timeOfDay(lastSync)} 更新` : "連線中…");
}

installTooltip(document.getElementById("tooltip"));
document.getElementById("skip").addEventListener("click", () => main.focus());
window.addEventListener("hashchange", refresh);
window.addEventListener("org:renewed", () => (renewed = true));
// 自己會留草稿的欄位（data-kept）與搜尋欄不算沒存。
document.addEventListener("input", ({ target }) => {
  if (!("kept" in target.dataset) && target.type !== "search") target.dataset.touched = "";
});
// 寫入操作成功後立即重讀，不等下一次輪詢。
window.addEventListener("org:refresh", () => {
  forgetInflight();
  refresh();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(tick, 1000);
setInterval(() => {
  if (!document.hidden) refresh();
  else if (Date.now() - shellAt >= HIDDEN_POLL_MS) refreshShell();
}, POLL_MS);
refresh();
document.documentElement.dataset.ready = "true";
