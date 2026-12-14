@echo off
setlocal enabledelayedexpansion

set "SHADOW_ROOT=%~dp0"
set "VENV_PY=%SHADOW_ROOT%.venv\Scripts\python.exe"
set "SERVER_PY=%SHADOW_ROOT%server.py"
set /a RELOAD_COUNT=0
set /a MAX_RELOADS=3

if not exist "%VENV_PY%" (
    echo [ERROR] Project venv Python not found at "%VENV_PY%".
    echo Run setup.py inside .venv first.
    exit /b 1
)

if not exist "%SERVER_PY%" (
    echo [ERROR] server.py not found at "%SERVER_PY%".
    exit /b 1
)

:run_loop
echo [SHADOW] Starting server (reload count: %RELOAD_COUNT%/%MAX_RELOADS%)...
"%VENV_PY%" "%SERVER_PY%"
set "EXIT_CODE=%ERRORLEVEL%"

if "%EXIT_CODE%"=="0" (
    echo [SHADOW] Shutdown complete.
    exit /b 0
)

if "%EXIT_CODE%"=="42" (
    set /a RELOAD_COUNT+=1
    if !RELOAD_COUNT! GTR %MAX_RELOADS% (
        echo [ERROR] Exceeded maximum graceful reload limit [%MAX_RELOADS%]. Halting.
        exit /b 1
    )
    echo [SHADOW] Graceful reload requested [exit code 42]. Restarting...
    goto run_loop
)

echo [ERROR] SHADOW exited unexpectedly with code %EXIT_CODE%.
exit /b %EXIT_CODE%
