// 帳號與額度：各 provider/profile 的登入狀態、額度桶、可用等級與 adapter 狀態。
// 只顯示觀察值、來源與觀察時間；不顯示 email、組織名稱或憑證（API 本身也不提供）。

import { button, commandLine, errorBlock, keeper, requestRefresh } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import { AUTH_LABEL, BUCKET_LABEL, CAPABILITY_LABEL, clock, label, pct, shortId, TIER_LABEL, TIER_STATE_LABEL } from "../lib/format.js";
import { figures, mono, pageHead, rel, tag } from "../lib/ui.js";

const STALE_SECONDS = 30 * 60;
const AUTH_DOT = { ok: "done", expired: "blocked", unknown: "queued" };
const BUCKET_TONE = { ok: "ok", low: "warn", exhausted: "bad", unknown: "muted" };

function source(value) {
  if (!value) return "來源未知";
  if (value === "probe") return "主動探測";
  if (value.startsWith("run:")) return `執行回報（run ${shortId(value.slice(4))}）`;
  return value;
}

function bucketCell(bucket, now) {
  const known = bucket.remaining != null;
  const stale = bucket.observed_at != null && now - bucket.observed_at > STALE_SECONDS;
  const tone = BUCKET_TONE[bucket.state] ?? "muted";
  return h("div", { class: cls("bucket", `tone-${tone}`), "data-tip": `${source(bucket.source)}，觀察於 ${clock(bucket.observed_at)}` },
    h("div", { class: "bucket-head" },
      h("span", { class: "bucket-value" }, known ? pct(bucket.remaining) : "未知"),
      ["low", "exhausted"].includes(bucket.state) ? h("span", { class: "bucket-state" }, label(BUCKET_LABEL, bucket.state)) : null),
    h("div", { class: "bucket-name mono" }, bucket.bucket ?? "—"),
    h("div", {
      class: cls("meter", !known && "is-unknown"), role: "meter", "aria-valuemin": 0, "aria-valuemax": 100,
      "aria-valuenow": known ? Math.round(bucket.remaining * 100) : null,
      "aria-label": `${bucket.bucket} 剩餘 ${known ? pct(bucket.remaining) : "未知"}`,
    }, known ? h("span", { style: { width: `${Math.max(0, Math.min(1, bucket.remaining)) * 100}%` } }) : null),
    h("div", { class: "bucket-note" }, bucket.resets_at != null ? [rel(bucket.resets_at, "重置時間："), "重置"] : "重置時間未知"),
    stale ? h("div", { class: "bucket-note is-stale" }, "數據過舊，", rel(bucket.observed_at, "觀察時間："), "觀察") : null,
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
          h("button", { type: "button", class: "login-dismiss", "aria-label": "關閉提示", onclick: () => ((result = null), draw()) }, icon("close", 14)),
        ),
      );
    }
    root.replaceChildren(...children);
  }
  draw();
  return root;
}

function tierLine(profile) {
  const tiers = profile.tiers && typeof profile.tiers === "object" ? Object.entries(profile.tiers) : [];
  if (!tiers.length) return null;
  return h("dl", { class: "tiers" }, tiers.map(([tier, state]) => h("div", { class: state === "unavailable" ? "is-off" : null },
    h("dt", null, `${label(TIER_LABEL, tier)}等級`),
    h("dd", null, mono(profile.tier_models?.[tier] ?? "—"), state !== "available" ? h("span", null, label(TIER_STATE_LABEL, state)) : null))));
}

function profileRow(provider, profile, buckets, active, now, keep) {
  return h("div", { class: "profile" },
    h("div", { class: "profile-id" },
      h("div", { class: "profile-name" }, h("strong", null, profile.profile ?? "—"),
        active ? h("span", { class: "run-state" }, h("span", { class: "live-dot" }), active === 1 ? "使用中" : `使用中，${active} 個 run`) : null),
      h("div", { class: cls("profile-auth", profile.auth_status === "expired" && "bad-text") },
        h("span", { class: `dot st-${AUTH_DOT[profile.auth_status] ?? "queued"}` }), label(AUTH_LABEL, profile.auth_status),
        profile.checked_at != null ? h("span", { class: "muted" }, rel(profile.checked_at, "檢查時間："), "檢查") : null),
      profile.login_expires_at != null ? h("div", { class: "muted small" }, "登入 ", rel(profile.login_expires_at, "到期時間："), "到期") : null,
      profile.profile ? keep(`login:${provider}/${profile.profile}:${profile.auth_status}`, () => loginControl(provider, profile.profile, profile.auth_status)) : null),
    h("div", { class: "profile-quota" },
      buckets.length ? h("div", { class: "buckets" }, buckets.map((bucket) => bucketCell(bucket, now)))
        : h("p", { class: "muted" }, "還沒有額度數據。Runner 探測後，或下一次執行後會出現。"),
      tierLine(profile)),
  );
}

function adapterSummary(adapters) {
  const version = adapters.find((a) => a.capability === "version");
  const headless = adapters.find((a) => a.capability === "run_headless");
  const any = version ?? headless ?? adapters[0];
  if (!any) return null;
  return h("div", { class: "provider-meta" },
    h("span", { "data-tip": `manifest 驗證的版本：${any.verified_with ?? "未知"}` }, "CLI ", mono(any.cli_version ?? "未偵測到")),
    headless && headless.state !== "ok" ? tag("無法無頭執行", "bad") : null);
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

function capabilityList(adapters, models, provider, openSet) {
  if (!adapters.length) return null;
  const details = h(
    "details",
    { class: "caps", open: openSet.has(provider) },
    h("summary", { "data-key": `caps:${provider}` }, icon("chevron", 14), `CLI 能力，${adapters.filter((a) => a.state === "ok").length} / ${adapters.length} 項啟用`),
    models?.length ? h("p", { class: "caps-models" }, "執行中觀察到的模型：", models.map((model, i) => [i ? "、" : "", mono(model)])) : null,
    h(
      "div",
      { class: "caps-grid" },
      ...adapters.map((a) => h("div", { class: cls("cap", a.state !== "ok" && "is-off") }, h("span", { class: `dot st-${a.state === "ok" ? "done" : a.state === "changed" ? "in_review" : "idle"}` }), h("span", null, label(CAPABILITY_LABEL, a.capability)), h("span", { class: "cap-state" }, a.state === "ok" ? "啟用" : a.state === "changed" ? "版本變更" : "未啟用"))),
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
    root.append(pageHead("帳號與額度"), body);
    return (data) => {
      const now = Date.now() / 1000;
      const profiles = data.profiles ?? [];
      const buckets = data.buckets ?? [];
      const adapters = data.adapters ?? [];
      const activeRuns = (data.activeRuns ?? []).filter((run) => run.state === "claimed" || (run.state === "in_review" && run.phase === "review"));
      const providers = [...new Set([...profiles, ...buckets, ...adapters, ...activeRuns].map((row) => row.provider).filter(Boolean))].sort();
      if (!providers.length) {
        body.replaceChildren(empty("key", "還沒有任何帳號資料", "用 org login <provider> 登入。Runner 啟動後會探測 CLI 版本與額度。"));
        return;
      }
      const okCount = profiles.filter((p) => p.auth_status === "ok").length;
      const low = buckets.filter((b) => b.state === "low" || b.state === "exhausted").length;
      const unknown = buckets.filter((b) => b.state === "unknown" || (b.observed_at != null && now - b.observed_at > STALE_SECONDS)).length;
      swap(body,
        figures(
          { label: "已登入帳號", value: `${okCount} / ${profiles.length}`, tone: okCount < profiles.length ? "warn" : null },
          { label: "額度偏低或用盡", value: String(low), note: low ? "派工會避開" : "都有餘裕", tone: low ? "warn" : null },
          { label: "額度未知或過舊", value: String(unknown), note: unknown ? "等待下一次觀察" : null },
        ),
        h("div", { class: "providers" }, providers.map((provider) => {
          const mine = adapters.filter((a) => a.provider === provider);
          const accounts = new Map(profiles.filter((p) => p.provider === provider).map((p) => [p.profile, p]));
          const quota = buckets.filter((b) => b.provider === provider);
          const runs = activeRuns.filter((run) => run.provider === provider).map((run) => run.profile ?? "default");
          const trouble = (name) => (accounts.get(name)?.auth_status === "expired" ? 0 : quota.some((b) => b.profile === name && b.state === "exhausted") ? 1 : 2);
          const names = [...new Set([...accounts.keys(), ...quota.map((b) => b.profile), ...runs])].sort((x, y) => trouble(x) - trouble(y) || x.localeCompare(y));
          return h("section", { class: "provider" },
            h("header", { class: "provider-head" }, h("h2", null, provider), adapterSummary(mine)),
            adapterWarning(mine),
            names.length
              ? names.map((name) => profileRow(
                  provider,
                  accounts.get(name) ?? { profile: name, auth_status: "unknown" },
                  quota.filter((b) => b.profile === name),
                  runs.filter((profile) => profile === name).length,
                  now,
                  keep,
                ))
              : h("div", { class: "profile" }, h("div", { class: "profile-id" }, h("p", { class: "muted" }, "還沒有登入的帳號。"), keep(`login:${provider}/default`, () => loginControl(provider, "default", "unknown")))),
            capabilityList(mine, data.available_models?.[provider], provider, openSet),
          );
        })),
        h("p", { class: "footnote" }, "登入走各家 CLI 的官方流程，系統不經手憑證。額度是觀察值，移到數字上可看來源與觀察時間。"),
      );
    };
  },
};
