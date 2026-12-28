// 快速跳轉（Ctrl/⌘ K）：頁面、卡片與主題。

import { get } from "./api.js";
import { h, icon } from "./dom.js";
import { STATE_LABEL } from "./format.js";
import { requestTitle, shownState, STATUS, workHref } from "./requests.js";
import { PAGE_LIST, setTheme } from "./shell.js";
import { roleName } from "./roles.js";

const CARD_LIMIT = 12;

function workItems(requests) {
  return (requests?.requests ?? []).map((request) => ({
    group: "工作",
    title: requestTitle(request),
    meta: STATUS[request.status]?.text,
    text: [request.text, ...(request.projects ?? [])].filter(Boolean).join(" ").toLowerCase(),
    state: STATUS[request.status]?.dot.slice(3),
    open: !["accepted", "cancelled"].includes(request.status),
    href: workHref(request),
  }));
}

function cardItems(board) {
  const order = ["claimed", "in_review", "blocked", "queued", "done", "cancelled"];
  return order.flatMap((state) => (board?.cards?.[state] ?? []).map((card) => ({
    group: "任務",
    title: card.title ?? card.id,
    meta: `${card.id} · ${STATE_LABEL[shownState(card)]}`,
    text: [card.id, card.title, card.project, card.role_id, roleName(card.role_id)].filter(Boolean).join(" ").toLowerCase(),
    state: shownState(card),
    href: `#/history/${encodeURIComponent(card.id)}`,
  })));
}

const PAGE_ITEMS = PAGE_LIST.map(([name, text, iconName]) => ({
  group: "頁面", title: text, text: `${text} ${name}`.toLowerCase(), icon: iconName, href: `#/${name}`,
}));
for (const [param, title, iconName] of [["projects", "專案管理", "projects"], ["projects", "排程", "queue"], ["agents", "外部工具", "key"], ["data", "資料", "inbox"], ["audit", "操作紀錄", "history"]]) {
  PAGE_ITEMS.push({ group: "頁面", title, text: `${title} 設定 ${param}`, icon: iconName, href: `#/settings/${param}` });
}
const THEME_ITEMS = [["light", "切換為淺色", "sun"], ["dark", "切換為深色", "moon"], ["auto", "主題跟隨系統", "auto"]].map(([value, title, iconName]) => ({
  group: "主題", title, text: `${title} 主題 theme ${value}`, icon: iconName, run: () => setTheme(value),
}));

function search(query, { board, requests }) {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const cards = cardItems(board);
  const works = workItems(requests);
  if (!words.length) return [...PAGE_ITEMS, ...works.filter((work) => work.open).slice(0, 6)];
  const hit = (item) => words.every((word) => item.text.includes(word));
  return [...PAGE_ITEMS.filter(hit), ...works.filter(hit).slice(0, CARD_LIMIT), ...cards.filter(hit).slice(0, CARD_LIMIT), ...THEME_ITEMS.filter(hit)];
}

export function createPalette(getData) {
  const input = h("input", {
    type: "text", role: "combobox", "aria-expanded": "true", "aria-controls": "palette-list", "aria-autocomplete": "list",
    "aria-label": "搜尋工作、任務或頁面", placeholder: "輸入工作、任務或頁面", autocomplete: "off", spellcheck: "false",
  });
  const list = h("ul", { class: "palette-list", id: "palette-list", role: "listbox", "aria-label": "結果" });
  const dialog = h("dialog", { class: "palette", "aria-label": "搜尋或跳到" }, h("div", { class: "palette-input" }, icon("search", 18), input, h("kbd", null, "Esc")), list);
  document.body.append(dialog);
  let items = [];
  let selected = 0;
  let everything = null; // 看板平常只帶最近完成的卡，搜尋要找得到全部。

  function select(index, scroll = true) {
    selected = items.length ? (index + items.length) % items.length : 0;
    const options = list.querySelectorAll("[role=option]");
    options.forEach((option, i) => option.setAttribute("aria-selected", String(i === selected)));
    if (options[selected]) {
      input.setAttribute("aria-activedescendant", options[selected].id);
      // 第一筆要連同組名一起露出來。
      if (scroll) (selected ? options[selected] : list.firstElementChild).scrollIntoView({ block: "nearest" });
    } else input.removeAttribute("aria-activedescendant");
  }

  function go(item) {
    dialog.close();
    if (item.run) item.run();
    else location.hash = item.href;
  }

  function draw() {
    items = search(input.value, everything ?? getData());
    if (!items.length) {
      list.replaceChildren(h("li", { class: "palette-none" }, "找不到。可以輸入工作內容、任務標題、ID、專案或職位。"));
      select(0);
      return;
    }
    let group;
    list.replaceChildren(...items.flatMap((item, index) => {
      const row = h("li", {
        class: "palette-item", role: "option", id: `palette-${index}`, onclick: () => go(item), onpointermove: () => index !== selected && select(index, false),
      },
      item.state ? h("span", { class: `dot st-${item.state}` }) : icon(item.icon, 17),
      h("span", { class: "palette-title" }, item.title), item.meta ? h("span", { class: "palette-meta" }, item.meta) : null);
      if (item.group === group) return [row];
      group = item.group;
      return [h("li", { class: "palette-group", role: "presentation" }, group), row];
    }));
    select(0);
  }

  input.addEventListener("input", draw);
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "ArrowDown") select(selected + 1);
    else if (event.key === "ArrowUp") select(selected - 1);
    else if (event.key === "Enter" && items[selected]) go(items[selected]);
    else return;
    event.preventDefault();
  });
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });

  function open() {
    if (dialog.open) return;
    for (const other of document.querySelectorAll("dialog.sheet[open]")) other.close();
    input.value = "";
    everything = null;
    draw();
    dialog.showModal();
    input.focus();
    Promise.all([get("/board?done=all"), get("/requests?all=1")]).then(([board, requests]) => {
      everything = { board, requests };
      if (dialog.open && input.value.trim()) draw();
    }, () => {});
  }
  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (dialog.open) dialog.close();
      else if (!document.querySelector("dialog[open]:not(.sheet)")) open();
    }
  });
  return open;
}
