@echo off
cd /d "%~dp0"
echo Installing requirements...
python -m pip install -r requirements.txt || goto :err
echo Starting Drive Sync in the background...
start "" pythonw "%~dp0drive_sync_tray.pyw"
echo Done. Look for the icon next to the clock.
pause
exit /b 0
:err
echo Failed. Make sure Python is installed and added to PATH.
pause
