@echo off
setlocal
cd /d "%~dp0"
title MirrorWeb-Multi
if not exist "runtime\python.exe" (
  echo Missing runtime\python.exe. Restore the bundled runtime folder.
  pause
  exit /b 1
)
"runtime\python.exe" -X utf8 -m server.main %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
