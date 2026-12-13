import io
import os

content = r"""@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title MirrorWeb
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem 优先使用真实安装的 Python，避开 WindowsApps 里的 Microsoft Store 存根
set "PY="
for %%V in (313 312 311 310) do (
  if not defined PY (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
  )
)
if not defined PY (
  for %%V in (313 312 311 310) do (
    if not defined PY (
      if exist "C:\Python%%V\python.exe" set "PY=C:\Python%%V\python.exe"
    )
  )
)
if not defined PY (
  for %%V in (313 312 311 310) do (
    if not defined PY (
      if exist "%ProgramFiles%\Python%%V\python.exe" set "PY=%ProgramFiles%\Python%%V\python.exe"
    )
  )
)
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo.
  echo [MirrorWeb] 找不到 Python。
  echo 请安装 Python 3.10 或更高版本，并勾选 "Add python.exe to PATH"。
  echo 下载地址: https://www.python.org/downloads/windows/
  echo.
  pause
  exit /b 1
)

echo [MirrorWeb] 使用 Python: %PY%
%PY% -c "import PIL" >nul 2>nul
if errorlevel 1 (
  echo [MirrorWeb] 首次运行，正在安装依赖 Pillow ...
  %PY% -m pip install --user -r requirements.txt
  if errorlevel 1 (
    echo.
    echo [MirrorWeb] 依赖安装失败。请检查网络后重试。
    echo.
    pause
    exit /b 1
  )
)

echo.
%PY% -m server.main %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [MirrorWeb] 服务异常退出，退出码 %RC%
) else (
  echo [MirrorWeb] 服务已停止。
)
pause
endlocal
"""

path = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "run.bat")
)
with io.open(path, "w", encoding="utf-8", newline="\r\n") as f:
    f.write(content)
print("written:", path, os.path.getsize(path), "bytes")
