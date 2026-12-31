@echo off
cd /d "%~dp0"
set "VENV=%TEMP%\cuktech-venv"
set PYTHONDONTWRITEBYTECODE=1
py -3 -m venv "%VENV%" || goto :err
"%VENV%\Scripts\python.exe" -m pip install -q -r requirements.txt pyinstaller || goto :err
"%VENV%\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onedir --windowed --log-level ERROR ^
  --name "CUKTECH 10 GaN Charger Ultra 120W - By Phi" --icon "%CD%\assets\icon.ico" ^
  --add-data "%CD%\web;web" --add-data "%CD%\assets;assets" ^
  --hidden-import webview.platforms.winforms ^
  --hidden-import webview.platforms.edgechromium ^
  --hidden-import pystray._win32 ^
  --exclude-module webview.platforms.android --exclude-module tkinter ^
  --exclude-module pystray._gtk --exclude-module pystray._appindicator --exclude-module pystray._util.gtk ^
  --workpath "%TEMP%\cuktech-build" --specpath "%TEMP%\cuktech-build" --distpath "%TEMP%\cuktech-dist" app.py || goto :err
rmdir /s /q "%TEMP%\cuktech-build"
set "APP=CUKTECH 10 GaN Charger Ultra 120W - By Phi"
rem Chi dong ban dang chay sau khi build thanh cong
taskkill /F /IM "%APP%.exe" >nul 2>&1
timeout /t 2 /nobreak >nul
robocopy "%TEMP%\cuktech-dist\%APP%" "%CD%\dist\%APP%" /MIR /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto :err
rmdir /s /q "%TEMP%\cuktech-dist"
del /q "%CD%\dist\%APP%.exe" >nul 2>&1
start "" "%CD%\dist\%APP%\%APP%.exe"
exit /b 0
:err
echo.
echo Build that bai. Hay chup man hinh loi.
pause
exit /b 1
