"""Two-tier Flex geometry in mm. No camera, robot, model service or network I/O.

LabscriptAI Research Citation License v1.0. Gao, Yuan et al. Autonomous
Liquid-handling Robotics Scripting for Accessible and Responsible Protein
Engineering. bioRxiv (2025), DOI 10.1101/2025.09.30.679666.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from importlib import import_module
import json
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[3]
CAD = ROOT / "automation/flex3d/cad/flex"
DECK = json.loads((CAD / "deck/ot3_standard.json").read_text())
AREAS = {a["id"]: a for a in DECK["locations"]["addressableAreas"]}
SLOTS = {a["id"].removeprefix("cutout"): a["position"] for a in DECK["locations"]["cutouts"]
         if re.fullmatch(r"cutout[A-D][1-3]", a["id"])}
PE50 = "pe_50a_1_ts_96_tiprack_50ul"
BLUE = "opentrons_flex_96_tiprack_1000ul"
YELLOW = "opentrons_flex_96_tiprack_200ul"
PLATE = "corning_96_wellplate_360ul_flat"
TUBES = "opentrons_24_aluminumblock_nest_1.5ml_snapcap"
PCR = "opentrons_96_wellplate_200ul_pcr_full_skirt"
TC = "thermocyclerModuleV2"
TRASH = "trashBinAdapter"
MODES = ("sim", "live", "replay")
SCHEMA = "flex.physical-agi.learned-labware.v1"


def number(value, field="mm"):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"Invalid {field}")
    return value


def vector(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("Expected XYZ in mm")
    return [number(x) for x in value]


def offset(value):
    if value is None:
        return [0., 0., 0.]
    if isinstance(value, Mapping) and value and set(value) <= set("xyz"):
        value = [value.get(k, 0.) for k in "xyz"]
    xyz = vector(value)
    if max(map(abs, xyz)) > 5:
        raise ValueError("OFFSET_RECHECK_REQUIRED: maximum ±5 mm per axis")
    return xyz


def _key(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Labware name required")
    return re.sub(r"[\s_-]+", "", name.casefold().replace("μ", "u"))


def _grid(kind, version, size, a1, depth, diameter, volume, grip, *, pitch=9., rows=8, cols=12):
    # Lossless regular grids from opentrons_shared_data 9.1.2, schema 2.
    # The twin interpreter need not have the Opentrons SDK installed.
    wells = {chr(65+r) + str(c+1): dict(x=round(a1[0]+pitch*c, 4), y=round(a1[1]-pitch*r, 4),
             z=a1[2], depth=depth, diameter=diameter, totalLiquidVolume=volume)
             for c in range(cols) for r in range(rows)}
    return dict(kind=kind, definition_version=version, size=size, wells=wells, grip_height_mm=grip)


def _standards():
    pe = json.loads((ROOT / f"automation/labware/{PE50}.json").read_text())
    items = {
        PE50: dict(kind="tiprack", size=[pe["dimensions"][k+"Dimension"] for k in "xyz"],
                   grip_height_mm=pe["gripHeightFromLabwareBottom"], wells=pe["wells"],
                   definition_version=pe["version"]),
        BLUE: _grid("tiprack", 1, [127.75, 85.75, 99], [14.38, 74.38, 1.5], 97.5, 5.47, 1000, 23.9),
        YELLOW: _grid("tiprack", 1, [127.75, 85.75, 99], [14.38, 74.38, 1.5], 97.5, 5.59, 200, 23.9),
        PLATE: _grid("plate", 5, [127.76, 85.47, 14.22], [14.37, 74.24, 3.552], 10.668, 6.858, 360, 12.2),
        TUBES: _grid("tubes", 3, [127.75, 85.5, 43.7], [20.75, 68.62, 5.8], 37.9, 9.9, 1500, None,
                     pitch=17.25, rows=4, cols=6),
        # A compatible plate for the TC. A generic flat plate is not a PCR plate.
        PCR: _grid("plate", 4, [127.76, 85.48, 16.], [14.38, 74.24, 1.05], 14.95, 5.5, 200, 10.),
    }
    for name in ("magneticBlockV1", TC, "temperatureModuleV2", "heaterShakerModuleV1"):
        m = json.loads((CAD / f"modules/{name}.json").read_text())
        d = m["dimensions"]
        items[name] = dict(kind="module", size=[d["xDimension"], d["yDimension"], d["bareOverallHeight"]],
                           wells={}, grip_height_mm=None, module=m)
    box = AREAS["movableTrashA3"]["boundingBox"]
    items[TRASH] = dict(kind="trash", size=[box[k+"Dimension"] for k in "xyz"], wells={}, grip_height_mm=None)
    return items


_STANDARDS = _standards()
_ALIASES = {_key(k): k for k in _STANDARDS}
for _model, _names in {
    PE50: ("PE50", "PE-50A-1-TS", "黑架", "PE50黑架", "黑色枪头架"),
    BLUE: ("蓝架", "1000ul", "1000ul蓝架", "Flex 1000ul tiprack"),
    YELLOW: ("黄架", "200ul", "200ul黄架", "Flex 200ul tiprack"),
    PLATE: ("96孔板", "96 well plate", "Corning 96", "Corning 360ul"),
    TUBES: ("24管铝块", "1.5ml离心管架"), PCR: ("PCR板", "PCR plate"),
    TC: ("热循环仪", "thermocycler"), TRASH: ("垃圾桶", "trash"),
}.items():
    _ALIASES.update({_key(n): _model for n in _names})


def _standard(name, slot, delta):
    entry = _STANDARDS[name]
    x, y, z = entry["size"]
    # Project rack envelopes differ from the manufacturer's well definitions.
    # Preserve both. Never lower the collision envelope or rescale well depths.
    height = {BLUE: 100.9, YELLOW: 66.}.get(name, z)
    origin = [a+b for a, b in zip(SLOTS.get(slot, [0]*3), delta)]
    if name == TRASH:
        area = AREAS.get("movableTrash" + (slot or "A3"))
        if not area:
            raise ValueError("Unsupported trash position")
        corner = area["offsetFromCutoutFixture"]
    elif entry["kind"] == "module":
        m = entry["module"]
        transforms = m["slotTransforms"]["ot3_standard"].get(slot, {})
        matrix = transforms.get("cornerOffsetFromSlot")
        corner = [m["cornerOffsetFromSlot"][k] + (matrix[i][3] if matrix else 0)
                  for i, k in enumerate("xyz")]
    else:
        corner = [0., 0., 0.]
    origin = [a+b for a, b in zip(origin, corner)]
    wells = {k: w.copy() for k, w in entry["wells"].items()}
    return dict(tier="tier1_standard", status="inferred", name=name, kind=entry["kind"], slot=slot,
                dimensions_mm=dict(x=x, y=y, z=height), height_mm=height, definition_height_mm=z,
                definition_version=entry.get("definition_version"), collision_height_mm=max(height, z),
                grip_height_mm=entry["grip_height_mm"], origin_mm=origin, offset_mm=delta, wells=wells,
                well_xyz_mm={k: [round(w[axis]+origin[i], 6) for i, axis in enumerate("xyz")]
                             for k, w in wells.items()})


def _geometry(obs):
    """Accept the bottle part of a frame-v1 observation. Never infer an inner bore or a fill."""
    if not isinstance(obs, Mapping) or obs.get("status", "observed") != "observed":
        raise ValueError("OBSERVED_GEOMETRY_REQUIRED")
    mouth = vector(obs.get("mouth_center_mm"))
    diameter = number(obs.get("outer_diameter_mm"))
    profile = obs.get("envelope_profile_mm")
    if mouth[2] <= 0 or diameter <= 0 or not isinstance(profile, list) or len(profile) < 2:
        raise ValueError("MEASURED_ENVELOPE_REQUIRED")
    last = -math.inf
    sections = []
    for p in profile:
        if not isinstance(p, dict) or number(p.get("radius_mm")) <= 0 or number(p.get("z_mm")) <= last:
            raise ValueError("INVALID_ENVELOPE")
        last = p["z_mm"]
        sections.append({k: p[k] for k in ("z_mm", "radius_mm", "source") if k in p})
    if abs(last-mouth[2]) > .01 or sections[-1].get("source") == "inferred_mouth":
        raise ValueError("MOUTH_ENVELOPE_MISMATCH")
    height = number(obs.get("height_mm", mouth[2]-sections[0]["z_mm"]))
    if height <= 0 or abs(height+sections[0]["z_mm"]-mouth[2]) > .01:
        raise ValueError("INVALID_HEIGHT")
    rec = obs.get("reconstruction")
    if rec is not None:
        if not isinstance(rec, dict) or rec.get("third_view_verified") is not True:
            raise ValueError("THIRD_VIEW_UNVERIFIED")
        if "primary_views" in rec or "verification_view" in rec:
            pair, third = rec.get("primary_views"), rec.get("verification_view")
            if (not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]
                    or not third or third in pair):
                raise ValueError("THIRD_VIEW_NOT_INDEPENDENT")
    uncertainty = obs.get("uncertainty_mm")
    if uncertainty is not None:
        uncertainty = {k: number(uncertainty.get(k)) for k in ("xy", "z", "diameter")}
        if min(uncertainty.values()) < 0:
            raise ValueError("INVALID_UNCERTAINTY")
    fields = obs.get("unknown_fields", [])
    if not isinstance(fields, list) or not all(isinstance(k, str) for k in fields):
        raise ValueError("INVALID_UNKNOWN_FIELDS")
    unknown = set(fields)
    if unknown.intersection(("mouth_center_mm", "outer_diameter_mm", "envelope_profile_mm")):
        raise ValueError("UNKNOWN_GEOMETRY")
    result = dict(kind="vessel", status="observed", mouth_center_mm=mouth, height_mm=height,
                  outer_diameter_mm=diameter, envelope_profile_mm=sections, envelope_opacity=.35,
                  uncertainty_mm=uncertainty, reconstruction=deepcopy(rec))
    for k in ("inner_diameter_mm", "liquid_level_mm", "bottom_z_mm", "available_ul"):
        val = obs.get(k)
        result[k] = None if val is None or k in unknown else number(val, k)
        if result[k] is None and k in ("inner_diameter_mm", "liquid_level_mm"):
            unknown.add(k)
    inner = result["inner_diameter_mm"]
    level = result["liquid_level_mm"]
    if inner is not None and not 0 < inner <= diameter:
        raise ValueError("INVALID_INNER_DIAMETER")
    if level is not None and not sections[0]["z_mm"] <= level < mouth[2]:
        raise ValueError("INVALID_LIQUID_LEVEL")
    result.update(unknown_fields=sorted(unknown), change_event=obs.get("change_event", "unknown"),
                  liquid_available=obs.get("liquid_available") is True)
    return result


def _evidence(runs):
    if not isinstance(runs, (list, tuple)) or not runs:
        raise ValueError("VERIFIED_RUNS_REQUIRED")
    records = []
    for r in runs:
        if (not isinstance(r, Mapping) or r.get("source_mode") not in ("sim", "live")
                or r.get("verdict") != "matched"
                or any(r.get(k, True) is not True for k in ("ok", "accepted", "verified"))
                or r.get("anomalies") or r.get("should_stop") or r.get("should_replan")):
            raise ValueError("UNVERIFIED_RUN")
        records.append({k: r[k] for k in ("source_mode", "verdict", "run_id") if k in r})
    return records


class TwoTierLabwareCatalog:
    """Hint is a model/alias or {model, slot, source_mode}. Bare inputs default to sim.

    wells are native bottom coordinates, well_xyz_mm are offset bottom coordinates
    in deck space (slot-local without a slot). Learned shapes never cache a fill.
    A JSON path is optional. Each promotion needs matched sim/live run receipts.
    """

    def __init__(self, catalog_path=None, *, reconstructor=None):
        self.path = Path(catalog_path) if catalog_path is not None else None
        self.reconstructor = reconstructor
        self._learned = {}
        if self.path and self.path.exists():
            data = json.loads(self.path.read_text())
            if data.get("schema") != SCHEMA or not isinstance(data.get("items"), list):
                raise ValueError("INVALID_CATALOG")
            for row in data["items"]:
                self._register(row["name"], row["geometry"], row["verified_runs"])

    def _register(self, name, geometry, runs):
        key = _key(name)
        if not key or key in {"unknown", "未知", "陌生耗材"} or key in _ALIASES or key in self._learned:
            raise ValueError("MODEL_ALREADY_EXISTS")
        g = _geometry(geometry)
        mode = geometry.get("source_mode", "sim")
        if mode not in MODES:
            raise ValueError("SOURCE_MODE_MISMATCH")
        # Localize the learned vessel to the deck plane and slot centre. No
        # hidden previous pose, liquid amount or sensor feedback may survive.
        z0 = g["mouth_center_mm"][2] - g["height_mm"]
        for p in g["envelope_profile_mm"]:
            p["z_mm"] -= z0
        g["mouth_center_mm"] = [64., 43., g["height_mm"]]
        g.update(source_mode=mode, liquid_level_mm=None, liquid_available=False, available_ul=None,
                 change_event="unknown")
        if g["bottom_z_mm"] is not None:
            g["bottom_z_mm"] -= z0
        g["unknown_fields"] = sorted(set(g["unknown_fields"]) | {"liquid_level_mm"})
        self._learned[key] = dict(name=name, geometry=g, verified_runs=_evidence(runs))

    def promote_novel_to_learned(self, name, geometry_obs, verified_runs, catalog_path=None):
        """Atomically commit an independently verified shape. A count is not a receipt."""
        path = self.path if catalog_path is None else Path(catalog_path)
        if path and path != self.path and path.exists():
            raise ValueError("Load the destination catalog before adding records")
        self._register(name, geometry_obs, verified_runs)
        if path:
            tmp = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as stream:
                    tmp = Path(stream.name)
                    json.dump(dict(schema=SCHEMA, items=list(self._learned.values())), stream,
                              ensure_ascii=False, allow_nan=False, indent=2)
                tmp.replace(path)
                self.path = path
            except Exception:
                del self._learned[_key(name)]
                raise
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
        return self.resolve_labware(dict(model=name, source_mode=geometry_obs.get("source_mode", "sim")))

    def resolve_labware(self, vlm_hint, geometry_obs=None, offset_mm=None):
        hint = vlm_hint if isinstance(vlm_hint, Mapping) else {"model": vlm_hint}
        name = hint.get("model") or hint.get("load_name") or hint.get("loadName") or hint.get("name") or "unknown"
        key = _key(name)
        raw = geometry_obs if isinstance(geometry_obs, Mapping) else {}
        mode = hint.get("source_mode", raw.get("source_mode", "sim"))
        slot = hint.get("slot", raw.get("slot"))
        if slot == "unknown":
            slot = None
        if mode not in MODES or raw.get("source_mode", mode) != mode:
            raise ValueError("SOURCE_MODE_MISMATCH")
        if slot is not None and slot not in SLOTS:
            raise ValueError("INVALID_SLOT")
        if raw.get("slot") not in (None, "unknown", slot):
            raise ValueError("SLOT_MISMATCH")
        delta = offset(offset_mm)
        if key in _ALIASES:
            return dict(_standard(_ALIASES[key], slot, delta), source_mode=mode)
        if key in self._learned:
            row = self._learned[key]
            g = deepcopy(row["geometry"])
            shape_mode = g.pop("source_mode")
            shape_reconstruction = g.pop("reconstruction")
            # A new mouth observation can localize a known shape directly. Do not
            # run LoDE again or promote last run's liquid reading into this run.
            current = "mouth_center_mm" in raw
            if current:
                if raw.get("status") != "observed" or slot is None:
                    raise ValueError("CURRENT_POSE_REQUIRED")
                measured = vector(raw["mouth_center_mm"])
                local = offset([m-s-p for m, s, p in zip(measured, SLOTS[slot], g["mouth_center_mm"])])
                if offset_mm is not None and math.dist(delta, local) > .01:
                    raise ValueError("OFFSET_RECHECK_REQUIRED")
                delta = local
            shift = [a+b for a, b in zip(SLOTS.get(slot, [0]*3), delta)]
            g["mouth_center_mm"] = [a+b for a, b in zip(g["mouth_center_mm"], shift)]
            for p in g["envelope_profile_mm"]:
                p["z_mm"] += shift[2]
            if g["bottom_z_mm"] is not None:
                g["bottom_z_mm"] += shift[2]
            if current:
                if "outer_diameter_mm" in raw and abs(number(raw["outer_diameter_mm"])-g["outer_diameter_mm"]) > .01:
                    raise ValueError("LEARNED_SHAPE_MISMATCH")
                for k in ("inner_diameter_mm", "liquid_level_mm", "liquid_available", "bottom_z_mm",
                          "available_ul", "change_event"):
                    if k in raw:
                        g[k] = raw[k]
                g.update(uncertainty_mm=raw.get("uncertainty_mm"), unknown_fields=raw.get("unknown_fields", []))
                g = _geometry(g)
            g.update(status="observed" if current else "inferred", verified_runs=deepcopy(row["verified_runs"]),
                     shape_source_mode=shape_mode, shape_reconstruction=shape_reconstruction)
            return dict(g, tier="tier1_learned", name=row["name"], slot=slot, offset_mm=delta, source_mode=mode)
        if any(delta):
            raise ValueError("NOVEL_REQUIRES_MEASURED_POSE")
        if "images" in raw:
            fit = self.reconstructor
            if fit is None:
                try:
                    module = import_module("scripts.flex-physical-agi.real2sim.lode_bottle_estimator")
                except ModuleNotFoundError as exc:
                    if exc.name not in ("scripts", "scripts.flex-physical-agi"):
                        raise
                    module = import_module("real2sim.lode_bottle_estimator")
                fit = module.estimate_bottle_lode
            geometry_obs = fit(raw["images"], raw["cams"], raw.get("perception", hint))
            if not (geometry_obs.get("reconstruction") or {}).get("third_view_verified"):
                raise ValueError("THIRD_VIEW_UNVERIFIED")
        return dict(_geometry(geometry_obs), tier="tier2_novel_reconstructed", name=name,
                    slot=slot, offset_mm=delta, source_mode=mode)
