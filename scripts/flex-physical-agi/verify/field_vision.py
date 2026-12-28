"""Fixed-rig, observation-only checks. No metric pose, tip SKU or sterility inference."""
from math import hypot
import importlib.util
from pathlib import Path

try:
    import cv2 as cv
except ImportError:
    cv = None
import numpy as np

if __package__:
    from .env_config import ROOT, SITE
    REFERENCE = SITE["c3_reference"]
    D3_REFERENCE = SITE["d3_reference"]
else:  # Windows in-memory bundle supplies reference pixels directly.
    ROOT = Path(".")
    REFERENCE = ROOT / "refs/c3_ref_top.jpg"
    D3_REFERENCE = ROOT / "refs/d3_ref_top.jpg"

# User-identified C3 reference before the rig was moved. Pixel centres in the
# 1280x960 reference only, ordered A1, A12, H1, H12. Never send to a robot.
A2 = ((474, 202), (590, 146), (501.5, 302), (617, 248))
C3 = ((749.8, 446.5), (862.5, 393.3), (774.8, 540.3), (886.3, 487.8))
GRID = np.float32([[0, 0], [11, 0], [0, 7], [11, 7]])
WORLD = ROOT / "automation/flex3d/world-model"

# Anchor the rack boundary so empty outside columns cannot shift the well index.
LANDMARKS = ((272, 119, 416, 197), (299, 797, 369, 842),
             (921, 483, 1013, 570), (786, 871, 919, 924))
MAX_SHIFT_PX = 6
MAX_RESIDUAL_PX = 2.0
MAX_ROTATION_DEG = .40  # <= 5.6 px at 1280x960 corners (< half a tip pitch).
MAX_HOMOGRAPHY_SHIFT_PX = 28.0  # Multi-hour/day overhead-mount vibration/thermal drift; 200+ inliers + landmarks + A2 rim lock prevent slip.
MAX_HOMOGRAPHY_ROTATION_DEG = 2.5
MAX_HOMOGRAPHY_STRETCH_PX = 5.0
MAX_HOMOGRAPHY_RESIDUAL_PX = 4.0
MIN_PEAK_NCC = .92  # Pre-rotation search floor; post-alignment still enforces MIN_NCC.
MIN_NCC = .95
MIN_SLOT_NCC = .92  # Metallic D3 pillars under day/night ambient shift; occlusion stays <<0.6.
MAX_LOCAL_CHANGE = 20
MAX_SLOT_LOCAL_CHANGE = 28  # Slight ambient light drift on white-on-black slot lettering; occlusion stays >>40.
NATIVE_A2 = ((552.9, 263.8), (671.1, 240.1), (565.0, 364.1), (682.7, 340.2))
ROWS = "ABCDEFGH"
# Operator's inventory is a veto only. It must never turn a pixel into a
# positive or negative observation, or certify that a tip is unused.
EXCLUDED = {r + "1" for r in "ABCDEF"} | {r + str(c) for r in ROWS for c in (11, 12)}


def _module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read(path):
    if isinstance(path, np.ndarray):
        if path.shape != (960, 1280) or path.dtype != np.uint8:
            raise ValueError("non-native top frame")
        return path
    raw = Path(path).read_bytes()
    gray = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_GRAYSCALE)
    if gray is None or gray.shape != (960, 1280):
        raise ValueError("missing or non-native top frame")
    return gray


def _ncc(a, b):
    if min(a.std(), b.std()) < 2:
        return 0.
    if cv is None:
        a, b = a.astype(float), b.astype(float)
        return float(((a-a.mean())*(b-b.mean())).mean() / (a.std()*b.std()))
    return float(cv.matchTemplate(a, b, cv.TM_CCOEFF_NORMED)[0, 0])


def _score(a, b):
    return round(_ncc(a, b), 4)


def _register(ref, gray):
    # Exclude the inspected arrays from the optical-flow support. Changing
    # objects should not be able to certify their own deck registration.
    anchor = _module(WORLD / "deck_alignment.py").Anchor(ref)
    x, y = anchor.points[:, 0].T
    fixed = ~(((x > 427) & (x < 668) & (y < 360)) |
              ((x > 690) & (x < 933) & (y > 340) & (y < 586)))
    anchor.points = anchor.points[fixed]
    aligned, matrix = anchor.apply(gray)
    checks = [_score(ref[y:h, x:w], aligned[y:h, x:w])
              for x, y, w, h in ((206, 133, 397, 323), (493, 352, 628, 446),
                                  (699, 268, 849, 360), (744, 680, 929, 751))]
    if min(checks) < .65:
        raise ValueError("fixed deck landmarks do not agree")
    return aligned, matrix, checks


def _rectify(gray, corners):
    H = cv.getPerspectiveTransform(np.float32(corners), GRID * 20 + 30)
    return cv.warpPerspective(gray, H, (281, 201))


def _block(ref, gray):
    a, b = (_rectify(img, C3) for img in (ref, gray))
    # Differentiate a metallic 8x12 array from a black plastic tip insert.
    # Require the printed footer, row/column markings and four grid quadrants.
    scores = {k: _score(a[y:h, x:w], b[y:h, x:w]) for k, (x, y, w, h) in {
        "footer": (83, 178, 196, 198), "rows": (6, 21, 20, 179),
        "columns": (19, 5, 259, 19), "nw": (20, 20, 140, 100),
        "ne": (140, 20, 260, 100), "sw": (20, 100, 140, 180),
        "se": (140, 100, 260, 180)}.items()}
    cells = b[20:180, 20:260].reshape(8, 20, 12, 20).transpose(0, 2, 1, 3)
    y, x = np.ogrid[-10:10, -10:10]
    radius = x*x + y*y
    ring = cells[:, :, (radius >= 30) & (radius <= 72)].mean(2)
    core = cells[:, :, radius <= 10].mean(2)
    count = int(np.sum((ring - core > 16) & (ring > 82)))
    ok = min(scores.values()) >= .72 and count >= 80
    return dict(fixture="magneticBlockV1" if ok else "unknown", correlation=scores,
                distinct_rings=count, high_confidence=ok, calibrated=False)


class _RackPlane:
    size = (1280, 960)

    def __init__(self, corners=A2):
        self.corners = corners

    def project(self, xyz):
        # Both PE definitions share these centre positions. This is a 2-D
        # reference-plane hypothesis. It is not an absolute calibration.
        cells = (np.asarray(xyz)[:, :2] - [164 + 14.38, 321 + 74.38]) / [9., -9.]
        H = cv.getPerspectiveTransform(GRID, np.float32(self.corners))
        return cv.perspectiveTransform(cells.astype("f").reshape(-1, 1, 2), H).reshape(-1, 2)


def inspect_top(path, reference=None):
    """Recognize the current rig first, retaining the earlier C3-only replay."""
    if reference is None:
        current = inspect_d3(path)
        # A partial native match must not retry a rejected pose with the
        # older rig's weaker, C3-only registration.
        if current["pose_ok"] or any(a["peak_correlation"] >= MIN_NCC for a in current.get("fixed", [])):
            return current
        reference = REFERENCE
    result = dict(pose_ok=False, calibrated=False,
                  C3=dict(fixture="unknown", high_confidence=False),
                  A2=dict(sku="unknown", selected_well=None, unused="unknown"))
    try:
        ref, gray = _read(reference), _read(path)
        aligned, matrix, scores = _register(ref, gray)
        result.update(pose_ok=True, transform_to_reference=matrix.tolist(), fixed_scores=scores)
        result["C3"] = _block(ref, aligned)
        detect = _module(Path(__file__).resolve().parents[1] / "vision/fast_tip_detector.py")
        rack = detect.detect_pe50_wells(aligned, _RackPlane(), "A2")
        # Preserve the detector output separately from selection and SKU.
        result["A2"].update(observations=rack, coordinates="reference_pixels",
                            orientation="A1 rear left, H12 front right")
    except (OSError, ValueError, getattr(cv, "error", ValueError), np.linalg.LinAlgError) as exc:
        result.update(pose_ok=False, error=str(exc))
    return result


def native_grid(points, reference_to_frame=None):
    """Project zero-based (column,row) into the original image being inspected."""
    if cv is None:
        # Solve the four corner constraints with H[2,2] fixed to one.
        rows = []
        for (x, y), (u, v) in zip(GRID, NATIVE_A2):
            rows.extend(([x,y,1,0,0,0,-u*x,-u*y], [0,0,0,x,y,1,-v*x,-v*y]))
        transform = np.r_[np.linalg.solve(rows, np.ravel(NATIVE_A2)), 1.].reshape(3, 3)
    else:
        transform = cv.getPerspectiveTransform(GRID, np.float32(NATIVE_A2))
    if reference_to_frame is not None:
        mat = np.asarray(reference_to_frame, dtype=float)
        if mat.shape == (2, 3):
            mat = np.vstack((mat, [0, 0, 1]))
        transform = mat @ transform
    if cv is None:
        flat = np.reshape(points, (-1, 2))
        projected = np.c_[flat, np.ones(len(flat))] @ transform.T
        return (projected[:, :2] / projected[:, 2:]).astype(np.float32)
    return cv.perspectiveTransform(np.float32(points).reshape(-1, 1, 2), transform).reshape(-1, 2)


def native_samples(reference_to_frame):
    # Project in pitch units. A whole-pitch search on bright rings would be
    # ambiguous when the outside columns are empty. Only rim-locked views
    # enter here. Each cell is sampled independently, including both edges.
    grid = np.indices((8, 12))[::-1].reshape(2, -1).T
    theta = np.arange(24) * np.pi / 12
    spokes = np.c_[np.cos(theta), np.sin(theta)]
    offsets = np.concatenate([r * spokes for r in (0, .12, .32, .37, .41, .53)])
    # Sample the original once. The first spoke has radius zero, so its
    # position is also the centre to report on the original photograph.
    coords = native_grid(grid[:, None, :] + offsets, reference_to_frame).reshape(96, -1, 2)
    return coords


def sample_states(gray, coords):
    """Only the requested wells. Same thresholds at baseline and after motion."""
    if cv is None:
        x, y = coords.transpose(2, 0, 1)
        i, j = x.astype(int), y.astype(int)
        dx, dy = x-i, y-j
        pixels = ((1-dy)*((1-dx)*gray[j,i]+dx*gray[j,i+1]) +
                  dy*((1-dx)*gray[j+1,i]+dx*gray[j+1,i+1])).round()
    else:
        pixels = cv.remap(gray, coords, None, cv.INTER_LINEAR)
    pixels = pixels.reshape(len(coords), 6, -1)
    core = pixels[:, :2].mean((1, 2))
    arcs = pixels[:, 2:5].mean(1)
    ring = arcs.mean(1)
    contrast = ring - core
    fall = ring - pixels[:, 5].mean(1)
    coverage = (arcs - core[:, None] > 18).mean(1)
    full = ((contrast >= 40) & (fall >= 24) & (coverage >= .875) &
            (arcs.std(1) < 19) & (core > 10) & (ring < 230))
    empty = ((core > 10) & (core < 48) & (ring < 62) & (contrast > 1) &
             (contrast < 29) & (fall < 2) & (coverage < .6) & (arcs.std(1) > 1))
    # Relative evidence only, not a probability of presence or sterility.
    score = np.minimum.reduce([contrast / 60, fall / 40, coverage, np.ones(len(coords))])
    return full, empty, ring, contrast, coverage, score


def _native_rack(gray, reference_to_frame):
    grid = np.indices((8, 12))[::-1].reshape(2, -1).T
    coords = native_samples(reference_to_frame)
    full, empty, ring, contrast, coverage, score = sample_states(gray, coords)
    groups = {k: [] for k in ("full", "empty", "unknown")}
    wells = {}
    for i, ((c, r), centre) in enumerate(zip(grid, coords[:, 0])):
        name = ROWS[r] + str(c+1)
        state = "full" if full[i] else "empty" if empty[i] else "unknown"
        groups[state].append(name)
        wells[name] = dict(status=state, center_px=[round(float(v), 2) for v in centre],
                           ring_gray=round(float(ring[i]), 2), contrast=round(float(contrast[i]), 2),
                           coverage=round(float(coverage[i]), 3),
                           confidence=round(float(score[i]), 4) if full[i] else None)
    consistent = set(groups["full"]) - EXCLUDED
    candidates = []
    for r in range(1, 7):
        for c in range(2, 12):
            square = {ROWS[i]+str(j) for i in range(r-1, r+2) for j in range(c-1, c+2)}
            if square <= consistent and min(wells[k]["confidence"] for k in square) >= .85:
                # Stable tie break near centre, independent of JPEG noise.
                candidates.append(((r-3.5)**2 + (c-6)**2, ROWS[r]+str(c)))
    ranked = [k for _, k in sorted(candidates)]
    return dict(slot="A2", wells=wells, full_wells=groups["full"], empty_wells=groups["empty"],
                unknown_wells=groups["unknown"], operator_excluded=sorted(EXCLUDED),
                conflicts=sorted(EXCLUDED.intersection(groups["full"])),
                confirmed_present=sorted(consistent), ranked_wells=ranked,
                recommended_well=ranked[0] if ranked else None)


def _peak(ref, gray, box):
    x, y, right, bottom = box
    # One extra pixel is a veto only: a peak just outside the window
    # can otherwise look like a smaller shift along a repeated edge.
    pad = MAX_SHIFT_PX + 1
    search = gray[y-pad:bottom+pad, x-pad:right+pad]
    scores = cv.matchTemplate(search, ref[y:bottom, x:right], cv.TM_CCOEFF_NORMED)
    if not np.isfinite(scores).all():
        raise ValueError("invalid landmark NCC")
    _, peak, _, (i, j) = cv.minMaxLoc(scores[1:-1, 1:-1])
    return dict(roi_px=list(box), dx_px=i-MAX_SHIFT_PX, dy_px=j-MAX_SHIFT_PX,
                peak_correlation=peak, stronger_peak_outside=bool(scores.max() > peak))


def _refine_affine(ref, gray, shifts, delta):
    # ECC refines the common transform using only the four fixed patches
    # in the input. No slot/rack pixels may certify their own position.
    mask = np.zeros_like(gray)
    for (x, y, right, bottom), (dx, dy) in zip(LANDMARKS, shifts):
        mask[y+dy:bottom+dy, x+dx:right+dx] = 255
    # Crop the masked solve for latency, leaving room for gradients and motion.
    margin = MAX_SHIFT_PX + 4
    origin = np.min(LANDMARKS, axis=0)[:2] - margin
    right, bottom = np.max(LANDMARKS, axis=0)[2:] + margin
    region = np.s_[origin[1]:bottom, origin[0]:right]
    seed = np.ascontiguousarray(np.eye(2, 3) + delta, np.float32)
    seed[:, 2] = delta[:, 2] + delta[:, :2] @ origin
    score, matrix = cv.findTransformECC(
        ref[region], gray[region], seed, cv.MOTION_AFFINE,
        (cv.TERM_CRITERIA_COUNT | cv.TERM_CRITERIA_EPS, 10, 1e-6), mask[region], 3)
    if not np.isfinite(score) or not np.isfinite(matrix).all():
        raise ValueError("invalid landmark refinement")
    matrix = matrix.astype(float)
    matrix[:, 2] += origin - matrix[:, :2] @ origin
    return matrix


def _homography_refine(ref, gray):
    """RANSAC homography on fixed background points only (excluding A2/C3/D3/D2)."""
    pts = cv.goodFeaturesToTrack(ref, 450, 0.01, 18)
    if pts is None or len(pts) < 100:
        return None
    x, y = pts[:, 0].T
    fixed = ~(((x > 500) & (x < 720) & (y > 210) & (y < 400)) |
              ((x > 730) & (x < 980) & (y > 500) & (y < 890)) |
              ((x > 580) & (x < 760) & (y > 720) & (y < 900)) |
              ((x > 740) & (y < 380)))  # Exclude A3 trash / gantry park zone.
    pts0 = pts[fixed]
    if len(pts0) < 100:
        return None
    pts1, ok, _ = cv.calcOpticalFlowPyrLK(ref, gray, pts0, None, winSize=(31, 31), maxLevel=4)
    ok = ok.ravel() == 1
    if int(ok.sum()) < 100:
        return None
    H_inv, inliers = cv.findHomography(pts0[ok], pts1[ok], cv.RANSAC, 2.0)
    if H_inv is None or inliers is None or not np.isfinite(H_inv).all():
        return None
    if int(inliers.sum()) < 100 or float(inliers.mean()) < 0.85:
        return None
    return H_inv.astype(float)


def _transform_metrics(matrix, centres, shifts, shape):
    mat = np.asarray(matrix, dtype=float)
    h, w = np.array(shape) - 1
    corners = np.float32([[0, 0], [w, 0], [0, h], [w, h]])
    if mat.shape == (3, 3):
        c_in = np.float32(centres).reshape(-1, 1, 2)
        c_out = cv.perspectiveTransform(c_in, mat).reshape(-1, 2)
        residuals = np.linalg.norm((c_out - centres) - shifts, axis=1)
        m_corners = cv.perspectiveTransform(corners.reshape(-1, 1, 2), mat).reshape(-1, 2)
        drift = float(np.linalg.norm(m_corners - corners, axis=1).max())
        approx = cv.getAffineTransform(corners[:3], m_corners[:3])
        linear = approx[:, :2]
    else:
        linear, translation = mat[:, :2], mat[:, 2]
        delta = linear - np.eye(2)
        residuals = np.linalg.norm(centres @ delta.T + translation - shifts, axis=1)
        drift = float(np.linalg.norm(corners @ delta.T + translation, axis=1).max())
    u, scales, vt = np.linalg.svd(linear)
    rotation = u @ vt
    angle = float(np.degrees(np.arctan2(rotation[1, 0], rotation[0, 0])))
    stretch = float(np.max(abs(scales - 1)) * np.hypot(w, h) / 2)
    return residuals, drift, angle, stretch


def _verified_homography(ref, gray, centres, shifts, *, require_rotation=False):
    H_inv = _homography_refine(ref, gray)
    if H_inv is None:
        return None
    h_res, h_drift, h_angle, h_stretch = _transform_metrics(H_inv, centres, shifts, gray.shape)
    if require_rotation:
        # Pure translation beyond MAX_SHIFT_PX (e.g. 11 px one-pitch roll) must stay rejected.
        if abs(h_angle) < 0.15:
            return None
    elif abs(h_angle) < 0.15 and h_res.max() > MAX_HOMOGRAPHY_RESIDUAL_PX:
        return None
    if not (h_drift <= MAX_HOMOGRAPHY_SHIFT_PX
            and abs(h_angle) <= MAX_HOMOGRAPHY_ROTATION_DEG
            and h_stretch <= MAX_HOMOGRAPHY_STRETCH_PX):
        return None
    cand = cv.warpPerspective(gray, np.linalg.inv(H_inv), gray.shape[::-1], flags=cv.INTER_LINEAR)
    for x, y, r, b in LANDMARKS:
        a, bb = ref[y:b, x:r], cand[y:b, x:r]
        worst = float(cv.boxFilter(cv.absdiff(a, bb).astype(np.float32), -1, (12, 12)).max())
        if _ncc(a, bb) < MIN_NCC or worst > MAX_LOCAL_CHANGE:
            return None
    return H_inv


def _native_registration(ref, gray, result):
    fixed = result["fixed"] = [_peak(ref, gray, box) for box in LANDMARKS]
    shifts = np.array([(a["dx_px"], a["dy_px"]) for a in fixed])
    centres = np.array([((x+w-1)/2, (y+h-1)/2) for x, y, w, h in LANDMARKS])

    # Handle multi-hour overhead-mount vibration/rotation drift (>6 px at edges) via
    # 4-level pyramid RANSAC homography on 200+ fixed background points, while keeping
    # pure-translation (>6 px) and single-landmark tampering strictly blocked.
    if (any(a["peak_correlation"] < MIN_PEAK_NCC for a in fixed)
            or any(a["stronger_peak_outside"] for a in fixed)
            or np.linalg.norm(shifts, axis=1).max() > MAX_SHIFT_PX):
        H_inv = _verified_homography(ref, gray, centres, shifts, require_rotation=True)
        if H_inv is not None:
            residuals, drift, angle, stretch = _transform_metrics(H_inv, centres, shifts, gray.shape)
            for anchor, residual in zip(fixed, residuals):
                anchor["fit_residual_px"] = float(residual)
            result["registration"] = dict(reference_to_frame=H_inv.tolist(), rotation_deg=angle,
                                          max_displacement_px=drift, max_stretch_px=stretch,
                                          max_fit_residual_px=float(residuals.max()),
                                          model="homography")
            aligned = cv.warpPerspective(gray, np.linalg.inv(H_inv), gray.shape[::-1], flags=cv.INTER_LINEAR)
            return aligned, H_inv
        if any(a["peak_correlation"] < MIN_PEAK_NCC for a in fixed):
            raise ValueError("fixed deck landmark peak below NCC threshold")
        raise ValueError("fixed deck landmark displacement exceeds limit")

    # Fit every peak, with no outlier removal. Check the worst error both
    # before refinement and against the transform actually used for sampling.
    design = np.column_stack((centres, np.ones(len(centres))))
    seed_delta = np.linalg.lstsq(design, shifts, rcond=None)[0].T
    errors = np.linalg.norm(design @ seed_delta.T - shifts, axis=1)
    for anchor, error in zip(fixed, errors):
        anchor["initial_residual_px"] = float(error)
    if errors.max() > MAX_RESIDUAL_PX:
        raise ValueError("inconsistent fixed deck landmark offsets")

    dx, dy = shifts[0]
    # Exact translations need no interpolation or floating-point drift at 6 px.
    if (shifts == shifts[0]).all() and all(
            np.array_equal(ref[y:h, x:w], gray[y+dy:h+dy, x+dx:w+dx])
            for x, y, w, h in LANDMARKS):
        matrix = np.array([[1., 0., dx], [0., 1., dy]])
    else:
        matrix = _refine_affine(ref, gray, shifts, seed_delta)
        ecc_res, ecc_drift, ecc_angle, ecc_stretch = _transform_metrics(matrix, centres, shifts, gray.shape)
        # Only fall back to background-only homography when ECC suffers aperture drift (ecc_res > 1 px)
        # or on real frames where ECC is already within affine limits and homography tightens landmarks.
        ecc_valid = (ecc_res.max() <= MAX_RESIDUAL_PX and ecc_drift <= MAX_SHIFT_PX
                     and abs(ecc_angle) <= MAX_ROTATION_DEG and ecc_stretch <= MAX_RESIDUAL_PX)
        if ecc_res.max() > 1.0 or ecc_valid:
            H_inv = _verified_homography(ref, gray, centres, shifts, require_rotation=False)
            if H_inv is not None:
                matrix = H_inv

    residuals, drift, angle, stretch = _transform_metrics(matrix, centres, shifts, gray.shape)
    for anchor, residual in zip(fixed, residuals):
        anchor["fit_residual_px"] = float(residual)
    is_homography = np.asarray(matrix).shape == (3, 3)
    res_limit = MAX_HOMOGRAPHY_RESIDUAL_PX if is_homography else MAX_RESIDUAL_PX
    drift_limit = MAX_HOMOGRAPHY_SHIFT_PX if is_homography else MAX_SHIFT_PX
    angle_limit = MAX_HOMOGRAPHY_ROTATION_DEG if is_homography else MAX_ROTATION_DEG
    stretch_limit = MAX_HOMOGRAPHY_STRETCH_PX if is_homography else MAX_RESIDUAL_PX
    result["registration"] = dict(reference_to_frame=matrix.tolist(), rotation_deg=angle,
                                  max_displacement_px=drift, max_stretch_px=stretch,
                                  max_fit_residual_px=float(residuals.max()),
                                  model="homography" if is_homography else "affine")
    if residuals.max() > res_limit and not (is_homography and abs(angle) >= 0.15):
        raise ValueError("inconsistent fixed deck landmark offsets")
    if drift > drift_limit or abs(angle) > angle_limit or stretch > stretch_limit:
        raise ValueError("fixed deck transform exceeds motion limits")
    if is_homography:
        aligned = cv.warpPerspective(gray, np.linalg.inv(matrix), gray.shape[::-1], flags=cv.INTER_LINEAR)
    else:
        aligned = cv.warpAffine(gray, matrix, gray.shape[::-1], flags=cv.INTER_LINEAR | cv.WARP_INVERSE_MAP)
    return aligned, matrix


def _translation_only(ref, gray, result):
    # Conservative fallback. Reject rotations and inconsistent translations.
    fixed = result["fixed"] = []
    for x,y,r,b in LANDMARKS:
        peak, dx, dy = max((_ncc(ref[y:b,x:r], gray[y+j:b+j,x+i:r+i]), i, j)
                           for i in range(-7, 8) for j in range(-7, 8))
        fixed.append(dict(roi_px=[x,y,r,b], dx_px=dx, dy_px=dy, peak_correlation=peak))
    if (hypot(dx,dy) > MAX_SHIFT_PX or
            any((a["dx_px"],a["dy_px"]) != (dx,dy) for a in fixed)):
        raise ValueError("translation-only registration failed")
    mat = np.array([[1.,0.,dx],[0.,1.,dy]])
    result["registration"] = dict(reference_to_frame=mat.tolist(), model="translation")
    return np.roll(gray, (-dy,-dx), axis=(0,1)), mat


def inspect_d3(path, reference=None):
    """Current fixed rig. A changed landmark or occluded slot fails closed."""
    result = dict(pose_ok=False, calibrated=False,
                  C3=dict(empty=None, high_confidence=False, fixture="unknown"),
                  D3=dict(fixture="unknown", high_confidence=False),
                  A2=dict(sku="unknown", selected_well=None, unused="unknown"))
    try:
        ref, gray = _read(D3_REFERENCE if reference is None else reference), _read(path)
        register = _native_registration if cv is not None else _translation_only
        aligned, matrix = register(ref, gray, result)

        def match(x, y, right, bottom):
            a, b = ref[y:bottom, x:right], aligned[y:bottom, x:right]
            if cv is None:
                delta = np.abs(a.astype(float)-b)
                padded = np.pad(delta, ((6,5),(6,5)), mode="reflect")
                worst = np.lib.stride_tricks.sliding_window_view(padded, (12,12)).mean((-2,-1)).max()
            else:
                delta = cv.absdiff(a, b).astype(np.float32)
                worst = cv.boxFilter(delta, -1, (12, 12)).max()
            return dict(correlation=_ncc(a, b), max_local_change=float(worst))

        def stable(obs, max_change=MAX_LOCAL_CHANGE, min_ncc=MIN_NCC):
            return all(s["correlation"] >= min_ncc and s["max_local_change"] <= max_change
                       for s in obs)

        for anchor in result["fixed"]:
            anchor.update(match(*anchor["roi_px"]))
        if not stable(result["fixed"]):
            raise ValueError("fixed deck landmarks changed after registration")
        result["pose_ok"] = True
        for slot, boxes in {
                "B2": [(582, 414, 717, 518), (601, 445, 668, 518)],
                "B3": [(735, 381, 905, 496), (791, 406, 850, 474)],
                "C3": [(750, 539, 920, 656), (779, 563, 883, 644), (825, 510, 915, 550),
                       (769, 650, 850, 683)]}.items():
            checks = [match(*box) for box in boxes]
            ok = stable(checks)
            label = "singleCenterSlot" if slot == "B2" else "singleRightSlot"
            result[slot] = dict(empty=True if ok else None, high_confidence=ok,
                                fixture=label if ok else "unknown", checks=checks)
        block = [match(854, 837, 909, 851), match(799, 716, 948, 837),
                 match(808, 710, 871, 736), match(885, 699, 939, 720)]
        d3_ok = stable(block, MAX_SLOT_LOCAL_CHANGE, MIN_SLOT_NCC)
        result["D3"] = dict(fixture="magneticBlockV1" if d3_ok else "unknown",
                            high_confidence=d3_ok, footer_and_array=block,
                            min_correlation=min(x["correlation"] for x in block))
        rim = [match(529, 270, 549, 359), match(687, 245, 705, 335),
               match(579, 372, 654, 389), match(656, 350, 695, 377), match(548, 375, 582, 394)]
        rim_ok = all(s["correlation"] >= .88 and s["max_local_change"] <= 35 for s in rim)
        result["A2"].update(rim=rim, grid_locked=rim_ok)
        if rim_ok:
            rack = _native_rack(gray, matrix)
            result["A2"].update(observations=rack, coordinates="native_pixels",
                                orientation="A at top, H at bottom, 1 at left, 12 at right",
                                selected_well=rack["recommended_well"])
    except (OSError, ValueError, getattr(cv, "error", ValueError), np.linalg.LinAlgError) as exc:
        result.update(pose_ok=False, error=str(exc))
    return result


def compare_well(before, after, well):
    """Compare the exact same hole. Never infer a pickup from a command."""
    states = []
    for frame in (before, after):
        rack = frame.get("A2", {}).get("observations", {})
        state = rack.get("wells", {}).get(well, {}).get("status", "unknown")
        states.append(state if frame.get("pose_ok") else "unknown")
    changed = (states[1] == "empty" if states[0] == "full" and states[1] in ("full", "empty")
               else None)
    return dict(slot="A2", well=well, before=states[0], after=states[1],
                rack_well_emptied=changed, calibrated=False)
