"""Offline JSON CLI. Run as python -m verify or python scripts/flex-physical-agi/verify."""

import argparse
import json
from pathlib import Path
import sys

if __package__ != "verify":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify import list_cards
from verify.judge import evaluate
from verify.ledger import compute_metrics


def main(argv=None):
    parser = argparse.ArgumentParser(description="Flex 离线动作核验")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("cards")
    judge = commands.add_parser("judge")
    judge.add_argument("--card", required=True)
    judge.add_argument("--obs", required=True, type=Path)
    judge.add_argument("--profile", type=Path)
    judge.add_argument("--now-ms", type=int)
    metrics = commands.add_parser("ledger-metrics")
    metrics.add_argument("--ledger", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "cards":
            data = list_cards()
        elif args.command == "judge":
            observation = json.loads(args.obs.read_text(encoding="utf-8"))
            profile = json.loads(args.profile.read_text(encoding="utf-8")) if args.profile else None
            data = evaluate(args.card, observation, profile, args.now_ms).to_dict()
        else:
            data = compute_metrics(args.ledger)
        print(json.dumps(data, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
