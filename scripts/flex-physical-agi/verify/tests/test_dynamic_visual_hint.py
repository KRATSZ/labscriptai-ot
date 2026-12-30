"""Offline tests for the optional local visual-model identity hint."""

from __future__ import annotations

import time

import numpy as np

from verify.dynamic.visual_hint import LocalVision


def _images() -> dict[str, np.ndarray]:
    return {view: np.full((64, 80, 3), 120, dtype=np.uint8)
            for view in ("top", "front", "side")}


def test_absent_backend_is_safe_and_has_no_physical_claims() -> None:
    result = LocalVision(model="none").suggest(_images())
    assert result["reason"] == "unavailable"
    assert result["label"] == "未知"
    assert result["views"] == []
    assert result["consistent"] is None
    assert result["guess_only"] is True
    assert result["height_mm"] is None
    assert result["material"] is None
    assert result["contents"] is None
    assert result["action_allowed"] is False


def test_two_views_must_agree_before_a_generic_label_is_returned() -> None:
    calls: list[str] = []

    def describe(image, *, view, prompt):
        assert image.flags["C_CONTIGUOUS"]
        assert "Do not state height" in prompt
        calls.append(view)
        return {"label": "透明瓶"}

    result = LocalVision(describe, model="local-test").suggest(_images())
    assert result["reason"] == "matched"
    assert result["label"] == "透明瓶"
    assert result["views"] == ["top", "front", "side"]
    assert result["consistent"] is True
    assert sorted(calls) == ["front", "side", "top"]
    assert result["height_mm"] is None
    assert result["action_allowed"] is False


def test_object_backend_with_legacy_one_argument_describe_is_supported() -> None:
    class Backend:
        model = "local-object-backend"

        def describe(self, image):
            return {"object": "test tube rack"}

    result = LocalVision(Backend()).suggest(_images())
    assert result["reason"] == "matched"
    assert result["label"] == "test tube rack"
    assert result["model"] == "local-object-backend"


def test_conflicting_views_abstain() -> None:
    def describe(image, *, view, prompt):
        return "蓝色多孔架" if view == "top" else "透明瓶"

    result = LocalVision(describe).suggest(_images())
    assert result["reason"] == "conflict"
    assert result["label"] == "未知"
    assert result["consistent"] is False
    assert {v: x["label"] for v, x in result["per_view"].items()} == {
        "top": "蓝色多孔架", "front": "透明瓶", "side": "透明瓶"
    }


def test_refusal_and_verbose_answers_are_not_cleaned_into_identity() -> None:
    values = iter(("I cannot identify this object", "```unknown```", "a bottle"))

    def describe(image, *, view, prompt):
        return next(values)

    result = LocalVision(describe).suggest(_images())
    # A single plausible label cannot overrule refused/unknown views.
    assert result["reason"] == "ambiguous"
    assert result["label"] == "未知"
    assert result["consistent"] is False


def test_multiline_model_explanation_is_rejected() -> None:
    def describe(image, *, view, prompt):
        return "blue rack\nI am not certain about this answer"

    result = LocalVision(describe).suggest(_images())
    assert result["reason"] == "refused"
    assert result["label"] == "未知"
    assert all(item["reason"] == "verbose_answer"
               for item in result["per_view"].values())


def test_normalizes_short_prefix_and_supports_box_crops() -> None:
    seen: list[tuple[int, int]] = []

    def describe(image, *, view, prompt):
        seen.append(image.shape[:2])
        return "label: blue rack"

    boxes = {view: [0.25, 0.25, 0.5, 0.5] for view in ("top", "front")}
    result = LocalVision(describe).suggest({"top": _images()["top"], "front": _images()["front"]}, boxes)
    assert result["label"] == "blue rack"
    assert result["reason"] == "matched"
    assert seen == [(32, 40), (32, 40)]


def test_timeout_is_explicit_and_does_not_leak_a_partial_label() -> None:
    def describe(image, *, view, prompt):
        time.sleep(0.08)
        return "瓶子"

    result = LocalVision(describe, timeout_s=0.005).suggest(_images())
    assert result["reason"] == "timeout"
    assert result["label"] == "未知"
    assert result["consistent"] is False


def test_invalid_view_is_not_substituted_or_padded() -> None:
    def describe(image, *, view, prompt):
        return "object"

    result = LocalVision(describe).suggest({"top": np.zeros((4, 4, 3), dtype=np.uint8),
                                             "front": _images()["front"]})
    assert result["reason"] == "need_views"
    assert result["views"] == ["front"]


def test_constructor_rejects_unbounded_configuration() -> None:
    try:
        LocalVision(timeout_s=0)
    except ValueError:
        pass
    else:
        raise AssertionError("non-positive timeout must be rejected")
    try:
        LocalVision(min_views=1)
    except ValueError:
        pass
    else:
        raise AssertionError("one-view identity must not be enabled")


def test_subclasses_share_only_a_generic_noun_and_never_a_part():
    images = _images()
    def classify(alt):
        return LocalVision(lambda image, view: "玻璃瓶" if view == "front" else alt).suggest(images)
    assert classify("clear plastic bottle")["label"] == "瓶子"
    assert classify("bottle cap")["reason"] == "conflict"
    assert classify("150 ml")["label"] == "未知"


def test_unboxed_images_cannot_support_a_cropped_hypothesis():
    result = LocalVision(lambda image: "瓶子").suggest(_images(), boxes={"front": [0, 0, 1, 1]})
    assert result["reason"] == "need_views"
