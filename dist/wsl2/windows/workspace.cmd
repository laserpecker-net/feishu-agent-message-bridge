@echo off
rem Feishu personal agent - Windows workspace launcher.
rem Double-click from the extracted release package root.
setlocal
chcp 65001 >NUL
set "SCRIPT=%~dp0repo\dist\wsl2\windows\workspace.ps1"
if not exist "%SCRIPT%" (
  echo [ERROR] workspace.ps1 not found:
  echo         "%SCRIPT%"
  echo Re-extract the release package, then try again.
  pause
  exit /b 2
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [ERROR] Workspace failed with exit code %RC%. Read the Chinese error above.
  pause
)
exit /b %RC%
