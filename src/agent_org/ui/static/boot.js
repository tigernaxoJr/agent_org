// 先於模組執行：第一次繪製前套用主題；介面載入失敗時說明狀況，等服務恢復後自動重載。
(() => {
  const root = document.documentElement;
  const RETRIES = "agent-org-boot-retries";
  try {
    const theme = localStorage.getItem("agent-org-theme");
    // 預設淺色；只有選了「跟隨系統」才交給系統決定。
    if (theme === "dark") root.dataset.theme = theme;
    else if (theme === "auto") root.removeAttribute("data-theme");
  } catch {
    // 讀不到偏好時跟隨系統。
  }

  let failed = false;
  let missingStyle = false;

  function explain() {
    const view = document.getElementById("view");
    if (!view || root.dataset.ready) return;
    const box = document.createElement("div");
    const title = document.createElement("h1");
    const text = document.createElement("p");
    const reload = document.createElement("button");
    box.className = "boot";
    box.setAttribute("role", "alert");
    title.textContent = "介面沒有載入完成";
    text.textContent = "可能是 Agent Org 正在重新啟動，或已經關閉。服務恢復後，這個頁面會自動重新載入。";
    reload.type = "button";
    reload.className = "btn btn-primary";
    reload.textContent = "重新載入";
    reload.addEventListener("click", () => location.reload());
    box.append(title, text, reload);
    view.replaceChildren(box);
  }

  // 只是載入得慢、後來自己完成的，不能重載，否則會清掉使用者正在輸入的內容。
  const settled = () => root.dataset.ready && !missingStyle;

  function recover() {
    let count = 0;
    try {
      count = Number(sessionStorage.getItem(RETRIES)) || 0;
    } catch {
      count = 3; // 沒有計數就不自動重載，避免停不下來。
    }
    if (count >= 3) return;
    const timer = setInterval(async () => {
      if (settled()) {
        clearInterval(timer);
        return;
      }
      try {
        const response = await fetch("api/board", { cache: "no-store", headers: { "X-Org-View": document.querySelector('meta[name="org-view"]')?.content ?? "" } });
        if (!response.ok || settled()) return;
        clearInterval(timer);
        sessionStorage.setItem(RETRIES, String(count + 1));
        location.reload();
      } catch {
        // 還沒恢復，下一輪再試。
      }
    }, 3000);
  }

  function fail() {
    if (failed) return;
    failed = true;
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", explain, { once: true });
    else explain();
    recover();
  }

  // 相依的模組讀不到時，error 會出現在外層的 script 元素上。
  addEventListener("error", (event) => {
    const style = event.target instanceof HTMLLinkElement && event.target.rel === "stylesheet";
    missingStyle ||= style;
    if (style || event.target instanceof HTMLScriptElement) fail();
  }, true);
  setTimeout(() => {
    if (!root.dataset.ready) {
      fail();
      return;
    }
    try {
      if (!failed) sessionStorage.removeItem(RETRIES);
    } catch {
      // 沒有儲存空間時本來就不會自動重載。
    }
  }, 8000);
})();
