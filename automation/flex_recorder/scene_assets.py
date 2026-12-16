"""Prepare a passive Flex deck cutaway without exposing the run or its analysis."""

import hashlib
import json
import re
import shutil
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "flex3d" / "web" / "vendor"


def _load(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def _origins(export):
    """PR #15 reports the center of the top lattice in millimeters."""
    origins = {}
    for command in _load(export / "analysis.json").get("commands", []):
        if command.get("commandType") != "loadLabware":
            continue
        definition = command["result"].get("definition")
        if not definition or not definition.get("wells"):
            continue
        wells = definition["wells"].values()
        origins[definition["parameters"]["loadName"]] = [
            -sum(w[axis] for w in wells) / len(wells) for axis in ("x", "y")
        ] + [-definition["dimensions"]["zDimension"]]
    return origins


def prepare(export: Path, dest: Path) -> None:
    """Stage only render data and the two vendored ES modules under /model/."""
    scene = json.loads((export / "scene.json").read_bytes())
    raw = (export / "view.json").read_bytes()
    source = scene.get("source", {})
    if (
        source.get("view_sha256")
        and hashlib.sha256(raw).hexdigest() != source["view_sha256"]
    ):
        raise ValueError("The Flex view does not match its scene manifest.")
    view = json.loads(raw)
    if (
        view["units"]["length"] != "m"
        or view["coordinate_system"] != "mujoco_world_z_up"
    ):
        raise ValueError("The Flex export must use meters with Z up.")
    catalog = _load(export / "catalog.json")
    parts = _load(export / "parts.json")
    if parts.get("revision") and parts["revision"] != source.get("revision"):
        raise ValueError("Flex accessories and deck must use the same revision.")

    # Explicit allowlist. Never replay the export's example labware positions,
    # dynamic simulation, overhead tools, or shell in the deck view.
    origins = _origins(export)
    entities = {e["body_id"]: e["load_name"] for e in scene["entities"]}
    models, fixed, meshes, textures = {}, [], {}, {}
    for geom in view["geoms"]:
        if geom["group"] or geom["rgba"][3] <= 0.01:
            continue
        body, name = geom["body"], geom["body_name"]
        if body in entities:
            key = entities[body]
            if key not in origins:
                continue
            model = models.setdefault(
                key, {"origin": origins[key], "body": body, "geoms": []}
            )
            if body != model["body"]:
                continue  # Repeated instances share one template.
            swatch = catalog.get("appearance", {}).get(key, {}).get("swatch")
            if swatch and geom["tex"] is None and geom["rgba"][3] == 1:
                geom["rgba"] = [*swatch, 1]
            model["geoms"].append(geom)
        elif name == "chassis" or re.fullmatch(r"mod\d+_detail_(base|lid)", name):
            if name == "chassis" and geom["name"].startswith("rail_"):
                continue  # Overhead rails would occlude the cutaway when orbiting.
            if name == "mod1_detail_lid":
                # The reviewed layout has a closed lid at the exported hinge.
                view["home"][str(body)][3:] = [1, 0, 0, 0, 1, 0, 0, 0, 1]
            fixed.append(geom)
        else:
            continue
        if geom["mesh"] is not None:
            meshes[geom["mesh"]] = view["meshes"][geom["mesh"]]
        if geom["tex"] is not None:
            file = view["textures"][geom["tex"]]["file"]
            if not re.fullmatch(r"[A-Za-z0-9_-]+\.png", file):
                raise ValueError("Invalid Flex texture filename.")
            textures[geom["tex"]] = file

    inventory = parts.get("models", {}) if parts.get("confirmed") is True else {}
    for name, spec in catalog.get("accessories", {}).items():
        if spec["part"] in inventory:
            models[name] = {"origin": spec["origin"], "pieces": inventory[spec["part"]]}
    # Additional fixed references from the PR #15 confirmed layout.
    fixtures = []
    for name, anchor in (
        ("trash", [321.75, 325, 0]),
        ("heaterShakerModuleV1", [64, 43, -49.325]),
    ):
        if name in inventory:
            fixtures.append({"anchor": anchor, "pieces": inventory[name]})

    data = {
        "revision": source.get("revision"),
        "offset": scene["deck"]["corner_offset_mm"],
        "home": {g["body"]: view["home"][str(g["body"])] for g in fixed},
        "fixed": fixed,
        "fixtures": fixtures,
        "models": models,
        "meshes": meshes,
        "textures": textures,
    }
    dest.mkdir(parents=True, exist_ok=True)
    for file in textures.values():
        texture = export / "flex_assets" / file
        if not texture.resolve().is_relative_to(export.resolve() / "flex_assets"):
            raise ValueError("Flex texture is outside its asset directory.")
        shutil.copyfile(texture, dest / file)
    shutil.copyfile(VENDOR / "three.module.js", dest / "three.module.js")
    orbit = (VENDOR / "OrbitControls.js").read_text(encoding="utf-8")
    (dest / "OrbitControls.js").write_text(
        orbit.replace("from 'three'", "from './three.module.js'"), encoding="utf-8"
    )
    (dest / "deck.json").write_text(
        json.dumps(data, separators=(",", ":"), allow_nan=False)
    )
