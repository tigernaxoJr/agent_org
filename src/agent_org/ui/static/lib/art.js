// 插圖直接放進頁面，線條才會跟著主題換色。讀不到時留白，不影響操作。

import { h } from "./dom.js";

const loaded = new Map();

export function art(name) {
  const root = h("div", { class: "art", "aria-hidden": "true" });
  if (!loaded.has(name)) {
    loaded.set(name, fetch(`art/${name}.svg`).then((response) => {
      if (!response.ok) throw new Error("missing");
      return response.text();
    }).then((text) => new DOMParser().parseFromString(text, "image/svg+xml").documentElement).catch(() => {
      loaded.delete(name);
      return null;
    }));
  }
  loaded.get(name).then((node) => node?.localName === "svg" && root.append(document.importNode(node, true)));
  return root;
}
