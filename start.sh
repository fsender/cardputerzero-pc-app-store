#!/usr/bin/env bash
# Cardputer Zero 商店目录 —— 一行启动：本地服务器(11020) + 自动打开页面
# 用法: bash cz_apps/start.sh   （或 chmod +x 后 ./cz_apps/start.sh）
exec python3 "$(dirname "$0")/server.py" --open "$@"
