@echo off
cd /d "%~dp0"
where uv >nul 2>nul || (
  echo uv is not installed. Install it with:
  echo   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  pause & exit /b 1
)
echo Installing requirements with uv...
uv sync || goto :err
echo Starting Drive Sync in the background...
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0drive_sync_tray.pyw"
echo Done. Look for the icon next to the clock.
pause
exit /b 0
:err
echo Failed.
pause
