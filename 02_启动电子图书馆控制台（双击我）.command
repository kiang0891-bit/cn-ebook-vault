#!/bin/bash
cd "$(dirname "$0")" || exit 1
if [ ! -f "./config.json" ]; then
  echo "还没有完成初始化！请先双击运行：01_初始化向导（双击我）.command"
  read -n 1 -s -r -p "按任意键退出..."
  exit 1
fi
PORT=8787
URL="http://127.0.0.1:${PORT}"

if lsof -iTCP:${PORT} -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "电子图书馆控制台已经在运行中，正在打开浏览器..."
  open "$URL"
  exit 0
fi

echo "正在启动电子图书馆控制台（请保持本窗口最小化即可，关闭窗口会停止服务）..."
(sleep 1.5 && open "$URL") &
python3 ./server.py --port "${PORT}"
