@echo off
rem ============================================================================
rem  feishu-bridge Windows prerequisites - STEP 02 / verify  (READ ONLY)
rem
rem  Runs the same assertions as step 01's final stage, via
rem  install-windows.ps1 -Mode PrereqCheck. No administrator needed.
rem  Prints one receipt line at the end:  VERIFY host=... exit=...
rem
rem  ASCII-only on purpose (cmd.exe + CP936).
rem ============================================================================
setlocal
cd /d "%~dp0"

chcp 65001 >NUL
set "PS=powershell.exe -NoProfile -ExecutionPolicy Bypass"
%PS% -File "%~dp0scripts\verify.ps1" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [OK] Verification passed. This machine is ready for the next stage.
) else (
  echo [FAIL] Verification did not pass, exit code %RC%. Every [fail] line above names what is missing.
)
echo.
pause
exit /b %RC%
