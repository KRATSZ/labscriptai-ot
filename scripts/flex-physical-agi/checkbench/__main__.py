"""Run at project root with PYTHONPATH=scripts/flex-physical-agi."""
import argparse
import json
from pathlib import Path
import sys

from . import DEFAULT_OUT, digest
from .freeze import SEED, freeze


def main(argv=None, *, live_factory=None, ask=None):
    parser = argparse.ArgumentParser(description="WetLab-CheckBench v1 离线优先")
    commands = parser.add_subparsers(dest="cmd", required=True)
    read = commands.add_parser("preflight", help="只读检查六项状态与三路相机，永不授权动作")
    read.add_argument("--out", type=Path, help="保存原始回执和三张 JPEG 的新目录")
    for name in ("freeze", "run", "replay"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("--root", "--out", type=Path, default=DEFAULT_OUT)
        if name in ("freeze", "run"):
            sub.add_argument("--mode", choices=("sim", "live"), default="sim")
        if name == "freeze":
            sub.add_argument("--seed", type=int, default=SEED)
        elif name == "run":
            sub.add_argument("--smoke", action="store_true")
            sub.add_argument("--live-armed", action="store_true", help="仅武装本局，仍需操作员二次确认")
        else:
            sub.add_argument("--pin", help="外部保留的冻结摘要")
    options = parser.parse_args(argv)
    try:
        if options.cmd == "preflight":
            from .transport import inspect_site, publish_preflight, summary
            report, frames = inspect_site()
            if options.out is not None:
                publish_preflight(options.out, report, frames)
            result = summary(report)
        elif options.cmd == "freeze":
            result = dict(pin=freeze(options.root, options.seed, options.mode),
                          freeze_id=digest((options.root / "freeze.jsonl").read_bytes()),
                          root=str(options.root), seed=options.seed, mode=options.mode)
        elif options.cmd == "run":
            if options.live_armed and options.mode != "live":
                raise ValueError("--live-armed 仅适用于 --mode live")
            if options.live_armed and live_factory is None:
                # Bind the read-only verify configuration before its first import.
                import os
                from .site import load_site
                try:
                    serial = load_site()["robot_serial"]
                except (OSError, ValueError, TypeError, KeyError):
                    # Let the ordinary read-only preflight preserve the diagnostic.
                    options.live_armed = False
                else:
                    os.environ.setdefault("FLEX_VERIFY_ROBOT_SERIAL", serial)
            from .runner import run
            prompt = (ask or input) if options.live_armed else None
            result = run(options.root, options.mode, smoke=options.smoke, ask=prompt,
                         live_armed=options.live_armed, live_factory=live_factory)
        else:
            from .replay import replay
            result = replay(options.root, options.pin)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"停止，保留现场证据。{type(exc).__name__} {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
