"""Camera-only Flex scene estimates. No equipment interface or state writes."""

from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

import cv2 as cv
import numpy as np

from deck_alignment import Anchor
from deck_arrays import Arrays
from deck_calibration import VIEWS, Camera, board_hint, corners
from deck_catalog import annotate
from deck_continuity import StationaryContinuity
from deck_depth import Sweep, available_views, rectmap
from deck_evidence import Evidence, changed_surfaces
from deck_fiducial import board_pose
from deck_identity import describe, overlay_boxes, visible_outlines
from deck_instances import static_instances
from deck_proposals import ProposalCache
from deck_rim import RimVerifier
from deck_visibility import Visibility


class Changes:
    """Compare actual reference views, including occupied slots.

    Only slots explicitly surveyed empty may yield a removal. Neither a missing
    camera nor lack of texture is positive evidence of an empty footprint.
    """

    def __init__(self, cams, slots, references, empty):
        self.maps = {}
        self.baseline = {}
        self.empty = set(empty)
        self.valid = {}
        self.memory = {}
        x, y = np.meshgrid(np.arange(-58, 59, 3), np.arange(-37, 38, 3))
        self.names = list(slots)
        for k, c in cams.items():
            centers = np.array(list(slots.values()))[:, :2].T[:, :, None, None]
            u, v = centers
            self.maps[k] = rectmap(c, x + u, y + v, 0)
            self.valid[k] = np.ones(len(self.names), bool)
            uv = self.maps[k][0].reshape(len(slots), -1, 2)
            valid = ((uv >= 3) & (uv < np.array(c.size) - 3)).all(axis=2)
            for i, name in enumerate(slots):
                if not valid[i].all():
                    self.empty.discard(name)
            table = {tag: self.sample(k, views[k]) for tag, views in references.items()}
            self.baseline[k] = np.stack(
                [table[name if name in table else "default"][i] for i, name in enumerate(slots)]
            )

    def sample(self, key, im):
        return cv.remap(im, *self.maps[key], cv.INTER_LINEAR).reshape(len(self.names), -1)

    def compare(self, images, t):
        ratios = np.array(
            [
                (cv.absdiff(self.sample(k, images[k]), self.baseline[k]) > 38).mean(1)
                for k in available_views(images)
            ]
        ).T
        for i, key in enumerate(available_views(images)):
            ratios[~self.valid[key], i] = np.nan
        return self.update(t, ratios)

    def update(self, t, ratios):
        result = {}
        for name, r in zip(self.names, np.asarray(ratios)):
            state = (
                "different"
                if r[0] > 0.14 and np.any(r[1:] > 0.10)
                else ("baseline" if len(r) == len(VIEWS) else "partial")
                if np.all(r < 0.055)
                else "uncertain"
            )
            prev = self.memory.get(name)
            if not prev or not 0 < t - prev["time"] <= 500:
                prev = {"time": t, "phase": "", "since": t, "changed": False}
            if prev["phase"] != state:
                prev.update(phase=state, since=t)
            if t - prev["since"] >= 350:
                if state == "different":
                    prev.update(changed=True)
                if state == "baseline" and prev["changed"]:
                    prev.update(changed=False, returned=t)
            prev["time"] = t
            self.memory[name] = prev
            if state == "different" and prev["changed"]:
                result[name] = "added" if name in self.empty else "changed"
            elif state == "baseline" and t - prev.get("returned", -1e9) < 2000:
                result[name] = "cleared" if name in self.empty else "restored"
            elif state not in ("baseline", "partial") or prev["changed"]:
                result[name] = "uncertain"
        return result


def unambiguous(fits):
    """Leave overlapping height hypotheses to independent depth estimation."""
    return [
        g
        for g in fits
        if not any(
            other is not g
            and np.linalg.norm(np.asarray(other["center"][:2]) - g["center"][:2]) < 58
            for other in fits
        )
    ]


def tracking_states(active, shown, outlines, t):
    """Describe continuity separately from geometry. Missing is not removal."""
    states = []
    visible = {g["id"] for g in shown + outlines}
    for g in shown:
        if g.get("model"):
            continue
        state = "observed"
        if g.get("possible_return"):
            state = "possible_return"
        elif g.get("reacquired"):
            state = "recovered"
        elif g.get("provisional"):
            state = "candidate"
        states.append({"id": g["id"], "state": state, "slot": g["slot"]})
    for g in outlines:
        states.append({"id": g["id"], "state": "outline", "slot": g["slot"]})
    for key, track in active.items():
        if key in visible or track.get("retired") or track.get("model"):
            continue
        if track["seen"] < 3 or not 0 < t - track["time"] <= 4000:
            continue
        states.append(
            {
                "id": key,
                "state": "missing",
                "last_slot": track["slot"],
                "last_depth_age_ms": t - track["time"],
            }
        )
    return states


class Twin:
    def __init__(
        self,
        profile,
        scene,
        references=None,
        empty=(),
        anchors=None,
        catalog=None,
        proposals=None,
        excluded_views=(),
        fixtures=(),
        valid_background=None,
        screen_board=False,
        cache_proposals=False,
    ):
        self.cams = {k: Camera(**profile["cameras"][k]) for k in VIEWS}
        self.catalog = catalog or {}
        self.proposals = proposals
        self.cache = ProposalCache(proposals) if proposals and cache_proposals else None
        self.excluded_views = frozenset(excluded_views)
        if self.excluded_views not in (set(), {"side"}, {"front"}):
            raise ValueError("Only one supporting view may be excluded")
        # Share a single metric projection across all items with the same
        # rack dimensions. A fit is not a model ID.
        sizes = {
            tuple(spec["size"])
            for spec in self.catalog.values()
            if spec.get("volume") and spec["cols"] == 12 and not spec["support_mm"]
        }
        self.rims = [RimVerifier(self.cams, size) for size in sorted(sizes)]
        self.extent = profile["board_mm"]
        self.screen_board = screen_board
        self.board_seen = False
        self.slots = {k: v["center_mm"] for k, v in scene["deck"]["slot_centers"].items()}
        self.anchors = {k: Anchor(v) for k, v in anchors.items()} if anchors else {}
        self.transforms = {}
        reference_raw = references["default"] if references else {}
        if self.anchors and references:
            references = {
                tag: {k: self.anchors[k].apply(im)[0] for k, im in views.items()}
                for tag, views in references.items()
            }
        # Check live drift relative to the reviewed camera shift. Background
        # images above were captured before it. Still fit the full transform
        # from current evidence; never add a constant shift to the observations.
        for k, delta in profile.get("reviewed_shift_px", {}).items():
            shift = np.asarray(delta, float)
            if shift.shape != (2,) or not np.isfinite(shift).all() or np.linalg.norm(shift) > 12:
                raise ValueError("Invalid camera reference shift")
            self.anchors[k].reference_shift = shift
        self.fixtures = set(fixtures)
        self.valid_background = {}
        for k, m in (valid_background or {}).items():
            if (
                m is None
                or k not in self.anchors
                or k not in reference_raw
                or m.shape[::-1] != self.cams[k].size
            ):
                raise ValueError("Invalid background validity mask")
            M = self.anchors[k].estimate(reference_raw[k])
            self.valid_background[k] = cv.warpAffine(m, M, self.cams[k].size) > 254
        self.visibility = Visibility(self.cams, self.slots, references) if references else None
        self.sweep = Sweep(self.cams)
        self.arrays = Arrays(self.cams)
        self.references = references
        self.evidence = Evidence()
        self.continuity = StationaryContinuity(self.cams)
        self.changes = Changes(self.cams, self.slots, references, empty) if references else None
        for k, valid in self.valid_background.items():
            for gate in (self.changes, self.visibility):
                samples = cv.remap(
                    valid.astype("uint8") * 255, *gate.maps[k], cv.INTER_LINEAR
                ).reshape(len(self.slots), -1)
                ok = (samples == 255).all(1)
                gate.valid[k] &= ok
                if gate is self.changes:
                    gate.empty.difference_update(
                        name for name, good in zip(self.slots, ok) if not good
                    )
        self.pool = ThreadPoolExecutor(4)
        self.last = None

    def close(self):
        self.pool.shutdown()
        self.sweep.close()

    def slot(self, c):
        xy = np.asarray(c[:2])
        best = min(self.slots, key=lambda k: np.linalg.norm(xy - self.slots[k][:2]))
        return best if (abs(xy - self.slots[best][:2]) < [82, 53.5]).all() else "跨区"

    def decode(self, k, data):
        im = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
        if im is None or im.shape[::-1] != self.cams[k].size:
            raise ValueError(f"{k} frame format changed")
        if k in self.excluded_views:
            return None
        if not self.anchors:
            return im, im, None
        try:
            return im, *self.anchors[k].apply(im)
        except ValueError:
            # Reject this view only. The top camera and another independent
            # aligned view are still mandatory for every spatial observation.
            if k == "top":
                raise
            return None

    def inspect_top(self, buffer, transform, stamp=None):
        top = cv.imdecode(np.frombuffer(buffer, np.uint8), cv.IMREAD_COLOR)
        if transform is not None:
            top = cv.warpAffine(top, transform, top.shape[:2][::-1])
        if self.cache and stamp is not None:
            return top, self.cache(top, stamp)
        return top, self.proposals(top) if self.proposals else []

    def detect(self, k, raw, M):
        hits = corners(raw)
        if M is None:
            return hits
        return {i: M[:, :2] @ point + M[:, 2] for i, point in hits.items()}

    def observe(self, times, buffers):
        start = perf_counter()
        if (
            set(times) != set(VIEWS)
            or not np.isfinite(list(times.values())).all()
            or np.ptp(list(times.values())) > 50
        ):
            raise ValueError("Missing or unsynchronized views")
        if self.last and any(times[k] <= self.last[k] for k in VIEWS):
            raise ValueError("Capture timestamps must increase")
        frames = dict(zip(VIEWS, self.pool.map(self.decode, VIEWS, [buffers[k] for k in VIEWS])))
        frames = {k: v for k, v in frames.items() if v is not None}
        used = available_views(frames)
        images = {k: v[1] for k, v in frames.items()}
        self.transforms = {k: v[2] for k, v in frames.items()}
        if self.last is None and self.cache:
            self.cache.key = None
        color = (
            self.pool.submit(self.inspect_top, buffers["top"], self.transforms["top"], times["top"])
            if self.catalog or self.proposals or self.references
            else None
        )
        # A single tag in ANY view triggers the original full-resolution search
        # in ALL aligned views. Once found, keep that search through partial cover.
        search = not self.screen_board or (self.last is not None and self.board_seen)
        if not search:
            search = any(self.pool.map(board_hint, [v[0] for v in frames.values()]))
        tasks = (
            {k: self.pool.submit(self.detect, k, v[0], v[2]) for k, v in frames.items()}
            if search
            else {}
        )
        if self.last and times["top"] - self.last["top"] > 500:
            self.arrays.last = []
        fits = [
            self.pool.submit(rim.find, images, 3 * (self.arrays.step % 60)) for rim in self.rims
        ]
        candidates = self.pool.submit(self.arrays.prepare, images)
        cloud = self.sweep.cloud(images)
        hits = {k: f.result() for k, f in tasks.items()}
        board = board_pose(hits, self.cams, self.extent)
        self.board_seen = board is not None
        if board:
            board["slot"] = self.slot(board["center"])
            local = (cloud - board["center"]) @ np.asarray(board["rotation"]).T
            cloud = cloud[~(abs(local) < [*((np.array(self.extent) / 2) + 6), 10]).all(1)]

        def verified_rims():
            # Wait for the other height searches only when the elevated-plane
            # candidates are ready. Always merge in catalog order.
            yield from unambiguous([g for fit in fits for g in fit.result()])

        arrays = self.arrays.find(images, cloud, candidates.result(), verified_rims())
        top, masks = color.result() if color else (None, [])
        if self.catalog:
            annotate(self.catalog, arrays, self.cams["top"], top)
        for g in arrays:
            g["slot"] = self.slot(g["center"])
        t = times["top"]
        changes = self.changes.compare(images, t) if self.changes else {}
        surfaces = []
        if self.references:
            support = []
            for k in used:
                ref = self.references["default"][k]
                if k in self.valid_background:
                    ref = np.where(self.valid_background[k], ref, images[k])
                support.append((self.cams[k], images[k], ref))
            # Search the full measured volume. Slot changes are not prerequisites
            # for finding an object and cannot establish its identity.
            surfaces = changed_surfaces(cloud, support, arrays, board, top, masks)
        if masks:
            occupied = arrays + surfaces + ([board] if board else [])
            stationary = static_instances(cloud, self.cams["top"], top, masks, occupied)
            surfaces.extend(g for g in stationary if self.slot(g["center"]) not in self.fixtures)
            describe(arrays + surfaces, self.cams["top"], top, masks)
        for g in surfaces:
            g["slot"] = self.slot(g["center"])
        if self.last is None:
            self.evidence.active.clear()
            self.continuity.reset()
            if self.visibility:
                self.visibility.last = None
        shown, lost = self.evidence.update(t, arrays + surfaces, changes)
        arrays = [g for g in shown if g["cols"]]
        surfaces = [g for g in shown if not g["cols"]]
        # Keep direct observations and short-lived visual confirmations separate.
        # A continued pose never feeds the detector, association or training data.
        continued = self.continuity.update(
            t, images, arrays, surfaces, board, top_color=top, changes=changes
        )
        outlines = visible_outlines(self.evidence.active, shown, top, masks, t) if masks else []
        reviews = (
            self.visibility.update(images, t, shown + continued + outlines + ([board] if board else []))
            if self.visibility
            else []
        )
        boxes = overlay_boxes(shown + outlines, self.transforms["top"], top.shape) if masks else []
        self.last = dict(times)
        return {
            "views": list(used),
            "outlines": outlines,
            "tracking": tracking_states(self.evidence.active, shown, outlines, t),
            "boxes": boxes,
            "regions": reviews,
            "lost": lost,
            "surfaces": surfaces,
            "time_ms": t,
            "span_ms": max(times.values()) - min(times.values()),
            "board": board,
            "arrays": arrays,
            "continued": continued,
            "changes": changes,
            "tracks": [],
            "events": [],
            "review": True,
            "points_mm": cloud.tolist(),
            "compute_ms": round((perf_counter() - start) * 1000, 1),
        }


class Comparison:
    """Undistorted image and matching pinhole projection, cropped around deck."""

    def __init__(self, cams):
        self.maps = {}
        self.geometry = {}
        w, h = 880, 660
        for k, c in cams.items():
            center = c.R @ np.array([228, 204, 20]) + c.t
            focal = center[2] * 1.35
            px, py = np.array([w / 2, h / 2]) - focal * center[:2] / center[2]
            K = np.array([[focal, 0, px], [0, focal, py], [0, 0, 1]])
            self.maps[k] = cv.initUndistortRectifyMap(c.K, c.dist, None, K, (w, h), cv.CV_16SC2)
            self.geometry[k] = {
                "eye": c.eye.tolist(),
                "R": c.R.tolist(),
                "f": focal,
                "px": px,
                "py": py,
                "width": w,
                "height": h,
            }

    def warp(self, k, image):
        return cv.remap(image, *self.maps[k], cv.INTER_LINEAR)
