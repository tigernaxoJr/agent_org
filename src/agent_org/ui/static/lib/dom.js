// 只用 DOM API 建立節點；資料一律以文字節點放入，不解析 HTML 字串。

const SVG_NS = "http://www.w3.org/2000/svg";

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

function assign(el, props) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") el.setAttribute("class", value);
    else if (key === "style") {
      for (const [name, v] of Object.entries(value)) if (v != null) el.style.setProperty(name, String(v));
    } else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
}

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  assign(el, props);
  append(el, children);
  return el;
}

export function svg(tag, props, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  assign(el, props);
  append(el, children);
  return el;
}

export function cls(...names) {
  return names.filter(Boolean).join(" ");
}

// 重畫後把鍵盤焦點還給同一個元素（依 data-key），輪詢才不會打斷鍵盤操作。
export function swap(container, ...nodes) {
  const active = document.activeElement;
  const key = container.contains(active) ? active.closest("[data-key]")?.dataset.key : null;
  container.replaceChildren(...nodes.flat(Infinity).filter((node) => node != null && node !== false));
  if (key && !container.contains(document.activeElement)) {
    container.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
  }
}

const ICONS = {
  reply: "M4 5h16v11H11l-5 4v-4H4zM12 8v3.5M12 13.6h.01",
  review: "M8 4h8v3H8zM8 5.5H5V21h14V5.5h-3M8.5 14l2.5 2.5 4.5-5",
  gear: "M12 3a9 9 0 1 0 9 9M12 7.5V12l3 2M17 3.5l3.5 1-1 3.5",
  done: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM8 12.3l2.7 2.7 5.3-5.8",
  queue: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7.5V12l3 2",
  edit: "M4 20h4L19.5 8.5l-4-4L4 16zM13.5 6.5l4 4",
  file: "M6 3h8l4 4v14H6zM14 3v4h4M9 12h6M9 16h6",
  flask: "M9 3h6M10 3v6L4.5 19a1.5 1.5 0 0 0 1.3 2h12.4a1.5 1.5 0 0 0 1.3-2L14 9V3M7.5 15h9",
  book: "M4 5c3-1 6-.5 8 1.5 2-2 5-2.5 8-1.5v14c-3-1-6-.5-8 1.5-2-2-5-2.5-8-1.5zM12 6.5v14",
  merge: "M6 8.5v7M6 8.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM6 20.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM18 14a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM6 8.5c0 3 4 3 9.5 3",
  home: "M4 11 12 4l8 7v9h-5v-6H9v6H4z",
  work: "M4 6h2M4 12h2M4 18h2M10 6h10M10 12h10M10 18h10",
  chat: "M4 5h16v11H9l-5 4zM8 9h8M8 12h5",
  projects: "M3 6h7l2 2h9v11H3z",
  plus: "M12 5v14M5 12h14",
  send: "M12 19V5m-6 6 6-6 6 6",
  stop: "M6 6h12v12H6z",
  board: "M3 4h4v16H3zM10 4h4v10h-4zM17 4h4v6h-4z",
  history: "M12 7v5l3 2M3.5 12a8.5 8.5 0 1 0 2.5-6M3 4v4h4",
  accounts: "M4 16a8 8 0 1 1 16 0M12 16l4-5M4 20h16",
  roles: "M9 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM2.5 20c.6-3.6 3-5.5 6.5-5.5s5.9 1.9 6.5 5.5M16 4.3a3.5 3.5 0 0 1 0 6.4M18 14.9c2 .7 3.2 2.4 3.5 5.1",
  usage: "M4 20V10M10 20V4M16 20v-7M21 20H3",
  sun: "M12 4V2M12 22v-2M4 12H2M22 12h-2M5.6 5.6 4.2 4.2M19.8 19.8l-1.4-1.4M5.6 18.4l-1.4 1.4M19.8 4.2l-1.4 1.4M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8z",
  moon: "M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z",
  auto: "M12 3a9 9 0 1 0 0 18zM12 3a9 9 0 0 1 0 18",
  arrow: "M15 18l-6-6 6-6",
  alert: "M12 9v4M12 17h.01M10.3 3.9 2.4 18a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  inbox: "M3 13h5l1.5 3h5l1.5-3h5M5 5h14l2 8v6H3v-6z",
  key: "M15 7a4 4 0 1 1-3.9 4.9L4 19v2h3l1-1v-2h2v-2h2l1.1-1.1A4 4 0 0 1 15 7z",
  pulse: "M3 12h4l3-8 4 16 3-8h4",
  settings: "M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1M15 4v4M9 10v4M17 16v4",
  check: "M5 12.5l4.5 4.5L19 7",
  copy: "M9 9h10v10H9zM5 15V5h10",
  unlock: "M7 11V8a5 5 0 0 1 9.6-2M5 11h14v10H5zM12 15v2",
  login: "M14 4h5v16h-5M10 8l4 4-4 4M14 12H4",
  search: "M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13zM15.5 15.5 20 20",
  close: "M6 6l12 12M18 6 6 18",
  cancel: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9 9l6 6M15 9l-6 6",
  more: "M4 7h16M4 12h16M4 17h16",
  down: "M12 5v14m-6-6 6 6 6-6",
  chevron: "M9 6l6 6-6 6",
  panel: "M4 5h16v14H4zM15 5v14",
  bell: "M6 16v-5a6 6 0 0 1 12 0v5l1.5 2.5h-15zM10 21.5h4",
  undo: "M9 7 4 12l5 5M4 12h10a6 6 0 0 1 6 6v1",
};

export function icon(name, size = 16) {
  return svg(
    "svg",
    {
      class: "icon",
      width: size,
      height: size,
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": 1.6,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    svg("path", { d: ICONS[name] || ICONS.inbox }),
  );
}

export function empty(iconName, title, hint) {
  return h(
    "div",
    { class: "empty" },
    icon(iconName, 26),
    h("div", { class: "empty-title" }, title),
    hint ? h("div", { class: "empty-hint" }, hint) : null,
  );
}

// 共用的懸停提示：data-tip 屬性的文字會顯示在游標附近。
export function installTooltip(tip) {
  const show = (target, x, y) => {
    if (tip.textContent !== target.dataset.tip) tip.textContent = target.dataset.tip;
    tip.hidden = false;
    const { width, height } = tip.getBoundingClientRect();
    const left = Math.min(window.innerWidth - width - 8, Math.max(8, x - width / 2));
    const top = y - height - 12 < 8 ? y + 16 : y - height - 12;
    tip.style.setProperty("left", `${left}px`);
    tip.style.setProperty("top", `${top}px`);
  };
  document.addEventListener("pointermove", (event) => {
    if (event.pointerType === "touch") return;
    const target = event.target instanceof Element ? event.target.closest("[data-tip]") : null;
    if (target) show(target, event.clientX, event.clientY);
    else tip.hidden = true;
  });
  document.addEventListener("focusin", (event) => {
    const target = event.target instanceof Element ? event.target.closest("[data-tip]") : null;
    if (!target || !event.target.matches(":focus-visible")) return;
    const rect = target.getBoundingClientRect();
    show(target, rect.left + rect.width / 2, rect.top);
  });
  document.addEventListener("focusout", () => (tip.hidden = true));
  document.addEventListener("scroll", () => (tip.hidden = true), true);
}
