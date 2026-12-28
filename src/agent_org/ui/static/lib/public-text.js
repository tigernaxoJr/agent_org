// 對話是自由文字，串流時也以目前累積的全文比對。規則與 api/http.py 的 _PRIVATE_TEXT 相同，test_ui.py 會比對兩邊的結果。
const PRIVATE_TEXT = new RegExp([
  /[\w.+-]+@[\w.-]+\.[\w-]+/,
  /\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b/,
  /(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z\d]{12}|AKIA)[\w.-]+/,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)/,
  /\bBearer[ \t]+\S+/,
  /(?:\b(?:org(?:anization)?(?:[ _-]name)?|session[ _-]?id|config(?:uration)?[ _-]?(?:dir(?:ectory)?|path))|組織名稱|工作階段識別碼)\s*[:：=][^\r\n]*/,
  // 「忘記密碼：可以重設」是一般句子，只遮看起來像憑證的內容，並留下前面的名稱。
  /(?<label>(?:api[ _-]?key|password|token|憑證|密碼|權杖)["']?\s*[:：=]\s*)[!-~]{3}[^\r\n]*/,
  // 後面還有分隔號的資料夾名稱可以有空白；中文標點之後不是路徑。
  /(?:\b[A-Z]:|(?<![\w\\])\\{2}[\w.$-]+)\\+(?:[^\\/:*?"<>|\r\n]+\\+)*[^\s"'<>，。；：、）」]*/,
  /(?:\b[A-Z]:\/|(?<![\w/])\/(?=(?:home|Users|var|etc|tmp|opt|srv|root|mnt|media|Volumes)\/))(?:(?:home|Users)\/[^\s/"'<>]+(?: [^\s/"'<>]+){0,2}\/[^\s"'<>，。；：、）」]*|[^\s"'<>，。；：、）」]+)/,
  /\bfile:\/\/[^\s"'<>，。；：、）」]*/,
].map((rule) => rule.source).join("|"), "gi");

export function publicText(value) {
  return String(value ?? "").replace(PRIVATE_TEXT, (...found) => `${found.at(-1).label ?? ""}［已遮蔽］`);
}
