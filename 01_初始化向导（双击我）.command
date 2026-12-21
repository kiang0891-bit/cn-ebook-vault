#!/bin/bash
cd "$(dirname "$0")" || exit 1
python3 ./setup_library.py
status=$?
read -n 1 -s -r -p "按任意键关闭本窗口..."
echo
exit "$status"
