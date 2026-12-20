// 帳號與額度：各 provider/profile 的登入狀態、額度桶、可用等級與 adapter 狀態。
// 只顯示觀察值、來源與觀察時間；不顯示 email、組織名稱或憑證（API 本身也不提供）。

import { button, commandLine, errorBlock, keeper, requestRefresh } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { cls, empty, h, icon } from "../lib/dom.js";
import { AUTH_LABEL, BUCKET_LABEL, CAPABILITY_LABEL, clock, label, pct, shortId, TIER_LABEL, TIER_STATE_LABEL } from "../lib/format.js";
import { mono, pageHead, rel, stat, tag } from "../lib/ui.js";

const STALE_SECONDS = 30 * 60;
const AUTH_TONE = { ok: "ok", expired: "bad", unknown: "muted" };
const BUCKET_TONE = { ok: "ok", low: "warn", exhausted: "bad", unknown: "muted" };
const TIER_TONE = { available: "ok", unavailable: "bad", unknown: "muted" };

function source(value) {
  if (!value) return "來源未知";
  if (value === "probe") return "主動探測";
  if (value.startsWith("run:")) return `執行回報（run ${shortId(value.slice(4))}）`;
  return value;
}

function meter(bucket) {
  const known = bucket.remaining != null;
  return h(
    "div",
    {
      class: cls("meter", `tone-${BUCKET_TONE[bucket.state] ?? "muted"}`, !known && "is-unknown"),
      role: "meter",
      "aria-valuemin": 0,
      "aria-valuemax": 100,
      "aria-valuenow": known ? Math.round(bucket.remaining * 100) : null,
      "aria-label": `${bucket.bucket} 剩餘 ${known ? pct(bucket.remaining) : "未知"}`,
    },
    known ? h("span", { class: "meter-fill", style: { width: `${Math.max(0, Math.min(1, bucket.remaining)) * 100}%` } }) : null,
  );
}

function bucketRow(bucket, now) {
  const stale = bucket.observed_at != null && now - bucket.observed_at > STALE_SECONDS;
  return h(
    "div",
    { class: "bucket" },
    h(
      "div",
      { class: "bucket-head" },
      h("span", { class: "bucket-name mono" }, bucket.bucket ?? "—"),
      h("span", { class: "bucket-value" }, bucket.remaining != null ? `剩餘 ${pct(bucket.remaining)}` : "剩餘未知"),
      tag(label(BUCKET_LABEL, bucket.state), BUCKET_TONE[bucket.state] ?? "muted"),
    ),
    meter(bucket),
    h(
      "div",
      { class: "bucket-meta" },
      h("span", null, bucket.resets_at != null ? ["重置 ", rel(bucket.resets_at, "重置時間："), h("span", { class: "muted" }, `（${clock(bucket.resets_at)}）`)] : "重置時間未知"),
      h("span", null, source(bucket.source), " · 觀察於 ", rel(bucket.observed_at, "觀察時間："), stale ? [" ", tag("數據過舊", "warn", "超過 30 分鐘沒有新的觀察值")] : null),
    ),
  );
}

// 登入一律交給 CLI 的官方流程：UI 只請 Runner 開新的終端機視窗，或給出要執行的指令。
export function loginControl(provider, profile, authStatus, providerLabel = "") {
  const root = h("div", { class: "login" });
  let busy = false;
  let result = null;
  let error = null;
  const start = async () => {
    busy = true;
    error = null;
    draw();
    try {
      result = await post("/login", { provider, profile });
      requestRefresh();
    } catch (failure) {
      error = failure;
    } finally {
      busy = false;
      draw();
    }
  };
  function draw() {
    const text = busy ? "開啟中…" : providerLabel ? `登入 ${providerLabel}` : authStatus === "ok" ? "重新登入" : "登入";
    const children = [
      h(
        "div",
        { class: "login-row" },
        providerLabel ? null : h("span", { class: "login-hint" }, "登入交給 CLI 的官方流程，系統不經手憑證。"),
        button(text, { tone: authStatus === "ok" ? "ghost" : "quiet", iconName: "login", disabled: busy, onclick: start }),
      ),
    ];
    if (error) children.push(errorBlock(error));
    if (result) {
      children.push(
        h(
          "div",
          { class: "login-result" },
          h(
            "div",
            { class: "login-note" },
            result.launched ? "已在新的終端機視窗開啟登入流程，完成後這裡會自動更新。沒看到視窗時，也可以自己執行：" : "請在 org repo 目錄的終端機執行下列指令，完成後這裡會自動更新：",
          ),
          commandLine(result.command),
          h("button", { type: "button", class: "login-dismiss", "aria-label": "關閉提示", onclick: () => ((result = null), draw()) }, "×"),
        ),
      );
    }
    root.replaceChildren(...children);
  }
  draw();
  return root;
}

function profileCard(provider, profile, buckets, active, now, keep) {
  const tiers = profile.tiers && typeof profile.tiers === "object" ? Object.entries(profile.tiers) : [];
  return h(
    "div",
    { class: "profile" },
    h(
      "div",
      { class: "profile-head" },
      h("div", { class: "profile-name" }, icon("key", 15), h("span", null, profile.profile ?? "—")),
      h("div", { class: "profile-badges" },
        active ? tag(active === 1 ? "使用中" : `使用中 · ${active} 個 run`, "info") : null,
        tag(label(AUTH_LABEL, profile.auth_status), AUTH_TONE[profile.auth_status] ?? "muted"),
      ),
    ),
    h(
      "div",
      { class: "profile-meta" },
      h("span", null, "登入檢查於 ", rel(profile.checked_at, "檢查時間：")),
      profile.login_expires_at != null ? h("span", null, "登入到期 ", rel(profile.login_expires_at, "到期時間：")) : null,
    ),
    tiers.length
      ? h(
          "div",
          { class: "tiers" },
          h("span", { class: "tiers-label" }, "可用等級"),
          ...tiers.map(([tier, state]) => {
            const model = profile.tier_models?.[tier];
            return h(
              "span",
              { class: cls("tier-chip", `tone-${TIER_TONE[state] ?? "muted"}`), "data-tip": `${label(TIER_LABEL, tier)}等級${model ? ` → ${model}` : ""}：${label(TIER_STATE_LABEL, state)}`, tabindex: 0 },
              h("span", { class: "dot" }),
              h("span", { class: "tier-name" }, label(TIER_LABEL, tier)),
              model ? h("span", { class: "mono tier-model" }, model) : null,
              h("span", { class: "tier-state" }, label(TIER_STATE_LABEL, state)),
            );
          }),
        )
      : null,
    buckets.length
      ? h("div", { class: "buckets" }, ...buckets.map((b) => bucketRow(b, now)))
      : h("div", { class: "muted small pad-y" }, "尚未觀察到額度數據。Runner 探測或下一次執行後會出現。"),
    profile.profile ? keep(`login:${provider}/${profile.profile}:${profile.auth_status}`, () => loginControl(provider, profile.profile, profile.auth_status)) : null,
  );
}

function modelList(models) {
  if (!models?.length) return null;
  return h("div", { class: "models" }, h("span", { class: "models-label" }, "執行中觀察到的模型"), ...models.map((m) => h("span", { class: "mono model-chip" }, m)));
}

function adapterSummary(adapters) {
  const version = adapters.find((a) => a.capability === "version");
  const headless = adapters.find((a) => a.capability === "run_headless");
  const any = version ?? headless ?? adapters[0];
  const parts = [];
  if (any) {
    parts.push(h("span", null, "CLI ", mono(any.cli_version ?? "未偵測到")));
    parts.push(h("span", { class: "muted" }, `manifest 驗證版本 ${any.verified_with ?? "未知"}`));
  }
  if (headless) parts.push(headless.state === "ok" ? tag("可無頭執行", "ok") : tag("無法無頭執行", "bad"));
  return parts;
}

function adapterWarning(adapters) {
  const version = adapters.find((a) => a.capability === "version");
  const failing = adapters.filter((a) => a.capability !== "version" && a.state !== "ok");
  const lines = [];
  if (version?.state === "changed") lines.push(`CLI 版本 ${version.cli_version ?? "?"} 尚未驗證（manifest 驗證的是 ${version.verified_with ?? "?"}），只啟用離線契約內的能力。`);
  else if (version?.state === "unknown") lines.push("偵測不到 CLI 版本，這個 provider 暫時不會被派工。");
  if (failing.length) lines.push(`未啟用的能力：${failing.map((a) => label(CAPABILITY_LABEL, a.capability)).join("、")}`);
  if (!lines.length) return null;
  return h("div", { class: "banner tone-warn" }, icon("alert", 16), h("div", null, ...lines.map((line) => h("div", null, line))));
}

function capabilityList(adapters, provider, openSet) {
  if (!adapters.length) return null;
  const details = h(
    "details",
    { class: "caps", open: openSet.has(provider) },
    h("summary", null, `Adapter 能力（${adapters.filter((a) => a.state === "ok").length}/${adapters.length} 啟用）`, h("span", { class: "muted" }, " · 檢查於 ", rel(Math.max(...adapters.map((a) => a.checked_at ?? 0)) || null))),
    h(
      "div",
      { class: "caps-grid" },
      ...adapters.map((a) => h("div", { class: cls("cap", `tone-${a.state === "ok" ? "ok" : a.state === "changed" ? "warn" : "muted"}`) }, h("span", { class: "dot" }), h("span", null, label(CAPABILITY_LABEL, a.capability)), h("span", { class: "cap-state" }, a.state === "ok" ? "啟用" : a.state === "changed" ? "版本變更" : "未啟用"))),
    ),
  );
  details.addEventListener("toggle", () => (details.open ? openSet.add(provider) : openSet.delete(provider)));
  return details;
}

export default {
  title: () => "帳號與額度",
  async load() {
    const [data, board] = await Promise.all([get("/providers"), get("/board")]);
    return { ...data, activeRuns: board.active_runs ?? [] };
  },
  mount(root) {
    const body = h("div", { class: "page-body" });
    const openSet = new Set();
    const keep = keeper();
    root.append(pageHead("帳號與額度", "各 provider 帳號的登入狀態、額度餘裕與可用等級。數字都是觀察值，附來源與觀察時間。"), body);
    return (data) => {
      const now = Date.now() / 1000;
      const profiles = data.profiles ?? [];
      const buckets = data.buckets ?? [];
      const adapters = data.adapters ?? [];
      const activeRuns = (data.activeRuns ?? []).filter((run) => run.state === "claimed" || (run.state === "in_review" && run.phase === "review"));
      const providers = [...new Set([...profiles, ...buckets, ...adapters, ...activeRuns].map((row) => row.provider).filter(Boolean))].sort();
      if (!providers.length) {
        body.replaceChildren(h("div", { class: "panel" }, empty("key", "還沒有任何帳號資料", "用 org login <provider> 登入；Runner 啟動後會探測 CLI 版本與額度。")));
        return;
      }
      const okCount = profiles.filter((p) => p.auth_status === "ok").length;
      const low = buckets.filter((b) => b.state === "low" || b.state === "exhausted").length;
      const unknown = buckets.filter((b) => b.state === "unknown" || (b.observed_at != null && now - b.observed_at > STALE_SECONDS)).length;
      body.replaceChildren(
        h(
          "div",
          { class: "stats" },
          stat("Provider", String(providers.length)),
          stat("已登入帳號", `${okCount} / ${profiles.length}`, null, okCount < profiles.length ? "warn" : null),
          stat("額度偏低或用盡", String(low), low ? "派工會避開這些額度桶" : "所有額度桶都有餘裕", low ? "warn" : null),
          stat("未知或過舊", String(unknown), "需要重新觀察的額度桶", unknown ? "muted" : null),
        ),
        h(
          "div",
          { class: "providers" },
          ...providers.map((provider) => {
            const mine = adapters.filter((a) => a.provider === provider);
            const accounts = new Map(profiles.filter((p) => p.provider === provider).map((p) => [p.profile, p]));
            const quota = buckets.filter((b) => b.provider === provider);
            const runs = activeRuns.filter((run) => run.provider === provider).map((run) => run.profile ?? "default");
            const names = [...new Set([...accounts.keys(), ...quota.map((b) => b.profile), ...runs])].sort();
            const cards = names.map((name) => profileCard(
              provider,
              accounts.get(name) ?? { profile: name, auth_status: "unknown" },
              quota.filter((b) => b.profile === name),
              runs.filter((profile) => profile === name).length,
              now,
              keep,
            ));
            return h(
              "section",
              { class: "panel provider" },
              h("header", { class: "provider-head" }, h("h2", { class: "provider-name" }, provider), h("div", { class: "provider-meta" }, ...adapterSummary(mine))),
              adapterWarning(mine),
              modelList(data.available_models?.[provider]),
              cards.length
                ? h("div", { class: "profiles" }, ...cards)
                : h("div", { class: "no-profile" }, h("span", { class: "muted small" }, "還沒有登入的帳號。"), keep(`login:${provider}/default`, () => loginControl(provider, "default", "unknown"))),
              capabilityList(mine, provider, openSet),
            );
          }),
        ),
      );
    };
  },
};
