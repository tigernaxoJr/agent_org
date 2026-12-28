// 讀取 API 的薄包裝；UI 不保存任何狀態，每次都向 Runner 重新讀取。

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export const viewId = document.querySelector('meta[name="org-view"]')?.content ?? "";
let generation = null;

// 外殼與頁面常在同一刻讀同一個端點：進行中的請求共用一次連線，但各自解析，互不影響。
const inflight = new Map();
// 看板沒有變動時伺服器只回 304，沿用上一次的內容。只留在記憶體，不進瀏覽器快取。
const latest = new Map();

async function read(path) {
  const known = latest.get(path);
  const headers = { ...(viewId && { "X-Org-View": viewId }), Accept: "application/json", ...(known && { "If-None-Match": known.etag }) };
  const response = await fetch(`api${path}`, { cache: "no-store", headers });
  const generation = response.headers.get("X-Org-Generation");
  if (known && response.status === 304) return { ...known, generation };
  const etag = response.headers.get("ETag");
  const result = { ok: response.ok, status: response.status, etag, generation, text: await response.text() };
  if (etag && response.ok) {
    latest.delete(path);
    latest.set(path, result);
    if (latest.size > 20) latest.delete(latest.keys().next().value);
  }
  return result;
}

function request(path) {
  let pending = inflight.get(path);
  if (!pending) {
    pending = read(path)
      .finally(() => {
        if (inflight.get(path) === pending) inflight.delete(path);
      });
    inflight.set(path, pending);
  }
  return pending;
}

// 寫入之後的讀取不可以搭上寫入前就送出的請求。
export function forgetInflight() {
  inflight.clear();
}

// 服務重新啟動後要換上新的畫面。還有沒存的欄位時只換權杖，什麼時候重新載入由人決定。
async function renew(next) {
  if (document.querySelector("[data-touched]")) {
    const page = await fetch("./", { cache: "no-store" }).then((response) => response.text(), () => "");
    const found = new DOMParser().parseFromString(page, "text/html");
    const token = found.querySelector('meta[name="org-token"]')?.content;
    // 另一個分頁可能已經換成別的帳號，這裡的內容不能寫進那個帳號。
    if (token && (found.querySelector('meta[name="org-view"]')?.content ?? "") === viewId) {
      document.querySelector('meta[name="org-token"]').content = token;
      generation = next;
      window.dispatchEvent(new Event("org:renewed"));
      return;
    }
  }
  location.reload();
  throw new ApiError(0, "正在重新連線到 Agent Org");
}

export async function get(path) {
  let response;
  try {
    response = await request(path);
  } catch {
    throw new ApiError(0, "暫時無法讀取 Agent Org 的資料。");
  }
  const next = response.generation;
  if (next && generation && next !== generation) await renew(next);
  if (next) generation = next;
  let body = null;
  try {
    body = JSON.parse(response.text);
  } catch {
    // 非 JSON 回應交由下方狀態碼處理。
  }
  if (response.status === 401) {
    location.reload();
    throw new ApiError(401, "請先登入");
  }
  if (!response.ok) throw new ApiError(response.status, body?.error ?? `HTTP ${response.status}`);
  return body;
}

// 寫入只限人該做的事；每個請求都帶上 index.html 裡的本機權杖。
export async function post(path, body = {}) {
  const token = document.querySelector('meta[name="org-token"]')?.content ?? "";
  let response;
  try {
    response = await fetch(`api${path}`, {
      method: "POST",
      cache: "no-store",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Org-Token": token },
      body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "暫時無法連線到 Agent Org，無法確認這個操作是否完成。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    // 非 JSON 回應交由下方狀態碼處理。
  }
  if (response.status === 401) {
    location.reload();
    throw new ApiError(401, "請先登入");
  }
  if (!response.ok) {
    const error = new ApiError(response.status, data?.error ?? `HTTP ${response.status}`);
    error.details = Array.isArray(data?.details) ? data.details : [];
    throw error;
  }
  return data;
}

export async function upload(file) {
  const token = document.querySelector('meta[name="org-token"]')?.content ?? "";
  let response;
  try {
    response = await fetch("api/attachments", {
      method: "POST",
      cache: "no-store",
      headers: {
        Accept: "application/json",
        "Content-Type": file.type || "application/octet-stream",
        "X-Filename": encodeURIComponent(file.name),
        "X-Org-Token": token,
      },
      body: file,
    });
  } catch {
    throw new ApiError(0, "暫時無法連線到 Agent Org，檔案上傳失敗。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    // 非 JSON 回應交由下方狀態碼處理。
  }
  if (response.status === 401) {
    location.reload();
    throw new ApiError(401, "請先登入");
  }
  if (!response.ok) throw new ApiError(response.status, data?.error ?? `HTTP ${response.status}`);
  return data;
}
