#!/bin/sh
# 启动网页控制台。可用 PYTHON=/path/to/python 指定解释器（需已安装 playwright）。
PY="${PYTHON:-python3}"
exec "$PY" "$(dirname "$0")/subq_console.py" "$@"
