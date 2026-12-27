@echo off
rem SPDX-FileCopyrightText: 2026 AFKeeper contributors
rem SPDX-License-Identifier: GPL-3.0-only
rem Scripted API check against a running demo stack (run-test.bat demo).
rem Creates a demo user (Full preset), an account and a bot, sends a command and stops it.
rem   smoke-test.bat                     against http://127.0.0.1:8000
rem   smoke-test.bat http://127.0.0.1:9000
setlocal EnableExtensions

set "BASE=http://127.0.0.1:8000"
if not "%~1"=="" set "BASE=%~1"

python -c "import json" >nul 2>&1
if errorlevel 1 goto :nopython

set "TMPD=%TEMP%\botserver-smoke"
if not exist "%TMPD%" mkdir "%TMPD%"
set "JAR=%TMPD%\cookies.txt"
if exist "%JAR%" del /q "%JAR%"

echo == health
curl -s "%BASE%/api/health"
echo.

echo == demo sign-in
> "%TMPD%\login.json" echo {"username":"bat-tester","preset":"full"}
curl -s -c "%JAR%" -H "Content-Type: application/json" --data-binary "@%TMPD%\login.json" "%BASE%/api/auth/demo"
if errorlevel 1 goto :failed
echo.

echo == account
> "%TMPD%\account.json" echo {"name":"BatDemo"}
for /f "usebackq delims=" %%I in (`curl -s -b "%JAR%" -H "Content-Type: application/json" --data-binary "@%TMPD%\account.json" "%BASE%/api/accounts/demo" ^| python -c "import json,sys;print(json.load(sys.stdin)['id'])"`) do set "ACC=%%I"
if not defined ACC goto :failed
echo account: %ACC%

echo == start bot
> "%TMPD%\bot.json" echo {"account_id":"%ACC%","host":"mc.example.com","port":25565,"kind":"SMART"}
for /f "usebackq delims=" %%I in (`curl -s -b "%JAR%" -H "Content-Type: application/json" --data-binary "@%TMPD%\bot.json" "%BASE%/api/bots" ^| python -c "import json,sys;print(json.load(sys.stdin)['bot_id'])"`) do set "BOT=%%I"
if not defined BOT goto :failed
echo bot: %BOT%

> "%TMPD%\say.json" echo {"action":"say","message":"hello from smoke-test.bat"}
curl -s -o NUL -w "say: %%{http_code}\n" -b "%JAR%" -H "Content-Type: application/json" --data-binary "@%TMPD%\say.json" "%BASE%/api/bots/%BOT%/commands"
> "%TMPD%\cancel.json" echo {"action":"cancel"}
curl -s -o NUL -w "cancel: %%{http_code}\n" -b "%JAR%" -H "Content-Type: application/json" --data-binary "@%TMPD%\cancel.json" "%BASE%/api/bots/%BOT%/commands"
curl -s -o NUL -w "stop: %%{http_code}\n" -b "%JAR%" -X DELETE "%BASE%/api/bots/%BOT%"

echo done: expect say/cancel/stop 204 above.
exit /b 0

:nopython
>&2 echo missing python on PATH
exit /b 1

:failed
>&2 echo step failed - is the demo stack running and DEMO_MODE=true^?
exit /b 1
