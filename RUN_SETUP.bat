@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

title Assetto Corsa Installer v3.0

echo ============================================================================
echo   Assetto Corsa - Modular Installer v3.0
echo ============================================================================
echo.

if not exist "ac_setup.py" (
    echo [ERROR] ac_setup.py not found next to RUN_SETUP.bat.
    pause
    exit /b 1
)

if not exist "config.json" (
    echo [ERROR] config.json not found next to RUN_SETUP.bat.
    pause
    exit /b 1
)

if not exist "mods.json" (
    echo [ERROR] mods.json not found next to RUN_SETUP.bat.
    pause
    exit /b 1
)

if not exist "ac_setup_lib\__init__.py" (
    echo [ERROR] ac_setup_lib folder not found next to RUN_SETUP.bat.
    pause
    exit /b 1
)

set "PY_EXE="
set "PY_ARG="

call :try_py python ""
if not defined PY_EXE call :try_py py "-3"
if not defined PY_EXE call :try_py py ""

if not defined PY_EXE (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%LOCALAPPDATA%\Python\pythoncore-3*" "%ProgramFiles%\Python3*") do (
        if exist "%%~D\python.exe" call :try_py "%%~D\python.exe" ""
    )
)

if not defined PY_EXE (
    echo [ERROR] Python 3.10+ was not found.
    echo.
    echo Please install Python 3.10+ from https://www.python.org/downloads/
    echo Check "Add python.exe to PATH" during installation, then run RUN_SETUP.bat again.
    echo.
    pause
    exit /b 1
)

if defined PY_ARG (
    echo Python found: %PY_EXE% %PY_ARG%
    echo.
    "%PY_EXE%" %PY_ARG% "ac_setup.py"
) else (
    echo Python found: %PY_EXE%
    echo.
    "%PY_EXE%" "ac_setup.py"
)
set "EXIT_CODE=%errorlevel%"

echo.
if "%EXIT_CODE%"=="0" (
    echo [DONE] Setup finished without critical errors.
) else if "%EXIT_CODE%"=="130" (
    echo [ABORTED] Setup stopped by user. Progress saved.
) else (
    echo [ERROR] Setup exited with code %EXIT_CODE%.
    echo See details above and in ac_setup.log.
)

echo.
pause
exit /b %EXIT_CODE%

:try_py
if defined PY_EXE exit /b 0
set "CAND_EXE=%~1"
set "CAND_ARG=%~2"
if defined CAND_ARG (
    "%CAND_EXE%" %CAND_ARG% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
) else (
    "%CAND_EXE%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
)
if errorlevel 1 exit /b 1
set "PY_EXE=%CAND_EXE%"
set "PY_ARG=%CAND_ARG%"
exit /b 0