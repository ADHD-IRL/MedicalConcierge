@echo off
setlocal EnableDelayedExpansion
title Medical Concierge
cd /d "%~dp0"

echo.
echo  ============================================
echo    Medical Concierge - starting up
echo  ============================================
echo.

rem --- 1. Find Python (py launcher first, then python on PATH) ---
set "PYTHON="
where py >nul 2>nul && set "PYTHON=py -3"
if not defined PYTHON (
    where python >nul 2>nul && set "PYTHON=python"
)
if not defined PYTHON (
    echo  Python was not found on this computer.
    echo.
    echo  1. Go to  https://www.python.org/downloads/
    echo  2. Click "Download Python" and run the installer.
    echo  3. IMPORTANT: tick the box "Add python.exe to PATH".
    echo  4. When it finishes, double-click this file again.
    echo.
    pause
    exit /b 1
)

rem --- 2. Create the private Python environment on first run ---
if not exist ".venv\Scripts\python.exe" (
    echo  First-time setup: preparing the app ^(about a minute^)...
    %PYTHON% -m venv .venv
    if errorlevel 1 (
        echo  Could not set up the Python environment. See the message above.
        pause
        exit /b 1
    )
)

rem --- 3. Install/update dependencies when requirements change ---
fc /b backend\requirements.txt .venv\installed.txt >nul 2>nul
if errorlevel 1 (
    echo  Installing components ^(first run only^)...
    ".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
    ".venv\Scripts\python.exe" -m pip install --quiet -r backend\requirements.txt
    if errorlevel 1 (
        echo  Installing components failed. Check your internet connection and try again.
        pause
        exit /b 1
    )
    copy /y backend\requirements.txt .venv\installed.txt >nul
)

rem --- 4. First-run: ask for the Anthropic API key ---
if not exist "backend\.env" (
    echo.
    echo  One-time setup: the app needs an Anthropic API key to read documents.
    echo  Get one at  https://console.anthropic.com  ^(Settings ^> API keys^).
    echo  You can also press Enter to skip for now and add it later.
    echo.
    set "APIKEY="
    set /p APIKEY="  Paste your API key here and press Enter: "
    (
        echo ANTHROPIC_API_KEY=!APIKEY!
        echo EXTRACTION_MODEL=claude-sonnet-5
        echo RXNORM_BASE_URL=https://rxnav.nlm.nih.gov/REST
        echo DB_PATH=./medconcierge.sqlite3
        echo REVIEW_CONFIDENCE_THRESHOLD=0.6
        echo PDF_RENDER_DPI=200
    ) > "backend\.env"
    echo.
)

rem --- 4b. First-run: make the key that encrypts your records ---
rem ensure-key adds DATA_KEY to backend\.env only if there isn't one, and
rem exits with 10 when it has just made one. Losing that key loses every
rem record for good, so on the one run that creates it we stop and wait
rem instead of letting the warning scroll past into the browser opening.
cd backend
"..\.venv\Scripts\python.exe" -m app.storage ensure-key --env-file .env
set "KEYMADE=%errorlevel%"
cd ..
if "%KEYMADE%"=="10" (
    echo.
    echo  ============================================================
    echo    READ THIS ONCE - you will not be asked again
    echo  ============================================================
    echo    Your records are encrypted with a key just created in
    echo    backend\.env  - the line that starts with  DATA_KEY=
    echo.
    echo    That is the ONLY copy of it. If this PC is lost, stolen or
    echo    wiped, nothing in the app can ever be read back - and that
    echo    includes every backup of it.
    echo.
    echo    Copy that line into a password manager now, or onto a USB
    echo    stick you keep somewhere separate from this PC.
    echo  ============================================================
    echo.
    echo    Press any key once you have done that...
    pause >nul
    echo.
)
echo.

rem --- 5. Check the setup before anything confusing can happen ---
echo  Checking your setup...
echo.
cd backend
"..\.venv\Scripts\python.exe" -m app.preflight
set PREFLIGHT=%errorlevel%
cd ..
echo.
if not "%PREFLIGHT%"=="0" (
    echo  ------------------------------------------------------------
    echo   Something above needs fixing. The app will still start, and
    echo   you can keep using the parts that work, but read the lines
    echo   marked FAIL first - each one says exactly what to change.
    echo  ------------------------------------------------------------
    echo.
    echo  Press any key to start anyway...
    pause >nul
    echo.
)

rem --- 6. Start the app and open the browser ---
echo  Starting Medical Concierge at http://localhost:8000
echo.
echo  Leave this window open while you use the app.
echo  Close this window when you are done - your data is saved automatically.
echo.
start "" "http://localhost:8000"
cd backend
"..\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000

echo.
echo  Medical Concierge has stopped. You can close this window.
pause >nul
