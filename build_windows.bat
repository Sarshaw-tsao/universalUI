@echo off
rem Build dist\AeroprobingInc.exe (run on Windows, Python 3.11+)
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --onefile --windowed --name AeroprobingInc --paths src src\universal_ui\__main__.py
echo Built dist\AeroprobingInc.exe
