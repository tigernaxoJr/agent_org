// 帳號與額度：各 provider/profile 的登入狀態、額度桶、可用等級與 adapter 狀態。
// 只顯示觀察值、來源與觀察時間；不顯示 email、組織名稱或憑證（API 本身也不提供）。

import { button, commandLine, errorBlock, keeper, requestRefresh, toast } from "../lib/actions.js";
import { get, post } from "../lib/api.js";
import { cls, empty, h, icon, swap } from "../lib/dom.js";
import { AUTH_LABEL, BUCKET_LABEL, CAPABILITY_LABEL, clock, label, pct, shortId, TIER_LABEL, TIER_STATE_LABEL } from "../lib/format.js";
import { figures, mono, pageHead, rel, tag } from "../lib/ui.js";

const STALE_SECONDS = 30 * 60;
const AUTH_DOT = { ok: "done", expired: "blocked", unknown: "queued" };
const BUCKET_NAME = { "5h": "每 5 小時額度", weekly: "每週額度" };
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
    h("div", { class: "bucket-name" }, label(BUCKET_NAME, bucket.bucket, bucket.bucket ?? "—")),
    h("div", {
      class: cls("meter", !known && "is-unknown"), role: "meter", "aria-valuemin": 0, "aria-valuemax": 100,
      "aria-valuenow": known ? Math.round(bucket.remaining * 100) : null,
      "aria-label": `${bucket.bucket} 剩餘 ${known ? pct(bucket.remaining) : "未知"}`,
    }, known ? h("span", { style: { width: `${Math.max(0, Math.min(1, bucket.remaining)) * 100}%` } }) : null),
    bucket.resets_at != null
      ? [
          h("div", { class: "bucket-note" }, rel(bucket.resets_at, "重置時間："), "重置"),
          h("div", { class: "bucket-note mono" }, clock(bucket.resets_at)),
        ]
      : h("div", { class: "bucket-note" }, "重置時間未知"),
    stale ? h("div", { class: "bucket-note is-stale" }, "數據過舊，", rel(bucket.observed_at, "觀察時間："), "觀察") : null,
  );
}

// 本機啟動 CLI 登入，遠端由網頁提供官方登入連結及後續步驟。
export function loginControl(provider, profile, authStatus, providerLabel = "") {
  const root = h("div", { class: "login" });
  let busy = false;
  let sending = false;
  let result = null;
  let session = null;
  let lastSessionJson = "";
  let error = null;
  let timer = null;

  // 持久保留輸入框與送出表單，輪詢更新輸出時不會清空文字或搶走焦點。
  const codeInput = h("input", {
    class: "form-input mono", type: "text", autocomplete: "off", spellcheck: "false",
    "data-key": `login-input:${provider}/${profile}`,
    placeholder: "若驗證頁要求貼回授權碼或網址，貼在這裡送出",
  });
  const sendBtn = button("送出", { tone: "quiet" });
  sendBtn.type = "submit";
  const inputForm = h("form", {
    class: "login-input-row",
    onsubmit: (event) => {
      event.preventDefault();
      sendCode();
    },
  }, codeInput, sendBtn);

  const webNote = h("div", { class: "login-note" });
  const webLinks = h("div", { class: "login-links" });
  const webCode = h("div", { class: "login-code", hidden: true });
  const webOutput = h("pre", { class: "login-output mono" });
  const webDismiss = h("button", { type: "button", class: "login-dismiss", onclick: () => cancel() }, icon("close", 14));
  const webBox = h("div", { class: "login-result login-web" }, webNote, webLinks, webCode, webOutput, inputForm, webDismiss);
  let lastUrlsJson = "";
  let lastCode = null;

  const stopPolling = () => {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  };

  function syncWebBox() {
    if (!session) return;
    if (session.status === "ok") {
      webNote.className = "login-note";
      webNote.textContent = "已完成官方驗證並更新登入狀態。";
    } else if (session.status === "error") {
      webNote.className = "login-note bad-text";
      webNote.textContent = session.error || "登入沒有完成，請再試一次。";
    } else if (session.browser_callback && session.callback_pending) {
      webNote.className = "login-note";
      webNote.textContent = "正在等候 Codex 確認登入…";
    } else if (session.browser_callback && session.urls?.length) {
      webNote.className = session.error ? "login-note bad-text" : "login-note";
      webNote.textContent = session.error || "在官方頁面登入後，瀏覽器會開啟本機網址。即使頁面顯示無法連線，也請複製網址列的完整網址並貼到下方。";
    } else {
      webNote.className = "login-note";
      webNote.textContent = session.urls?.length
        ? "請點下方連結在官方頁面完成授權，完成後這裡會自動更新："
        : "正在啟動官方登入流程，請稍候…";
    }
    const urls = session.urls ?? [];
    const urlsJson = JSON.stringify(urls);
    if (urlsJson !== lastUrlsJson) {
      lastUrlsJson = urlsJson;
      webLinks.hidden = !urls.length;
      webLinks.replaceChildren(...urls.map((url, idx) => h("a", {
        class: "btn btn-primary", href: url, target: "_blank", rel: "noopener noreferrer",
      }, icon("login", 14), h("span", null, idx === 0 ? "開啟官方驗證頁面" : `開啟連結 ${idx + 1}`))));
    }
    const code = session.code ?? null;
    if (code !== lastCode) {
      lastCode = code;
      webCode.hidden = !code;
      if (code) {
        const labelEl = h("span", null, "複製代碼");
        webCode.replaceChildren(
          h("span", { class: "muted small" }, "裝置驗證碼"),
          h("strong", { class: "mono" }, code),
          h("button", {
            type: "button", class: "btn btn-ghost",
            onclick: async () => {
              try {
                await navigator.clipboard.writeText(code);
                labelEl.textContent = "已複製";
              } catch {
                labelEl.textContent = "請手動選取";
              }
              setTimeout(() => (labelEl.textContent = "複製代碼"), 1500);
            },
          }, icon("copy", 13), labelEl),
        );
      } else {
        webCode.replaceChildren();
      }
    }
    const output = session.output ?? "";
    webOutput.hidden = !output;
    if (webOutput.textContent !== output) {
      webOutput.textContent = output;
      webOutput.scrollTop = webOutput.scrollHeight;
    }
    const browserCallback = session.browser_callback === true;
    inputForm.hidden = session.status !== "running" || (browserCallback && !urls.length);
    codeInput.type = browserCallback ? "password" : "text";
    codeInput.placeholder = browserCallback ? "貼上登入後的完整回呼網址" : "若驗證頁要求貼回授權碼或網址，貼在這裡送出";
    codeInput.setAttribute("aria-label", browserCallback ? "登入回呼網址" : "授權碼或網址");
    sendBtn.disabled = sending || session.callback_pending === true;
    sendBtn.lastChild.textContent = sending ? "送出中…" : browserCallback ? "完成登入" : "送出";
    webDismiss.setAttribute("aria-label", session.status === "running" ? "取消登入" : "關閉提示");
  }

  const poll = async () => {
    if (!session || session.status !== "running" || !root.isConnected) {
      stopPolling();
      return;
    }
    const id = session.id;
    try {
      const next = await get(`/login/status?id=${encodeURIComponent(id)}`);
      if (session?.id !== id || session.status !== "running") return;
      const nextJson = JSON.stringify(next);
      if (nextJson === lastSessionJson) return;
      const wasRunning = session.status === "running";
      session = next;
      lastSessionJson = nextJson;
      syncWebBox();
      if (next.status !== "running") {
        stopPolling();
        if (wasRunning && next.status === "ok") {
          toast(`${provider} 登入完成`);
          requestRefresh();
        }
      }
    } catch {
      // Transient polling errors are retried on the next tick.
    }
  };

  const start = async () => {
    stopPolling();
    busy = true;
    error = null;
    session = null;
    lastSessionJson = "";
    lastUrlsJson = "";
    lastCode = null;
    codeInput.value = "";
    draw();
    try {
      result = await post("/login", { provider, profile });
      if (result.mode === "web" && result.session) {
        session = result.session;
        lastSessionJson = JSON.stringify(session);
        if (session.status === "running") timer = setInterval(poll, 1500);
        else if (session.status === "ok") {
          toast(`${provider} 登入完成`);
          requestRefresh();
        }
      } else {
        requestRefresh();
      }
    } catch (failure) {
      error = failure;
    } finally {
      busy = false;
      draw();
    }
  };

  const sendCode = async () => {
    const text = codeInput.value.trim();
    if (!text || session?.status !== "running" || sending || session.callback_pending) return;
    const id = session.id;
    sending = true;
    error = null;
    draw();
    try {
      const next = await post("/login/input", { id, text });
      if (session?.id !== id || session.status !== "running") return;
      session = next;
      lastSessionJson = JSON.stringify(next);
      codeInput.value = "";
      if (next.status === "ok") {
        toast(`${provider} 登入完成`);
        requestRefresh();
      }
    } catch (failure) {
      if (session?.id === id && session.status === "running") error = failure;
    } finally {
      sending = false;
      draw();
    }
  };

  const cancel = async () => {
    stopPolling();
    if (session?.status === "running") {
      try {
        session = await post("/login/cancel", { id: session.id });
      } catch {
        // Ignore cancel errors and dismiss the panel.
      }
    }
    result = null;
    session = null;
    lastSessionJson = "";
    draw();
  };

  const startBtn = button("", { tone: authStatus === "ok" ? "ghost" : "quiet", iconName: "login", onclick: start });
  const row = h("div", { class: "login-row" }, startBtn);
  const errorHolder = h("div");
  const panelHolder = h("div");
  root.append(row, errorHolder, panelHolder);

  function draw() {
    startBtn.disabled = busy || sending;
    startBtn.lastChild.textContent = busy ? "開啟中…" : providerLabel ? `登入 ${providerLabel}` : authStatus === "ok" ? "重新登入" : "登入";
    errorHolder.replaceChildren(error ? errorBlock(error) : "");
    if (session) {
      syncWebBox();
      if (panelHolder.firstChild !== webBox) panelHolder.replaceChildren(webBox);
    } else if (result) {
      panelHolder.replaceChildren(
        h(
          "div",
          { class: "login-result" },
          h(
            "div",
            { class: "login-note" },
            result.launched ? "登入流程已在新的終端機視窗開啟。若沒看到視窗，可以執行下方指令。" : "請在 Agent Org 安裝資料夾開啟終端機並執行下方指令。登入後，這裡會自動更新。",
          ),
          commandLine(result.command),
          h("button", { type: "button", class: "login-dismiss", "aria-label": "關閉提示", onclick: () => ((result = null), draw()) }, icon("close", 14)),
        ),
      );
    } else {
      panelHolder.replaceChildren();
    }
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
        active ? h("span", { class: "run-state" }, h("span", { class: "live-dot" }), active === 1 ? "使用中" : `使用中，${active} 個任務`) : null),
      h("div", { class: cls("profile-auth", profile.auth_status === "expired" && "bad-text") },
        h("span", { class: `dot st-${AUTH_DOT[profile.auth_status] ?? "queued"}` }), label(AUTH_LABEL, profile.auth_status),
        profile.checked_at != null ? h("span", { class: "muted" }, rel(profile.checked_at, "檢查時間："), "檢查") : null),
      profile.login_expires_at != null ? h("div", { class: "muted small" }, "登入 ", rel(profile.login_expires_at, "到期時間："), "到期") : null,
      profile.profile ? keep(`login:${provider}/${profile.profile}:${profile.auth_status}`, () => loginControl(provider, profile.profile, profile.auth_status)) : null),
    h("div", { class: "profile-quota" },
      buckets.length ? h("div", { class: "buckets" }, buckets.map((bucket) => bucketCell(bucket, now)))
        : h("p", { class: "muted" }, "尚未取得額度。下次查詢或執行任務後會更新。"),
      tierLine(profile)),
  );
}

export function installControl(provider, installed) {
  const root = h("div", { class: "cli-install" });
  let busy = false;
  let error = null;
  const run = async () => {
    busy = true;
    error = null;
    draw();
    try {
      const result = await post("/cli/install", { provider });
      const ver = result?.version ? `（${result.version}）` : "";
      toast(`${provider} 工具已${installed ? "更新" : "安裝"}完成${ver}`);
      requestRefresh();
    } catch (failure) {
      error = failure;
    } finally {
      busy = false;
      draw();
    }
  };
  function draw() {
    const labelText = busy ? (installed ? "更新中…" : "安裝中…") : (installed ? "更新工具" : "安裝工具");
    root.replaceChildren(
      button(labelText, { tone: installed ? "ghost" : "primary", disabled: busy, onclick: run }),
      ...(error ? [errorBlock(error)] : []),
    );
  }
  draw();
  return root;
}

function adapterSummary(adapters, provider, keep) {
  const version = adapters.find((a) => a.capability === "version");
  const headless = adapters.find((a) => a.capability === "run_headless");
  const any = version ?? headless ?? adapters[0];
  const installed = Boolean(any?.cli_version);
  const checkedAt = any?.checked_at;
  return h("div", { class: "provider-meta" },
    any ? h("span", { "data-tip": `已驗證的版本 ${any.verified_with ?? "未知"}` }, "目前版本 ", mono(any.cli_version ?? "未偵測到")) : null,
    checkedAt != null ? h("span", { class: "provider-checked" }, "上次檢查 ", rel(checkedAt, "上次檢查／更新時間："), "（", clock(checkedAt), "）") : null,
    headless && headless.state !== "ok" ? tag("無法自動執行任務", "bad") : null,
    keep(`install:${provider}:${installed}`, () => installControl(provider, installed)),
  );
}

function adapterWarning(adapters) {
  const version = adapters.find((a) => a.capability === "version");
  const off = adapters.filter((a) => a.capability !== "version" && a.state !== "ok");
  const retired = off.filter((a) => a.capability?.startsWith("model:"));
  const failing = off.filter((a) => !retired.includes(a));
  const lines = [];
  if (version?.state === "changed") lines.push(`目前的版本是 ${version.cli_version ?? "未知"}，已驗證的版本是 ${version.verified_with ?? "未知"}。這個服務的功能可能受限。`);
  else if (version?.state === "unknown") lines.push("無法確認服務工具的版本。系統暫時不會將任務交給這個服務。");
  if (failing.length) lines.push(`未啟用的能力：${failing.map((a) => label(CAPABILITY_LABEL, a.capability)).join("、")}`);
  if (retired.length) lines.push(`這個服務的模型清單裡已經沒有：${retired.map((a) => a.capability.slice(6)).join("、")}。請到職位頁改選其他模型，或更新 runner/providers.yaml。`);
  if (!lines.length) return null;
  return h("div", { class: "banner tone-warn" }, icon("alert", 16), h("div", null, ...lines.map((line) => h("div", null, line))));
}

function capabilityList(adapters, models, provider, openSet) {
  if (!adapters.length) return null;
  const details = h(
    "details",
    { class: "caps", open: openSet.has(provider) },
    h("summary", { "data-key": `caps:${provider}` }, icon("chevron", 14), `功能檢查，${adapters.filter((a) => a.state === "ok").length} / ${adapters.length} 項可用`),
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
    root.append(pageHead("帳號與額度", "各家 AI 服務的登入狀態與剩餘額度。登入過期時，在這裡重新登入。"), body);
    return (data) => {
      const now = Date.now() / 1000;
      const profiles = data.profiles ?? [];
      const buckets = data.buckets ?? [];
      const adapters = data.adapters ?? [];
      const activeRuns = (data.activeRuns ?? []).filter((run) => run.state === "claimed" || (run.state === "in_review" && run.phase === "review"));
      const providers = [...new Set([...profiles, ...buckets, ...adapters, ...activeRuns].map((row) => row.provider).filter(Boolean))].sort();
      if (!providers.length) {
        body.replaceChildren(empty("key", "還沒有任何帳號資料", "到首次使用引導選擇要登入的 AI 服務。"),
          h("a", { class: "btn btn-quiet", href: "#/chat?setup=1" }, "首次使用引導"));
        return;
      }
      const okCount = profiles.filter((p) => p.auth_status === "ok").length;
      const low = buckets.filter((b) => b.state === "low" || b.state === "exhausted").length;
      const unknown = buckets.filter((b) => b.state === "unknown" || (b.observed_at != null && now - b.observed_at > STALE_SECONDS)).length;
      swap(body,
        figures(
          { label: "已登入帳號", value: `${okCount} / ${profiles.length}`, tone: okCount < profiles.length ? "warn" : null },
          { label: "額度偏低或用盡", value: String(low), note: low ? "派工會避開" : buckets.length ? "都有餘裕" : null, tone: low ? "warn" : null },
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
            h("header", { class: "provider-head" }, h("h2", null, provider), adapterSummary(mine, provider, keep)),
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
        h("p", { class: "footnote" }, "畫面顯示最近一次查到的額度。將游標移到數字上可查看來源和查詢時間。"),
      );
    };
  },
};
