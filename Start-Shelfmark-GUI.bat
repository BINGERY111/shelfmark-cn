@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo 未找到虚拟环境 .venv，请先运行 uv sync --locked --no-default-groups
  pause
  exit /b 1
)

echo 正在启动 Shelfmark 独立窗口版...
".venv\Scripts\python.exe" launch_window.py %*
if %errorlevel% neq 0 (
  echo 启动异常，退出码: %errorlevel%
  pause
)
