"""Fixed camera observations only. No robot or command inputs to the classifiers."""

import time
from functools import lru_cache

import cv2 as cv
import numpy as np


def _ms(t):
    return round((time.perf_counter_ns() - t) / 1e6, 4)


def _feature(gray, view):
    top = view == "top"
    if gray.dtype != np.uint8 or gray.shape != ((960, 1280) if top else (720, 1280)):
        raise ValueError("wrong camera geometry")
    # Includes hinge, central cover and block. Side also sees the raised lid.
    patch = gray[180:540, 280:520] if top else gray[100:380, 720:980]
    return cv.resize(patch, (24, 32), interpolation=cv.INTER_AREA)


def fit_lid(opened, closed, run_id):
    """Each input is (top, side). Never update templates on holdout frames."""
    templates = {}
    for i, view in enumerate(("top", "side")):
        a, b = _feature(opened[i], view), _feature(closed[i], view)
        if cv.absdiff(a, b).mean() < (18 if i == 0 else 8):
            raise ValueError("no clear lid transition")
        templates[view] = dict(open=a.tolist(), closed=b.tolist())
    return dict(
        run_id=run_id,
        fit=["open_lid-01", "close_lid-01"],
        version=1,
        max_mae=15,
        max_tile_delta=60,
        min_margin_fraction=0.45,
        templates=templates,
    )


@lru_cache(maxsize=1)
def _profile():
    # The in-memory worker receives the profile from its coordinator.
    from .env_config import SITE, load_calibration
    return load_calibration(SITE, "m2_profile")


def inspect_thermocycler_lid(top_gray, side_gray=None, profile=None):
    t = time.perf_counter_ns()
    states, scores = [], []
    # A mismatched site profile is a configuration error, not an ambiguous frame.
    p = _profile() if profile is None else profile
    try:
        for view, gray in (("top", top_gray), ("side", side_gray)):
            if view == "side" and gray is None:
                continue
            sample = _feature(gray, view)
            refs = {
                k: np.asarray(p["templates"][view][k], np.uint8)
                for k in ("open", "closed")
            }
            separation = cv.absdiff(*refs.values()).mean()
            errors = {k: cv.absdiff(sample, ref) for k, ref in refs.items()}
            state, other = sorted(errors, key=lambda k: errors[k].mean())
            err = errors[state]
            margin = (errors[other].mean() - err.mean()) / max(1.0, separation)
            tiles = cv.resize(err, (12, 16), interpolation=cv.INTER_AREA)
            if (
                separation < 8
                or margin < p["min_margin_fraction"]
                or err.mean() > p["max_mae"]
                or tiles.max() > p["max_tile_delta"]
                or err.max() > 105
            ):
                states.append("unknown")
            else:
                states.append(state)
            scores.append(round(float(max(0, min(1, margin))), 4))
    except (
        AttributeError,
        KeyError,
        ValueError,
        TypeError,
        OSError,
        cv.error,
        OverflowError,
    ):
        states.append("unknown")
    state = states[0] if len(set(states)) == 1 else "unknown"
    return dict(
        state=state,
        occluded=state == "unknown",
        score=min(scores) if state != "unknown" else 0.0,
        vision_ms=_ms(t),
    )


# Approximate plate-plane quadrilaterals for this fixed 1280 x 960 rig only.
# Order TL TR BR BL. Not surveyed or suitable for issuing motion coordinates.
SLOTS = {
    "B2": ((551, 421), (708, 389), (725, 521), (568, 554)),
    "B3": ((732, 384), (886, 351), (904, 481), (748, 513)),
    "C3": ((749, 540), (906, 507), (924, 638), (767, 670)),
}
CORNERS = np.float32([[-64, -43], [64, -43], [64, 43], [-64, 43]])
GRID = np.float32([(9 * (x - 5.5), 9 * (y - 3.5)) for y in range(8) for x in range(12)])


def slot_transform(slot):
    return cv.getPerspectiveTransform(CORNERS, np.float32(SLOTS[slot]))


def _valid(gray):
    return (
        isinstance(gray, np.ndarray)
        and gray.ndim == 2
        and gray.dtype == np.uint8
        and gray.size > 0
    )


def _project(points, h):
    return cv.perspectiveTransform(np.float32(points).reshape(1, -1, 2), h)[0]


def _rack_pose(gray, slot, reference, result):
    """Fixed-rig PE200 appearance relative to the pre-move A2 well plane.

    Extrapolate pitch vectors, not the deck-plane transform. B3 is a distant
    extrapolation: never turn that residual into an absolute seating verdict.
    """
    if not (_valid(reference) and _valid(gray) and reference.shape == gray.shape == (960, 1280)
            and slot in ("A2", "B3")):
        return result()
    axes = np.array([[117.68 / 99, 12.98 / 63], [-26.16 / 99, 100.01 / 63]])
    delta = axes @ ([164, 107] if slot == "B3" else [0, 0])
    x, y, w, h = 561, 265, 111, 73
    template = reference[y:y+h, x:x+w]
    if template.std() < 10:
        return result()
    ox, oy = np.rint([x, y] + delta).astype(int) - 28
    search = gray[oy:oy+h+56, ox:ox+w+56]
    scores = cv.matchTemplate(search, template, cv.TM_CCOEFF_NORMED)
    _, score, _, (u, v) = cv.minMaxLoc(scores)
    if score < .55 or not (0 < u < 56 and 0 < v < 56):
        return result(template_ncc=score)
    # Require the rack body across the entire footprint and agreement of
    # non-periodic tip patterns. The neighbouring plate may be occluded.
    shift = np.float64([ox+u-x, oy+v-y])
    def subpixel(a,b,c):
        return float(.5*(a-c)/(a-2*b+c)) if a-2*b+c < -1e-6 else 0.
    shift += [subpixel(*scores[v, u-1:u+2]), subpixel(*scores[v-1:v+2, u])]
    patch = gray[oy+v:oy+v+h, ox+u:ox+u+w]
    if (patch < 90).mean() < .65:
        return result(template_ncc=score)
    residual = shift - delta
    estimate = np.linalg.solve(axes, residual)
    return result("rack_visible", template_ncc=score, displacement_px=shift.tolist(),
                  predicted_displacement_px=delta.tolist(), offset_px=residual.tolist(),
                  offset_mm=estimate.tolist(), placement_error_mm=float(np.linalg.norm(estimate)),
                  metric_calibrated=False, basis="A2 before-frame template and M3 tip-plane pitch; B3 extrapolated")


def inspect_plate_seat(top_gray, slot, reference_empty_gray=None, homography=None, *, pe200_reference=None):
    """homography maps slot-centred mm (right/down) to input pixels, not the reverse.

    Infer plate pose from a 12 x 8 circular lattice and check the perimeter.
    No inference of plate contents, rack identity or mechanical engagement.
    """
    t = time.perf_counter_ns()

    def result(state="unknown", **pose):
        return dict(
            state=state,
            slot=slot,
            occluded=state == "unknown",
            vision_ms=_ms(t),
            **pose,
        )

    if pe200_reference is not None:
        return _rack_pose(top_gray, slot, pe200_reference, result)
    if not _valid(top_gray) or slot not in SLOTS:
        return result()
    if homography is None and top_gray.shape != (960, 1280):
        return result()
    try:
        h = (
            slot_transform(slot)
            if homography is None
            else np.asarray(homography, float)
        )
        if h.shape != (3, 3) or not np.isfinite(h).all():
            return result()
        rect = np.array([[2, 0, 180], [0, 2, 128], [0, 0, 1.0]]) @ np.linalg.inv(h)
        quad = _project(CORNERS, h)
        if (
            not np.isfinite(quad).all()
            or np.any(quad < 0)
            or np.any(quad >= top_gray.shape[::-1])
            or abs(cv.contourArea(quad)) < 7000
        ):
            return result()
    except (ValueError, TypeError, np.linalg.LinAlgError, cv.error):
        return result()
    patch = cv.warpPerspective(top_gray, rect, (360, 256))
    core = patch[42:214, 52:308]
    if core.std() < 5 or np.mean(core < 4) > 0.12:
        return result()
    if reference_empty_gray is not None:
        if (
            not _valid(reference_empty_gray)
            or reference_empty_gray.shape != top_gray.shape
        ):
            return result()
        ref = cv.warpPerspective(reference_empty_gray, rect, (360, 256))[42:214, 52:308]
        if ref.std() >= 5 and np.mean(cv.absdiff(core, ref) > 28) < 0.015:
            return result("empty")

    # Both dark and light wells are possible. Discard nested duplicate edges.
    binary = cv.threshold(cv.GaussianBlur(patch, (3, 3), 0), 0, 255, cv.THRESH_OTSU)[1]
    contours = cv.findContours(binary, cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)[0]
    points = []
    for c in contours:
        x, y, w, b = cv.boundingRect(c)
        if (
            7 <= w <= 17
            and 7 <= b <= 17
            and 0.73 < w / b < 1.37
            and cv.contourArea(c) > 0.49 * w * b
        ):
            points.append((x + (w - 1) / 2, y + (b - 1) / 2))
    if not 90 <= len(points) <= 250:
        return result()
    pts = (np.float32(points) - [180, 128]) / 2
    # Local point density rejects isolated structures on adjacent slots.
    dist = np.sum((pts[:, None] - pts[None, :]) ** 2, axis=2)
    block = pts[((dist > 7**2) & (dist < 11**2)).sum(axis=1) >= 2]
    if len(block) < 90:
        return result()
    (cx, cy), (w, b), angle = cv.minAreaRect(block.astype(np.float32))
    if w < b:
        w, b, angle = b, w, angle - 90
    if abs(w - 99) > 3 or abs(b - 63) > 3 or abs(angle) > 25:
        return result()
    rot = cv.getRotationMatrix2D((0, 0), -angle, 1)[:, :2]
    grid = GRID @ rot.T + [cx, cy]
    misses = (
        np.min(np.sum((grid[:, None] - block[None, :]) ** 2, axis=2), axis=1) > 1.6**2
    )
    if misses.sum() > 3 or misses.reshape(8, 12).sum(axis=1).max() > 1:
        return result()
    # Require a visible plate rim on all four edges, not just a patch of circles.
    box = CORNERS @ rot.T + [cx, cy]
    if np.any(np.abs(box) > [88, 62]):
        return result()
    rim = cv.warpAffine(
        patch,
        cv.getRotationMatrix2D((180 + 2 * cx, 128 + 2 * cy), angle, 1),
        (360, 256),
    )
    x, y = round(180 + 2 * cx), round(128 + 2 * cy)
    edges = [rim[y - 70 : y + 70, x + i - 5 : x + i + 6] for i in (-128, 128)]
    edges += [rim[y + i - 5 : y + i + 6, x - 105 : x + 105].T for i in (-86, 86)]
    if any(np.median(np.ptp(edge, axis=1)) < 15 for edge in edges):
        return result()
    center, origin = _project([(cx, cy), (0, 0)], h)
    error = float(np.hypot(cx, cy))
    return result(
        "seated" if error <= 2 and abs(angle) <= 2 else "skewed",
        center_px=center.tolist(),
        offset_px=(center - origin).tolist(),
        offset_mm=[cx, cy],
        placement_error_mm=error,
        angle_deg=float(angle),
        wells_visible=int(96 - misses.sum()),
        metric_calibrated=False,
    )


def inspect_surrounding_clear(
    before_gray, current_gray, corridor_boxes, ignore_slots=()
):
    """Compare only visible corridor pixels. All boxes are exclusive xyxy pixels.

    ignore_slots accepts slot names or explicit boxes for verified shadow regions.
    A global blackout, missing area, or excessive scene change is inconclusive.
    """
    t = time.perf_counter_ns()

    def result(clear=None, regions=()):
        return dict(surrounding_clear=clear, hotspots=list(regions), vision_ms=_ms(t))

    if not (
        _valid(before_gray)
        and _valid(current_gray)
        and before_gray.shape == current_gray.shape
    ):
        return result()
    height, width = current_gray.shape
    boxes, ignores = [], []
    try:
        for regions, out in ((corridor_boxes, boxes), (ignore_slots, ignores)):
            for item in regions:
                if isinstance(item, str):
                    if item not in SLOTS or (height, width) != (960, 1280):
                        return result()
                    out.append(np.int32(SLOTS[item]))
                else:
                    a, b, c, d = item
                    if not (0 <= a < c <= width and 0 <= b < d <= height):
                        return result()
                    out.append(
                        np.int32([[a, b], [c - 1, b], [c - 1, d - 1], [a, d - 1]])
                    )
        if not boxes:
            return result()
    except (TypeError, ValueError, OverflowError):
        return result()
    x, y, w, h = cv.boundingRect(np.vstack(boxes))
    mask = np.zeros((h, w), np.uint8)
    for polygons, color in ((boxes, 255), (ignores, 0)):
        for poly in polygons:
            cv.fillConvexPoly(mask, poly - np.int32([x, y]), color)
    visible = cv.countNonZero(mask)
    if visible < 100:
        return result()
    a, b = [img[y : y + h, x : x + w] for img in (before_gray, current_gray)]
    if any(not 7 < cv.mean(v, mask)[0] < 249 for v in (a, b)):
        return result()
    delta = cv.bitwise_and(
        cv.threshold(cv.absdiff(a, b), 36, 255, cv.THRESH_BINARY)[1], mask
    )
    if cv.countNonZero(delta) > visible * 0.55:
        return result()
    blobs = cv.morphologyEx(delta, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
    regions = []
    for contour in cv.findContours(blobs, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]:
        if cv.contourArea(contour) >= 24:
            i, j, r, s = cv.boundingRect(contour)
            regions.append([x + i, y + j, x + i + r, y + j + s])
    return result(not regions, regions)


class Sweep:
    """One transfer, fed by every decoded top frame. Latch faults and gaps."""

    def __init__(self, before, stamp, boxes, ignore):
        self.before, self.last, self.boxes, self.ignore = before, stamp, boxes, ignore
        self.clear = True
        self.count = 0
        self.hotspots = []
        self.max_ms = 0.0

    def observe(self, stamp, image):
        if stamp <= self.last:
            return
        if stamp - self.last > 100 and self.clear is True:
            self.clear = None
        row = inspect_surrounding_clear(self.before, image, self.boxes, self.ignore)
        self.count += 1
        self.last = stamp
        self.max_ms = max(self.max_ms, row["vision_ms"])
        if row["surrounding_clear"] is False:
            self.clear = False
            if not self.hotspots:
                self.hotspots = row["hotspots"][:16]
        elif row["surrounding_clear"] is None and self.clear is True:
            self.clear = None
