@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if not errorlevel 1 (
    py -3 "%~dp0nexus_app.py" %*
) else (
    python "%~dp0nexus_app.py" %*
)
if errorlevel 1 pause
