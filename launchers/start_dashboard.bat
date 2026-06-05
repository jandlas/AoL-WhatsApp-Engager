@echo off
REM AoL Lead Engager - daily launcher for Windows coordinators.
REM
REM Double-click this file in File Explorer. It will:
REM   1. Activate the .venv created by setup.bat
REM   2. Launch the Streamlit dashboard
REM   3. Open your default browser to the dashboard URL
REM
REM Keep this Command Prompt window open while you use the tool - closing it
REM stops the dashboard.

cd /d "%~dp0\.."

if not exist .venv (
    echo [X] Setup not complete - .venv\ not found.
    echo     Double-click launchers\setup.bat first.
    pause
    exit /b 1
)

call .venv\Scripts\activate.bat

echo.
echo ========================================
echo Launching AoL Lead Engager dashboard...
echo ========================================
echo.
echo Once it loads, your browser will open to http://localhost:8501
echo If the browser doesn't open automatically, visit that URL manually.
echo.
echo Keep this window open while you use the tool.
echo Close this window (or press Ctrl-C) to stop the dashboard.
echo.

REM Open browser shortly after Streamlit starts.
start "" /b cmd /c "timeout /t 3 /nobreak >nul && start http://localhost:8501"

streamlit run app.py --server.headless true

pause
