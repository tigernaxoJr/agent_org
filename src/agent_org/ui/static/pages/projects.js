import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon } from "../lib/dom.js";
import { publicText } from "../lib/public-text.js";
import { pageHead, section, tag } from "../lib/ui.js";

function field(name, label, props = {}, hint = null, hintId = null) {
  return h("label", { class: "field" },
    h("span", { class: "field-label" }, label),
    h("input", { class: "form-input", name, type: "text", ...props }),
    hint ? h("span", { class: "form-hint", id: hintId }, hint) : null,
  );
}

export function projectForm(onAdded, { create = false, guided = false } = {}) {
  const error = h("div");
  const submitLabel = create ? "建立專案" : "匯入專案";
  const idHint = create ? "new-project-id-hint" : "import-project-id-hint";
  const submit = button(submitLabel, { tone: "primary", iconName: "plus" });
  submit.type = "submit";
  const applyHint = create ? "new-project-apply-hint" : "import-project-apply-hint";
  const advanced = h("details", { class: "project-commands" },
    h("summary", null, icon("chevron", 14), "進階設定"),
    h("div", null,
      h("div", null,
        h("label", { class: "project-toggle" },
          h("input", { name: "auto_merge", type: "checkbox", role: "switch", checked: true,
            "aria-describedby": applyHint }),
          "通過檢查後自動套用成果",
        ),
        h("p", { id: applyHint, class: "form-hint" }, "成果會更新本機專案。關閉時，由你自己套用。"),
      ),
      h("p", { class: "form-hint" }, "下列指令可留空，由系統自動偵測。"),
      field("setup", "準備環境的指令", { spellcheck: "false", placeholder: "例如 uv sync" }),
      field("test", "測試指令", { spellcheck: "false", placeholder: "例如 uv run pytest" }),
      field("lint", "檢查指令", { spellcheck: "false", placeholder: "例如 uv run ruff check" })),
  );
  const fields = h("fieldset", { class: "form-fields" },
    create ? null : field("repo", "專案資料夾或遠端網址", {
      required: true, "aria-describedby": "repo-hint", autocomplete: "off", spellcheck: "false",
      placeholder: "/workspace/my-project 或 https://example.com/team/project",
    }, "填寫 Agent Org 可存取、已有版本紀錄的資料夾，或填遠端網址來複製專案。", "repo-hint"),
    field("id", "專案代號", {
      required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]{0,63}", placeholder: "my-project",
      title: "以小寫英文字母或數字開頭，可包含連字號。", spellcheck: "false",
      "aria-describedby": idHint,
    }, "使用小寫英文字母、數字和連字號。", idHint),
    guided ? null : advanced,
    error,
    h("div", { class: "form-actions" }, submit),
  );
  const form = h("form", { class: "project-form", autocomplete: "off" }, fields);
  const repoInput = form.elements.namedItem("repo");
  const idInput = form.elements.namedItem("id");
  repoInput?.addEventListener("blur", () => {
    if (idInput.value.trim()) return;
    const raw = repoInput.value.trim().replace(/^["']|["']$/g, "").replace(/[\\/]+$/, "");
    const tail = raw.split(/[/:\\]/).pop()?.replace(/\.git$/i, "") ?? "";
    const guessed = tail.toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64);
    if (guessed && /^[a-z0-9]/.test(guessed)) idInput.value = guessed;
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (fields.disabled) return;
    const data = new FormData(form);
    const body = { id: data.get("id").trim() };
    if (!guided) body.auto_merge = data.has("auto_merge");
    if (create) body.create_empty = true;
    else body.repo = data.get("repo").trim();
    for (const name of ["setup", "test", "lint"]) {
      const command = data.get(name)?.trim();
      if (command) body[name] = command;
    }
    fields.disabled = true;
    submit.lastChild.textContent = create ? "建立中…" : "匯入中…";
    error.replaceChildren();
    try {
      const project = await post("/projects", body);
      form.reset();
      advanced.open = false;
      onAdded(project);
      toast(create ? "專案已建立" : "專案已匯入");
      requestRefresh();
    } catch (failure) {
      if (["setup", "test", "lint"].some((name) => body[name])) advanced.open = true;
      error.replaceChildren(errorBlock({
        message: publicText(failure.message),
        details: failure.details?.map(publicText),
      }));
    } finally {
      fields.disabled = false;
      submit.lastChild.textContent = submitLabel;
    }
  });
  return form;
}

function remoteSettings(project) {
  const path = `/projects/${encodeURIComponent(project.id)}/remote`;
  const status = h("p", { class: "form-hint", role: "status" });
  const error = h("div");
  const submit = button("儲存遠端設定", { tone: "quiet" });
  submit.type = "submit";
  const fields = h("fieldset", { class: "form-fields", disabled: true },
    field("url", "遠端網址", { required: true, autocomplete: "off", spellcheck: "false", maxlength: 2000,
      placeholder: "https://example.com/team/project" }, "私有專案的存取權限由 Agent Org 的執行環境提供。"),
    error,
    h("div", { class: "form-actions" }, submit),
  );
  const form = h("form", { autocomplete: "off" }, fields);
  const input = form.elements.namedItem("url");
  const panel = h("details", { class: "project-commands" },
    h("summary", null, icon("chevron", 14), "遠端伺服器"),
    h("div", null, status, form),
  );
  let loaded = false;
  let loading = false;

  function display({ configured, url }) {
    status.textContent = !configured ? "尚未設定遠端伺服器。"
      : url ? "已設定遠端伺服器。" : "已有遠端設定，可填入新網址更新。";
    input.value = url ?? "";
  }

  panel.addEventListener("toggle", async () => {
    if (!panel.open || loaded || loading) return;
    loading = true;
    status.textContent = "正在讀取遠端設定…";
    error.replaceChildren();
    try {
      display(await get(path));
      loaded = true;
      fields.disabled = false;
    } catch (failure) {
      status.textContent = "關閉並重新展開即可再試。";
      error.replaceChildren(errorBlock({ message: publicText(failure.message) }));
    } finally {
      loading = false;
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    error.replaceChildren();
    try {
      display(await post(path, { url: input.value.trim() }));
      toast("已儲存遠端設定");
    } catch (failure) {
      error.replaceChildren(errorBlock({ message: publicText(failure.message) }));
    } finally {
      fields.disabled = false;
    }
  });
  return panel;
}

function projectCommandsEditor(project, onUpdated) {
  const path = `/projects/${encodeURIComponent(project.id)}/update`;
  const error = h("div");
  const submit = button("儲存專案設定", { tone: "quiet" });
  submit.type = "submit";
  const autoMerge = h("input", { name: "auto_merge", type: "checkbox", role: "switch", checked: Boolean(project.auto_merge) });
  const setupInput = h("input", { class: "form-input", name: "setup", type: "text", spellcheck: "false", value: project.setup ?? "" });
  const testInput = h("input", { class: "form-input", name: "test", type: "text", spellcheck: "false", value: project.test ?? "" });
  const lintInput = h("input", { class: "form-input", name: "lint", type: "text", spellcheck: "false", value: project.lint ?? "" });
  const fields = h("fieldset", { class: "form-fields" },
    h("label", { class: "project-toggle" }, autoMerge, "通過檢查後自動套用成果"),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "準備環境的指令"), setupInput),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "測試指令"), testInput),
    h("label", { class: "field" }, h("span", { class: "field-label" }, "檢查指令"), lintInput),
    error,
    h("div", { class: "form-actions" }, submit),
  );
  const form = h("form", { autocomplete: "off" }, fields);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    error.replaceChildren();
    try {
      // 只送出改過的欄位，才不會蓋掉別人在這段時間存的設定。
      const changed = Object.fromEntries([["setup", setupInput], ["test", testInput], ["lint", lintInput]]
        .map(([name, input]) => [name, input.value.trim()]).filter(([name, value]) => value !== (project[name] ?? "")));
      if (autoMerge.checked !== Boolean(project.auto_merge)) changed.auto_merge = autoMerge.checked;
      if (!Object.keys(changed).length) return void toast("沒有需要儲存的變更。");
      const updated = await post(path, changed);
      onUpdated?.(updated);
      toast(`已更新專案 ${project.id} 的設定`);
      requestRefresh();
    } catch (failure) {
      error.replaceChildren(errorBlock({ message: publicText(failure.message) }));
    } finally {
      fields.disabled = false;
    }
  });
  return h("details", { class: "project-commands" },
    h("summary", null, icon("chevron", 14), "編輯指令與自動套用"),
    h("div", null, form),
  );
}

export function projectList(onRemoved, { manageRemote = false, onUpdated = null } = {}) {
  const root = h("div", { class: "project-list" });
  const keep = keeper();
  let json;
  return {
    root,
    update(projects) {
      const next = JSON.stringify(projects);
      if (json === next) return;
      json = next;
      root.replaceChildren(projects.length
        ? h("ul", null, projects.map((project) => h("li", null,
            h("div", { class: "project-head" },
              h("strong", null, publicText(project.id)),
              h("span", { class: "muted small" }, publicText(project.repo_display)),
              project.repo_exists === false ? tag("找不到專案資料夾", "bad", "請先確認專案資料夾存放的位置，再交辦任務。") : null,
              project.auto_merge ? null : tag("成果需手動套用", "muted", "通過檢查後，由你自己把成果套用到專案。"),
              manageRemote ? h("a", { class: "btn btn-quiet", href: `#/schedules/${encodeURIComponent(project.id)}` }, "排程") : null,
              project.editable === false ? null : keep(`delete:${project.id}`, () => action({
                text: "移除",
                tone: "ghost",
                confirm: {
                  title: `移除專案 ${project.id}？`,
                  body: "專案會從 Agent Org 移除，原有資料夾與檔案會保留。",
                  okText: "移除專案",
                  tone: "bad",
                },
                run: () => post(`/projects/${encodeURIComponent(project.id)}/delete`),
                success: () => {
                  onRemoved?.(project.id);
                  return `已移除專案 ${project.id}`;
                },
              }))),
            h("details", { class: "project-commands" },
              h("summary", null, icon("chevron", 14), "進階資訊"),
              h("dl", { class: "project-checks" }, [
                ["更新目標", project.default_branch], ["準備環境", project.setup], ["測試", project.test], ["檢查", project.lint],
              ].map(([label, value]) => h("div", null, h("dt", null, label), h("dd", null, value ? h("code", null, publicText(value)) : h("span", { class: "muted" }, "未設定"))))),
            ),
            project.editable === false ? h("p", { class: "muted small" }, "這個專案寫在 projects.yaml，要修改設定或移除時請編輯那個檔案。")
              : manageRemote ? keep(`edit:${project.id}`, () => projectCommandsEditor(project, onUpdated)) : null,
            manageRemote && project.repo_exists !== false ? keep(`remote:${project.id}`, () => remoteSettings(project)) : null,
          )))
        : empty("projects", "還沒有專案", "建立空白專案或匯入已有版本紀錄的專案，即可開始交辦。"));
    },
  };
}

export default {
  title: () => "專案管理 · 設定",
  load: () => get("/projects"),
  mount(view, route) {
    let projects = [];
    const list = projectList((removedId) => {
      projects = projects.filter((item) => item.id !== removedId);
      list.update(projects);
    }, {
      manageRemote: true,
      onUpdated: (updated) => {
        projects = projects.map((item) => (item.id === updated.id ? updated : item));
        list.update(projects);
      },
    });
    const onAdded = (project) => {
      projects = [...projects.filter((item) => item.id !== project.id), project];
      list.update(projects);
    };
    const importPanel = h("details", { class: "project-commands", open: route.query.has("import") },
      h("summary", null, icon("chevron", 14), "匯入現有專案"),
      h("div", null, projectForm(onAdded)),
    );
    view.append(
      pageHead("專案管理", "專案是 AI 員工工作的資料夾。先建立或匯入一個，就能開始交辦。", h("a", { class: "btn btn-ghost", href: "#/chat?setup=1" }, "首次使用引導")),
      h("div", { class: "page-body projects-layout" },
        section("我的專案", null, list.root),
        section("建立空白專案", null, h("div", { class: "panel pad form-panel" }, projectForm(onAdded, { create: true }), importPanel)),
      ),
    );
    return (data) => {
      projects = data;
      list.update(data);
    };
  },
};
