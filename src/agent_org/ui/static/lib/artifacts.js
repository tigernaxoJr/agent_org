// 產出檔案的名稱、大小、下載與接續交辦：工作頁與成果頁共用。

import { post } from "./api.js";
import { readDraft, saveDraft } from "./composer.js";
import { h } from "./dom.js";

const PREVIEW_EXT = /\.(?:txt|md|csv|json|png|jpe?g|webp|pdf)$/i;
export const GB = 1024 ** 3;

// 交件資料夾是系統的約定，不需要讓人看到。
export const artifactName = (path) => path.replace(/^\.org-artifacts\//, "");

export function bytes(size) {
  if (size == null) return "—";
  const unit = [["GB", GB], ["MB", 1024 ** 2], ["KB", 1024]].find(([, factor]) => size >= factor);
  if (!unit) return `${size} B`;
  const value = size / unit[1];
  return `${value >= 10 ? Math.round(value) : Math.round(value * 10) / 10} ${unit[0]}`;
}

export const zipHref = (cardId) => `api/cards/${encodeURIComponent(cardId)}/artifacts.zip`;

export function artifactLinks(runId, path) {
  const href = `api/runs/${encodeURIComponent(runId)}/artifacts/${path.split("/").map(encodeURIComponent).join("/")}`;
  const name = artifactName(path);
  async function reuse(button) {
    button.disabled = true;
    try {
      const meta = await post("/attachments/from-artifact", { run_id: runId, path });
      const draft = readDraft("chat");
      saveDraft("chat", { text: draft.text, files: [...(draft.files ?? []), meta] });
      location.hash = "#/chat";
    } catch (error) {
      button.disabled = false;
      button.textContent = error.message || "無法附加";
    }
  }
  return [
    PREVIEW_EXT.test(path)
      ? h("a", { class: "link small", href: `${href}?inline=1`, target: "_blank", rel: "noopener noreferrer", "data-key": `preview:${runId}/${path}`, "aria-label": `預覽 ${name}` }, "預覽")
      : null,
    h("a", { class: "link small", href, download: path.split("/").pop() || path, "data-key": `download:${runId}/${path}`, "aria-label": `下載 ${name}` }, "下載"),
    h("button", { type: "button", class: "link small", "data-key": `reuse:${runId}/${path}`, "aria-label": `用 ${name} 繼續交辦`, onclick: (event) => reuse(event.currentTarget) }, "繼續交辦"),
  ];
}
