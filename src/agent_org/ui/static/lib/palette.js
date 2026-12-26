// 快速跳轉（Ctrl/⌘ K）：頁面、卡片與主題。

import { get } from "./api.js";
import { h, icon } from "./dom.js";
import { STATE_LABEL } from "./format.js";
import { PAGE_LIST, setTheme } from "./shell.js";

const CARD_LIMIT = 12;

function cardItems(board) {
  const order = ["claimed", "in_review", "blocked", "queued", "done"];
  return order.flatMap((state) => (board?.cards?.[state] ?? []).map((card) => ({
    group: "卡片",
    title: card.title ?? card.id,
    meta: `${card.id} · ${STATE_LABEL[state]}`,
    text: [card.id, card.title, card.project, card.role_id].filter(Boolean).join(" ").toLowerCase(),
    state,
    href: `#/history/${encodeURIComponent(card.id)}`,
  })));
}

const PAGE_ITEMS = PAGE_LIST.map(([name, text, iconName]) => ({
  group: "頁面", title: text, text: `${text} ${name}`.toLowerCase(), icon: iconName, href: `#/${name}`,
}));
PAGE_ITEMS.push({ group: "頁面", title: "專案管理", text: "專案管理 設定 projects", icon: "projects", href: "#/settings/projects" });
const THEME_ITEMS = [["light", "切換為淺色", "sun"], ["dark", "切換為深色", "moon"], ["auto", "主題跟隨系統", "auto"]].map(([value, title, iconName]) => ({
  group: "主題", title, text: `${title} 主題 theme ${value}`, icon: iconName, run: () => setTheme(value),
}));

function search(query, board) {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const cards = cardItems(board);
  if (!words.length) return [...PAGE_ITEMS, ...cards.filter((card) => ["claimed", "in_review", "blocked"].includes(card.state)).slice(0, 6)];
  const hit = (item) => words.every((word) => item.text.includes(word));
  return [...PAGE_ITEMS.filter(hit), ...cards.filter(hit).slice(0, CARD_LIMIT), ...THEME_ITEMS.filter(hit)];
}

export function createPalette(getBoard) {
  const input = h("input", {
    type: "text", role: "combobox", "aria-expanded": "true", "aria-controls": "palette-list", "aria-autocomplete": "list",
    "aria-label": "搜尋頁面或卡片", placeholder: "輸入頁面、卡片標題或 ID", autocomplete: "off", spellcheck: "false",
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
    items = search(input.value, everything ?? getBoard());
    if (!items.length) {
      list.replaceChildren(h("li", { class: "palette-none" }, "找不到。可以輸入頁面名稱、卡片標題、ID、專案或職位。"));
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
    get("/board?done=all").then((board) => {
      everything = board;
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
