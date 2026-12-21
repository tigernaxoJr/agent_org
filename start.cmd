@echo off
rem Double-click to start Agent Org. Checks Git and uv first, then runs "uv run org start".
chcp 65001 >nul
cd /d "%~dp0"

where git >nul 2>nul
if errorlevel 1 goto no_git

set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>nul
if not errorlevel 1 goto have_uv
echo 找不到 uv（Agent Org 用它安裝與執行）。
set /p "answer=要現在自動安裝 uv 嗎？輸入 Y 後按 Enter："
if /i not "%answer%"=="Y" goto no_uv
powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
where uv >nul 2>nul
if errorlevel 1 goto no_uv

:have_uv
where codex >nul 2>nul || where claude >nul 2>nul || where agy >nul 2>nul
if errorlevel 1 (
  echo 提醒：找不到 codex、claude 或 agy，至少要安裝其中一家 AI CLI 才能派工。
  echo 網頁仍會開啟，可以先看看介面。
  echo.
)
echo 正在啟動 Agent Org，第一次會先安裝依賴，請稍候。關閉時在這個視窗按 Ctrl+C。
uv run org start
if errorlevel 1 (
  echo.
  echo 啟動失敗，請看上面的訊息。也可以在本資料夾打開 coding agent，請它「幫我啟動 Agent Org」。
  pause
)
exit /b

:no_git
echo 找不到 Git。請先安裝：https://git-scm.com/downloads ，裝好後再雙擊本檔。
pause
exit /b 1

:no_uv
echo 沒有安裝 uv。安裝說明：https://docs.astral.sh/uv/getting-started/installation/ ，裝好後再雙擊本檔。
pause
exit /b 1
