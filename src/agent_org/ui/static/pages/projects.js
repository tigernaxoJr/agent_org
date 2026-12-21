import { button, errorBlock, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { empty, h, icon } from "../lib/dom.js";
import { publicText } from "../lib/public-text.js";
import { pageHead, section } from "../lib/ui.js";

const ERRORS = new Map([
  ["Project configuration is unavailable.", "無法寫入專案設定。"],
  ["Project configuration is being updated.", "專案設定正在更新，請稍後再試。"],
  ["This project id already exists.", "這個專案 ID 已被使用。"],
  ["Project id must contain lowercase letters, numbers or hyphens.", "專案 ID 須使用小寫英文字母、數字或連字號。"],
  ["Provide an absolute path to a local Git repository.", "請輸入本機 Git 儲存庫的絕對路徑。"],
  ["Choose the root of a Git working tree.", "請選擇 Git 工作目錄的根資料夾。"],
  ["Choose an accessible local Git working tree.", "請選擇可存取的本機 Git 工作目錄。"],
  ["The Git repository needs a local default branch with a commit.", "Git 儲存庫的本機預設分支須至少有一筆提交。"],
  ["The project and runtime directories must be separate.", "專案與執行資料須放在不同的目錄，且彼此不能包含。"],
  ["Project configuration did not pass validation.", "專案設定未通過驗證。"],
  ["The project configuration could not be updated safely.", "無法安全更新專案設定。"],
  ["Unknown project field.", "專案表單含有未知欄位。"],
]);

function field(name, label, props = {}) {
  return h("label", { class: "field" },
    h("span", { class: "field-label" }, label),
    h("input", { class: "form-input", name, type: "text", ...props }),
  );
}

export function projectForm(onAdded) {
  const error = h("div");
  const submit = button("登記專案", { tone: "primary", iconName: "plus" });
  submit.type = "submit";
  const fields = h("fieldset", { class: "form-fields" },
    field("repo", "本機 Git 儲存庫的絕對路徑", {
      required: true, "aria-describedby": "repo-hint", autocomplete: "off", spellcheck: "false",
    }),
    h("p", { class: "form-hint", id: "repo-hint" }, "輸入 Git 工作目錄的根資料夾，系統會偵測預設分支。"),
    field("id", "專案 ID", {
      required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]{0,63}", placeholder: "my-project",
      title: "以小寫英文字母或數字開頭，可包含連字號。", spellcheck: "false",
    }),
    h("div", { class: "project-commands" },
      field("setup", "安裝依賴指令（留空自動偵測）", { spellcheck: "false" }),
      field("test", "測試指令（留空自動偵測）", { spellcheck: "false" }),
      field("lint", "靜態檢查指令（留空自動偵測）", { spellcheck: "false" }),
    ),
    h("label", { class: "project-toggle" },
      h("input", { name: "auto_merge", type: "checkbox", role: "switch", checked: true }),
      "驗收通過後自動合併",
    ),
    error,
    h("div", { class: "form-actions" }, submit),
  );
  const form = h("form", { class: "project-form", autocomplete: "off" }, fields);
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
    submit.lastChild.textContent = "登記中…";
    error.replaceChildren();
    try {
      const project = await post("/projects", body);
      form.reset();
      onAdded(project);
      toast("專案已登記");
      requestRefresh();
    } catch (failure) {
      error.replaceChildren(errorBlock({
        message: ERRORS.get(failure.message) ??
          (/\p{Script=Han}/u.test(failure.message) ? publicText(failure.message) : "登記失敗，請檢查欄位後再試。"),
        details: failure.details?.map(publicText),
      }));
    } finally {
      fields.disabled = false;
      submit.lastChild.textContent = "登記專案";
    }
  });
  return form;
}

export function projectList() {
  const root = h("div", { class: "panel project-list" });
  let json;
  return {
    root,
    update(projects) {
      const next = JSON.stringify(projects);
      if (json === next) return;
      json = next;
      root.replaceChildren(projects.length ?
        h("ul", null, projects.map((project) =>
          h("li", null,
            icon("projects", 18),
            h("div", { class: "project-name" },
              h("strong", null, publicText(project.id)),
              h("span", null, publicText(project.repo_display)),
            ),
            h("span", { class: "project-branch" }, "預設分支 ", h("code", null, publicText(project.default_branch))),
            h("span", { class: "project-commands-summary" },
              [["安裝", project.setup], ["測試", project.test], ["檢查", project.lint]]
                .map(([label, command]) => h("span", null, `${label} `, h("code", null, command ? publicText(command) : "無")))),
          ),
        )) : empty("projects", "尚未登記專案"));
    },
  };
}

export default {
  title: () => "專案",
  load: () => get("/projects"),
  mount(view) {
    let projects = [];
    const list = projectList();
    const form = projectForm((project) => {
      projects = [...projects.filter((item) => item.id !== project.id), project];
      list.update(projects);
    });
    view.append(
      pageHead("專案", "管理調度助理可以使用的本機 Git 專案。",
        h("a", { class: "btn btn-quiet", href: "#/chat?setup=1" }, icon("check", 14), "首次使用引導")),
      h("div", { class: "page-body projects-layout" },
        section("已登記專案", null, list.root),
        section("新增專案", null, h("div", { class: "panel pad" }, form)),
      ),
    );
    return (data) => {
      projects = data;
      list.update(data);
    };
  },
};
