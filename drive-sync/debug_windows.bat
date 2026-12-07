@echo off
cd /d "%~dp0"
echo Running Drive Sync with a console so errors are visible...
echo.
uv run python drive_sync_tray.pyw
echo.
echo Exit code: %errorlevel%
echo Log file: %APPDATA%\DriveSync\drive_sync.log
pause
