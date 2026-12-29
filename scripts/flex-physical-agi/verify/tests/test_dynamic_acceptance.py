"""Independent acceptance checks for the observation-only Flex world model.

The fixtures use unfamiliar synthetic objects rather than the labware catalogue.
They only exercise registered images and never call a device or action API.
"""

from __future__ import annotations

import cv2 as cv
import numpy as np
import pytest

from verify.dynamic.world import World


WIDTH, HEIGHT = 912, 814
SLOT_X = {"1": 0, "2": 328, "3": 656}
SLOT_Y = {"A": 0, "B": 214, "C": 428, "D": 642}


def _base() -> np.ndarray:
    """Textured neutral deck. A flat image is intentionally not a fixture."""

    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH]
    shade = np.uint8(58 + ((xx // 23 + yy // 19) % 5) * 3)
    image = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
    image[:] = shade[..., None]
    for x in range(0, WIDTH, 82):
        cv.line(image, (x, 0), (x, HEIGHT - 1), (72, 72, 72), 1)
    for y in range(0, HEIGHT, 71):
        cv.line(image, (0, y), (WIDTH - 1, y), (72, 72, 72), 1)
    return image


def _box(slot: str, *, dx: int = 24, dy: int = 22, width: int = 132, height: int = 94) -> list[int]:
    return [SLOT_X[slot[1]] + dx, SLOT_Y[slot[0]] + dy, width, height]


def _draw(objects: list[tuple[str, list[int], tuple[int, int, int], int]]) -> np.ndarray:
    image = _base()
    for label, (x, y, w, h), colour, pattern in objects:
        cv.rectangle(image, (x, y), (x + w - 1, y + h - 1), colour, -1)
        # Equal-colour objects have independent stable texture for identity QA.
        if pattern == 1:
            for p in range(x + 8, x + w, 16):
                cv.line(image, (p, y + 4), (p, y + h - 5), (30, 30, 30), 2)
        elif pattern == 2:
            for p in range(y + 8, y + h, 16):
                cv.line(image, (x + 4, p), (x + w - 5, p), (30, 30, 30), 2)
        cv.putText(image, label, (x + 7, y + min(h - 8, 26)), cv.FONT_HERSHEY_SIMPLEX, 0.55, (235, 235, 235), 1, cv.LINE_AA)
    return image


def _observe(world: World, image: np.ndarray, seq: int, t: float, **kwargs) -> dict:
    result = world.observe(image, seq=seq, t=t, **kwargs)
    assert isinstance(result, dict)
    assert set(("quality", "tracks", "events", "slots")).issubset(result)
    assert isinstance(result["tracks"], list)
    assert isinstance(result["events"], list)
    assert isinstance(result["slots"], dict)
    return result


def _ids(result: dict) -> set[str]:
    return {str(row["id"]) for row in result["tracks"] if row.get("status") != "removed"}


def test_unfamiliar_object_requires_two_frames_and_is_retained_as_unknown() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    candidate = _draw([("X", _box("B2"), (34, 142, 202), 1)])
    first = _observe(world, candidate, 1, 0.1)
    assert not any(event.get("type") == "appeared" for event in first["events"]), first
    second = _observe(world, candidate, 2, 0.2)
    assert _ids(second), second
    assert any(event.get("type") == "appeared" for event in second["events"]), second
    assert second["slots"]["B2"]["status"] in {"unknown", "occluded", "unobserved"}


def test_move_keeps_identity_and_emits_moved_event() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    first = _draw([("X", _box("B2"), (34, 142, 202), 1)])
    _observe(world, first, 1, 0.1)
    present = _observe(world, first, 2, 0.2)
    before_ids = _ids(present)
    assert before_ids
    moving = _draw([("X", _box("C2"), (34, 142, 202), 1)])
    moved_first = _observe(world, moving, 3, 0.3)
    moved = _observe(world, moving, 4, 0.4)
    assert _ids(moved) & before_ids, (before_ids, moved)
    assert any(
        event.get("type") == "moved"
        for event in (*moved_first["events"], *moved["events"])
    ), (moved_first, moved)


def test_explicit_feed_dropout_does_not_erase_last_visible_object() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    frame = _draw([("X", _box("C1"), (34, 142, 202), 2)])
    _observe(world, reference, 0, 0.0)
    _observe(world, frame, 1, 0.1)
    visible = _observe(world, frame, 2, 0.2)
    ids = _ids(visible)
    assert ids
    interrupted = _observe(world, None, 3, 0.3, unavailable="stale")
    assert interrupted["quality"] == "stale"
    assert _ids(interrupted) & ids
    assert not any(event.get("type") == "removed" for event in interrupted["events"])


def test_duplicate_and_out_of_order_sequence_is_rejected_without_mutation() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    frame = _draw([("X", _box("A1"), (34, 142, 202), 1)])
    _observe(world, frame, 1, 0.1)
    current = _observe(world, frame, 2, 0.2)
    with pytest.raises(ValueError):
        world.observe(_base(), seq=2, t=9.9)
    with pytest.raises(ValueError):
        world.observe(_base(), seq=1, t=9.8)
    after = _observe(world, frame, 3, 0.3)
    assert _ids(after) >= _ids(current)


def test_two_similar_objects_do_not_swap_ids_when_one_moves() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    initial = _draw([
        ("L", _box("A1"), (34, 142, 202), 1),
        ("R", _box("A3"), (34, 142, 202), 2),
    ])
    _observe(world, initial, 1, 0.1)
    stable = _observe(world, initial, 2, 0.2)
    assert len(_ids(stable)) >= 2, stable
    left_id = next((row["id"] for row in stable["tracks"] if "A1" in row.get("slots", [])), None)
    right_id = next((row["id"] for row in stable["tracks"] if "A3" in row.get("slots", [])), None)
    assert left_id and right_id and left_id != right_id, stable
    moved = _draw([
        ("L", _box("A1"), (34, 142, 202), 1),
        ("R", _box("B3"), (34, 142, 202), 2),
    ])
    _observe(world, moved, 3, 0.3)
    result = _observe(world, moved, 4, 0.4)
    rows = {row["id"]: row for row in result["tracks"]}
    assert right_id in rows and left_id in rows, result
    assert "B3" in rows[right_id].get("slots", [])
    assert "A1" in rows[left_id].get("slots", [])


def test_object_spanning_two_slots_is_not_forced_to_one_slot() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    spanning = _draw([("W", [508, SLOT_Y["B"] + 22, 190, 94], (180, 72, 36), 2)])
    _observe(world, spanning, 1, 0.1)
    result = _observe(world, spanning, 2, 0.2)
    rows = [row for row in result["tracks"] if row.get("status") != "removed"]
    assert rows, result
    assert any(len(row.get("slots", [])) >= 2 or row.get("status") == "ambiguous" for row in rows), result


def test_timestamp_regression_is_rejected_without_erasing_state() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 4.0)
    frame = _draw([("X", _box("D1"), (34, 142, 202), 1)])
    _observe(world, frame, 1, 5.0)
    before = _observe(world, frame, 2, 6.0)
    with pytest.raises(ValueError):
        world.observe(frame, seq=3, t=5.5)
    after = _observe(world, frame, 4, 7.0)
    assert _ids(after) >= _ids(before)


def test_off_grid_object_is_not_assigned_a_real_slot() -> None:
    reference = _base()
    world = World(reference, space="bev", source="synthetic")
    _observe(world, reference, 0, 0.0)
    off_grid = _draw([("O", [880, 760, 28, 28], (100, 180, 40), 1)])
    _observe(world, off_grid, 1, 0.1)
    result = _observe(world, off_grid, 2, 0.2)
    real_slots = {f"{r}{c}" for r in "ABCD" for c in "123"}
    assert not any(set(row.get("slots", [])) & real_slots for row in result["tracks"])
