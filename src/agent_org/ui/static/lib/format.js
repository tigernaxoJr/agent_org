// 數字、時間與代碼的顯示用文字。

const integer = new Intl.NumberFormat("zh-TW", { maximumFractionDigits: 0 });

export const STATES = ["queued", "claimed", "in_review", "done", "blocked", "cancelled"];

export const STATE_LABEL = {
  queued: "等待中",
  claimed: "進行中",
  in_review: "檢查中",
  done: "完成",
  blocked: "需要協助",
  cancelled: "已取消",
};

export const HOLD_LABEL = {
  card_token_budget: "已達單一任務 token 上限",
  daily_token_budget: "已達每日 token 上限",
  needs_unscoped_writes: "所選 AI 服務不支援寫入沙盒，請在職位設定開啟「允許無沙盒寫入」或改選其他服務",
  no_eligible_cli: "目前沒有符合條件的可用 AI 服務，請檢查帳號登入與職位設定",
  no_reviewer: "等 AI 帳號恢復後審查成果",
};

export const ERROR_LABEL = {
  auth: "登入失效",
  quota: "額度不足",
  session_busy: "同一段工作仍在進行",
  too_long: "內容太長",
  timeout: "超過時間上限",
  other: "執行失敗",
};

export const AUTH_LABEL = { ok: "已登入", expired: "登入過期", unknown: "狀態未知" };

export const BUCKET_LABEL = { ok: "充足", low: "偏低", exhausted: "已用盡", unknown: "未知" };

export const TIER_LABEL = { high: "高", medium: "中", low: "低" };

export const TIER_STATE_LABEL = { available: "可用", unavailable: "不可用", unknown: "未知" };

export const CAPABILITY_LABEL = {
  version: "CLI 版本",
  run_headless: "自動執行任務",
  set_cwd: "指定工作目錄",
  resume: "延續上次工作",
  fork: "從上次工作另開一輪",
  concurrent_writer_guard: "並行寫入保護",
  auto_compact_threshold: "自動壓縮門檻",
  usage_per_call: "每次用量回報",
  quota_snapshot: "讀取剩餘額度",
  auth_status: "登入狀態查詢",
  login: "登入",
  config_dir: "獨立設定目錄",
  list_models: "列出模型",
  system_instructions: "系統指示",
  error_signatures: "錯誤辨識",
  mcp_stdio: "MCP（stdio）",
  workspace_write_sandbox: "工作區寫入沙箱",
  read_only: "唯讀模式",
};

export function label(map, value, fallback = "—") {
  if (value == null || value === "") return fallback;
  return map[value] ?? value;
}

export function num(value) {
  return value == null ? "—" : integer.format(value);
}

export function compact(value) {
  if (value == null) return "—";
  const abs = Math.abs(value);
  if (abs >= 1e9) return `${trim(value / 1e9)}B`;
  if (abs >= 1e6) return `${trim(value / 1e6)}M`;
  if (abs >= 1e3) return `${trim(value / 1e3)}k`;
  return integer.format(value);
}

function trim(value) {
  return value >= 100 ? value.toFixed(0) : value >= 10 ? value.toFixed(1).replace(/\.0$/, "") : value.toFixed(2).replace(/\.?0+$/, "");
}

export function pct(fraction, digits = 0) {
  return fraction == null ? "—" : `${(fraction * 100).toFixed(digits)}%`;
}

export function duration(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分 ${String(s % 60).padStart(2, "0")} 秒`;
  const hr = Math.floor(m / 60);
  if (hr < 24) return `${hr} 小時 ${String(m % 60).padStart(2, "0")} 分`;
  return `${Math.floor(hr / 24)} 天 ${hr % 24} 小時`;
}

// 側欄用：只到分鐘，每頁都看得到的地方才不會一直跳動。
export function roughDuration(seconds) {
  const m = Math.floor(Math.max(0, seconds ?? 0) / 60);
  if (m < 1) return "剛開始";
  if (m < 60) return `${m} 分`;
  return m < 1440 ? `${Math.floor(m / 60)} 時 ${m % 60} 分` : `${Math.floor(m / 1440)} 天`;
}

export function shortDuration(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  const hr = Math.floor(m / 60);
  if (hr < 24) return `${hr}h ${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(hr / 24)}d ${hr % 24}h`;
}

export function relative(ts, now = Date.now() / 1000) {
  if (ts == null) return "—";
  const delta = ts - now;
  const abs = Math.abs(delta);
  if (delta >= 0) {
    const totalSeconds = Math.ceil(abs);
    if (totalSeconds <= 0) return "即將";
    if (totalSeconds < 60) return `${totalSeconds} 秒後`;
    if (totalSeconds < 3600) {
      return `${Math.floor(totalSeconds / 60)} 分 ${String(totalSeconds % 60).padStart(2, "0")} 秒後`;
    }
    const totalMinutes = Math.ceil(abs / 60);
    const d = Math.floor(totalMinutes / 1440);
    const hr = Math.floor((totalMinutes % 1440) / 60);
    const m = totalMinutes % 60;
    const parts = [];
    if (d) parts.push(`${d} 天`);
    if (hr) parts.push(`${hr} 小時`);
    if (m) parts.push(`${m} 分`);
    return `${parts.join(" ")}後`;
  }
  if (abs < 45) return "剛剛";
  const totalMinutes = Math.round(abs / 60);
  if (totalMinutes < 60) return `${totalMinutes} 分鐘前`;
  const d = Math.floor(totalMinutes / 1440);
  const hr = Math.floor((totalMinutes % 1440) / 60);
  const m = totalMinutes % 60;
  if (!d) return m ? `${hr} 小時 ${m} 分前` : `${hr} 小時前`;
  return hr ? `${d} 天 ${hr} 小時前` : `${d} 天前`;
}

const clockFormat = new Intl.DateTimeFormat("zh-TW", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const timeFormat = new Intl.DateTimeFormat("zh-TW", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
const fullFormat = new Intl.DateTimeFormat("zh-TW", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
  timeZoneName: "short",
});

export function clock(ts) {
  return ts == null ? "—" : clockFormat.format(new Date(ts * 1000));
}

export function timeOfDay(date) {
  return timeFormat.format(date);
}

export function full(ts) {
  return ts == null ? "" : fullFormat.format(new Date(ts * 1000));
}

export function shortId(value, size = 8) {
  return value ? value.slice(0, size) : "—";
}

export function totalTokens(row) {
  const parts = [row.cached_input_tokens, row.uncached_input_tokens, row.output_tokens];
  return parts.every((v) => v == null) ? null : parts.reduce((sum, v) => sum + (v ?? 0), 0);
}

export function cacheRate(row) {
  const { cached_input_tokens: hit, uncached_input_tokens: miss } = row;
  if (hit == null || miss == null || hit + miss === 0) return null;
  return hit / (hit + miss);
}
