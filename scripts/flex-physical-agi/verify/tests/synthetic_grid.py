"""Deterministic top-view fixture for the native ``win_fast_feedback.Rack``.

The fixture is deliberately a *model image*, not a disguised recording.  It
contains an A2 PE200-like 8 by 12 lattice in the coordinates used by
``field_vision.native_grid``.  Every well has a bright annulus except A12,
whose deliberately low-contrast dish is copied into D6 by the fast-feedback
test to model an empty hole.  The four registration patches and the labelled
slot/block patches are procedural texture, so ``inspect_d3`` can still run
with the same fixed-rig checks when the private reference photograph is not
available.

``make_grid()`` returns a fresh 960 by 1280, uint8, grayscale array.  It is
safe to pass the same array as both ``gray`` and ``reference``.  No product
code, camera, network, or saved image is read here.

This image is suitable for deterministic software assertions about native
registration, D6 selection, full/empty ring classification, local occlusion,
and the six-pixel translation guard.  It cannot establish real-camera
photometry, focus, glare, perspective drift, deck identity, or any physical
tip/pickup claim.
"""

import cv2 as cv
import numpy as np


_HEIGHT, _WIDTH = 960, 1280
_BACKGROUND = 30

# The same four-corner mapping is used by field_vision.NATIVE_A2.  Keeping the
# numbers local makes this fixture useful without importing a product module.
_GRID_CORNERS = np.float32(((0, 0), (11, 0), (0, 7), (11, 7)))
_NATIVE_A2 = np.float32(((552.9, 263.8), (671.1, 240.1),
                         (565.0, 364.1), (682.7, 340.2)))

# Fixed registration patches and the stable slot/block patches checked by
# field_vision.inspect_d3.  Coordinates are x, y, right, bottom.
_LANDMARKS = ((272, 119, 416, 197), (299, 797, 369, 842),
              (921, 483, 1013, 570), (786, 871, 919, 924))
_SLOT_BOXES = (
    (582, 414, 717, 518), (601, 445, 668, 518),  # B2
    (735, 381, 905, 496), (791, 406, 850, 474),  # B3
    (750, 539, 920, 656), (779, 563, 883, 644),  # C3
    (825, 510, 915, 550), (769, 650, 850, 683),  # C3 details
    (854, 837, 909, 851), (799, 716, 948, 837),  # D3 block
    (808, 710, 871, 736), (885, 699, 939, 720),
)
_RIM_BOXES = ((529, 270, 549, 359), (687, 245, 705, 335),
              (579, 372, 654, 389), (656, 350, 695, 377),
              (548, 375, 582, 394))


def _centres() -> np.ndarray:
    """Return the native 96-well centres in row-major A1..H12 order."""
    transform = cv.getPerspectiveTransform(_GRID_CORNERS, _NATIVE_A2)
    grid = np.indices((8, 12), dtype=np.float32)[::-1].reshape(2, -1).T
    return cv.perspectiveTransform(grid.reshape(-1, 1, 2), transform).reshape(-1, 2)


def _patch_texture(image: np.ndarray, boxes, seed: int, *, level: int = 82) -> None:
    """Draw non-repeating deterministic texture into ignored/check patches."""
    rng = np.random.default_rng(seed)
    for index, (x, y, right, bottom) in enumerate(boxes):
        h, w = bottom - y, right - x
        # Smooth random texture gives NCC a non-degenerate, unique template
        # while remaining visibly synthetic (and stable across platforms).
        raw = rng.integers(0, 256, (h, w), dtype=np.uint8)
        texture = cv.GaussianBlur(raw, (5, 5), 0).astype(np.int16)
        texture = np.clip(level + (texture - 128) // 2, 0, 255).astype(np.uint8)
        image[y:bottom, x:right] = texture
        # A border and label make these procedural regions obvious in a
        # rendered fixture without changing the rack's sampled wells.
        cv.rectangle(image, (x, y), (right - 1, bottom - 1), 150 + index % 3 * 20,
                     1, lineType=cv.LINE_8)


def _basis(centres: np.ndarray, index: int) -> np.ndarray:
    """Estimate the two local pitch vectors around a well."""
    row, col = divmod(index, 12)
    here = centres[index]
    right = centres[index + 1] - here if col < 11 else here - centres[index - 1]
    down = centres[index + 12] - here if row < 7 else here - centres[index - 12]
    return np.column_stack((right, down))


def _draw_well(image: np.ndarray, centre: np.ndarray, basis: np.ndarray,
               *, empty: bool = False) -> None:
    """Draw an elliptical ring in local pitch coordinates.

    ``sample_states`` samples radii .32, .37 and .41 for the ring and .53 for
    the outside falloff.  Drawing in the same local coordinates keeps the
    synthetic evidence stable over the mild perspective of the A2 plane.
    """
    inverse = np.linalg.inv(basis)
    cx, cy = np.rint(centre).astype(int)
    # The .53 sample is inside this seven-pixel neighbourhood at every corner.
    # Keep the empty donor a little tighter so its low-contrast edge does not
    # overwrite the adjacent (excluded but still useful) A11 ring.
    radius = 8 if not empty else 6
    yy, xx = np.mgrid[cy - radius:cy + radius + 1,
                      cx - radius:cx + radius + 1]
    delta = np.stack((xx - centre[0], yy - centre[1]), axis=-1)
    uv = delta @ inverse.T
    radial = np.hypot(uv[..., 0], uv[..., 1])
    angle = np.arctan2(uv[..., 1], uv[..., 0])
    patch = image[cy - radius:cy + radius + 1, cx - radius:cx + radius + 1]

    if empty:
        # A shallow, matte recess. A circular mask keeps adjacent rims intact.
        dish = 15.0 + 26.0 * radial + 4.0 * np.sin(4.0 * angle)
        inside = radial <= 0.49
        patch[inside] = dish[inside].astype(np.uint8)
        return

    # Low core, high annulus, low outside: full-ring evidence with ample
    # margin from the thresholds in field_vision.sample_states.
    ring = 152.0 + 5.0 * np.cos(4.0 * angle)
    mask = (radial >= 0.27) & (radial <= 0.47)
    patch[mask] = np.clip(ring[mask], 0, 255).astype(np.uint8)
    # Keep the centre intentionally dark even if a neighbouring ring's box
    # overlaps the eight-pixel construction window at the perspective edge.
    patch[(radial < 0.20)] = 21


def _draw_rim(image: np.ndarray) -> None:
    """Draw a procedural A2 perimeter and a visible synthetic legend."""
    for index, (x, y, right, bottom) in enumerate(_RIM_BOXES):
        cv.rectangle(image, (x, y), (right - 1, bottom - 1), 110 + index * 11,
                     2, lineType=cv.LINE_8)
        # Short deterministic bars keep each narrow patch above NCC's
        # variance floor while leaving the well centres untouched.
        for offset in range(4 + index % 3, right - x - 2, 11):
            cv.line(image, (x + offset, y + 2), (x + offset, bottom - 3),
                    54 + (offset + index) % 4 * 18, 1, lineType=cv.LINE_8)
    cv.putText(image, "SYNTHETIC A2 / D6", (42, 46), cv.FONT_HERSHEY_SIMPLEX,
               0.85, 205, 2, lineType=cv.LINE_AA)
    cv.putText(image, "FULL RINGS; A12 EMPTY SOURCE", (42, 75),
               cv.FONT_HERSHEY_SIMPLEX, 0.52, 165, 1, lineType=cv.LINE_AA)


def make_grid(*, inventory=False) -> np.ndarray:
    """Build and return a deterministic synthetic 8x12 top-view grayscale image."""
    image = np.full((_HEIGHT, _WIDTH), _BACKGROUND, dtype=np.uint8)

    # A tiny fixed background texture prevents accidental zero-variance NCC
    # if a checker later inspects an unlabeled area, without looking like a
    # real camera frame.  The seed and integer arithmetic are deterministic.
    rng = np.random.default_rng(20261228)
    background = rng.integers(-2, 3, image.shape, dtype=np.int16)
    image[:] = np.clip(image.astype(np.int16) + background, 0, 255).astype(np.uint8)

    _patch_texture(image, _LANDMARKS, 401, level=92)
    _patch_texture(image, _SLOT_BOXES, 902, level=102)
    _draw_rim(image)

    centres = _centres()
    for index, centre in enumerate(centres):
        row, column = divmod(index, 12)
        # Optional sparse layout for inventory, displacement and occlusion checks.
        empty = column == 11 or (column == 10 and row >= 2) or (column == 0 and row < 6)
        _draw_well(image, centre, _basis(centres, index), empty=empty if inventory else index == 11)

    # Draw a simple row/column legend away from the rack.  It documents the
    # orientation and gives humans a quick visual cue without entering any
    # sampled well or registration region.
    cv.putText(image, "A1", (520, 218), cv.FONT_HERSHEY_SIMPLEX, 0.42, 190, 1,
               lineType=cv.LINE_AA)
    cv.putText(image, "H12", (655, 388), cv.FONT_HERSHEY_SIMPLEX, 0.42, 190, 1,
               lineType=cv.LINE_AA)
    return np.ascontiguousarray(image, dtype=np.uint8)
