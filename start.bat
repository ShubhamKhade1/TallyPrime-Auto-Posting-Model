@echo off
setlocal EnableExtensions
title TallyPrime Auto-Poster

cd /d "%~dp0"

echo ============================================
echo   TallyPrime Auto-Poster - One-Click Start
echo ============================================
echo.

REM 1. Ensure Python is available
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not on PATH.
    echo Please install Python 3.10+ from https://www.python.org/downloads/
    echo and check "Add Python to PATH" during installation.
    echo.
    pause
    exit /b 1
)

REM 2. Create virtual environment on first run
if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment (.venv)...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

set "VENV_PY=.venv\Scripts\python.exe"
set "REQ_FILE=requirements.txt"
set "STAMP_FILE=.venv\.deps_installed"

REM 3. Install/update dependencies only on first run or when requirements.txt changes
set "NEED_INSTALL=0"
if not exist "%STAMP_FILE%" (
    set "NEED_INSTALL=1"
    goto :check_install
)

set "CUR_HASH="
set "OLD_HASH="
for /f "delims=" %%H in ('%VENV_PY% -c "import hashlib, pathlib; print(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest())"') do set "CUR_HASH=%%H"
set /p OLD_HASH=<"%STAMP_FILE%"
if not "%CUR_HASH%"=="%OLD_HASH%" set "NEED_INSTALL=1"

:check_install
if "%NEED_INSTALL%"=="1" (
    echo [2/3] Installing required packages (first-time setup)...
    %VENV_PY% -m pip install --upgrade pip
    %VENV_PY% -m pip install -r "%REQ_FILE%"
    if errorlevel 1 (
        echo [ERROR] Package installation failed. Check your internet connection and try again.
        pause
        exit /b 1
    )
    %VENV_PY% -c "import hashlib, pathlib; pathlib.Path('.venv/.deps_installed').write_text(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest())"
) else (
    echo [2/3] Dependencies already installed.
)

REM 4. Create default .env from .env.example if missing
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo Created .env from .env.example.
    )
)

REM 5. Launch Streamlit (opens browser automatically)
echo [3/3] Starting TallyPrime Auto-Poster at http://localhost:8501 ...
echo Press Ctrl+C in this window to stop the app.
echo.
"%VENV_PY%" -m streamlit run app.py
if errorlevel 1 (
    echo.
    echo [ERROR] The app stopped with an error. Review the message above.
    pause
    exit /b 1
)

endlocal
