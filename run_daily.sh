#!/bin/bash
# 每个交易日收盘后跑一次。分钟线源只保留最近几天，漏跑就永久缺那几天的数据。
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$HOME/.venvs/fin/bin/python"
LOG="$DIR/logs/daily_$(date +%Y%m).log"

mkdir -p "$DIR/logs"

# 周末直接跳过（1-5 是周一到周五）
DOW=$(date +%u)
if [ "$DOW" -gt 5 ]; then
    echo "[$(date '+%F %T')] 周末，跳过" >> "$LOG"
    exit 0
fi

{
    echo ""
    echo "===== $(date '+%F %T') ====="
    cd "$DIR" && "$PY" -m etf_tracker daily
} >> "$LOG" 2>&1

echo "[$(date '+%F %T')] 退出码 $?" >> "$LOG"
