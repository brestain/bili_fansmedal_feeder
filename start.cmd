@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\pythonw.exe" (
    echo Missing .venv. Please follow README.md to set up Python first.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "launcher.py"
