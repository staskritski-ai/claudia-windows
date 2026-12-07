@echo off
rem Builds dist\Claudia.exe (run on Windows; needs Python and PyInstaller)
cd /d "%~dp0"
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --noconsole --onefile --name Claudia --add-data "index.html;." app.py
echo Готово: dist\Claudia.exe
pause
