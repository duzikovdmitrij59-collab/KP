@echo off
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Measure-VSCode.ps1"
echo.
echo The measurement command has finished. Read the output above.
pause
