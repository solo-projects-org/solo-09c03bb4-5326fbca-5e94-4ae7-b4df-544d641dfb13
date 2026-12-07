#!/bin/sh
set -e

# 可选：容器首次启动时写入可试跑样例（已存在数据则跳过）
if [ "$SEED_SAMPLE" = "1" ]; then
    python -m app.seed
    python -m app.ocr_sample
fi

exec gunicorn -w 2 -b 0.0.0.0:8000 --timeout 60 'run:app'
