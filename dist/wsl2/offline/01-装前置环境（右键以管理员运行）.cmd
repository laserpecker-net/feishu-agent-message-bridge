@echo off
rem ============================================================================
rem  feishu-bridge Windows prerequisites - STEP 01 / install  (ADMINISTRATOR)
rem
rem  Installs: WSL2 + Ubuntu + systemd + apt base + Node >=18 + lark-cli
rem            + Windows OpenSSH Server.  It does NOT install the bridge
rem            service and does NOT log in to Feishu.
rem
rem  Offline first: payload\ holds every dependency; online is only consulted
rem  for whatever the payload cannot provide.
rem
rem  ASCII-only on purpose (cmd.exe + CP936). Chinese guidance is in the .ps1.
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

rem --- self-elevate -----------------------------------------------------------
net session >nul 2>&1
if errorlevel 1 (
  echo [*] Asking for administrator rights ...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" >nul 2>&1
  exit /b
)

chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0scripts\run-prereq.ps1" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [OK] Prerequisites are ready. Next step: run 02-...cmd to verify.
) else (
  if "%RC%"=="3010" (
    echo [REBOOT] Windows features were enabled. Restart this PC, then run 01-...cmd again.
  ) else (
    echo [STOP] Install not finished, exit code %RC%. Read the last [fail] block above.
  )
)
echo.
pause
exit /b %RC%
