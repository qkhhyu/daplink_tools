@echo off
setlocal
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Please run setup_dev.bat first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m daplink_tools %*
exit /b %ERRORLEVEL%
