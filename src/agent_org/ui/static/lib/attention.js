// 需要人處理的事：看板頂部與導覽徽章共用同一份判斷。

import { clock, HOLD_LABEL, label } from "./format.js";
import { roleName } from "./roles.js";

const REQUEST = { human_action: "需要你動手", role_request: "職位申請待處理" };

// 等到人改了設定才會開始的原因。其他（例如今天的用量上限）時間到就會繼續。
const NEEDS_SETTING = new Set(["needs_unscoped_writes", "no_eligible_cli"]);

// cards 為 false 時不列任務自己的問題，它們已經列在所屬的工作裡。
export function attentionItems({ board, roles, providers, library, cards = true }) {
  const items = [];
  // 請人處理的卡不會被派工，留在待領取也要列出；登入過期另有自己的一項。
  const requests = !cards ? [] : (board?.cards?.queued ?? []).filter((card) => REQUEST[card.kind] && !card.waiting_for?.length && !card.id?.startsWith("provider-login-"));
  for (const card of [...((cards && board?.cards?.blocked) || []), ...requests]) {
    items.push({
      key: `card:${card.id}`,
      page: "board",
      tone: "bad",
      title: card.title ?? card.id ?? "（無法顯示的任務）",
      detail: [REQUEST[card.kind] ?? "任務卡住了", card.rejection_count ? `退回 ${card.rejection_count} 次` : null].filter(Boolean).join("，"),
      href: `#/history/${encodeURIComponent(card.id)}`,
      action: "去處理",
    });
  }
  for (const profile of providers?.profiles ?? []) {
    if (profile.auth_status !== "expired") continue;
    items.push({
      key: `auth:${profile.provider}/${profile.profile}`,
      provider: profile.provider,
      page: "accounts",
      tone: "bad",
      title: `${profile.provider} 的登入已過期`,
      detail: `帳號 ${profile.profile}，重新登入前不會派工給它`,
      href: "#/accounts",
      action: "重新登入",
    });
  }
  const held = Object.groupBy((board?.cards?.queued ?? []).filter((card) => NEEDS_SETTING.has(card.dispatch_hold)), (card) => `${card.dispatch_hold}:${card.role_id}`);
  for (const [key, [card, ...others]] of Object.entries(held)) {
    // 登入過期已經列在上面，登入後就會開始。
    const usable = roles?.find((role) => role.id === card.role_id)?.routing?.allowed_cli ?? [];
    if (card.dispatch_hold === "no_eligible_cli" && items.some((item) => usable.includes(item.provider))) continue;
    items.push({
      key: `hold:${key}`,
      page: "roles",
      tone: "bad",
      title: `「${roleName(card.role_id)}」有 ${others.length + 1} 個任務不能開始`,
      detail: label(HOLD_LABEL, card.dispatch_hold),
      href: `#/roles/${encodeURIComponent(card.role_id)}`,
      action: "調整設定",
    });
  }
  for (const role of roles ?? []) {
    if (role.status !== "draft") continue;
    items.push({
      key: `role:${role.id}`,
      page: "roles",
      tone: "warn",
      title: `新職位「${roleName(role.id)}」等你核准`,
      detail: "核准後，執行長會接著安排工作",
      href: "#/roles",
      action: "前往核准",
    });
  }
  for (const item of library ?? []) {
    if (!item.asked.length) continue;
    items.push({
      key: `skill:${item.id}`,
      page: "tools",
      tone: "warn",
      title: `工具「${item.title}」要求額外權限`,
      detail: "決定前，工作仍由 AI 照原本的方式做",
      href: "#/tools",
      action: "查看",
    });
  }
  const exhausted = new Map();
  for (const bucket of providers?.buckets ?? []) {
    if (bucket.state !== "exhausted") continue;
    const key = `${bucket.provider}/${bucket.profile}`;
    exhausted.set(key, [...(exhausted.get(key) ?? []), bucket]);
  }
  for (const [key, buckets] of exhausted) {
    // 要等最晚重置的那一桶恢復，這個帳號才能再派工。
    const resets = buckets.map((bucket) => bucket.resets_at).filter((at) => at != null);
    items.push({
      key: `quota:${key}`,
      page: "accounts",
      tone: "warn",
      title: `${buckets[0].provider} 的額度已用盡`,
      detail: resets.length ? `帳號 ${buckets[0].profile}，${clock(Math.max(...resets))} 重置` : `帳號 ${buckets[0].profile}，重置時間未知`,
      href: "#/accounts",
      action: "查看額度",
    });
  }
  return items;
}
