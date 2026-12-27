// 共用附件上傳與顯示元件（對話、工作台、單件工作共用）。

import { upload } from "./api.js";
import { h, icon } from "./dom.js";

const PREVIEW_EXT = /\.(?:txt|md|csv|json|png|jpe?g|webp|pdf)$/i;

export function attachmentHref(id, { inline = false } = {}) {
  return `api/attachments/${encodeURIComponent(id)}${inline ? "?inline=1" : ""}`;
}

export function attachmentChips(list) {
  if (!list?.length) return null;
  return h(
    "div",
    { class: "composer-tools" },
    ...list.map((item) => {
      const preview = PREVIEW_EXT.test(item.name ?? "");
      return h(
        "a",
        {
          class: "chip link small",
          href: attachmentHref(item.id, { inline: preview }),
          target: preview ? "_blank" : null,
          rel: preview ? "noopener noreferrer" : null,
          download: preview ? null : item.name,
        },
        icon("file", 13),
        h("span", { class: "mono" }, item.name ?? item.id),
      );
    }),
  );
}

export function attachmentPicker({ onError = () => {}, isDisposed = () => false, loadStaged = false } = {}) {
  let pending = [];
  const bar = h("div", { class: "composer-tools", hidden: true });
  const input = h("input", { type: "file", multiple: true, hidden: true });
  const button = h(
    "button",
    { type: "button", class: "btn btn-ghost small", "aria-label": "附加檔案", onclick: () => input.click() },
    icon("file", 15),
    h("span", null, "附加"),
  );

  function draw() {
    bar.hidden = pending.length === 0;
    bar.replaceChildren(
      ...pending.map((item) =>
        h(
          "span",
          { class: "chip" },
          h("span", { class: "mono" }, item.name),
          h(
            "button",
            {
              type: "button",
              class: "btn btn-ghost small",
              "aria-label": `移除 ${item.name}`,
              onclick: () => {
                pending = pending.filter((entry) => entry.id !== item.id);
                draw();
              },
            },
            icon("close", 12),
          ),
        ),
      ),
    );
  }

  if (loadStaged) {
    try {
      const staged = sessionStorage.getItem("org-pending-attachment");
      if (staged) {
        sessionStorage.removeItem("org-pending-attachment");
        const parsed = JSON.parse(staged);
        if (parsed?.id && parsed?.name) {
          pending = [parsed];
          draw();
        }
      }
    } catch {
      // 忽略瀏覽器儲存限制。
    }
  }

  input.addEventListener("change", async () => {
    const files = [...(input.files ?? [])];
    input.value = "";
    for (const file of files) {
      try {
        const meta = await upload(file);
        if (isDisposed()) return;
        pending = [...pending, meta];
        draw();
      } catch (error) {
        onError(error);
      }
    }
  });

  return {
    bar,
    input,
    button,
    ids: () => pending.map((item) => item.id),
    items: () => pending.slice(),
    clear() {
      pending = [];
      draw();
    },
  };
}
