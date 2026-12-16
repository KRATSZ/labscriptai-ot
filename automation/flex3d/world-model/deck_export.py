"""Export passive visual assets from an existing Flex analysis and local model checkout."""

import argparse
import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path


def export(model_root, analysis, out):
    model_root = model_root.resolve()
    source = model_root / "automation/flex3d"
    if not (source / "sim/web_player.py").is_file():
        raise ValueError("Expected the root of a Flex model checkout")
    revision = subprocess.check_output(
        ["git", "-C", str(model_root), "rev-parse", "HEAD"], text=True
    ).strip()
    if subprocess.check_output(
        ["git", "-C", str(model_root), "status", "--porcelain", "--", "automation/flex3d"]
    ):
        raise ValueError("Please supply a clean model revision")
    sys.path.insert(0, str(source))
    from sim import web_player

    if not Path(web_player.__file__).resolve().is_relative_to(source):
        raise ValueError("A different version of the model was imported")
    out.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(analysis, out / "analysis.json")
    model = web_player.Model("worldmodel", out / "analysis.json", out)
    try:
        run = model.plan.run
        deck = run.deck
        view = json.loads(model.view_path.read_text())
        bodies = {g["body_name"]: g["body"] for g in view["geoms"]}
        entities = []
        for item in run.labware.values():
            name = next(
                (
                    item.key + suffix
                    for suffix in ("_lw", "_carrier")
                    if item.key + suffix in bodies
                ),
                None,
            )
            if not name:
                raise ValueError(f"Missing visual body for {item.load_name}")
            lw = item.labware
            entities.append(
                {
                    "load_name": item.load_name,
                    "body_name": name,
                    "body_id": bodies[name],
                    "kind": "tip_rack" if lw.is_tiprack else "labware",
                    "size_mm": [lw.x, lw.y, lw.z],
                }
            )
        w, h = deck.slot_size
        slots = {
            key: {"center_mm": [x + w / 2, y + h / 2, z]} for key, (x, y, z) in deck.slots.items()
        }
        scene = {
            "deck": {
                "slot_centers": slots,
                "corner_offset_mm": deck.corner,
                "slot_size_mm": deck.slot_size,
            },
            "entities": entities,
            "source": {
                "revision": revision,
                "view_sha256": sha256(model.view_path.read_bytes()).hexdigest(),
            },
        }
        (out / "scene.json").write_text(json.dumps(scene, indent=2, allow_nan=False))
    finally:
        model.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("model_checkout", "analysis", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    export(args.model_checkout, args.analysis, args.output.resolve())
