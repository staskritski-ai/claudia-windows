@echo off
rem Builds dist\Stiw-Bridge.exe (run on Windows; needs Python and PyInstaller)
cd /d "%~dp0"
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --noconsole --onefile --name Stiw-Bridge --collect-all keyring --collect-submodules win32ctypes --add-data "index.html;." --add-data "skills_catalog.json;." app.py
echo Готово: dist\Stiw-Bridge.exe
pause
