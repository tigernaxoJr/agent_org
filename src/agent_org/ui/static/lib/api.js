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
