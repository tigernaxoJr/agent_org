// 人不在這個分頁時也知道有事要處理：允許通知的話，工作開始等人時跳一則。

import { toast } from "./actions.js";
import { h, icon } from "./dom.js";
import { requestTitle, workHref } from "./requests.js";

const WAITS = { needs_you: "需要你回覆", to_review: "完成了，等你驗收" };
let known = null; // 工作 → 上次看到的狀態。第一次讀到的不算新的。

// 回傳正在等人的件數，給分頁標題用。
export function announce(requests) {
  const waiting = requests.filter((request) => WAITS[request.status]);
  if (known && document.hidden && globalThis.Notification?.permission === "granted") {
    for (const request of waiting.filter((item) => known.get(item.id) !== item.status)) {
      try {
        const note = new Notification(requestTitle(request), { body: WAITS[request.status], tag: `${request.id}:${request.status}` });
        note.onclick = () => {
          window.focus();
          location.hash = workHref(request);
          note.close();
        };
      } catch {
        // 有些環境允許通知，但不讓網頁直接建立。件數仍寫在分頁標題上。
      }
    }
  }
  known = new Map(requests.map((request) => [request.id, request.status]));
  return waiting.length;
}

// 只在還沒決定過時出現；之後由瀏覽器的網站設定開關。手機瀏覽器不支援網頁直接跳通知。
export function notifyButton() {
  const button = h("button", {
    type: "button", class: "btn btn-ghost group-all",
    hidden: globalThis.Notification?.permission !== "default" || matchMedia("(pointer: coarse)").matches,
    onclick: async () => {
      const answer = await Notification.requestPermission();
      button.hidden = answer !== "default";
      if (answer !== "default") toast(answer === "granted" ? "有工作需要你或等你驗收時，會跳出通知。" : "瀏覽器沒有允許通知。要打開請到網址列旁的網站設定。");
    },
  }, icon("bell", 15), "需要我時通知我");
  return button;
}
