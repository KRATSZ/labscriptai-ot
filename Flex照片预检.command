#!/bin/zsh
# Local, read-only. Opening a folder never starts a capture.
set -eu
here="${0:A:h}"
if (( $# )); then
    folder="${1:A}"
    shift
    auto_open=0
else
    folder=$(/usr/bin/osascript -e 'POSIX path of (choose folder with prompt "选本机照片文件夹。需要同一前缀的 -top.jpg、-front.jpg 和 -side.jpg。")') || exit 0
    auto_open=1
fi
if ! [[ -d "$folder" ]]; then
    echo '找不到照片文件夹。'
    exit 2
fi
args=()
if [[ -f "$folder/profile.json" ]]; then
    args+=(--profile "$folder/profile.json")
elif [[ -f "$here/.agent-runs/multi/profile.json" ]]; then
    args+=(--profile "$here/.agent-runs/multi/profile.json")
fi
"$here/Flex动态观察.command" precheck "$folder" "${args[@]}" "$@"
if (( auto_open )); then
    read -r "?回车关闭窗口。"
fi
