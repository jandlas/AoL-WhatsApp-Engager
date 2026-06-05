@echo off
REM AoL Lead Engager - one-time setup for Windows coordinators.
REM
REM Double-click this file in File Explorer to run. It will:
REM   1. Verify Python is installed
REM   2. Create a virtual environment in .venv\
REM   3. Install required dependencies + Streamlit (for the dashboard)
REM   4. Install Playwright + Chromium (for sending real WhatsApp messages)
REM      - skip this with --demo-only if you only want demo mode

setlocal enabledelayedexpansion

REM Move to the project directory (parent of this script).
cd /d "%~dp0\.."

set LOG=setup.log
echo Setup log: %LOG% > %LOG%

echo.
echo ========================================
echo AoL Lead Engager - first-time setup
echo ========================================
echo.

set DEMO_ONLY=0
for %%a in (%*) do (
    if "%%a"=="--demo-only" set DEMO_ONLY=1
)

REM --- 1. Check Python ---
where python >nul 2>nul
if errorlevel 1 (
    echo [X] Python is not installed.
    echo.
    echo     Download and install Python 3 from:
    echo     https://www.python.org/downloads/
    echo.
    echo     During install, check "Add Python to PATH".
    echo     Then double-click this file again.
    pause
    exit /b 1
)

for /f "tokens=*" %%v in ('python --version 2^>^&1') do echo [OK] Python found: %%v

REM --- 2. Create venv ---
if not exist .venv (
    echo Creating virtual environment in .venv\ ...
    python -m venv .venv
)

call .venv\Scripts\activate.bat
echo [OK] Virtual environment active

REM --- 3. Install requirements ---
echo Upgrading pip ...
python -m pip install --upgrade pip --quiet

echo Installing required dependencies ...
pip install -r requirements.txt --quiet
echo [OK] Required dependencies installed

echo Installing Streamlit (dashboard) ...
pip install streamlit --quiet
echo [OK] Streamlit installed

REM --- 4. Playwright (real-mode WhatsApp) ---
if "%DEMO_ONLY%"=="1" (
    echo.
    echo [!] --demo-only flag set: skipping Playwright install.
    echo     (You can only run demo mode. To enable real-mode WhatsApp later,
    echo     re-run setup without --demo-only.)
) else (
    echo.
    echo Installing Playwright + Chromium ^(~300 MB; first-time only^) ...
    pip install playwright --quiet
    python -m playwright install chromium
    echo [OK] Playwright + Chromium installed
)

REM --- 5. Sanity check ---
echo.
echo Running sanity check ...
python -c "import yaml, dotenv, langdetect, rich, streamlit; print('  [OK] all packages importable')"

echo.
echo === Final step: connect your Google account ===
echo.
python -m tools.connect_sheets
if errorlevel 1 (
    echo.
    echo Google sign-in skipped. Run "python -m tools.connect_sheets" later
    echo to finish setup. The demo mode will still work without it.
) else (
    echo Google sign-in complete.
)

echo.
echo ========================================
echo [OK] Setup complete.
echo ========================================
echo.
echo Next steps:
echo   1. Open .env.example, copy to .env, and fill in your credentials
echo      (Google Sheet ID + service account JSON for real mode).
echo   2. Double-click launchers\start_dashboard.bat to launch.
echo.
pause
