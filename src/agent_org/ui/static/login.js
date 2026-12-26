try {
  const theme = localStorage.getItem("agent-org-theme");
  if (theme === "dark") document.documentElement.dataset.theme = theme;
  else if (theme === "auto") document.documentElement.removeAttribute("data-theme");
} catch {
  // Ignore storage errors and keep the light theme.
}

const form = document.getElementById("login-form");
const username = document.getElementById("username");
const password = document.getElementById("password");
const errorBox = document.getElementById("login-error");
const submit = document.getElementById("login-submit");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  submit.disabled = true;
  errorBox.hidden = true;
  try {
    const response = await fetch("api/auth/login", {
      method: "POST",
      cache: "no-store",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ username: username.value.trim(), password: password.value }),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      errorBox.textContent = data?.error ?? `登入失敗（HTTP ${response.status}）`;
      errorBox.hidden = false;
      password.select();
      return;
    }
    if (location.pathname.endsWith("/login")) {
      location.replace("./");
    } else {
      // With a hash route, replacing the same URL can leave the login document in place.
      location.reload();
    }
  } catch {
    errorBox.textContent = "無法連線到 Agent Org，請稍後再試。";
    errorBox.hidden = false;
  } finally {
    submit.disabled = false;
  }
});
