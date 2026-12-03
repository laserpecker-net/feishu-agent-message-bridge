@echo off
rem ============================================================================
rem  feishu-bridge Windows prerequisites - STEP 00 / preflight  (READ ONLY)
rem
rem  Why this file is ASCII-only: cmd.exe parses .cmd bytes with the console/OEM
rem  codepage, so non-ASCII text in a .cmd can turn into mojibake (CP936 hosts).
rem  All Chinese guidance lives in scripts\preflight.ps1 instead.
rem
rem  By default this script upgrades itself to a private snapshot, so the
rem  elevated copy keeps running even if you close the console. Nothing
rem  personal is written: the snapshot lives in your own TEMP folder.
rem ============================================================================
setlocal
cd /d "%~dp0"

rem --- refuse network shares: elevation from a UNC path does not work ----------
set "HERE=%~dp0"
if "%HERE:~0,2%"=="\\" (
  echo.
  echo [!] This folder is on a network share:
  echo     %HERE%
  echo.
  echo     Copy the WHOLE folder to a local disk first, for example D:\feishu-kit,
  echo     then run it from there. Running from the share breaks elevation.
  echo.
  pause
  exit /b 2
)

rem --- no arguments: elevation would drop them silently ------------------------
rem This launcher is for double-click with zero arguments. If you need options
rem (-Distro / -DistroRoot / -SkipOpenSsh / -AllowLanSsh), run the .ps1 from an
rem administrator PowerShell instead, so nothing is silently ignored.
if not "%~1"=="" (
  echo.
  echo [!] This launcher takes no arguments, but got: %*
  echo     Options would be silently dropped when Windows shows the UAC prompt.
  echo     Instead open an administrator PowerShell and run:
  echo       powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-prereq.ps1 -Distro Ubuntu
  echo     Available options are listed in README.md section 8.
  echo.
  pause
  exit /b 1
)

rem --- self-elevate (reading Windows feature state needs admin) ----------------
net session >nul 2>&1
if errorlevel 1 (
  echo [*] Asking for administrator rights ...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" >nul 2>&1
  exit /b
)

chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0scripts\preflight.ps1" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [OK] Preflight passed. Next step: run 01-...cmd as administrator.
) else (
  echo [STOP] Preflight found problems, exit code %RC%. Fix them before running step 01.
)
echo.
pause
exit /b %RC%
