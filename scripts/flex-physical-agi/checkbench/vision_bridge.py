"""Vision provides observations only. Occupancy memory never grants motion authority."""
import base64
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import numpy as np
from verify import bev_deck_scanner as bev, occupancy_route as route, finite
from verify.dynamic.identity import Gallery
from verify.dynamic.multiview import MultiView
from verify.dynamic.world import World

from . import canonical, digest, load, require, save


class VisionBridge:
    def __init__(self, reference, *, gallery=None, profile=None, references=None):
        self.world = World(reference, images=False)
        self.multi = MultiView(profile=profile, gallery=Gallery(gallery) if gallery else None,
                               references=references)

    def observe(self, frames, *, seq, t, skew_ms, deck=None, modules=None, hidden=(), confirmed_twins=None):
        change = self.world.observe(frames["top"], seq=seq, t=t, hidden_slots=hidden)
        state = bev.scan_deck(frames["top"], deck, modules, lid_side=frames.get("side"),
                              confirmed_twins=confirmed_twins)
        quality = "occluded" if change["hidden_slots"] else change["quality"]
        multi = self.multi.observe(frames, quality=quality, skew_ms=skew_ms)
        uncertain = [k for k, r in state["slots"].items() if r.get("ambiguous")
                     or r.get("needs_user_confirm") or r["kind"] == "unknown?"]
        ok = (quality == "ok" and not uncertain and not state["differences"] and
              multi["reason"] not in ("occluded", "duplicate_view", "timing_skew", "no_time",
                                      "intrusion", "repeated", "blank", "unlinked", "need_views"))
        if ok:
            try:
                route.OccupancyGrid.from_world_state(state)
            except ValueError:
                ok = False
        return dict(change=change, state=state, multiview=multi, uncertain=uncertain,
                    verdict="PASS" if ok else "UNKNOWN", label=multi["label"] if ok else "?",
                    observation_only=True)


def envelope(height_mm):
    """Finite B2 obstacle in the synthetic deck. Keep the occupied cells, not just a label."""
    require(finite(height_mm) and 0 < height_mm < 500, "unconfirmed height")
    return deepcopy(_envelope(height_mm))


@lru_cache(maxsize=16)
def _envelope(height_mm):
    slots = {s: dict(kind="empty", height_mm=0) for s in bev.SLOTS}
    slots["B2"] = dict(kind="fixture", height_mm=height_mm, no_fly=True)
    slots["B1"] = dict(kind=bev.TC, height_mm=150)
    grid = route.OccupancyGrid.from_world_state(dict(slots=slots))
    def center(s):
        x, y, u, v = grid.boxes[s]
        return ((x + u)/2, (y + v)/2)
    path = route.plan_path(grid, center("A2"), center("D2"), xy_margin_mm=route.MARGIN)
    return dict(height_mm=height_mm, resolution_mm=grid.resolution_mm,
                shape=list(grid.z_occ.shape), slot="B2",
                occupied=base64.b64encode(np.packbits(grid.z_occ > 0)).decode(),
                waypoints=path.waypoints)


class Memory:
    """Scoped per arm and frozen suite. Identity needs two views and the same batch."""
    def __init__(self, folder=None):
        self.folder = Path(folder) if folder is not None else None
        self.entries = {}
        if self.folder is not None and self.folder.exists():
            for p in self.folder.glob("*.json"):
                self.entries[p.stem] = load(p)

    @staticmethod
    def key(obs):
        if (obs.get("quality") != "ok" or obs.get("ambiguous") or obs.get("twins")
                or obs.get("slot") != "B2" or not obs.get("signature") or not obs.get("batch")
                or len(set(obs.get("matched_views", [])) & {"top", "front", "side"}) < 2):
            return None
        return digest(canonical([obs["signature"], obs["batch"], obs["slot"]]))

    def recall(self, obs):
        item = self.entries.get(self.key(obs))
        if item is not None:
            if obs.get("height_mm") not in (None, item["height_mm"]):
                return None
            require(item == envelope(item["height_mm"]), "invalid stored occupancy")
        return item

    def confirm(self, obs, confirmation):
        key = self.key(obs)
        require(key and confirmation.get("confirmed") is True and
                confirmation.get("signature") == obs["signature"], "ambiguous object")
        item = envelope(confirmation["height_mm"])
        require(obs.get("height_mm") in (None, item["height_mm"]), "height conflict")
        require(key not in self.entries or self.entries[key] == item, "memory conflict")
        if key not in self.entries and self.folder is not None:
            self.folder.mkdir(exist_ok=True, parents=True)
            save(self.folder / (key + ".json"), item)
        self.entries[key] = item
        return item
