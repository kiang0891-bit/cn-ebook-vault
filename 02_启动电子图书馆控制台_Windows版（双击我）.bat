@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "config.json" (
  echo 还没有完成初始化！请先双击运行：01_初始化向导_Windows版（双击我）.bat
  pause
  exit /b 1
)
echo 正在启动个人电子图书馆控制台（请保持本窗口最小化即可）...
python server.py --port 8787 --open
pause
