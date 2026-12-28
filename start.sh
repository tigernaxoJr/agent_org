#!/bin/sh
# Start Agent Org. Checks Git and uv first, then starts it.
# Options go to "org start": sh start.sh --dev restarts by itself when the source changes.
cd "$(dirname "$0")" || exit 1

if ! command -v git >/dev/null 2>&1; then
  echo "找不到 Git。請先安裝：https://git-scm.com/downloads ，裝好後再執行本檔。"
  exit 1
fi

# The page installs codex and claude in the second folder.
PATH="$HOME/.local/bin:$HOME/.local/npm/bin:$PATH"
export PATH
if ! command -v uv >/dev/null 2>&1; then
  echo "找不到 uv（Agent Org 用它安裝與執行）。"
  printf "要現在自動安裝 uv 嗎？輸入 Y 後按 Enter："
  read -r answer
  case "$answer" in
    [Yy]) curl -LsSf https://astral.sh/uv/install.sh | sh ;;
  esac
  if ! command -v uv >/dev/null 2>&1; then
    echo "沒有安裝 uv。安裝說明：https://docs.astral.sh/uv/getting-started/installation/ ，裝好後再執行本檔。"
    exit 1
  fi
fi

if ! command -v codex >/dev/null 2>&1 && ! command -v claude >/dev/null 2>&1 && ! command -v agy >/dev/null 2>&1; then
  echo "提醒：找不到 codex、claude 或 agy，至少要安裝其中一家 AI CLI 才能派工。網頁仍會開啟，可以在「帳號與額度」安裝並登入。"
fi

echo "正在啟動 Agent Org，第一次會先安裝依賴，請稍候。關閉時按 Ctrl+C。"
exec uv run python -m agent_org start "$@"
