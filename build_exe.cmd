@echo off
setlocal
cd /d "%~dp0"
py -3.11 -m PyInstaller --noconfirm --clean --onefile --windowed --name LaserBridge ^
  --paths src --icon assets\app.ico --add-data "assets\app.ico;assets" ^
  --exclude-module tkinter --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.Qt3DCore ^
  app.py
echo.
echo output: dist\LaserBridge.exe
pause
