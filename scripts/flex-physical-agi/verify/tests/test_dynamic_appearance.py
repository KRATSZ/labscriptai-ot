"""Offline tests for conservative multi-view colour hints."""

from __future__ import annotations

import cv2 as cv
import numpy as np
import pytest

from verify.dynamic.appearance import describe_color, distance


def _scene(colour: tuple[int, int, int]) -> tuple[dict[str, np.ndarray], dict[str, list[float]]]:
    images: dict[str, np.ndarray] = {}
    boxes: dict[str, list[float]] = {}
    for view in ("top", "front", "side"):
        image = np.full((120, 160, 3), 104, np.uint8)
        cv.rectangle(image, (36, 24), (124, 96), colour, -1)
        images[view] = image
        boxes[view] = [36 / 160, 24 / 120, 88 / 160, 72 / 120]
    return images, boxes


def test_same_blue_centre_in_two_views_returns_only_short_colour_name() -> None:
    images, boxes = _scene((255, 0, 0))  # BGR blue

    assert describe_color({"top": images["top"], "front": images["front"]},
                          {"top": boxes["top"], "front": boxes["front"]}) == "蓝色"


def test_a_single_view_is_not_enough() -> None:
    images, boxes = _scene((255, 0, 0))

    assert describe_color({"top": images["top"]}, {"top": boxes["top"]}) == ""


@pytest.mark.parametrize("colour", [(255, 255, 255), (0, 0, 0), (120, 120, 120)])
def test_white_dark_and_colourless_crops_abstain(colour: tuple[int, int, int]) -> None:
    images, boxes = _scene(colour)

    assert describe_color(images, boxes) == ""


def test_mixed_centre_and_conflicting_views_abstain() -> None:
    images, boxes = _scene((255, 0, 0))
    mixed = images["top"].copy()
    mixed[24:97, 80:125] = (0, 0, 255)
    images["top"] = mixed
    assert describe_color(images, boxes) == ""

    images, boxes = _scene((255, 0, 0))
    images["front"] = _scene((0, 0, 255))[0]["front"]
    assert describe_color(images, boxes) == ""


def test_central_white_glare_abstains_instead_of_guessing_body_colour() -> None:
    images, boxes = _scene((255, 0, 0))
    for view in images:
        images[view][36:85, 66:95] = (255, 255, 255)

    assert describe_color(images, boxes) == ""


def test_invalid_box_and_wraparound_hue_distance_are_safe() -> None:
    images, boxes = _scene((0, 0, 255))

    assert describe_color(images, {**boxes, "side": [0.8, 0.8, 0.3, 0.3]}) == ""
    assert distance(359, 1) == pytest.approx(2)
