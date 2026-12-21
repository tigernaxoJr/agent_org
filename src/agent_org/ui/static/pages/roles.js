// 職位：registry、版本與 draft / active 狀態，附上各職位目前的工作量。

import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h } from "../lib/dom.js";
import { label, STATES, TIER_LABEL } from "../lib/format.js";
import { mono, pageHead, section, stat, tag } from "../lib/ui.js";

const CLI = ["codex", "claude", "agy"];
const TIERS = ["high", "medium", "low"];
const CUSTOM = "__custom__"; // 不會是模型名稱：模型名稱必須以英數字開頭

function option(value, text = value) {
  return h("option", { value }, text);
}

function field(title, input) {
  return h("label", { class: "field" }, h("span", { class: "field-label" }, title), input);
}

function routingEditor() {
  const dialog = h("dialog", { class: "panel routing-dialog", "aria-label": "調整職位路由" });
  let saving = false;
  dialog.addEventListener("cancel", (event) => {
    if (saving) event.preventDefault();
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
      // 模型清單向各 CLI 取得（伺服器快取 10 分鐘）；CLI 不提供清單時，用等級設定與執行紀錄裡的模型。
      const models = CLI.map((cli) => {
        const override = routing.models[cli] ?? {};
        const model = h("select", { class: "form-input", onchange: () => { syncCustom(); fillEfforts(); } });
        const custom = h("input", {
          class: "form-input", maxlength: 100, spellcheck: false, placeholder: "輸入模型名稱", hidden: true,
        });
        const effort = role.supports_effort[cli] ? h("select", { class: "form-input" }) : null;
        const hint = h("span", { class: "field-hint" }, "正在向 CLI 取得模型清單…");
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
          const levels = info?.efforts?.length ? info.efforts : TIERS.slice().reverse();
          effort.replaceChildren(
            option("", preset()?.effort ? `依等級（${preset().effort}）` : "依等級"),
            ...[...levels, ...(current && !levels.includes(current) ? [current] : [])].map((level) =>
              option(level, level === info?.default_effort ? `${level}（模型預設）` : level)),
          );
          effort.value = current;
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
              ? `清單取自 ${cli} CLI`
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
      const cancel = button("取消", { tone: "ghost", onclick: () => dialog.close() });
      const submit = button("儲存", { tone: "primary" });
      submit.type = "submit";
      const fields = h("fieldset", { class: "form-fields" },
        h("fieldset", { class: "routing-options" },
          h("legend", { class: "field-label" }, "允許的 CLI"),
          CLI.map((cli) => h("label", null, checks[cli], cli)),
        ),
        field("偏好 CLI", preferred), field("備援 CLI", fallback), field("預設等級", tier),
        models.map(({ row }) => row),
        reload,
      );

      function update() {
        const values = allowed();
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

      async function save(event) {
        event.preventDefault();
        if (saving) return;
        const allowed_cli = allowed();
        const body = {
          allowed_cli, preferred_cli: preferred.value, fallback_cli: fallback.value, model_tier: tier.value,
          models: Object.fromEntries(models.map(({ cli, value, effort }) => [
            cli,
            allowed_cli.includes(cli) ? { model: value(), ...(effort ? { effort: effort.value } : {}) } : {},
          ])),
        };
        saving = fields.disabled = submit.disabled = cancel.disabled = true;
        errorBox.replaceChildren();
        try {
          await post(`/roles/${encodeURIComponent(role.id)}/routing`, body);
          dialog.close();
          toast(`已儲存 ${role.id} 的路由設定。`);
          requestRefresh();
        } catch (error) {
          errorBox.replaceChildren(errorBlock(error));
        } finally {
          saving = fields.disabled = submit.disabled = cancel.disabled = false;
        }
      }

      update();
      preferred.value = routing.preferred_cli;
      fallback.value = routing.fallback_cli;
      dialog.replaceChildren(h("form", { onsubmit: save },
        h("h2", null, `調整 ${role.id}`), fields, errorBox,
        h("div", { class: "act-buttons" }, submit, cancel),
      ));
      dialog.showModal();
      loadModels();
    },
  };
}

function draftCard(role, keep) {
  const control = keep(`approve:${role.id}:${role.version}`, () =>
    action({
      text: "核准",
      iconName: "check",
      tone: "quiet",
      confirm: {
        title: `核准 ${role.id} v${role.version ?? "?"}？`,
        body: "會把 role.yaml 與 registry 的狀態改為啟用，先跑一次 org validate，沒通過就不寫入。啟用後這個職位就會被派工。",
        okText: "確認核准",
        tone: "warn",
      },
      run: () => post(`/roles/${encodeURIComponent(role.id)}/approve`),
      success: () => `已核准 ${role.id}，現在可以被派工。`,
    }),
  );
  return h(
    "div",
    { class: "draft" },
    h(
      "div",
      { class: "draft-main" },
      h("div", { class: "draft-name" }, mono(role.id ?? "—"), h("span", { class: "muted" }, role.version != null ? ` v${role.version}` : "")),
      h(
        "div",
        { class: "draft-meta" },
        `預設等級 ${label(TIER_LABEL, role.model_tier)}`,
        h("span", { class: "sep" }, "·"),
        `偏好 ${role.preferred_cli ?? "—"}`,
      ),
    ),
    control,
  );
}

const STATUS = { active: ["啟用", "ok"], draft: ["草稿・待核准", "warn"], unregistered: ["未登記", "bad"] };

export default {
  title: () => "職位",
  load: async () => {
    const [roles, board, defaults] = await Promise.all([get("/roles"), get("/board"), get("/roles/defaults")]);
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
  mount(root) {
    const body = h("div", { class: "page-body" });
    const editor = routingEditor();
    root.append(pageHead("職位", "職位總表（roles/registry.yaml）。新職位先登記為草稿，經人核准改為啟用後才會被派工。"), body, editor.dialog);
    const keep = keeper();
    return ({ roles, load, defaults }) => {
      if (!roles.length) {
        body.replaceChildren(h("div", { class: "panel" }, empty("roles", "registry 裡還沒有職位", "在 roles/registry.yaml 登記職位後會出現在這裡。")));
        return;
      }
      const known = new Set(roles.map((r) => r.id));
      const unregistered = Object.keys(load).filter((id) => id !== "undefined" && id !== "null" && !known.has(id));
      roles = [...roles, ...unregistered.map((id) => ({ id, status: "unregistered" }))];
      const active = roles.filter((r) => r.status === "active").length;
      const drafts = roles.filter((r) => r.status === "draft").length;
      body.replaceChildren(
        h(
          "div",
          { class: "stats" },
          stat("登記職位", String(roles.length - unregistered.length)),
          stat("啟用", String(active)),
          stat("待核准草稿", String(drafts), drafts ? "核准後才能派工" : "沒有待處理的草稿", drafts ? "warn" : null),
          unregistered.length ? stat("未登記", String(unregistered.length), "看板上有卡，但 registry 沒有這個職位", "bad") : null,
        ),
        drafts
          ? section(
              "待核准",
              "核准前請先讀過職位包的 role.yaml 與 soul.md",
              h("div", { class: "panel drafts" }, ...roles.filter((r) => r.status === "draft").map((role) => draftCard(role, keep))),
            )
          : "",
        h(
          "div",
          { class: "panel table-wrap" },
          h(
            "table",
            { class: "table" },
            h("thead", null, h("tr", null, h("th", null, "職位"), h("th", null, "版本"), h("th", null, "狀態"), h("th", { class: "hide-sm" }, "預設等級"), h("th", { class: "hide-sm" }, "偏好 CLI"), h("th", null, "模型"), h("th", { class: "num" }, "執行中"), h("th", { class: "num" }, "未完成"), h("th", { class: "num hide-sm" }, "已完成"), h("th", null, "操作"))),
            h(
              "tbody",
              null,
              ...roles.map((role) => {
                const [text, tone] = STATUS[role.status] ?? [role.status ?? "未知", "muted"];
                const work = load[role.id] ?? { open: 0, done: 0, active: 0 };
                const model = role.resolved?.[role.routing.preferred_cli];
                return h(
                  "tr",
                  null,
                  h("td", null, mono(role.id ?? "—")),
                  h("td", null, role.version != null ? `v${role.version}` : "—"),
                  h("td", null, tag(text, tone)),
                  h("td", { class: "hide-sm" }, label(TIER_LABEL, role.model_tier)),
                  h("td", { class: "hide-sm" }, role.preferred_cli ?? "—"),
                  h("td", null, mono([model?.model, model?.effort].filter(Boolean).join(" · ") || "—"),
                    model?.source === "override" ? tag("自訂", "info") : null),
                  h("td", { class: "num" }, work.active ? h("span", { class: "live-count" }, h("span", { class: "live-dot" }), String(work.active)) : "—"),
                  h("td", { class: "num" }, work.open ? String(work.open) : "—"),
                  h("td", { class: "num hide-sm" }, work.done ? String(work.done) : "—"),
                  h("td", null, role.routing && ["draft", "active"].includes(role.status)
                    ? button("調整", { onclick: () => editor.open(role, defaults) }) : null),
                );
              }),
            ),
          ),
        ),
      );
    };
  },
};
