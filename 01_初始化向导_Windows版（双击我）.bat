@echo off
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
python "%~dp0setup_library.py"
set "setup_status=%ERRORLEVEL%"
pause
exit /b %setup_status%
