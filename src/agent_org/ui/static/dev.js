// 只在 start --dev 時載入：樣式改了就地換上，其他介面檔或伺服器更新了就重新載入頁面。

const POLL_MS = 700;
let seen = null;

function swapStyles(version) {
  for (const old of document.querySelectorAll('link[rel="stylesheet"]')) {
    const next = old.cloneNode();
    next.href = `${old.getAttribute("href").split("?")[0]}?v=${version}`;
    // 新樣式載入後才拿掉舊的，畫面不會閃一下沒有樣式。
    next.addEventListener("load", () => old.remove(), { once: true });
    next.addEventListener("error", () => next.remove(), { once: true });
    old.after(next);
  }
}

async function check() {
  let next;
  try {
    const response = await fetch("api/dev", { cache: "no-store" });
    if (!response.ok) return;
    next = { ...(await response.json()), server: response.headers.get("X-Org-Generation") };
  } catch {
    return; // 伺服器正在重新啟動。
  }
  const last = seen;
  seen = next;
  if (!last) return;
  if (next.app !== last.app || next.server !== last.server) location.reload();
  else if (next.css !== last.css) swapStyles(next.css);
}

setInterval(() => {
  if (!document.hidden) check();
}, POLL_MS);
check();
