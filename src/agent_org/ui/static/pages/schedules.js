import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon, swap } from "../lib/dom.js";
import { STATE_LABEL } from "../lib/format.js";
import { publicText } from "../lib/public-text.js";
import { keyValues, pageHead, section, tag } from "../lib/ui.js";
import { roleName } from "../lib/roles.js";
import { toolResult } from "./tools.js";

const DAYS = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"];
const STATUS = { active: ["已啟用", "ok"], paused: ["已暫停", "warn"], ended: ["已結束", "muted"] };
const PROBLEMS = { role: "執行職位已停用。請選擇其他執行職位，再繼續排程。", project: "找不到排程指定的專案。", card: "到期時開不了任務，例如它要等的任務已經取消。請修改內容，再繼續排程。" };
const pathFor = (project) => `/projects/${encodeURIComponent(project)}/schedules`;

function field(label, input) {
  return h("label", { class: "field" }, h("span", { class: "field-label" }, label), input);
}

function formFor(project, { roles, tools }, schedule, onClose, onSave) {
  const card = schedule?.card;
  const weekly = Boolean(schedule?.weekdays.length);
  const input = (name, value, attrs = {}) => h("input", { class: "form-input", name, value, ...attrs });
  const area = (name, text, placeholder) => h("textarea", {
    class: "form-input", name, rows: 3, required: true, placeholder,
  }, text ?? "");
  const type = h("select", { class: "form-input", name: "frequency" },
    h("option", { value: "once", selected: !weekly }, "單次"),
    h("option", { value: "weekly", selected: weekly }, "每週"));
  const role = h("select", { class: "form-input", name: "role", required: true },
    h("option", { value: "", selected: !roles.some((item) => item.id === card?.role_id), disabled: true }, "選擇執行職位"),
    roles.map((item) => h("option", { value: item.id, selected: item.id === card?.role_id }, roleName(item.id))));
  const weekdays = h("fieldset", { class: "schedule-days", hidden: !weekly },
    h("legend", { class: "field-label" }, "執行日"),
    h("div", { class: "schedule-days-list" }, DAYS.map((label, index) => h("label", { class: "project-toggle" },
      h("input", { type: "checkbox", name: "weekdays", value: index + 1, checked: schedule?.weekdays.includes(index + 1) }),
      label))));
  const end = field("結束日期（選填）", input("end_date", schedule?.end_date ?? "", { type: "date" }));
  end.hidden = !weekly;
  type.addEventListener("change", () => { weekdays.hidden = end.hidden = type.value !== "weekly"; });

  const current = schedule?.tool?.id;
  const tool = tools.length || current ? h("select", { class: "form-input", name: "tool" },
    h("option", { value: "" }, "不使用，每次都交給 AI"),
    tools.map((item) => h("option", { value: item.id, selected: item.id === current }, item.title)),
    current && !tools.some((item) => item.id === current) ? h("option", { value: current, selected: true }, current) : null) : null;
  const errors = h("div");
  const submit = button(schedule ? "儲存變更" : "建立排程", { tone: "primary" });
  submit.type = "submit";
  const fields = h("fieldset", { class: "form-fields" },
    field("任務名稱", input("title", card?.title ?? "", { required: true })),
    field("執行職位", role),
    field("工作內容", area("description", card?.description, "這個職位需要做哪些事？")),
    field("驗收條件（每行一項）", area("acceptance", card?.acceptance.join("\n"), "要交付什麼、如何判斷做完？")),
    tool ? field("先用工具執行（需要判斷時才交給 AI）", tool) : null,
    field("頻率", type),
    weekdays,
    h("div", { class: "schedule-datetime" },
      field("開始日期", input("start_date", schedule?.start_date ?? "", { type: "date", required: true })),
      field("執行時間", input("time", schedule?.time ?? "", { type: "time", required: true }))),
    field("時區", input("timezone", schedule?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone ?? "Asia/Taipei",
      { required: true, placeholder: "Asia/Taipei", spellcheck: false })),
    end,
    errors,
    h("div", { class: "form-actions" }, submit, button("取消", { onclick: onClose })));
  const form = h("form", { class: "project-form" }, fields);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (fields.disabled) return;
    const values = new FormData(form);
    const selected = values.get("frequency") === "weekly" ? values.getAll("weekdays").map(Number) : [];
    if (values.get("frequency") === "weekly" && !selected.length) {
      errors.replaceChildren(errorBlock({ message: "請選擇至少一天。" }));
      return;
    }
    const body = {
      card: {
        ...card,
        project,
        title: values.get("title").trim(),
        description: values.get("description").trim(),
        role_id: values.get("role"),
        acceptance: values.get("acceptance").split("\n").map((value) => value.trim()).filter(Boolean),
      },
      timezone: values.get("timezone").trim(),
      start_date: values.get("start_date"),
      time: values.get("time"),
      weekdays: selected,
    };
    if (selected.length && values.get("end_date")) body.end_date = values.get("end_date");
    if (values.get("tool")) body.tool = values.get("tool") === current ? schedule.tool : { id: values.get("tool") };
    fields.disabled = true;
    errors.replaceChildren();
    try {
      const updated = await post(pathFor(project) + (schedule ? `/${schedule.id}/edit` : ""), body);
      onSave(updated);
      onClose();
      toast(schedule ? "排程已更新" : "排程已建立");
      requestRefresh();
    } catch (error) {
      errors.replaceChildren(errorBlock({ message: publicText(error.message) }));
    } finally {
      fields.disabled = false;
    }
  });
  return form;
}

function timestamp(seconds, zone) {
  if (seconds == null) return "—";
  const options = { dateStyle: "medium", timeStyle: "short", timeZone: zone };
  return new Intl.DateTimeFormat("zh-TW", options).format(new Date(seconds * 1000));
}

function scheduleRow(row, project, { tools }, keep, edit, onSave) {
  const [status, tone] = STATUS[row.status];
  const frequency = row.weekdays.length ? row.weekdays.map((day) => DAYS[day - 1]).join("、") : "單次";
  const next = row.next_at != null ? `${timestamp(row.next_at, row.timezone)}（${row.timezone}）` : "—";
  const latest = row.last_at != null ? `${timestamp(row.last_at, row.timezone)}${row.last_skipped ? "，上一輪未完成，已略過" : ""}` : "—";
  const [resultText, resultTone] = row.last_tool_status ? toolResult(row.last_tool_status) : [];
  const lastCard = row.last_card_id ? h("a", { href: `#/history/${encodeURIComponent(row.last_card_id)}` },
    `${row.last_card_id} · ${STATE_LABEL[row.last_card_state] ?? row.last_card_state}`) : null;
  const control = (name, label, message, confirm) => keep(`${row.id}:${name}`, () => action({
    text: label, confirm,
    run: () => post(`${pathFor(project)}/${row.id}/${name}`),
    success: (value) => { onSave(value); return message; },
  }));
  return h("li", null,
    h("div", { class: "project-head" }, h("strong", null, publicText(row.card.title)), tag(status, tone)),
    keyValues([
      ["執行職位", roleName(row.card.role_id)],
      ["頻率", `${frequency} ${row.time}`],
      ["先用工具", row.tool ? h("a", { class: "link", href: `#/tools/${encodeURIComponent(row.tool.id)}` },
        tools.find((item) => item.id === row.tool.id)?.title ?? row.tool.id) : null],
      ["結束日期", row.end_date],
      ["下次執行", next],
      ["最近一次", latest],
      ["工具結果", resultText ? [tag(resultText, resultTone), " ", publicText(row.last_tool_summary ?? "")] : null],
      ["最近任務", lastCard ?? "—"],
    ].filter(([, value]) => value != null)),
    row.problem ? h("p", { class: "form-hint" }, PROBLEMS[row.problem]) : null,
    row.status !== "ended" ? h("div", { class: "form-actions" },
      button("修改", { onclick: () => edit(row) }),
      row.status === "active"
        ? control("pause", "暫停", "排程已暫停")
        : control("resume", "繼續", "排程已繼續"),
      control("end", "結束", "排程已結束", {
        title: "結束這個排程？", body: "已建立的任務卡會保留。", okText: "結束排程", tone: "bad",
      }),
    ) : null);
}

export default {
  title: () => "排程",
  load: (route) => get(pathFor(route.param ?? "")),
  mount(view, route) {
    const project = route.param;
    const keep = keeper();
    const list = h("div", { class: "project-list" });
    const editor = h("div", { hidden: true });
    const add = button("新增排程", { tone: "primary", iconName: "plus", disabled: true, onclick: () => edit() });
    let data = { schedules: [], roles: [], tools: [] };

    function onSave(row) {
      data = { ...data, schedules: [row, ...data.schedules.filter((item) => item.id !== row.id)]
        .sort((a, b) => b.id - a.id) };
      draw();
    }
    function edit(row) {
      editor.replaceChildren(section(row ? "修改排程" : "新增排程", null,
        h("div", { class: "panel pad" }, formFor(project, data, row, () => { editor.hidden = true; }, onSave))));
      editor.hidden = false;
      editor.querySelector("input")?.focus();
    }
    function draw() {
      add.disabled = !data.roles.length;
      swap(list,
        data.roles.length ? null : h("p", { class: "form-hint" }, "先在對話請執行長安排執行職位，並核准職位草稿。"),
        data.schedules.length
          ? h("ul", null, data.schedules.map((row) => scheduleRow(row, project, data, keep, edit, onSave)))
          : empty("projects", "還沒有排程", "可在這裡新增，或請執行長從對話安排。"));
    }
    view.append(
      h("a", { class: "back", href: "#/settings/projects" }, icon("arrow", 15), "專案管理"),
      pageHead("排程", `${publicText(project)}：時間一到就自動建立任務。`, add),
      h("div", { class: "page-body projects-layout schedules-layout" }, section("已設定的排程", null, list), editor),
    );
    const update = (payload) => { data = payload; draw(); };
    update.notFound = () => list.replaceChildren(empty("projects", "找不到這個專案"));
    return update;
  },
};
