// 附件的上傳與顯示（對話、工作台、單件工作共用）。

import { upload } from "./api.js";
import { cls, h, icon } from "./dom.js";

const LIMIT_MB = 25; // 與 attachments.py 的 MAX_FILE_BYTES 相同。更大的檔案傳到一半才會被拒絕。
const PREVIEW_EXT = /\.(?:txt|md|csv|json|png|jpe?g|webp|pdf)$/i;

export function attachmentHref(id, { inline = false } = {}) {
  return `api/attachments/${encodeURIComponent(id)}${inline ? "?inline=1" : ""}`;
}

export function attachmentChips(list) {
  if (!list?.length) return null;
  return h("div", { class: "files" }, list.map((item) => {
    const preview = PREVIEW_EXT.test(item.name ?? "");
    return h("a", {
      class: "file-chip", href: attachmentHref(item.id, { inline: preview }),
      target: preview ? "_blank" : null, rel: preview ? "noopener noreferrer" : null, download: preview ? null : item.name,
    }, icon("file", 14), h("span", null, item.name ?? item.id));
  }));
}

// 檔案可以用按鈕選、拖進輸入框或直接貼上。
export function attachmentPicker({ files = [], onError = () => {}, onChange = () => {} } = {}) {
  let entries = files.map((meta) => ({ name: meta.name, meta }));
  const bar = h("div", { class: "files composer-files", hidden: true, "aria-label": "要附上的檔案" });
  const input = h("input", { type: "file", multiple: true, hidden: true });
  const button = h("button", { type: "button", class: "btn btn-ghost composer-attach", "aria-label": "附加檔案", "data-tip": "附加檔案，也可以拖進來或貼上", onclick: () => input.click() },
    icon("file", 15), h("span", null, "附加"));

  function draw() {
    bar.hidden = !entries.length;
    bar.replaceChildren(...entries.map((entry) => h("span", { class: cls("file-chip", !entry.meta && "is-loading") },
      entry.meta ? icon("file", 14) : h("span", { class: "live-dot", role: "img", "aria-label": "上傳中" }),
      h("span", null, entry.name),
      h("button", { type: "button", class: "file-remove", "aria-label": `移除 ${entry.name}`, onclick: () => {
        entries = entries.filter((other) => other !== entry);
        change();
      } }, icon("close", 13)))));
  }
  function change() {
    draw();
    onChange();
  }

  async function add(list) {
    // 一次全部列出來，才看得到還有哪些在上傳；依序送，不塞滿連線。
    const large = [...list].filter((file) => file.size > LIMIT_MB * 1024 * 1024);
    if (large.length) onError(new Error(`${large.map((file) => `「${file.name}」`).join("、")}超過 ${LIMIT_MB} MB，沒有附上。`));
    const added = [...list].filter((file) => !large.includes(file)).map((file) => ({ name: file.name || "貼上的檔案", file }));
    if (!added.length) return;
    entries = [...entries, ...added];
    change();
    for (const entry of added) {
      if (!entries.includes(entry)) continue; // 等待時已經移除。
      try {
        entry.meta = await upload(entry.file);
        entry.name = entry.meta.name;
      } catch (error) {
        entries = entries.filter((other) => other !== entry);
        onError(error);
      }
      change();
    }
  }

  input.addEventListener("change", () => {
    add(input.files ?? []).catch(onError);
    input.value = "";
  });
  draw();

  return {
    bar, input, button,
    items: () => entries.filter((entry) => entry.meta).map(({ meta: { id, name, mime, size } }) => ({ id, name, mime, size })),
    uploading: () => entries.some((entry) => !entry.meta),
    // 接在已經選的後面，還在上傳的也留著。
    append(list) {
      entries = [...entries.filter((entry) => !list.some(({ id }) => id === entry.meta?.id)), ...list.map((meta) => ({ name: meta.name, meta }))];
      change();
    },
    set(list) {
      entries = list.map((meta) => ({ name: meta.name, meta }));
      change();
    },
    // 把整個輸入區變成可以放檔案的地方。
    accept(form) {
      const hasFiles = (event) => [...(event.dataTransfer?.types ?? [])].includes("Files");
      form.addEventListener("dragover", (event) => {
        if (!hasFiles(event)) return;
        event.preventDefault();
        form.classList.add("is-drop");
      });
      form.addEventListener("dragleave", (event) => {
        if (!form.contains(event.relatedTarget)) form.classList.remove("is-drop");
      });
      form.addEventListener("drop", (event) => {
        form.classList.remove("is-drop");
        if (!hasFiles(event)) return;
        event.preventDefault();
        add(event.dataTransfer.files).catch(onError);
      });
      form.addEventListener("paste", (event) => {
        const files = event.clipboardData?.files;
        if (!files?.length) return;
        event.preventDefault();
        add(files).catch(onError);
      });
    },
  };
}
