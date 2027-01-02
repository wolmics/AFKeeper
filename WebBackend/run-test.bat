@echo off
rem SPDX-FileCopyrightText: 2026 AFKeeper contributors
rem SPDX-License-Identifier: GPL-3.0-only
rem Start the local test stack configured in test.env.
rem
rem   run-test.bat          demo mode: simulated Minecraft accounts/bots.
rem                         No Minecraft account or BotServer needed.
rem   run-test.bat live     real Microsoft sign-in and real bots, configured in
rem                         live.env (created on the first run, git-ignored).
rem                         Uses the builds in ..\workers\<version>\.
rem
rem   run-test.bat admin    print a one-time admin link for live.env: the first
rem                         admin, a lost password, or a user from before
rem                         website logins. Add a user name if there are several.
rem
rem Edit test.env or live.env to change settings (PORT, PUBLIC_URL, BOTSERVER_URL, ...).
rem Run this from WebBackend/ (or double-click it); it changes to its own folder.
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "MODE=%~1"
if "%MODE%"=="" set "MODE=demo"
if "%ENV_FILE%"=="" (
    if /i "%MODE%"=="demo" (set "ENV_FILE=test.env") else set "ENV_FILE=live.env"
)
if /i "%ENV_FILE%"=="live.env" if not exist live.env call :newlive

if not exist "%ENV_FILE%" goto :noenv
python -c "import fastapi, uvicorn, dotenv, websockets" >nul 2>&1
if errorlevel 1 goto :nodeps

rem Read values from the settings file. A variable already set in the shell wins, so
rem   set PORT=9000 & set PUBLIC_URL=http://127.0.0.1:9000
rem overrides the file for this run only.
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%ENV_FILE%") do (
    if /i "%%A"=="PUBLIC_URL" set "FILE_PUBLIC_URL=%%B"
    if /i "%%A"=="ADMIN_SETUP_TOKEN" set "FILE_ADMIN_SETUP_TOKEN=%%B"
)

if not defined PUBLIC_URL set "PUBLIC_URL=%FILE_PUBLIC_URL%"
if not defined PUBLIC_URL set "PUBLIC_URL=http://127.0.0.1:8000"

if /i "%MODE%"=="demo" goto :demo
if /i "%MODE%"=="live" goto :live
if /i "%MODE%"=="admin" goto :admin

>&2 echo usage: run-test.bat [demo^|live^|admin [user]]
set "CODE=1"
goto :done

rem ---------------------------------------------------------------------------
:demo
echo Demo mode: simulated Minecraft accounts and bots (no Microsoft login).
echo   page:      %PUBLIC_URL%/
echo   api docs:  %PUBLIC_URL%/api/docs
echo   first admin: choose a user name in the setup form and enter the ADMIN_SETUP_TOKEN from %ENV_FILE%
echo   demo login: choose limits and tick "Admin" for the admin panel
set "DEMO_MODE=true"
python -m backend --env-file "%ENV_FILE%"
set "CODE=%ERRORLEVEL%"
goto :done

rem ---------------------------------------------------------------------------
:live
echo Live mode: real Microsoft sign-in and real Minecraft bots.
echo   page:      %PUBLIC_URL%/
echo   settings:  %ENV_FILE%
set "DEMO_MODE=false"
python -m backend --env-file "%ENV_FILE%"
set "CODE=%ERRORLEVEL%"
goto :done

rem ---------------------------------------------------------------------------
:admin
set "DEMO_MODE=false"
python -m backend --env-file "%ENV_FILE%" --admin-link "%~2"
set "CODE=%ERRORLEVEL%"
goto :done

rem ---------------------------------------------------------------------------
:newlive
rem Real tokens are stored in live mode, so every copy gets its own random key.
python -c "import os,base64,pathlib as p;t=p.Path('live.env.example').read_text('utf-8').split('=GENERATE');p.Path('live.env').write_text(t[0]+''.join('='+base64.b64encode(os.urandom(32)).decode()+x for x in t[1:]),'utf-8')"
echo Created live.env. Set MS_CLIENT_ID in it to your approved Microsoft app.
exit /b 0

rem ---------------------------------------------------------------------------
:noenv
>&2 echo missing %ENV_FILE% ^(run this from WebBackend^)
set "CODE=1"
goto :done

:nodeps
>&2 echo missing Python packages: python -m pip install -r requirements.txt
set "CODE=1"
goto :done

rem ---------------------------------------------------------------------------
:done
endlocal & exit /b %CODE%
