// 輪詢重畫時只換內容有變的節點；沒變的留在原位，輸入到一半的文字與焦點都不會中斷。

import { roleNames } from "./roles.js";

export function arrange(parent, nodes) {
  const keep = new Set(nodes);
  for (const child of [...parent.children]) if (!keep.has(child)) child.remove();
  nodes.forEach((node, i) => {
    if (parent.children[i] !== node) parent.insertBefore(node, parent.children[i] ?? null);
  });
}

export function keyedList(parent) {
  let known = new Map();
  return (items, id, render) => {
    const next = new Map();
    const active = parent.contains(document.activeElement) ? document.activeElement : null;
    const range = active?.localName === "textarea" ? [active.selectionStart, active.selectionEnd] : null;
    for (const item of items) {
      const key = id(item);
      const json = JSON.stringify([item, roleNames()]); // 職位改名或晚到時也要重畫
      const old = known.get(key);
      next.set(key, old?.json === json ? old : { json, node: render(item) });
    }
    known = next;
    // 節點搬進重畫後的外框時會失去焦點，搬完還給它。
    arrange(parent, [...next.values()].map(({ node }) => node));
    if (active?.isConnected && document.activeElement !== active) {
      active.focus({ preventScroll: true });
      if (range) active.setSelectionRange(...range);
    }
  };
}
