@echo off
rem SPDX-FileCopyrightText: 2026 AFKeeper contributors
rem SPDX-License-Identifier: GPL-3.0-only
rem Start the local test stack configured in test.env.
rem
rem   run-test.bat          demo mode: simulated Minecraft accounts/bots.
rem                         No Minecraft account or BotServer needed.
rem   run-test.bat live     real stack: starts the local BotServer, then the
rem                         backend with DEMO_MODE=false. Needs a built
rem                         BotServer. test.env uses the private legacy
rem                         Microsoft device-code fallback for account linking.
rem
rem Edit test.env to change settings (PORT, PUBLIC_URL, BOTSERVER_URL, ...).
rem Run this from WebBackend/ (or double-click it); it changes to its own folder.
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "MODE=%~1"
if "%MODE%"=="" set "MODE=demo"
if "%ENV_FILE%"=="" set "ENV_FILE=test.env"

if not exist "%ENV_FILE%" goto :noenv
python -c "import fastapi, uvicorn, dotenv, websockets" >nul 2>&1
if errorlevel 1 goto :nodeps

rem Read values from test.env. A variable already set in the shell wins, so
rem   set PORT=9000 & set PUBLIC_URL=http://127.0.0.1:9000
rem overrides the file for this run only.
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%ENV_FILE%") do (
    if /i "%%A"=="PUBLIC_URL" set "FILE_PUBLIC_URL=%%B"
    if /i "%%A"=="BOTSERVER_URL" set "FILE_BOTSERVER_URL=%%B"
    if /i "%%A"=="BOTSERVER_TOKEN" set "FILE_BOTSERVER_TOKEN=%%B"
    if /i "%%A"=="ADMIN_EMAILS" set "FILE_ADMIN_EMAILS=%%B"
    if /i "%%A"=="ADMIN_SETUP_TOKEN" set "FILE_ADMIN_SETUP_TOKEN=%%B"
)

if not defined PUBLIC_URL set "PUBLIC_URL=%FILE_PUBLIC_URL%"
if not defined PUBLIC_URL set "PUBLIC_URL=http://127.0.0.1:8000"

if /i "%MODE%"=="demo" goto :demo
if /i "%MODE%"=="live" goto :live

>&2 echo usage: run-test.bat [demo^|live]
set "CODE=1"
goto :done

rem ---------------------------------------------------------------------------
:demo
echo Demo mode: simulated Minecraft accounts and bots (no Microsoft login).
echo   page:      %PUBLIC_URL%/
echo   api docs:  %PUBLIC_URL%/api/docs
if defined FILE_ADMIN_EMAILS echo   first admin: use the setup form as %FILE_ADMIN_EMAILS% with the ADMIN_SETUP_TOKEN from %ENV_FILE%
echo   demo login: pick a preset and tick "Demo admin" for the admin panel
set "DEMO_MODE=true"
python -m backend --env-file "%ENV_FILE%"
set "CODE=%ERRORLEVEL%"
goto :done

rem ---------------------------------------------------------------------------
:live
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "BOTSERVER_BIN=%ROOT%\BotServer\build\bin\Release\BotServer.exe"
if not exist "%BOTSERVER_BIN%" goto :nobin
if not exist "%ROOT%\Botcraft\bin\Assets" goto :noassets

if not defined BOTSERVER_URL set "BOTSERVER_URL=%FILE_BOTSERVER_URL%"
if not defined BOTSERVER_URL set "BOTSERVER_URL=ws://127.0.0.1:8765"
if not defined BOTSERVER_TOKEN set "BOTSERVER_TOKEN=%FILE_BOTSERVER_TOKEN%"
if not defined BOTSERVER_TOKEN set "BOTSERVER_TOKEN=test-botserver-token"

for /f "tokens=3 delims=:" %%P in ("%BOTSERVER_URL%") do set "BOTSERVER_PORT=%%P"

echo Starting BotServer on %BOTSERVER_URL%
rem Started in its own window and tracked by PID. Botcraft resolves Assets/
rem relative to the working directory, so it must run from Botcraft/bin.
for /f "usebackq tokens=*" %%I in (`powershell -NoProfile -Command "(Start-Process -FilePath '%BOTSERVER_BIN%' -ArgumentList '--bind','127.0.0.1','--port','%BOTSERVER_PORT%','--token','%BOTSERVER_TOKEN%' -WorkingDirectory '%ROOT%\Botcraft\bin' -PassThru).Id"`) do set "BOTSERVER_PID=%%I"

rem Wait up to 60 s for the manager port to accept connections.
python -c "import socket,sys,time;p=int(sys.argv[1]);exec('for _ in range(120):\n try:\n  socket.create_connection((\'127.0.0.1\',p),0.5).close();sys.exit(0)\n except OSError: time.sleep(0.5)\nsys.exit(1)')" %BOTSERVER_PORT%
if errorlevel 1 goto :noport

echo Live mode: real Minecraft bots; Microsoft account linking is handled by the backend.
echo   page:      %PUBLIC_URL%/
echo   api docs:  %PUBLIC_URL%/api/docs
echo   bot server: %BOTSERVER_URL% (token from %ENV_FILE%)
echo   microsoft: legacy device code in %ENV_FILE% ^(or set MS_CLIENT_ID for browser PKCE^)
if defined FILE_ADMIN_EMAILS echo   first admin: use the setup form as %FILE_ADMIN_EMAILS% with the ADMIN_SETUP_TOKEN from %ENV_FILE%
set "DEMO_MODE=false"
python -m backend --env-file "%ENV_FILE%"
set "CODE=%ERRORLEVEL%"
goto :done

rem ---------------------------------------------------------------------------
:noenv
>&2 echo missing %ENV_FILE% ^(run this from WebBackend^)
set "CODE=1"
goto :done

:nodeps
>&2 echo missing Python packages: python -m pip install -r requirements.txt
set "CODE=1"
goto :done

:nobin
>&2 echo BotServer is not built: %BOTSERVER_BIN%
set "CODE=1"
goto :done

:noassets
>&2 echo Botcraft assets missing: %ROOT%\Botcraft\bin\Assets
set "CODE=1"
goto :done

:noport
>&2 echo BotServer did not start listening on port %BOTSERVER_PORT%.
set "CODE=1"
goto :done

rem ---------------------------------------------------------------------------
:done
if defined BOTSERVER_PID taskkill /F /PID %BOTSERVER_PID% >nul 2>&1
endlocal & exit /b %CODE%
