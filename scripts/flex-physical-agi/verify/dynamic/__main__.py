"""Run a synthetic example, a local archive replay or a passive file inbox."""

import argparse
import sys
from pathlib import Path

import cv2 as cv
import numpy as np

from .feed import Report, replay, watch
from .world import SLOT_BOXES, World


def demo(out):
    """A standalone visual check, independent of the scoring benchmark."""
    y, x = np.indices((814, 912))
    bg = np.repeat((43 + x // 50 + y // 86).astype(np.uint8)[..., None], 3, axis=2)
    for i, j, w, h in SLOT_BOXES.values():
        cv.rectangle(bg, (i, j), (i+w-1, j+h-1), (98, 92, 82), -1)
        cv.rectangle(bg, (i+6, j+6), (i+w-7, j+h-7), (74, 70, 63), -1)
    world = World(bg, space="bev", source="synthetic")
    report = Report(out)
    # A small striped object appears, moves across a seam, is hidden and leaves.
    positions = [None, (88, 260), (88, 260), (88, 260), (227, 260),
                 (383, 260), (383, 260), "cover", "cover", (383, 260),
                 (383, 260), (383, 469), (383, 469), None, None, None, None]
    for i, pos in enumerate(positions):
        image = bg.copy()
        if pos == "cover":
            cv.rectangle(image, (0, 80), (850, 615), (183, 181, 178), -1)
        elif pos:
            a, b = pos
            cv.rectangle(image, (a, b), (a+135, b+84), (28, 124, 239), -1)
            for k in range(4):
                cv.line(image, (a+24*k+12, b+14), (a+24*k+38, b+70), (164, 222, 255), 6, cv.LINE_AA)
        report.add(world.observe(image, seq=i, t=i * 0.65))
    report.publish()
    return report


def main(argv=None):
    cv.setNumThreads(min(2, cv.getNumThreads()))
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "precheck":
        from .photo_check import main as precheck
        return precheck(argv[1:])
    parser = argparse.ArgumentParser(description="Flex 桌面观察器 · 仅读取本地图片")
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode, help_text in (("demo", "合成演示"), ("replay", "按输入顺序回放照片"), ("watch", "仅观察新到的本地文件")):
        p = sub.add_parser(mode, help=help_text)
        p.add_argument("--out", type=Path, required=True, help="新的输出目录")
        if mode != "demo":
            p.add_argument("--multiview", action="store_true", help="按同名配对顶视、正视及侧视图")
            p.add_argument("--profile", type=Path, help="历史机位标定 JSON，自动启用多视角")
            p.add_argument("--gallery", type=Path, help="按物体名分文件夹的多角度特写库")
            p.add_argument("--shape-reference", type=Path, help="测单件新增物体外形，给出空背景同组的顶视图")
            p.add_argument("--reference", type=Path, required=mode == "watch", help="基准图，回放时默认用第一张")
        if mode == "replay":
            p.add_argument("--vision-model", type=Path, help="本地 MLX 模型目录，按多视角目标框独立猜测类别")
            p.add_argument("frames", nargs="+", type=Path, help="按时间先后排列的顶视图文件")
            p.add_argument("--archive-corners", nargs=8, type=float, metavar="PX",
                           help="旧机位专用，台面左上起顺时针四角像素，只复核成对轮廓变化")
            p.add_argument("--interval", type=float, default=1.0, help="回放帧距，单位秒")
        if mode == "watch":
            p.add_argument("--open", action="store_true", dest="open_page", help="在本机浏览器打开报告")
            p.add_argument("--inbox", type=Path, required=True)
            p.add_argument("--pattern", default="*-top.jpg")
            p.add_argument("--stale-after", type=float, default=8.0)
            p.add_argument("--duration", type=float, help="最多观察多少秒，默认按 Ctrl+C 结束")
    args = vars(parser.parse_args(argv))
    mode = args.pop("mode")
    try:
        if mode != "demo":
            options = {key: args.pop(key) for key in ("profile", "gallery", "shape_reference")}
            options["vision_model"] = args.pop("vision_model", None)
            if args.pop("multiview") or any(options.values()):
                from .paired_feed import PairedFeed
                args["paired"] = PairedFeed(**options)
        if mode == "demo":
            result = demo(**args)
        elif mode == "replay":
            frames = args.pop("frames")
            if len(frames) == 1 and frames[0].is_dir():
                frames = sorted(frames[0].glob("*-top.jpg"))
                if not frames:
                    raise ValueError("所选文件夹里没有 *-top.jpg")
            result = replay(frames, **args)
        else:
            result = watch(**args)
    except (ValueError, OSError, cv.error) as exc:
        print(f"无法完成观察。{exc}", file=sys.stderr)
        return 2
    print((result.out / "index.html").resolve())
    if mode != "watch" and not any(f["quality"] == "ok" for f in result.frames):
        print("没有可用帧，请检查图像尺寸、基准图和机位。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
