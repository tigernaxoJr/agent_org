// 對話是自由文字。顯示前遮蔽常見的敏感格式，串流也以目前累積的全文比對。
const PRIVATE_TEXT = /[\w.+-]+@[\w.-]+|\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b|(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[\w-]{12}|AKIA)[\w.-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)|\bBearer[ \t]+\S+|(?:\b(?:org(?:anization)?(?:[ _-]name)?|session[ _-]?id|api[ _-]?key|password|(?:access[ _-]?)?token)|組織名稱|工作階段識別碼|憑證|密碼|權杖)\s*[:：=][^\r\n]*|\bfile:\/\/[^\s"'<>，。；、！？）】]+|(?:["'](?:[A-Z]:[/\\]|\\\\|\/)[^"'\r\n]+["'])|(?:\b[A-Z]:[/\\]|\\\\|(?<![\w:/])\/(?=[\w.~%-]))[^\s"'<>，。；、！？）】]+/gi;

export function publicText(value) {
  return String(value ?? "").replace(PRIVATE_TEXT, "［已遮蔽］");
}
