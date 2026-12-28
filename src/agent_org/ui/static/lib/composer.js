// 三個輸入框（工作台、對話、單件工作）與各處回覆欄共用：草稿、附件、送出鍵。

import { viewId } from "./api.js";
import { attachmentPicker } from "./attachments.js";
import { h } from "./dom.js";

// 打到一半的內容留在這個分頁：換頁、重新整理、服務重新啟動都還在。
const PREFIX = `agent-org-draft${viewId}:`;

// 舊版的交辦與對話草稿只有文字，升級後第一次開啟時接手。
const before = (key) => `agent-org-${key}-draft${viewId}`;

export function readDraft(key) {
  try {
    const saved = sessionStorage.getItem(PREFIX + key);
    return saved ? JSON.parse(saved) : { text: sessionStorage.getItem(before(key)) ?? "" };
  } catch {
    return {};
  }
}

export function saveDraft(key, value) {
  try {
    if (value.text || value.files?.length) sessionStorage.setItem(PREFIX + key, JSON.stringify(value));
    else sessionStorage.removeItem(PREFIX + key);
    sessionStorage.removeItem(before(key));
  } catch {
    // 沒有儲存空間時只是不保留草稿。
  }
}

// 單純的文字欄。程式改掉內容後要呼叫 area.saveDraft()。
export function keepDraft(area, key) {
  area.value = readDraft(key).text ?? "";
  area.dataset.kept = "";
  area.saveDraft = () => saveDraft(key, { text: area.value });
  area.addEventListener("input", area.saveDraft);
  return area;
}

// 手機的 Enter 是換行，用按鈕送出；中文輸入法選字時的 Enter 也不算。
const touch = matchMedia("(pointer: coarse)").matches;
function submits(event) {
  return event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && !touch;
}

export function composer({ key, label, placeholder = "", rows = 1, maxHeight = 220, onChange = () => {}, onError = () => {} }) {
  const draft = readDraft(key);
  const area = h("textarea", { class: "composer-input", rows, maxlength: 12000, "aria-label": label, placeholder, "data-kept": "", "data-key": `composer:${key}` });
  area.value = draft.text ?? "";
  const picker = attachmentPicker({ files: draft.files, onError, onChange: changed });

  let mounted = false;

  function changed() {
    if (mounted && !area.isConnected) return; // 頁面已經離開，之後的草稿由新的頁面負責。
    saveDraft(key, { text: area.value, files: picker.items() });
    onChange();
    fit();
  }
  function fit() {
    area.style.setProperty("height", "auto");
    if (area.scrollHeight) area.style.setProperty("height", `${Math.min(area.scrollHeight, maxHeight)}px`);
  }

  area.addEventListener("input", changed);
  area.addEventListener("keydown", (event) => {
    if (!submits(event)) return;
    event.preventDefault();
    area.form?.requestSubmit();
  });
  requestAnimationFrame(() => {
    changed();
    mounted = true;
  });

  return {
    area, picker, fit,
    get text() {
      return area.value.trim();
    },
    // 檔案還在上傳時不能送出，否則會少帶檔案。
    get ready() {
      return Boolean(area.value.trim()) && !picker.uploading();
    },
    body() {
      const ids = picker.items().map((item) => item.id);
      return { text: area.value, ...(ids.length ? { attachment_ids: ids } : {}) };
    },
    fill(text, files) {
      area.value = text;
      if (files) picker.append(files);
      changed();
      area.focus();
      area.setSelectionRange(text.length, text.length);
    },
    clear() {
      area.value = "";
      picker.set([]);
      changed();
    },
  };
}
