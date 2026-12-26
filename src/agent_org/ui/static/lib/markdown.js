// 對話用的 Markdown 顯示。只建立 DOM 節點，不解析 HTML；文字先遮蔽敏感資訊再解析。
// 掃描都是往前走，找不到結尾的記號只找一次，巢狀深度與長度有上限，輸入再怪也不會卡住畫面。

import { h, icon } from "./dom.js";
import { publicText } from "./public-text.js";

const MAX_LENGTH = 200_000;
const MAX_DEPTH = 6;
const MAX_COLUMNS = 24;
const CLOSER_TRIES = 40;

const FENCE = /^ {0,3}(`{3,}|~{3,}) *([\w+#.-]*)/;
const HEADING = /^ {0,3}(#{1,6}) +(\S.*)$/;
const RULE = /^ {0,3}(?:(?:\* *){3,}|(?:- *){3,}|(?:_ *){3,})$/;
const ITEM = /^( *)([-*+]|\d{1,9}[.)])( +|$)(.*)$/;
const QUOTE = /^ {0,3}> ?/;
const SPECIAL = /[\\`*_~[!<]|https?:\/\//g;
const LINK_TARGET = /\(<?([^()\s<>]*(?:\([^()\s<>]*\)[^()\s<>]*)*)>?(?: +"[^"\n]*")?\)/y;
const URL_TEXT = /https?:\/\/[^\s<>"'`，。；：、！？）」』】]+/y;
// 本機路徑的連結只留文字：遮蔽規則會連同右括號一起吃掉，所以要先處理。
const LOCAL_LINK = /!?\[([^[\]\n]*)\]\((?:file:|[a-z]:[\\/]|\\\\|[/~])[^()\s]*\)/gi;

function safeUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

function anchor(url, children) {
  return h("a", { class: "link", href: url, target: "_blank", rel: "noopener noreferrer" }, children);
}

const isWord = (char) => char !== undefined && /[\p{L}\p{N}]/u.test(char) && !/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/u.test(char);
const isSpace = (char) => char === undefined || /\s/.test(char);

// ---------- 行內 ----------

function inline(text, depth = 0) {
  const out = [];
  const missing = new Set(); // 已確定後面沒有的結尾記號
  let plain = "";
  let at = 0;
  const flush = () => {
    if (!plain) return;
    plain.split("\n").forEach((line, i) => out.push(i ? h("br") : null, line));
    plain = "";
  };
  const push = (node, next) => {
    flush();
    out.push(node);
    at = next;
  };
  const find = (needle, from) => {
    if (missing.has(needle)) return -1;
    const index = text.indexOf(needle, from);
    if (index < 0) missing.add(needle);
    return index;
  };

  while (at < text.length) {
    SPECIAL.lastIndex = at;
    const match = SPECIAL.exec(text);
    if (!match) break;
    plain += text.slice(at, match.index);
    at = match.index;
    const char = text[at];

    if (char === "\\") {
      if (/[!-/:-@[-`{-~]/.test(text[at + 1] ?? "")) {
        plain += text[at + 1];
        at += 2;
        continue;
      }
    } else if (char === "`") {
      const run = /^`+/.exec(text.slice(at, at + 32))[0];
      let end = find(run, at + run.length);
      for (let i = 0; end >= 0 && text[end + run.length] === "`" && i < CLOSER_TRIES; i += 1) {
        let skip = end;
        while (text[skip] === "`") skip += 1;
        end = text.indexOf(run, skip);
      }
      if (end >= 0 && text[end + run.length] !== "`") {
        const body = text.slice(at + run.length, end).replace(/\n/g, " ");
        push(h("code", null, body.length > 2 && body.startsWith(" ") && body.endsWith(" ") ? body.slice(1, -1) : body), end + run.length);
        continue;
      }
      plain += run;
      at += run.length;
      continue;
    } else if (char === "*" || char === "_" || char === "~") {
      let size = 1;
      while (text[at + size] === char && size < 4) size += 1;
      const valid = char === "~" ? size === 2 : size <= 3;
      const opens = valid && depth < MAX_DEPTH && !isSpace(text[at + size]) && !(char === "_" && isWord(text[at - 1]));
      if (opens) {
        const run = char.repeat(size);
        let end = find(run, at + size);
        for (let i = 0; end >= 0; i += 1) {
          const after = text[end + size];
          const closes = end > at + size && !isSpace(text[end - 1]) && after !== char && text[end - 1] !== char && !(char === "_" && isWord(after));
          if (closes) break;
          end = i < CLOSER_TRIES ? text.indexOf(run, end + 1) : -1;
        }
        if (end >= 0) {
          const body = inline(text.slice(at + size, end), depth + 1);
          const node = char === "~" ? h("del", null, body)
            : size === 1 ? h("em", null, body)
            : size === 2 ? h("strong", null, body)
            : h("strong", null, h("em", null, body));
          push(node, end + size);
          continue;
        }
      }
      plain += text.slice(at, at + size);
      at += size;
      continue;
    } else if (char === "[" || (char === "!" && text[at + 1] === "[")) {
      const start = at + (char === "!" ? 2 : 1);
      let end = find("]", start);
      // 標題裡可以有一層方括號。
      const nested = end >= 0 ? text.slice(start, end).lastIndexOf("[") : -1;
      if (nested >= 0 && text[end + 1] !== "(") end = text.indexOf("]", end + 1);
      LINK_TARGET.lastIndex = end + 1;
      const target = end >= 0 && end - start < 2000 ? LINK_TARGET.exec(text) : null;
      if (target) {
        const body = text.slice(start, end);
        const next = LINK_TARGET.lastIndex;
        // 圖片不載入，只留替代文字；非 http(s) 的連結只留文字。
        const url = char === "!" ? null : safeUrl(target[1]);
        const children = depth < MAX_DEPTH ? inline(body, depth + 1) : body;
        push(url ? anchor(url, children) : children, next);
        continue;
      }
    } else {
      const start = char === "<" ? at + 1 : at;
      URL_TEXT.lastIndex = start;
      const found = !isWord(text[start - 1]) ? URL_TEXT.exec(text)?.[0] : null;
      if (found && (char !== "<" || text[start + found.length] === ">")) {
        let value = char === "<" ? found : found.replace(/[.,;:!?*_~]+$/, "");
        while (value.endsWith(")") && value.split(")").length > value.split("(").length) value = value.slice(0, -1);
        const url = safeUrl(value);
        if (url) {
          push(anchor(url, value), start + value.length + (char === "<" ? 1 : 0));
          continue;
        }
      }
      plain += match[0];
      at += match[0].length;
      continue;
    }
    plain += char;
    at += 1;
  }
  plain += text.slice(at);
  flush();
  return out;
}

// ---------- 區塊 ----------

function codeBlock(lines, language) {
  const text = lines.join("\n");
  const label = h("span", null, "複製");
  const copy = h("button", {
    type: "button", class: "md-copy", "aria-label": "複製程式碼",
    onclick: async () => {
      try {
        await navigator.clipboard.writeText(text);
        label.textContent = "已複製";
      } catch {
        label.textContent = "請手動選取";
      }
      setTimeout(() => (label.textContent = "複製"), 1600);
    },
  }, icon("copy", 13), label);
  return h("div", { class: "md-code" },
    h("div", { class: "md-code-head" }, h("span", null, language || "文字"), copy),
    h("pre", { tabindex: 0 }, h("code", null, text)),
  );
}

function cells(line) {
  const body = line.trim().replace(/^\|/, "");
  const out = [""];
  for (let i = 0; i < body.length; i += 1) {
    if (body[i] === "\\" && body[i + 1] === "|") {
      out[out.length - 1] += "|";
      i += 1;
    } else if (body[i] === "|") {
      if (out.length > MAX_COLUMNS) return out;
      out.push("");
    } else out[out.length - 1] += body[i];
  }
  if (out.length > 1 && !out.at(-1).trim()) out.pop();
  return out.map((cell) => cell.trim());
}

function tableAt(lines, index) {
  if (!lines[index].includes("|") || !lines[index + 1]?.includes("-")) return null;
  const rule = cells(lines[index + 1]);
  if (rule.length > MAX_COLUMNS || !rule.every((cell) => /^:?-+:?$/.test(cell))) return null;
  const head = cells(lines[index]);
  if (head.length !== rule.length) return null;
  const align = rule.map((cell) => (cell.endsWith(":") ? (cell.startsWith(":") ? "center" : "right") : null));
  let next = index + 2;
  const rows = [];
  while (next < lines.length && lines[next].trim() && lines[next].includes("|")) rows.push(cells(lines[next++]));
  const cell = (tag, value, i) => h(tag, { style: align[i] ? { "text-align": align[i] } : null }, inline(value ?? ""));
  const node = h("div", { class: "md-table", tabindex: 0 }, h("table", null,
    h("thead", null, h("tr", null, head.map((value, i) => cell("th", value, i)))),
    h("tbody", null, rows.map((row) => h("tr", null, head.map((_, i) => cell("td", row[i], i))))),
  ));
  return { node, next };
}

const indentOf = (line) => line.length - line.trimStart().length;

function listAt(lines, index, depth) {
  const first = ITEM.exec(lines[index]);
  const base = first[1].length;
  const ordered = /\d/.test(first[2]);
  const items = [];
  let next = index;
  while (next < lines.length) {
    const match = ITEM.exec(lines[next]);
    if (!match || match[1].length < base || match[1].length > base + 1 || /\d/.test(match[2]) !== ordered || RULE.test(lines[next])) break;
    const body = [match[4]];
    const width = base + 2;
    next += 1;
    while (next < lines.length) {
      const line = lines[next];
      if (!line.trim()) {
        // 空行之後仍有縮排才算同一項。
        if (indentOf(lines[next + 1] ?? "") < width || !lines[next + 1]?.trim()) break;
        body.push("");
      } else if (indentOf(line) >= width) body.push(line);
      else if (ITEM.test(line) || startsBlock(line) || !body.at(-1).trim()) break;
      else body.push(line);
      next += 1;
    }
    // 內容以第一個續行的縮排為準往左移，清單層級才會一致。
    const rest = body.slice(1);
    const shift = Math.min(match[1].length + match[2].length + 1, ...rest.filter((line) => line.trim() && indentOf(line) >= width).map(indentOf));
    items.push([body[0], ...rest.map((line) => line.slice(Math.min(shift, indentOf(line))))]);
    // 項目之間可以隔一個空行。
    if (!lines[next]?.trim() && ITEM.test(lines[next + 1] ?? "") && indentOf(lines[next + 1]) >= base && indentOf(lines[next + 1]) <= base + 1) next += 1;
  }
  const start = ordered ? Number.parseInt(first[2], 10) : null;
  const node = h(ordered ? "ol" : "ul", { start: ordered && start !== 1 ? start : null }, items.map((body) => {
    const task = /^\[([ xX])\] +/.exec(body[0]);
    if (task) body[0] = body[0].slice(task[0].length);
    const children = blocks(body, depth + 1);
    // 只有一段文字時不包 <p>，行距才會緊湊。
    if (children[0]?.tagName === "P") children.splice(0, 1, ...children[0].childNodes);
    if (!task) return h("li", null, children);
    const done = task[1] !== " ";
    return h("li", { class: "md-task" }, h("span", { class: done ? "check is-done" : "check", role: "img", "aria-label": done ? "已完成" : "未完成" }), h("div", null, children));
  }));
  return { node, next };
}

// 能中斷段落的區塊開頭。有序清單只有從 1 開始才算，避免把句首的年份當成清單。
function startsBlock(line) {
  if (FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line)) return true;
  const item = ITEM.exec(line);
  return Boolean(item && item[4] && (!/\d/.test(item[2]) || Number.parseInt(item[2], 10) === 1));
}

function blocks(lines, depth) {
  const out = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    const fence = FENCE.exec(line);
    if (fence) {
      const [, mark, language] = fence;
      const closing = new RegExp(`^ {0,3}\\${mark[0]}{${mark.length},} *$`);
      const body = [];
      index += 1;
      while (index < lines.length && !closing.test(lines[index])) body.push(lines[index++]);
      index += 1;
      out.push(codeBlock(body, language));
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      const level = heading[1].length;
      let text = heading[2].trimEnd();
      if (text.endsWith("#")) text = text.replace(/#+$/, "").trimEnd() || text;
      out.push(h(`h${Math.min(6, level + 2)}`, { class: `md-h${Math.min(4, level)}` }, inline(text)));
      index += 1;
      continue;
    }
    if (RULE.test(line)) {
      out.push(h("hr"));
      index += 1;
      continue;
    }
    if (QUOTE.test(line) && depth < MAX_DEPTH) {
      const body = [];
      while (index < lines.length && QUOTE.test(lines[index])) body.push(lines[index++].replace(QUOTE, ""));
      out.push(h("blockquote", null, blocks(body, depth + 1)));
      continue;
    }
    const nested = ITEM.test(line) && depth < MAX_DEPTH ? listAt(lines, index, depth) : tableAt(lines, index);
    if (nested) {
      out.push(nested.node);
      index = nested.next;
      continue;
    }
    const paragraph = [line.trim()];
    index += 1;
    while (index < lines.length && lines[index].trim() && !(startsBlock(lines[index]) && depth < MAX_DEPTH) && !tableAt(lines, index)) paragraph.push(lines[index++].trim());
    out.push(h("p", null, inline(paragraph.join("\n"))));
  }
  return out;
}

export function maskedText(value) {
  return publicText(String(value ?? "").slice(0, MAX_LENGTH).replace(LOCAL_LINK, "$1"));
}

// masked：伺服器已經遮蔽過的成果，不再遮一次，否則 API 路徑也會被當成本機路徑。
export function renderMarkdown(value, { masked = false } = {}) {
  const fragment = document.createDocumentFragment();
  const text = (masked ? String(value ?? "").slice(0, MAX_LENGTH).replace(LOCAL_LINK, "$1") : maskedText(value)).replace(/\r\n?/g, "\n").replace(/\t/g, "    ");
  fragment.append(...blocks(text.split("\n"), 0));
  return fragment;
}
