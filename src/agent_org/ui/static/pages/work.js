// 所有工作的清單，以及單件工作：進度、成果、接受或要求修改。

import { errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { attachmentChips } from "../lib/attachments.js";
import { art } from "../lib/art.js";
import { composer, readDraft, saveDraft } from "../lib/composer.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import { keyedList } from "../lib/keyed.js";
import { renderMarkdown } from "../lib/markdown.js";
import { projectFilter } from "../lib/project-filter.js";
import { publicText } from "../lib/public-text.js";
import { acceptRequests, askPanel, cancelAction, cancelTask, cardHref, needsPerson, nowText, replyPanel, requestRow, requestTitle, restoreAction, STATUS, STATUS_ORDER, statusMark, taskWho, unfinished, waitReason } from "../lib/requests.js";
import { pageHead, rel, segmented } from "../lib/ui.js";
import { roleName } from "../lib/roles.js";

// ---------- 清單 ----------

function mountList(root, route) {
  const read = (next) => ({
    status: Object.hasOwn(STATUS, next.query.get("status") ?? "") ? next.query.get("status") : "all",
    project: next.query.get("project") ?? "",
    text: next.query.get("q") ?? "",
  });
  let filters = read(route);
  let data = null;
  const input = h("input", { class: "search", type: "search", value: filters.text, placeholder: "搜尋工作或任務", "aria-label": "搜尋工作" });
  const picker = projectFilter((project) => change({ project }));
  const controls = h("div", { class: "history-filters" });
  const list = h("div", { class: "group-list" });
  const none = h("div", { hidden: true });
  const draw = keyedList(list);
  root.append(pageHead("所有工作", "每件交辦過的工作，以及它拆成的任務。", picker.element, input), controls, list, none);

  function change(next) {
    filters = { ...filters, ...next };
    const query = new URLSearchParams();
    if (filters.status !== "all") query.set("status", filters.status);
    if (filters.project) query.set("project", filters.project);
    if (filters.text.trim()) query.set("q", filters.text.trim());
    window.history.replaceState(null, "", `#/work${query.size ? `?${query}` : ""}`);
    paint();
  }
  const hit = (request, status = filters.status) => {
    const needle = filters.text.trim().toLowerCase();
    return (status === "all" || request.status === status)
      && (!filters.project || request.projects?.includes(filters.project))
      && (!needle || [request.text, ...request.cards.flatMap((card) => [card.id, card.title, card.role_id, roleName(card.role_id)])].some((text) => text?.toLowerCase().includes(needle)));
  };
  function paint() {
    if (!data) return;
    const { requests, projects } = data;
    picker.update(projects, requests.flatMap((request) => request.cards), filters.project);
    const count = (status) => requests.filter((request) => hit(request, status)).length;
    const statuses = STATUS_ORDER.filter((key) => key !== "cancelled" || filters.status === key || requests.some((request) => request.status === key));
    swap(controls, segmented("依狀態篩選", [["all", "全部", count("all")], ...statuses.map((key) => [key, STATUS[key].text, count(key)])], filters.status, (status) => change({ status })));
    // 該你處理的在前，其餘依時間。
    const shown = requests.filter((request) => hit(request)).sort((a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status));
    const showProject = !filters.project && new Set(requests.flatMap((request) => request.projects ?? [])).size > 1;
    list.hidden = !shown.length;
    draw(shown.map((request) => ({ ...request, showProject })), (request) => request.id, (request) => requestRow(request, { showProject }));
    none.hidden = shown.length > 0;
    none.replaceChildren(...(shown.length ? [] : [requests.length
      ? empty("search", "沒有符合條件的工作", "換個關鍵字，或選「全部」再試一次。")
      : h("div", { class: "home-clear" }, art("assign"), h("h2", null, "還沒有工作"), h("p", null, "到工作台寫下你想完成的事。"), h("a", { class: "btn btn-primary", href: "#/home" }, "交辦工作"))]));
  }
  input.addEventListener("input", () => change({ text: input.value }));
  const update = (next) => {
    data = next;
    paint();
  };
  update.route = (next) => {
    filters = read(next);
    if (input.value.trim() !== filters.text) input.value = filters.text;
    paint();
  };
  return update;
}

// ---------- 單件工作 ----------

const STAGES = [["edit", "交辦"], ["gear", "執行"], ["review", "驗收"], ["done", "完成"]];

function stages(status, planned) {
  if (status === "cancelled" || (status === "accepted" && !planned)) return null;
  const at = planned ? { needs_you: 1, running: 1, to_review: 2, accepted: 4 }[status] : 0;
  return h("ol", { class: "stages", "aria-label": "目前進度" }, STAGES.map(([name, text], i) =>
    h("li", { class: cls(i < at && "is-done", i === at && "is-now", i === at && status === "needs_you" && "is-stuck"), "aria-current": i === at ? "step" : null },
      h("span", null, icon(i < at ? "check" : i === at && status === "needs_you" ? "reply" : name, 15)), text)));
}

const RESULT = {
  passed: ["check", "通過", "ok"],
  failed: ["close", "沒有通過", "bad"],
  said: ["file", "AI 回報完成", "muted"],
  unknown: ["more", "沒有回報", "muted"],
};

function verdict(status, content, evidence) {
  const [name, label, tone] = RESULT[status] ?? RESULT.unknown;
  return h("li", { class: `tone-${tone}` }, h("span", { class: "verdict", role: "img", "aria-label": label, "data-tip": label }, icon(name, 12)),
    h("div", null, content, evidence ? h("p", null, evidence) : null));
}

// 獨立審查只有整體結論；執行者自己寫的依據不能顯示成「通過」。
function criteria(card) {
  const wanted = (card.acceptance ?? []).filter(Boolean);
  if (!wanted.length) return null;
  const byIndex = new Map((card.result?.criteria ?? []).map((row) => [row.index, row]));
  const reviewed = card.state === "done" && card.result?.review?.status === "passed";
  const source = card.state !== "done" && !card.can_accept ? null : reviewed ? "另一個 AI 審查通過" : byIndex.size ? "由執行的 AI 自己回報" : "沒有逐條回報";
  return h("section", { class: "result-part" },
    h("h4", null, icon("review", 15), "驗收標準", source ? h("span", { class: reviewed ? "is-ok" : null }, source) : null),
    h("ul", { class: "verdicts" }, wanted.map((text, i) => {
      const row = byIndex.get(i + 1);
      // 手機沒有游標提示，圖示的意思要寫出來。
      const evidence = row?.evidence ? `依據：${row.evidence}` : !row && byIndex.size && !reviewed ? "AI 沒有回報這一項" : null;
      return verdict(reviewed ? "passed" : row ? (row.status === "failed" ? "failed" : "said") : "unknown", text, evidence);
    })));
}

const FILE_MARK = { added: ["新增", "ok"], deleted: ["刪除", "bad"], renamed: ["改名", "muted"] };

function files(result) {
  const list = result?.files;
  if (!list?.length) return null;
  const sum = (key) => list.reduce((total, file) => total + (file[key] ?? 0), 0);
  return h("details", { class: "result-files", open: list.length <= 6 },
    h("summary", { "data-key": "files" }, icon("file", 15), `變更 ${list.length}${result.files_truncated ? "+" : ""} 個檔案`,
      h("span", { class: "diff" }, h("b", null, `+${sum("added")}`), h("i", null, `−${sum("deleted")}`))),
    h("ul", null, list.map((file) => h("li", null, h("span", { class: "mono" }, file.path),
      FILE_MARK[file.status] ? h("span", { class: `file-mark tone-${FILE_MARK[file.status][1]}` }, FILE_MARK[file.status][0]) : null,
      file.added == null ? null : h("span", { class: "diff" }, h("b", null, `+${file.added}`), h("i", null, `−${file.deleted ?? 0}`))))),
    result.files_truncated ? h("p", { class: "muted small" }, "只列出前面的檔案。") : null);
}

const PREVIEW_EXT = /\.(?:txt|md|csv|json|png|jpe?g|webp|pdf)$/i;

function artifacts(result) {
  const list = result?.artifacts;
  if (!list?.length || !result.run_id) return null;
  const href = (path) => `api/runs/${encodeURIComponent(result.run_id)}/artifacts/${path.split("/").map(encodeURIComponent).join("/")}`;
  const name = (path) => path.split("/").pop() || path;
  async function reuse(path, button) {
    button.disabled = true;
    try {
      const meta = await post("/attachments/from-artifact", { run_id: result.run_id, path });
      const draft = readDraft("chat");
      saveDraft("chat", { text: draft.text, files: [...(draft.files ?? []), meta] });
      location.hash = "#/chat";
    } catch (error) {
      button.disabled = false;
      button.textContent = error.message || "無法附加";
    }
  }
  return h("details", { class: "result-files", open: list.length <= 6 },
    h("summary", { "data-key": "artifacts" }, icon("file", 15), `產出檔案（${list.length}）`),
    h("ul", null, list.map((path) => h("li", null,
      h("span", { class: "mono" }, path),
      PREVIEW_EXT.test(path) ? h("a", { class: "link small", href: `${href(path)}?inline=1`, target: "_blank", rel: "noopener noreferrer" }, "預覽") : null,
      h("a", { class: "link small", href: href(path), download: name(path) }, "下載"),
      h("button", { type: "button", class: "link small", onclick: (event) => reuse(path, event.currentTarget) }, "繼續交辦")))));
}

// 系統自己重跑過的才算「通過」，其他是執行的 AI 說的。
function checks(result) {
  if (!result?.checks?.length) return null;
  return h("section", { class: "result-part" }, h("h4", null, icon("flask", 15), "執行過的檢查", result.checks.some((row) => row.verified) ? null : h("span", null, "由執行的 AI 自己回報")),
    h("ul", { class: "verdicts" }, result.checks.map((row) => verdict(row.verified || row.status === "failed" ? row.status : "said", h("span", { class: "mono" }, row.name), row.evidence))));
}

function delivery(card) {
  if (card.state !== "done" || card.kind !== "task") return null;
  if (card.merged_sha) return h("p", { class: "applied" }, icon("merge", 15), "已套用到專案", h("span", { class: "mono" }, card.merged_sha.slice(0, 7)));
  if (!card.result?.files?.length) return null;
  return h("div", { class: "applied is-waiting" }, icon("alert", 14), h("div", null, "這個專案設定為自己套用成果。看過沒問題後，在專案資料夾執行",
    h("code", { class: "copyable" }, `git merge ${card.branch}`), "。"));
}

function outcome(card) {
  const result = card.result;
  return h("div", { class: "result" },
    result?.summary ? h("div", { class: "md" }, renderMarkdown(result.summary, { masked: true })) : h("p", { class: "muted" }, "這個任務沒有留下成果說明。"),
    delivery(card), criteria(card), checks(result), artifacts(result), files(result));
}

function answers(card) {
  return (card.answers ?? []).map((row) => h("blockquote", { class: "reason is-note" },
    h("strong", null, "你的回覆"), " ", h("span", { class: "muted small" }, rel(row.at)), h("p", null, publicText(row.text))));
}

function taskItem({ card, wait, cancels, cards }, solo, opened) {
  // 由人決定要不要通過時，成果就列在下方，不必到別頁找。
  const detail = needsPerson(card) ? [askPanel(card, { showTitle: false, cards }), card.can_accept ? outcome(card) : null]
    : card.state === "done" ? outcome(card)
    : h("div", { class: "result" },
      card.retry_count ? h("p", { class: "warn-text small" }, `檢查沒有通過，正在第 ${card.retry_count + 1} 次處理。`) : null,
      wait ? h("p", { class: "muted" }, wait) : null,
      card.description ? h("p", { class: "task-text" }, card.description) : null, criteria(card));
  const head = [h("h3", null, card.title ?? card.id), taskWho(card)];
  // 需要處理的一定攤開；完成的在只有少數任務時攤開，其餘收起保持可掃讀。
  return h("details", { class: cls("task", needsPerson(card) && "is-asking"), open: needsPerson(card) || (opened.get(card.id) ?? solo) },
    h("summary", { "data-key": `task:${card.id}`, onclick: (event) => opened.set(card.id, !event.currentTarget.parentElement.open) }, icon("chevron", 15), head),
    h("div", { class: "task-body" }, detail, answers(card),
      needsPerson(card) ? null : h("div", { class: "task-foot" }, h("a", { class: "link small", href: cardHref(card) }, `${card.id} 的執行經過`),
        card.state === "cancelled" ? restoreAction(card) : cancels ? cancelTask(card, () => cards) : null)));
}

function message(row) {
  const mine = row.role === "user";
  return h("article", { class: cls("talk", mine && "is-mine") },
    h("header", null, h("strong", null, mine ? row.author ?? "你" : "執行長"), rel(row.at)),
    mine ? h("p", null, publicText(row.text)) : h("div", { class: "md" }, renderMarkdown(row.text)),
    attachmentChips(row.attachments),
    row.error ? h("p", { class: "bad-text small" }, row.error)
      : mine && ["stopped", "error"].includes(row.status) ? h("p", { class: "muted small" }, row.status === "stopped" ? "已停止這次安排，可以再說一次。" : "這次沒有完成，可以再說一次。") : null);
}

const PLACE = (card) => (needsPerson(card) ? 0 : { claimed: 1, in_review: 2, queued: card.waiting_for?.length ? 4 : 3, done: 5 }[card.state] ?? 6);
const ASK_TEXT = {
  to_review: ["哪裡要改？寫下來，執行長會安排修改。", "要求修改"],
  running: ["想補充或改變方向？", "送出補充"],
  needs_you: ["要換個方向？直接告訴執行長。", "送出"],
  accepted: ["還想調整什麼？", "要求修改"],
  cancelled: ["想繼續的話，告訴執行長要怎麼做。", "送出"],
};

function mountWork(root, route) {
  // 從清單來的就真的返回，篩選條件與捲動位置才會在。
  const listed = !route.from?.param && ["work", "home"].includes(route.from?.name) ? route.from.name : null;
  const back = h("a", { class: "back", href: `#/${listed ?? "home"}`, onclick: (event) => {
    if (!listed || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    window.history.back();
  } }, icon("arrow", 15), listed === "work" ? "所有工作" : "工作台");
  const head = h("header", { class: "work-head" });
  const ask = h("div", { class: "work-ask" });
  const tasks = h("div", { class: "task-list" });
  const talks = h("div", { class: "talks" });
  const talkCount = h("span", { class: "section-meta" });
  const drawAsk = keyedList(ask);
  const drawTasks = keyedList(tasks);
  const drawTalks = keyedList(talks);
  const box = composer({ key: `work:${route.param}`, label: "要求修改或補充", maxHeight: 160, onChange: controls, onError: (error) => fail(error) });
  const { area, picker } = box;
  const change = h("button", { type: "submit", class: "btn btn-quiet" }, icon("edit", 15), h("span", null, "要求修改"));
  const accept = h("button", { type: "button", class: "btn btn-primary", onclick: acceptWork }, icon("check", 15), h("span", null, "接受成果"));
  const feedback = h("div", { hidden: true });
  const form = h("form", { class: "composer verdict-bar", onsubmit: send }, picker.bar, area, picker.input,
    h("div", { class: "composer-tools" }, picker.button, h("span", { class: "home-note" }), change, accept));
  picker.accept(form);
  // 驗收時直接顯示；其他時候收成一顆按鈕，免得跟任務裡的回覆框混淆。
  let wantsForm = false;
  const opener = h("button", { type: "button", class: "btn btn-quiet dock-open", onclick: () => {
    wantsForm = true;
    controls();
    box.fit();
    area.focus();
  } }, icon("edit", 15), h("span", null, "補充或改變方向"));
  const note = form.querySelector(".home-note");
  const layout = h("div", { class: "work-page" }, head,
    h("div", { class: "work-grid" },
      h("section", { "aria-label": "任務與成果" }, ask, tasks),
      h("aside", { "aria-label": "對話" }, h("div", { class: "section-head" }, h("h2", null, "這件工作的對話"), talkCount), talks)),
    h("div", { class: "verdict-dock" }, feedback, opener, form));
  root.append(back, layout);
  let work = null;
  let busy = false;
  let solo; // 開頁時任務少就全部攤開；之後不因任務變多而收起正在看的內容。
  const opened = new Map();
  // 只建立一次：每 5 秒的更新不能把展開中的確認收起來。
  const cancel = cancelAction({
    text: "取消工作", title: "取消這件工作？", okText: "取消工作", path: "/requests/cancel", body: { id: route.param },
    cards: () => work.cards.filter(unfinished), others: () => work.cards,
  });
  const missing = h("div", { hidden: true }, empty("inbox", "找不到這件工作", "連結可能打錯，或這件工作已經不在目前的資料裡。"));
  root.append(missing);

  function controls() {
    if (!work) return;
    const review = work.status === "to_review";
    const written = Boolean(box.text || picker.items().length || picker.uploading());
    form.hidden = !(review || wantsForm || written);
    opener.hidden = !form.hidden || Boolean(work.reply); // 執行長的提問已經有自己的回答欄。
    accept.hidden = !review || written;
    change.hidden = review && !written;
    change.className = cls("btn", written ? "btn-primary" : "btn-quiet");
    area.disabled = busy;
    change.disabled = busy || !box.ready;
    accept.disabled = busy;
  }
  function fail(error) {
    feedback.hidden = !error;
    feedback.replaceChildren(...(error ? [errorBlock(error)] : []));
  }
  async function attempt(run) {
    busy = true;
    fail(null);
    controls();
    try {
      await run();
      requestRefresh();
    } catch (error) {
      fail(error);
    } finally {
      busy = false;
      controls();
    }
  }
  function acceptWork() {
    return attempt(async () => {
      if (await acceptRequests([work.id])) toast("已接受，這件工作完成了。");
      else throw new Error("這件工作的狀態剛剛變了，請看過最新內容再決定。");
    });
  }
  function send(event) {
    event.preventDefault();
    if (busy || !box.ready) return;
    attempt(async () => {
      const { queued } = await post("/chat", { ...box.body(), request: work.id });
      box.clear();
      wantsForm = false;
      toast(queued ? "執行長正在回覆另一則訊息，這則排在下一個。" : "已交給執行長安排。");
    });
  }

  const update = (next) => {
    layout.hidden = false;
    missing.hidden = true;
    work = next;
    document.title = `${requestTitle(work)} · Agent Org`;
    // 第一行已經是標題，內文只補後面的部分。
    const [first, ...rest] = (work.text ?? "").trim().split("\n");
    const text = first.length > 121 ? work.text.trim() : rest.join("\n").trim();
    swap(head,
      h("div", { class: "work-title-row" }, h("h1", null, requestTitle(work)), statusMark(work.status),
        work.cards.some(unfinished) || (work.status === "running" && !work.cards.length && !work.awaits_role) ? cancel : null),
      text ? h("p", { class: "work-text" }, publicText(text)) : null,
      h("div", { class: "card-facts" }, nowText(work) ? h("span", null, nowText(work)) : null, work.projects?.length ? h("span", null, work.projects.join("、")) : null, h("span", null, "交辦於 ", rel(work.at))),
      stages(work.status, work.cards.length > 0));
    // 沒有任務時說明現在在哪一步；執行長的提問排在任務前面。
    drawAsk(work.reply ? [work.reply] : work.cards.length ? [] : [{ status: work.status, role: work.awaits_role }], (row) => String(row.turn ?? "empty"), (row) => row.turn
      ? h("div", { class: "need" }, replyPanel(work))
      : h("p", { class: "work-empty" }, row.role
        ? ["執行長提出了新職位，你核准後就會開始安排任務。", h("a", { class: "link", href: "#/roles" }, "前往核准")]
        : row.status === "running"
        ? ["執行長正在了解你的需求，任務排好後會列在這裡。", h("a", { class: "link", href: "#/chat" }, "看即時回覆")] : "這則訊息沒有開出任務，內容在對話裡。"));
    const cards = [...work.cards].sort((a, b) => PLACE(a) - PLACE(b));
    solo ??= cards.length <= 2;
    // 只有一個任務時，取消它就是取消整件工作，不必再放一顆按鈕。
    const several = cards.filter((card) => card.state !== "cancelled").length > 1;
    drawTasks(cards.map((card) => ({
      card, wait: waitReason(card, cards),
      // 只給用得到的任務，其他任務有進展時才不必重畫這一個。
      ...(unfinished(card) ? { cancels: several, cards: cards.filter((other) => other.waiting_for?.length).map(({ id, title, waiting_for }) => ({ id, title, waiting_for })) } : {}),
    })), ({ card }) => card.id, (item) => taskItem(item, solo, opened));
    const rows = work.messages ?? [];
    const last = rows.at(-1);
    const replying = last?.role === "user" && last.status === "running";
    drawTalks([...rows, ...(replying ? [{ waiting: true, at: last.at }] : [])], (row) => row.turn ?? "waiting", (row) => row.waiting
      ? h("div", { class: "msg-waiting", role: "status" }, h("span", { class: "live-dot" }), "執行長正在安排", h("span", { class: "mono", "data-started": Math.round(row.at) }, "")) : message(row));
    layout.classList.toggle("is-solo", !rows.length);
    talkCount.textContent = rows.length ? `${rows.length} 則` : "";
    const [placeholder, label] = ASK_TEXT[work.status] ?? ASK_TEXT.running;
    area.placeholder = replying ? "執行長正在安排，補充的內容會排在這次之後" : placeholder;
    change.lastChild.textContent = label;
    opener.lastChild.textContent = work.status === "accepted" ? "要求修改" : "補充或改變方向";
    note.textContent = work.status === "to_review" ? "接受只代表你看過了，不會再更動檔案" : "";
    controls();
  };
  update.notFound = () => {
    layout.hidden = true;
    missing.hidden = false;
  };
  return update;
}

export default {
  title: (route) => (route.param ? "工作" : "所有工作"),
  async load(route) {
    if (route.param) return get(`/requests/${encodeURIComponent(route.param)}`);
    const [requests, projects] = await Promise.all([get("/requests?all=1"), get("/projects").catch(() => [])]);
    return { requests: requests.requests, projects };
  },
  mount: (root, route) => (route.param ? mountWork(root, route) : mountList(root, route)),
};
