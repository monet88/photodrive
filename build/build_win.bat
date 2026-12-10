@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\.."

set "CRED_ARG="
if exist "credentials.json" (
  set "CRED_ARG=--add-data credentials.json;."
)

for /f "usebackq delims=" %%v in (`python -c "from core.config import APP_VERSION; print(APP_VERSION)"`) do set "APP_VER=%%v"
if not defined APP_VER set "APP_VER=2.5.0"
echo --- Building DriveFlow v!APP_VER! for Windows...

set "COMMON_EXCLUDES=--exclude-module PyQt5 --exclude-module PyQt6 --exclude-module PySide6 --exclude-module wx --exclude-module tkinter --exclude-module matplotlib --exclude-module numpy --exclude-module pandas"

echo --- [1/3] Building fast-start onedir bundle for Installer...
pyinstaller --noconfirm --onedir --windowed --name "DriveFlow" ^
  --workpath "build\work_onedir" ^
  --icon "assets\icon.ico" ^
  !COMMON_EXCLUDES! ^
  --add-data "ui;ui" ^
  --add-data "assets;assets" ^
  !CRED_ARG! ^
  main.py
if errorlevel 1 exit /b 1

echo --- [2/3] Building Windows Installer DriveFlow-Setup.exe...
set "ISCC="
if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if exist "C:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files\Inno Setup 6\ISCC.exe"
if not defined ISCC (
  for /f "delims=" %%i in ('where iscc 2^>nul') do if not defined ISCC set "ISCC=%%i"
)
if defined ISCC (
  "!ISCC!" /DMyAppVersion=!APP_VER! "build\installer.iss"
  if errorlevel 1 exit /b 1
  echo --- Installer ready: dist\DriveFlow-Setup.exe
) else (
  echo [ERROR] Inno Setup 6 ISCC.exe not found!
  exit /b 1
)

echo --- [3/3] Building portable single-file exe DriveFlow.exe...
pyinstaller --noconfirm --onefile --windowed --name "DriveFlow" ^
  --workpath "build\work_onefile" ^
  --icon "assets\icon.ico" ^
  !COMMON_EXCLUDES! ^
  --add-data "ui;ui" ^
  --add-data "assets;assets" ^
  !CRED_ARG! ^
  main.py
if errorlevel 1 exit /b 1

echo --- Build done: dist\DriveFlow-Setup.exe and dist\DriveFlow.exe
