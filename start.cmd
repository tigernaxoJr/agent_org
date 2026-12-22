@echo off
rem Double-click to start Agent Org. Checks Git and uv first, then starts it.
rem Options go to "org start": start.cmd --dev restarts by itself when the source changes.
rem Keep this file ASCII: cmd.exe loses its place in batch files with multi-byte text, so
rem the messages are in scripts\start-messages.txt.
chcp 65001 >nul
cd /d "%~dp0"

where git >nul 2>nul
if errorlevel 1 goto no_git

set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>nul
if not errorlevel 1 goto have_uv
call :say ask_uv
set "answer="
set /p "answer=> "
if /i not "%answer%"=="Y" goto no_uv
powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
where uv >nul 2>nul
if errorlevel 1 goto no_uv

:have_uv
where codex >nul 2>nul || where claude >nul 2>nul || where agy >nul 2>nul
if errorlevel 1 call :say no_cli
call :say starting
uv run python -m agent_org start %*
rem 130 means it was closed with Ctrl+C.
if errorlevel 1 if not %errorlevel%==130 (
  call :say failed
  pause
)
exit /b

:no_git
call :say no_git
pause
exit /b 1

:no_uv
call :say no_uv
pause
exit /b 1

:say
for /f "usebackq tokens=1* delims=:" %%a in ("scripts\start-messages.txt") do if "%%a"=="%~1" echo %%b
exit /b
