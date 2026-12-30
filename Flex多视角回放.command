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
out="$here/.agent-runs/dynamic/sessions/multi-$(date +%Y%m%d-%H%M%S)-$$"
replay_args=()
if [[ -f "$folder/profile.json" ]]; then
    replay_args+=(--profile "$folder/profile.json")
elif [[ -f "$here/.agent-runs/multi/profile.json" ]]; then
    echo '尝试用本机保存的旧机位标定。对不上就保留未知。'
    replay_args+=(--profile "$here/.agent-runs/multi/profile.json")
else
    echo '文件夹没有 profile.json，可能无法估高。'
fi
if [[ -d "$folder/gallery" ]]; then
    replay_args+=(--gallery "$folder/gallery")
fi
if [[ -f "$folder/background/ref-top.jpg" ]]; then
    replay_args+=(--shape-reference "$folder/background/ref-top.jpg")
fi
if (( auto_open )) && [[ -x "$here/.agent-runs/generalize/mlx/bin/python" && -f "$here/.agent-runs/generalize/model/model.safetensors" ]]; then
    echo '已启用本机视觉模型。只对当前画面提建议，不上传图片。'
    replay_args+=(--vision-model "$here/.agent-runs/generalize/model")
fi
echo '正在按文件名回放。只读取本机文件，长录像需要几分钟。'
"$here/Flex动态观察.command" replay --multiview --out "$out" "${replay_args[@]}" "$@" "$folder"
if (( auto_open )); then
    /usr/bin/open "$out/index.html"
fi
