@echo off
rem Build dist\universalUI.exe (run on Windows, Python 3.11+)
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --onefile --windowed --name universalUI --paths src src\universal_ui\__main__.py
echo Built dist\universalUI.exe
