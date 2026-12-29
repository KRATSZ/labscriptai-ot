#!/bin/zsh
# macOS user entry point. Opens only a file picker and a local HTML report.
set -eu
cd "$(dirname "$0")"
export PYTHONPATH="$PWD/scripts/flex-physical-agi"
export PYTHONDONTWRITEBYTECODE=1
runner="$PWD/.agent-runs/dynamic/py/bin/python"
if ! [[ -x "$runner" ]]; then
    echo '还未安装本地观察环境。请按 docs/flex-dynamic-world.md 的安装说明准备。'
    exit 2
fi
if (( $# )); then
    exec "$runner" -m verify.dynamic "$@"
fi
echo '选择一张机位正确、无遮挡的 1280 × 960 基准图。'
echo '只读取同目录此后新写入的 *-top.jpg。请保持本窗口打开，按 Ctrl+C 结束。'
ref=$(/usr/bin/osascript -e 'POSIX path of (choose file with prompt "选一张 Flex 顶视基准图。开始后只读取同目录新写入的 *-top.jpg。" of type {"public.jpeg","public.png"})') || exit 0
out="$PWD/.agent-runs/dynamic/sessions/$(date +%Y%m%d-%H%M%S)-$$"
exec "$runner" -m verify.dynamic watch --reference "$ref" --inbox "$(dirname "$ref")" --out "$out" --open
