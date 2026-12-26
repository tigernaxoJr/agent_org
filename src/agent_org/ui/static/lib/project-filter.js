import { h } from "./dom.js";

export function projectFilter(onChange) {
  const select = h("select", {
    class: "form-input project-filter",
    "aria-label": "依專案篩選",
    onchange: () => onChange(select.value),
  });
  let optionsKey;

  return {
    element: select,
    update(projects, cards, selected) {
      const ids = [...new Set([selected, ...projects.map((project) => project.id), ...cards.map((card) => card.project)].filter(Boolean))].sort();
      const key = JSON.stringify(ids);
      if (key !== optionsKey) {
        optionsKey = key;
        select.replaceChildren(h("option", { value: "" }, "全部專案"), ...ids.map((id) => h("option", { value: id }, id)));
      }
      select.value = selected;
    },
  };
}
