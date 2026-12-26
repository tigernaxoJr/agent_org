import { action, button, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon } from "../lib/dom.js";
import { publicText } from "../lib/public-text.js";
import { mono, pageHead, section, tag } from "../lib/ui.js";

function field(name, label, props = {}, hint = null, hintId = null) {
  return h("label", { class: "field" },
    h("span", { class: "field-label" }, label),
    h("input", { class: "form-input", name, type: "text", ...props }),
    hint ? h("span", { class: "form-hint", id: hintId }, hint) : null,
  );
}

export function projectForm(onAdded) {
  const error = h("div");
  const submit = button("登記專案", { tone: "primary", iconName: "plus" });
  submit.type = "submit";
  const commands = h("details", { class: "project-commands" },
    h("summary", null, icon("chevron", 14), "自訂指令（選填，留空會自動偵測）"),
    h("div", null,
      field("setup", "安裝依賴", { spellcheck: "false", placeholder: "例如 uv sync" }),
      field("test", "測試", { spellcheck: "false", placeholder: "例如 uv run pytest" }),
      field("lint", "靜態檢查", { spellcheck: "false", placeholder: "例如 uv run ruff check" })),
  );
  const fields = h("fieldset", { class: "form-fields" },
    field("repo", "Git 儲存庫（網址或本機路徑）", {
      required: true, "aria-describedby": "repo-hint", autocomplete: "off", spellcheck: "false",
      placeholder: "https://github.com/owner/repo.git 或 /workspace/my-project",
    }, "貼上 Git 網址會自動 clone 到工作區，也可以填本機工作目錄的絕對路徑。預設分支會自動偵測。", "repo-hint"),
    field("id", "專案 ID", {
      required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]{0,63}", placeholder: "my-project",
      title: "以小寫英文字母或數字開頭，可包含連字號。", spellcheck: "false",
    }),
    commands,
    h("label", { class: "project-toggle" },
      h("input", { name: "auto_merge", type: "checkbox", role: "switch", checked: true }),
      "驗收通過後自動合併",
    ),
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
    const body = { id: data.get("id").trim(), repo: data.get("repo").trim(), auto_merge: data.has("auto_merge") };
    for (const name of ["setup", "test", "lint"]) {
      const command = data.get(name).trim();
      if (command) body[name] = command;
    }
    fields.disabled = true;
    const isUrl = /^(?:https?:\/\/|ssh:\/\/|git@)/i.test(body.repo);
    submit.lastChild.textContent = isUrl ? "Clone 並登記中…" : "登記中…";
    error.replaceChildren();
    try {
      const project = await post("/projects", body);
      form.reset();
      commands.open = false;
      onAdded(project);
      toast("專案已登記");
      requestRefresh();
    } catch (failure) {
      if (["setup", "test", "lint"].some((name) => body[name])) commands.open = true;
      error.replaceChildren(errorBlock({
        message: publicText(failure.message),
        details: failure.details?.map(publicText),
      }));
    } finally {
      fields.disabled = false;
      submit.lastChild.textContent = "登記專案";
    }
  });
  return form;
}

export function projectList(onRemoved) {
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
              h("span", { class: "muted small" }, publicText(project.repo_display), "，分支 ", mono(publicText(project.default_branch))),
              project.repo_exists === false ? tag("找不到目錄", "bad", "登記的儲存庫目錄不存在，派到這個專案的卡會失敗") : null,
              project.auto_merge ? null : tag("不自動合併", "muted", "驗收通過後要自己合併分支"),
              keep(`delete:${project.id}`, () => action({
                text: "刪除",
                tone: "ghost",
                confirm: {
                  title: `刪除專案 ${project.id}？`,
                  body: "只會移除登記紀錄，不會刪除儲存庫檔案。",
                  okText: "刪除專案",
                  tone: "bad",
                },
                run: () => post(`/projects/${encodeURIComponent(project.id)}/delete`),
                success: () => {
                  onRemoved?.(project.id);
                  return `已刪除專案 ${project.id}`;
                },
              }))),
            h("dl", { class: "project-checks" }, [["安裝", project.setup], ["測試", project.test], ["檢查", project.lint]]
              .map(([label, command]) => h("div", null, h("dt", null, label), h("dd", null, command ? h("code", null, publicText(command)) : h("span", { class: "muted" }, "未設定"))))),
          )))
        : empty("projects", "還沒有登記專案", "請從右側表單貼上 Git 網址或填寫本機路徑來登記第一個專案，登記後調度助理才能派工。"));
    },
  };
}

export default {
  title: () => "專案管理 · 設定",
  load: () => get("/projects"),
  mount(view) {
    let projects = [];
    const list = projectList((removedId) => {
      projects = projects.filter((item) => item.id !== removedId);
      list.update(projects);
    });
    const form = projectForm((project) => {
      projects = [...projects.filter((item) => item.id !== project.id), project];
      list.update(projects);
    });
    view.append(
      h("a", { class: "back", href: "#/settings" }, icon("arrow", 15), "設定"),
      pageHead("專案管理", null, h("a", { class: "btn btn-ghost", href: "#/chat?setup=1" }, "首次使用引導")),
      h("div", { class: "page-body projects-layout" },
        section("已登記", null, list.root),
        section("登記新專案", null, form),
      ),
    );
    return (data) => {
      projects = data;
      list.update(data);
    };
  },
};
