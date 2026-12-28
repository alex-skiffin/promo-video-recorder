@echo off
setlocal enabledelayedexpansion
echo [INFO] start_server.bat v4
cd /d "%~dp0"

rem ============================================================
rem  video-recorder MCP - Windows launcher
rem
rem  Usage:
rem    start_server.bat           start the server (default)
rem    start_server.bat stop      stop the server
rem    start_server.bat restart   restart the server
rem    start_server.bat status    show server status
rem
rem  Optional environment variables:
rem    VIDEO_MCP_PORT    (default 8766)    listen port
rem    VIDEO_MCP_HOST    (default 0.0.0.0) listen address
rem    VIDEO_MCP_CHROME  browser exe (auto-detected: Chrome, else Edge)
rem
rem  Files created here:
rem    video_mcp.pid    server PID       video_mcp.log    stdout
rem    video_mcp.err    stderr           video_outputs\   recordings
rem ============================================================

set "MODE=start"
if /i "%~1"=="stop"    set "MODE=stop"
if /i "%~1"=="restart" set "MODE=restart"
if /i "%~1"=="status"  set "MODE=status"

set "PORT=8766"
if defined VIDEO_MCP_PORT set "PORT=%VIDEO_MCP_PORT%"
set "HOST=0.0.0.0"
if defined VIDEO_MCP_HOST set "HOST=%VIDEO_MCP_HOST%"

set "PIDFILE=video_mcp.pid"
set "LOGFILE=video_mcp.log"
set "ERRFILE=video_mcp.err"

if /i "%MODE%"=="stop"    goto :do_stop
if /i "%MODE%"=="status"  goto :do_status
if /i "%MODE%"=="restart" call :stop_server

rem ---------- 1. locate Python >= 3.10 ----------
set "PYEXE="
for %%P in (py python python3) do if not defined PYEXE call :try_python %%P
if not defined PYEXE goto :no_python
"%PYEXE%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] %PYEXE% is older than Python 3.10.
    goto :no_python
)
echo [OK] Python: %PYEXE%

rem ---------- 2. dependencies ----------
"%PYEXE%" -c "import playwright, mcp, uvicorn" >nul 2>nul
if errorlevel 1 (
    echo [SETUP] Installing dependencies: pip install -r requirements.txt ...
    "%PYEXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed. Check the network connection.
        goto :die
    )
)
echo [OK] Dependencies present (playwright, mcp, uvicorn).

rem ---------- 3. browser ----------
if defined VIDEO_MCP_CHROME (
    echo [OK] Browser ^(env VIDEO_MCP_CHROME^): %VIDEO_MCP_CHROME%
) else (
    echo [INFO] Browser auto-detection is done by the server ^(Chrome or Edge^).
)

rem ---------- 4. port free? ----------
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 1 } else { exit 0 }" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Port %PORT% is already in use by another process.
    echo         Stop it, or set VIDEO_MCP_PORT to a free port and re-run.
    goto :die
)

rem ---------- 5. already running? ----------
if exist "%PIDFILE%" (
    set "OLDPID="
    for /f "tokens=1" %%i in ('type "%PIDFILE%" 2^>nul') do set "OLDPID=%%i"
    if defined OLDPID (
        tasklist /FI "PID eq !OLDPID!" 2>nul | find "!OLDPID!" >nul
        if not errorlevel 1 (
            echo [WARN] Server already running ^(PID !OLDPID!^). Use: %~nx0 restart
            goto :eof_or_pause
        )
    )
)

rem ---------- 6. launch detached ----------
if not exist "video_outputs" mkdir "video_outputs"
set "VIDEO_MCP_HOST=%HOST%"
set "VIDEO_MCP_PORT=%PORT%"
echo [START] Launching server (detached, log: %LOGFILE%, err: %ERRFILE%) ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $p = Start-Process -FilePath '%PYEXE%' -ArgumentList 'server.py' -WorkingDirectory '%CD%' -WindowStyle Hidden -PassThru -RedirectStandardOutput '%CD%\%LOGFILE%' -RedirectStandardError '%CD%\%ERRFILE%'; Set-Content -LiteralPath '%CD%\%PIDFILE%' -Value $p.Id -NoNewline"
if errorlevel 1 (
    echo [ERROR] Failed to launch the server process.
    goto :die
)
set "NEWPID="
for /f "tokens=1" %%i in ('type "%PIDFILE%" 2^>nul') do set "NEWPID=%%i"

rem ---------- 7. health check ----------
ping -n 3 127.0.0.1 >nul
set "HEALTH="
for /f "delims=" %%i in ('curl -s -m 5 http://127.0.0.1:%PORT%/health 2^>nul') do set "HEALTH=%%i"
if defined HEALTH (
    echo [OK] PID !NEWPID! - health: !HEALTH!
) else (
    echo [WARN] PID !NEWPID! started but no health response yet.
    echo        Check %CD%\%ERRFILE% and %CD%\%LOGFILE%
)

rem ---------- 8. summary ----------
echo.
echo   MCP:    http://127.0.0.1:%PORT%/mcp
echo   health: http://127.0.0.1:%PORT%/health
echo   out:    %CD%\video_outputs\
echo   log:    %CD%\%LOGFILE%   err: %CD%\%ERRFILE%
echo   stop:   %~nx0 stop
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | Select-Object -ExpandProperty IPAddress"`) do echo   LAN:    http://%%i:%PORT%/mcp
goto :eof_or_pause

rem ============================================================ subroutines

:do_stop
call :stop_server
goto :eof_or_pause

:do_status
if not exist "%PIDFILE%" (
    echo [STATUS] not running ^(no %PIDFILE%^).
    goto :eof_or_pause
)
set "PIDV="
for /f "tokens=1" %%i in ('type "%PIDFILE%" 2^>nul') do set "PIDV=%%i"
tasklist /FI "PID eq !PIDV!" 2>nul | find "!PIDV!" >nul
if errorlevel 1 (
    echo [STATUS] %PIDFILE% exists but process !PIDV! is dead.
    goto :eof_or_pause
)
echo [STATUS] running, PID !PIDV!
curl -s -m 5 http://127.0.0.1:%PORT%/health
echo.
goto :eof_or_pause

:stop_server
if not exist "%PIDFILE%" (
    echo [STOP] No %PIDFILE% - nothing to stop.
    exit /b 0
)
set "OLDPID="
for /f "tokens=1" %%i in ('type "%PIDFILE%" 2^>nul') do set "OLDPID=%%i"
if not defined OLDPID (
    echo [STOP] %PIDFILE% is empty - removing it.
    del "%PIDFILE%" >nul 2>nul
    exit /b 0
)
echo [STOP] Killing server tree, PID !OLDPID! ...
taskkill /PID !OLDPID! /T /F >nul 2>nul
del "%PIDFILE%" >nul 2>nul
ping -n 2 127.0.0.1 >nul
echo [STOP] Done.
exit /b 0

:try_python
where %1 >nul 2>nul || exit /b 0
for /f "delims=" %%i in ('%1 -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%i"
exit /b 0

:no_python
echo [ERROR] Python 3.10+ not found.
echo         Install it from https://www.python.org/downloads/
echo         (check "Add python.exe to PATH" during installation) and re-run.

:eof_or_pause
echo %cmdcmdline% | find /i /c "%~f0" >nul && pause
exit /b 0

:die
echo %cmdcmdline% | find /i /c "%~f0" >nul && pause
exit /b 1
