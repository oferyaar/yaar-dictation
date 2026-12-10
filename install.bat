@echo off
setlocal
cd /d "%~dp0"
echo === Yaar Dictation - install ===

echo Closing any running copy of Dictation...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*dictation.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

where python >nul 2>nul
if errorlevel 1 (
  echo Python not found. Installing Python 3.12 with winget...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  echo.
  echo Python installed. Close this window and run install.bat again.
  pause
  exit /b
)

echo Installing packages...
python -m pip install --upgrade pip >nul
python -m pip install sounddevice numpy requests pyperclip pystray pillow pycaw comtypes
if errorlevel 1 (
  echo Package install failed.
  pause
  exit /b
)

for /f "delims=" %%P in ('python -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"') do set PYW=%%P

echo Creating desktop shortcut "Dictation"...
powershell -NoProfile -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Dictation.lnk');" ^
  "$s.TargetPath='%PYW%';$s.Arguments='\"%~dp0dictation.py\"';$s.WorkingDirectory='%~dp0';$s.IconLocation='%SystemRoot%\System32\imageres.dll,-5373';$s.Save()"

echo Turning on "Start with Windows" (can be turned off from the tray menu)...
powershell -NoProfile -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Yaar Dictation.lnk');" ^
  "$s.TargetPath='%PYW%';$s.Arguments='\"%~dp0dictation.py\"';$s.WorkingDirectory='%~dp0';$s.Save()"

echo Starting dictation...
start "" "%PYW%" "%~dp0dictation.py"

echo.
echo Done. Look for the blue microphone icon near the clock.
pause
