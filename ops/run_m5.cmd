@echo off
cd /d "%~dp0.."
if not exist logs mkdir logs
if "%~1"=="monitor" (
    ".venv\Scripts\python.exe" src\monitor.py >> logs\monitor.log 2>&1
) else (
    ".venv\Scripts\python.exe" src\run_pipeline.py --scheduled >> logs\pipeline.log 2>&1
)
exit /b %errorlevel%
