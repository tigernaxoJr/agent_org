// 職位名稱：畫面一律顯示職位的中文名稱，代號只在職位頁與沒有名稱時出現。

import { publicText } from "./public-text.js";

const BUILT_IN = { orchestrator: "調度助理" };
let names = new Map();

export function setRoles(roles) {
  if (roles) names = new Map(roles.filter((role) => role.title).map((role) => [role.id, publicText(role.title)]));
}
export const roleNames = () => [...names];
export const roleName = (id) => (Object.hasOwn(BUILT_IN, id ?? "") ? BUILT_IN[id] : names.get(id) || id || "—");
