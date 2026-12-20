// 讀取 API 的薄包裝；UI 不保存任何狀態，每次都向 Runner 重新讀取。

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function get(path) {
  let response;
  try {
    response = await fetch(`api${path}`, { cache: "no-store", headers: { Accept: "application/json" } });
  } catch {
    throw new ApiError(0, "無法連線到 Runner 的讀取 API");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    // 非 JSON 回應交由下方狀態碼處理。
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
    throw new ApiError(0, "無法連線到 Runner，操作沒有送出。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    // 非 JSON 回應交由下方狀態碼處理。
  }
  if (!response.ok) {
    const error = new ApiError(response.status, data?.error ?? `HTTP ${response.status}`);
    error.details = Array.isArray(data?.details) ? data.details : [];
    throw error;
  }
  return data;
}
