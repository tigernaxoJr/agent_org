// 職位：名冊、版本與 draft / active 狀態，附上各職位目前的工作量。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon, swap } from "../lib/dom.js";
import { label, STATES, TIER_LABEL } from "../lib/format.js";
import { renderMarkdown } from "../lib/markdown.js";
import { mono, monogram, pageHead, section, skeleton, tag } from "../lib/ui.js";
import { roleName } from "../lib/roles.js";

const CLI = ["codex", "claude", "agy"];
const TIERS = ["high", "medium", "low"];
const CUSTOM = "__custom__"; // 不會是模型名稱：模型名稱必須以英數字開頭

function option(value, text = value) {
  return h("option", { value }, text);
}

function field(title, input) {
  return h("label", { class: "field" }, h("span", { class: "field-label" }, title), input);
}

const TOOL_LABEL = {
  read_repo: "讀取專案",
  write_repo: "修改專案",
  run_tests: "執行測試",
  web: "查詢網路",
  write_task_card: "建立任務",
  cancel_card: "取消任務",
  get_card: "查看任務",
  list_cards: "查看看板",
  submit_result: "提交成果",
  get_skill: "使用技能",
  get_capacity: "查看額度",
  search_history: "搜尋過去的任務",
  search_lessons: "搜尋過去的檢討",
  propose_role: "提出新職位",
  register_project: "登記專案",
  create_schedule: "安排排程",
  destructive_shell: "執行破壞性指令",
  write_roles: "修改職位設定",
};

function toolList(title, names, iconName, tone) {
  return h("section", { class: `role-tools tone-${tone}` }, h("h3", null, title),
    names.length
      ? h("ul", null, names.map((name) => h("li", { "data-tip": name }, icon(iconName, 15), TOOL_LABEL[name] ?? name)))
      : h("p", { class: "field-hint" }, "沒有列出項目"));
}

function abilities({ tools, skills }) {
  return [
    h("p", { class: "field-hint" }, "這裡只能查看。權限改錯可能讓 AI 做出不該做的事，需要調整時請修改伺服器上的職位檔案。"),
    toolList("可以做", tools.allow, "check", "ok"),
    toolList("不能做", tools.deny, "close", "bad"),
    h("section", { class: "role-tools" }, h("h3", null, "技能"),
      !skills ? h("p", { class: "field-hint" }, "目前讀不到這個職位的技能。")
        : skills.length ? h("ul", { class: "role-skills" }, skills.map((skill) => h("li", null,
          skill.library ? h("a", { class: "link", href: `#/tools/${encodeURIComponent(skill.name)}` }, skill.name) : h("strong", null, skill.name), skill.preload ? tag("每次載入") : null, h("p", null, skill.description))))
          : h("p", { class: "field-hint" }, "沒有另外指定技能")),
  ];
}

// 工作說明：預設用讀的，按「編輯」才換成文字框。
function soulPanel(role, useShipped) {
  const root = h("div", { class: "role-panel" }, skeleton(4));
  let saved = null;
  let title = null;
  let area = null;
  return {
    root,
    show(data) {
      saved = data;
      // 執行長的職稱是固定的，不提供欄位。
      title = role.id === "orchestrator" ? null : h("input", { class: "form-input", maxlength: 30, value: data.title });
      area = h("textarea", { class: "form-input soul-input", maxlength: 20000, spellcheck: false, "aria-label": "工作說明" });
      area.value = data.soul;
      const view = h("div", { class: "md soul-view" });
      const toggle = button("編輯", { onclick: () => edit(area.hidden) });
      function edit(on) {
        area.hidden = !on;
        view.hidden = on;
        toggle.lastChild.textContent = on ? "預覽" : "編輯";
        if (on) area.focus();
        else view.replaceChildren(area.value.trim() ? renderMarkdown(area.value, { masked: true }) : h("p", { class: "field-hint" }, "還沒有工作說明。"));
      }
      root.replaceChildren(
        ...(data.shipped_version ? [h("div", { class: "banner tone-info" }, icon("alert", 16),
          h("span", null, `Agent Org 更新時附了這個職位的 v${data.shipped_version}。你改過這個職位，所以還是用你的版本。`),
          button("改用附的版本", { onclick: useShipped }))] : []),
        ...(title ? [field("職稱", title)] : []),
        h("div", { class: "soul-head" }, h("h3", null, "工作說明"), toggle),
        h("p", { class: "field-hint" }, "這位員工每次開始工作前都會先讀這份說明。儲存後版本會加一，從下一次工作開始生效。"),
        view, area,
      );
      edit(false);
    },
    body() {
      if (!saved) return null;
      const next = { soul: area.value, revision: saved.revision };
      if (title && title.value.trim() !== saved.title) next.title = title.value.trim();
      return next.soul === saved.soul && next.title === undefined ? null : next;
    },
    // 後面的模型設定若失敗，再按一次儲存時不能重送已經寫入的說明。
    stored(text, revision) {
      saved = { ...saved, soul: text.soul, title: text.title ?? saved.title, revision };
    },
  };
}

const TABS = [["soul", "工作說明"], ["model", "模型"], ["abilities", "權限與技能"]];

function roleEditor() {
  const dialog = h("dialog", { class: "routing-dialog", "aria-label": "員工設定" });
  let saving = false;
  let leave = () => dialog.close();
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    if (!saving) leave();
  });
  // 連按兩次 Esc 時瀏覽器會略過 cancel 直接關閉，所以按鍵這一層就先攔下。
  dialog.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    if (!saving) leave();
  });
  return {
    dialog,
    open(role, defaults) {
      const routing = role.routing;
      const checks = Object.fromEntries(CLI.map((cli) => [cli, h("input", {
        type: "checkbox", checked: routing.allowed_cli.includes(cli), onchange: update,
      })]));
      const allowed = () => CLI.filter((cli) => checks[cli].checked);
      const [preferred, fallback] = Array.from({ length: 2 }, () => h("select", { class: "form-input", required: true }));
      const tier = h("select", { class: "form-input", onchange: update },
        TIERS.map((value) => option(value, label(TIER_LABEL, value))),
      );
      tier.value = routing.model_tier;
      const unscopedCheck = h("input", {
        type: "checkbox",
        checked: Boolean(routing.allow_unscoped_writes),
      });
      const unscopedField = h(
        "div",
        { class: "field", hidden: true },
        h("label", { class: "project-toggle" }, unscopedCheck, "允許在無寫入沙盒的服務執行寫入任務"),
        h("span", { class: "field-hint" }, "部分服務（例如 agy）未提供目錄層級寫入沙盒；勾選後才可將修改專案的任務派給這類服務。"),
      );
      // 模型清單向各 CLI 取得（伺服器快取 10 分鐘）；CLI 不提供清單時，用等級設定與執行紀錄裡的模型。
      const models = CLI.map((cli) => {
        const override = routing.models[cli] ?? {};
        const model = h("select", { class: "form-input", onchange: () => { syncCustom(); fillEfforts(); } });
        const custom = h("input", {
          class: "form-input", maxlength: 100, spellcheck: false, placeholder: "輸入模型名稱", hidden: true,
        });
        const effort = role.supports_effort[cli] ? h("select", { class: "form-input" }) : null;
        const hint = h("span", { class: "field-hint" }, "正在取得模型清單…");
        let catalog = null;
        const preset = () => defaults[cli]?.tiers[tier.value];
        const value = () => (model.value === CUSTOM ? custom.value.trim() : model.value);
        function syncCustom() {
          custom.hidden = model.value !== CUSTOM;
        }
        function fillModels() {
          const current = model.options.length ? value() : override.model ?? "";
          const names = catalog ?? [];
          model.replaceChildren(
            option("", preset()?.model ? `依等級（${preset().model}）` : "依等級"),
            ...names.map((item) => option(item.model, item.label && item.label !== item.model ? `${item.label}（${item.model}）` : item.model)),
            option(CUSTOM, "自訂…"),
          );
          if (!current) model.value = "";
          else if (names.some((item) => item.model === current)) model.value = current;
          else {
            model.value = CUSTOM;
            custom.value = current;
          }
          syncCustom();
          fillEfforts();
        }
        function fillEfforts() {
          if (!effort) return;
          const current = effort.options.length ? effort.value : override.effort ?? "";
          const info = catalog?.find((item) => item.model === (value() || preset()?.model));
          const levels = info?.efforts ?? TIERS.slice().reverse();
          effort.replaceChildren(
            option("", preset()?.effort ? `依等級（${preset().effort}）` : "依等級"),
            ...[...levels, ...(current && !levels.includes(current) ? [current] : [])].map((level) =>
              option(level, level === info?.default_effort ? `${level}（模型預設）` : level)),
          );
          effort.value = current;
          effort.disabled = !levels.length && !current;
        }
        const row = h("fieldset", { class: "routing-model" },
          h("legend", { class: "mono" }, cli),
          field("模型", h("div", { class: "routing-model-pick" }, model, custom)),
          effort ? field("effort", effort) : null,
          hint,
        );
        return {
          cli, effort, row, value, fillModels,
          setCatalog(entry) {
            catalog = entry?.models ?? [];
            hint.textContent = entry?.source === "cli"
              ? `模型由 ${cli} 提供`
              : `${cli} 沒有提供模型清單；選項來自等級設定與執行紀錄，其他模型請選「自訂」`;
            fillModels();
          },
          failed() {
            catalog ??= [];
            hint.textContent = "無法取得模型清單，請選「自訂」輸入模型名稱";
            fillModels();
          },
        };
      });
      const reload = button("重新取得模型清單", { tone: "ghost", onclick: () => loadModels(true) });
      async function loadModels(refresh = false) {
        reload.disabled = true;
        try {
          const data = await get(`/roles/models${refresh ? "?refresh=1" : ""}`);
          for (const item of models) item.setCatalog(data[item.cli]);
        } catch {
          for (const item of models) item.failed();
        } finally {
          reload.disabled = false;
        }
      }
      const errorBox = h("div");
      const cancel = button("取消", { tone: "ghost", onclick: () => leave() });
      const submit = button("儲存", { tone: "primary" });
      submit.type = "submit";
      const fields = h("fieldset", { class: "form-fields" },
        h("fieldset", { class: "routing-options" },
          h("legend", { class: "field-label" }, "可使用的 AI 服務"),
          CLI.map((cli) => h("label", null, checks[cli], cli)),
        ),
        unscopedField,
        h("div", { class: "routing-basics" }, field("優先使用的服務", preferred), field("備用服務", fallback), field("預設等級", tier)),
        h("div", { class: "routing-models" }, h("div", { class: "routing-models-head" }, h("h3", null, "各服務的模型"), reload), models.map(({ row }) => row)),
      );

      function update() {
        const values = allowed();
        const hasUnscoped = values.some((cli) => role.supports_write_sandbox?.[cli] === false);
        unscopedField.hidden = !hasUnscoped && !unscopedCheck.checked;
        for (const select of [preferred, fallback]) {
          const previous = select.value;
          select.replaceChildren(...values.map((cli) => option(cli)));
          if (values.includes(previous)) select.value = previous;
        }
        for (const { cli, row, fillModels } of models) {
          row.hidden = row.disabled = !values.includes(cli);
          fillModels();
        }
        submit.disabled = !values.length;
      }

      function routingBody() {
        const allowed_cli = allowed();
        return {
          allowed_cli, preferred_cli: preferred.value, fallback_cli: fallback.value, model_tier: tier.value,
          allow_unscoped_writes: unscopedCheck.checked,
          models: Object.fromEntries(models.map(({ cli, value, effort }) => [
            cli,
            allowed_cli.includes(cli) ? { model: value(), ...(effort ? { effort: effort.value } : {}) } : {},
          ])),
        };
      }

      const path = `/roles/${encodeURIComponent(role.id)}`;
      const soul = soulPanel(role, useShipped);
      const powers = h("div", { class: "role-panel" }, skeleton(4));
      const panels = { soul: soul.root, model: fields, abilities: powers };
      let routingSaved;
          const routingChanged = () => JSON.stringify(routingBody()) !== routingSaved;

      const tabs = h("div", { class: "seg", role: "tablist", "aria-label": "員工設定" }, TABS.map(([key, text], i) => h("button", {
        type: "button", role: "tab", class: "seg-btn", id: `role-tab-${key}`, "aria-controls": `role-panel-${key}`, onclick: () => choose(key),
        onkeydown: (event) => {
          const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
          if (!step) return;
          const next = TABS[(i + step + TABS.length) % TABS.length][0];
          choose(next);
          document.getElementById(`role-tab-${next}`).focus();
        },
      }, text)));
      function choose(key) {
        TABS.forEach(([name], i) => {
          const on = name === key;
          tabs.children[i].setAttribute("aria-selected", String(on));
          tabs.children[i].tabIndex = on ? 0 : -1;
          panels[name].hidden = !on;
        });
      }
      for (const [key] of TABS) {
        panels[key].id = `role-panel-${key}`;
        panels[key].setAttribute("role", "tabpanel");
        panels[key].setAttribute("aria-labelledby", `role-tab-${key}`);
      }

      const footer = h("footer");
      const usual = () => footer.replaceChildren(cancel, submit);
      // 需要再確認一次時，直接換掉底部的按鈕，不另外疊視窗。
      function ask(text, no, yes, tone, run) {
        const back = button(no, { tone: "ghost", onclick: usual });
        footer.replaceChildren(h("p", { role: "alert" }, text), back, button(yes, { tone, onclick: () => { usual(); run(); } }));
        back.focus();
      }
      leave = () => {
        if (!soul.body() && !routingChanged()) dialog.close();
        else ask("修改還沒有儲存。", "繼續編輯", "放棄修改", "danger", () => dialog.close());
      };

      function useShipped() {
        ask("你寫的工作說明會停用。要保留的內容請先複製下來。", "先不要", "改用附的版本", "danger", async () => {
          errorBox.replaceChildren();
          try {
            await post(`${path}/restore`);
            dialog.close();
            toast(`「${roleName(role.id)}」已改用附的版本，下一次工作開始生效。`);
            requestRefresh();
          } catch (error) {
            errorBox.replaceChildren(errorBlock(error));
          }
        });
      }

      async function save(confirmed) {
        if (saving) return;
        const text = soul.body();
        const routingNext = routingChanged() ? routingBody() : null;
        if (!text && !routingNext) return dialog.close();
        if (text && role.id === "orchestrator" && !confirmed) {
          ask("執行長負責分派所有工作，說明寫錯會影響每一件事。確定要儲存？", "再看一下", "確定儲存", "primary", () => save(true));
          return;
        }
        saving = submit.disabled = cancel.disabled = true;
        for (const panel of [soul.root, fields]) panel.inert = true;
        errorBox.replaceChildren();
        let part = "soul";
        try {
          if (text) {
            soul.stored(text, (await post(`${path}/definition`, text)).revision);
          }
          part = "model";
          if (routingNext) await post(`${path}/routing`, routingNext);
          dialog.close();
          toast(text ? `已儲存「${text.title ?? roleName(role.id)}」的設定，下一次工作開始生效。` : `已儲存「${roleName(role.id)}」的設定。`);
          requestRefresh();
        } catch (error) {
          choose(part);
          errorBox.replaceChildren(errorBlock(error));
          errorBox.scrollIntoView({ block: "nearest" });
        } finally {
          saving = cancel.disabled = false;
          submit.disabled = !allowed().length;
          for (const panel of [soul.root, fields]) panel.inert = false;
        }
      }

      update();
      preferred.value = routing.preferred_cli;
      fallback.value = routing.fallback_cli;
      routingSaved = JSON.stringify(routingBody());
      usual();
      choose("soul");
      dialog.replaceChildren(h("form", { onsubmit: (event) => { event.preventDefault(); save(); } },
        h("header", null, monogram(role.id, { size: 32 }), h("div", null, h("h2", null, roleName(role.id)), h("span", { class: "role-id" }, `${role.id} · v${role.version}`))),
        h("div", { class: "role-tabs" }, tabs),
        h("div", { class: "routing-body" }, soul.root, fields, powers, errorBox),
        footer,
      ));
      dialog.showModal();
      loadModels();
      get(path).then((data) => {
        soul.show(data);
        powers.replaceChildren(...abilities(data));
      }, (error) => {
        for (const panel of [soul.root, powers]) panel.replaceChildren(errorBlock(error));
      });
    },
  };
}

const editable = (role) => Boolean(role.routing) && ["draft", "active"].includes(role.status);

function draftCard(role, keep, read) {
  const control = keep(`approve:${role.id}:${role.version}:${roleName(role.id)}`, () =>
    action({
      text: "核准",
      iconName: "check",
      tone: "quiet",
      confirm: {
        title: `核准「${roleName(role.id)}」？`,
        body: "核准後，執行長就可以把工作派給這個職位。",
        okText: "確認核准",
        tone: "warn",
      },
      run: () => post(`/roles/${encodeURIComponent(role.id)}/approve`),
      success: () => `已核准「${roleName(role.id)}」，現在可以被派工。`,
    }),
  );
  return h("div", { class: "draft" },
    monogram(role.id, { size: 36 }),
    h("div", { class: "draft-main" },
      h("strong", null, roleName(role.id)),
      h("span", { class: "role-id" }, [roleName(role.id) !== role.id && role.id, role.version != null && `v${role.version}`].filter(Boolean).join(" · ")),
      h("span", null, `預設${label(TIER_LABEL, role.model_tier)}等級，偏好 ${role.preferred_cli ?? "—"}`)),
    editable(role) ? button("看工作說明", { tone: "ghost", onclick: () => read(role) }) : null,
    control,
  );
}

const STATUS = { active: ["啟用", "done"], draft: ["待核准", "in_review"], unregistered: ["未登記", "blocked"], invalid: ["設定有誤", "blocked"] };
const STATUS_TIP = {
  unregistered: "看板上有這個職位的任務，但找不到這個職位的檔案",
};

export default {
  title: () => "職位",
  load: async () => {
    const [roles, board, defaults] = await Promise.all([get("/roles"), get("/board?done=all"), get("/roles/defaults")]);
    const load = {};
    for (const state of STATES) {
      for (const card of board.cards[state] ?? []) {
        const row = (load[card.role_id] ??= { open: 0, done: 0, active: 0 });
        if (state === "done") row.done += 1;
        else if (state !== "blocked") row.open += 1;
      }
    }
    for (const run of board.active_runs ?? []) (load[run.role_id] ??= { open: 0, done: 0, active: 0 }).active += 1;
    return { roles, load, defaults };
  },
  mount(root, route) {
    const body = h("div", { class: "page-body" });
    const editor = roleEditor();
    root.append(pageHead("職位", "每個職位是一位分工明確的 AI 員工。在這裡核准新職位、修改工作說明，或調整使用的模型。"), body, editor.dialog);
    const keep = keeper();
    // 網址帶職位代號時直接打開它的設定，關閉後回到清單。
    let wanted = route.param;
    editor.dialog.addEventListener("close", () => {
      if (location.hash.startsWith("#/roles/")) location.replace("#/roles");
    });
    return ({ roles, load, defaults }) => {
      if (!roles.length) {
        body.replaceChildren(empty("roles", "還沒有登記任何職位", "請執行長提出職位草稿，你核准後就會出現在這裡。"));
        return;
      }
      const known = new Set(roles.map((r) => r.id));
      const unregistered = Object.keys(load).filter((id) => id !== "undefined" && id !== "null" && !known.has(id));
      const drafts = roles.filter((r) => r.status === "draft");
      const active = roles.filter((r) => r.status === "active").length;
      const all = [...roles, ...unregistered.map((id) => ({ id, status: "unregistered" }))];
      swap(body,
        drafts.length
          ? section("等你核准", "核准前請先看過工作說明", h("div", { class: "drafts" }, drafts.map((role) => draftCard(role, keep, (item) => editor.open(item, defaults)))))
          : null,
        section("所有職位", [`${active} 個啟用`, unregistered.length ? `${unregistered.length} 個未登記` : null].filter(Boolean).join("，"),
          h("div", { class: "table-wrap" }, h("table", { class: "table is-stack roles-table" },
            h("thead", null, h("tr", null, h("th", null, "職位"), h("th", null, "狀態"), h("th", null, "模型"), h("th", { class: "is-wide" }, "預設等級"), h("th", { class: "num" }, "執行中"), h("th", { class: "num" }, "未完成"), h("th", { class: "num is-wide" }, "已完成"), h("th", null, h("span", { class: "sr-only" }, "操作")))),
            h("tbody", null, all.map((role) => {
              const [text, dot] = STATUS[role.problem ? "invalid" : role.status] ?? [role.status ?? "未知", "queued"];
              const work = load[role.id] ?? { open: 0, done: 0, active: 0 };
              const model = role.resolved?.[role.routing?.preferred_cli];
              return h("tr", null,
                h("td", { class: "stack-title" }, h("span", { class: "role-cell" }, monogram(role.id, { size: 32 }), h("span", null, h("strong", null, roleName(role.id)), h("span", { class: "role-id" }, [roleName(role.id) !== role.id && role.id, role.version != null && `v${role.version}`].filter(Boolean).join(" · "))))),
                h("td", { "data-label": "狀態" }, h("span", { class: "pill", "data-tip": STATUS_TIP[role.status] ?? null }, h("span", { class: `dot st-${dot}` }), text),
                  role.problem ? h("div", { class: "cell-sub role-problem" }, role.problem) : null),
                h("td", { "data-label": "模型" }, role.preferred_cli ? [h("div", null, mono([model?.model, model?.effort].filter(Boolean).join(" · ") || "—")), h("div", { class: "cell-sub" }, role.preferred_cli, model?.source === "override" ? "，自訂" : "，依等級")] : "—"),
                h("td", { class: "is-wide", "data-label": "預設等級" }, label(TIER_LABEL, role.model_tier)),
                h("td", { class: "num", "data-label": "執行中" }, work.active ? h("span", { class: "run-state" }, h("span", { class: "live-dot" }), String(work.active)) : h("span", { class: "muted" }, "0")),
                h("td", { class: "num", "data-label": "未完成" }, work.open ? String(work.open) : h("span", { class: "muted" }, "0")),
                h("td", { class: "num is-wide", "data-label": "已完成" }, work.done ? String(work.done) : h("span", { class: "muted" }, "0")),
                h("td", { class: "row-action" }, editable(role)
                  ? h("button", { type: "button", class: "btn btn-quiet", "aria-label": `設定「${roleName(role.id)}」`, "data-key": `edit:${role.id}`, onclick: () => editor.open(role, defaults) }, "設定") : null),
              );
            }))))),
      );
      if (wanted) {
        const target = roles.find((role) => role.id === wanted);
        wanted = null;
        if (target && editable(target)) editor.open(target, defaults);
        else {
          toast("這個職位目前沒有可以調整的設定。");
          location.replace("#/roles");
        }
      }
    };
  },
};
