from pathlib import Path

from verify.dynamic.viewer import SLOT_ORDER, VIEW_ORDER, normalise_frame, normalise_frames, render_report


def test_normalise_frame_keeps_uncertainty_and_transition_evidence():
    frame = normalise_frame(
        {
            "seq": "4",
            "t": 1.25,
            "captured_at": 1_700_000_000,
            "stale_after": 4,
            "source": "observation",
            "quality": "occluded",
            "reason": "遮挡",
            "image": "https://example.invalid/not-embedded.jpg",
            "tracks": [
                {
                    "id": "obj-1",
                    "bbox": [-3, 10, 30, 40],
                    "slots": ["A2", "not-a-slot"],
                    "status": "present",
                    "last_seen": 2,
                },
                {"bbox": [0, 0, 1, 1]},
            ],
            "slots": {"A2": {"kind": "tiprack_black_twin", "status": "known", "changed": True}},
            "events": [
                {
                    "type": "slot_changed",
                    "id": "obj-1",
                    "slots": ["A2"],
                    "from_slots": ["A1"],
                    "before": "tiprack_black_twin",
                    "after": "empty",
                }
            ],
        }
    )

    assert frame["seq"] == 4
    assert frame["captured_at"] == 1_700_000_000
    assert frame["stale_after"] == 4
    assert frame["image"] is None
    assert frame["tracks"][0]["bbox"] == [0, 10, 30, 40]
    assert frame["tracks"][0]["slots"] == ["A2"]
    assert frame["events"][0]["from_slots"] == ["A1"]
    assert frame["events"][0]["before"] == "tiprack_black_twin"
    assert frame["events"][0]["after"] == "empty"
    assert set(frame["slots"]) == set(SLOT_ORDER)
    assert frame["slots"]["A1"]["status"] == "unobserved"
    assert frame["slots"]["A2"]["changed"] is True


def test_render_report_is_one_standalone_html_with_safe_embedded_payload(tmp_path):
    out = render_report(
        [
            {
                "seq": 1,
                "t": 0.5,
                "source": "archive",
                "quality": "ok",
                "captured_at": 1_700_000_000,
                "tracks": [{"id": "</script><b>track", "bbox": [2, 4, 10, 12], "status": "ambiguous"}],
                "slots": {
                    "B3": {"kind": "tiprack_black_twin", "status": "known"},
                },
                "events": [
                    {
                        "type": "slot_changed",
                        "id": "track",
                        "slots": ["B3"],
                        "from_slots": ["A2"],
                        "before": "tiprack_black_twin",
                        "after": "empty",
                    }
                ],
            }
        ],
        tmp_path / "index.html",
        title="测试 Flex",
        live=True,
    )
    text = Path(out).read_text(encoding="utf-8")

    assert out.name == "index.html"
    assert "var boot =" in text
    assert "测试 Flex" in text
    assert "captured_at" in text
    assert "slot_positions" in text
    assert "from_slots" in text
    assert "tiprack_black_twin" in text
    assert "变化前" in text
    assert "</script><b>track" not in text
    assert "\\u003c/script\\u003e" in text
    assert "fetch(" not in text
    assert "XMLHttpRequest" not in text
    assert "https://" not in text


def test_normalise_frames_accepts_bundle_and_invalid_input_becomes_empty():
    assert normalise_frames({"frames": [{"seq": 3}]})[0]["seq"] == 3
    assert normalise_frames({"seq": 7, "quality": "ok"})[0]["seq"] == 7
    assert normalise_frames(None) == []
    assert normalise_frames("not a frame list") == []


def test_normalise_frame_keeps_safe_multi_view_identity_and_relative_height():
    frame = normalise_frame(
        {
            "quality": "ok",
            "views": {
                "top": "data:image/jpeg;base64,ZmFrZQ==",
                "front": "https://example.invalid/front.jpg",
                "not-a-camera": "data:image/jpeg;base64,ZmFrZQ==",
            },
            "multi": {
                "label": "磁力模块",
                "reason": "height_estimated",
                "message": "看起来是磁力模块",
                "views": ["top", "front", "top", "bad"],
                "slot": "C2",
                "height_mm": None,
                "approx_height_mm": 86,
                "uncertainty_mm": 4.5,
                "timing": "verified",
                "timing_source": "frames.jsonl",
                "skew_ms": 12,
                "calibration": "relative_only",
                "method": "relative silhouette",
                "boxes": {"top": [-0.1, 0.2, 1.4, 0.5], "front": ["bad", 0, 1, 1]},
            },
        }
    )

    assert set(frame["views"]) == {"top"}
    assert frame["multi"]["label"] == "磁力模块"
    assert frame["multi"]["views"] == ["top", "front"]
    assert frame["multi"]["slot"] == "C2"
    assert frame["multi"]["height_mm"] is None
    assert frame["multi"]["approx_height_mm"] == 86.0
    assert frame["multi"]["uncertainty_mm"] == 4.5
    assert frame["multi"]["timing"] == "verified"
    assert frame["multi"]["timing_source"] == "frames.jsonl"
    assert frame["multi"]["calibration"] == "relative_only"
    assert frame["multi"]["boxes"]["top"] == [0.0, 0.2, 1.0, 0.5]
    assert "front" not in frame["multi"]["boxes"]


def test_malformed_multi_evidence_fails_closed_to_unknown_states():
    frame = normalise_frame(
        {
            "views": {"top": "data:image/jpeg;base64,ZmFrZQ=="},
            "multi": {
                "label": [],
                "reason": "中文原因",
                "message": None,
                "slot": "not-a-slot",
                "height_mm": float("nan"),
                "approx_height_mm": -3,
                "uncertainty_mm": True,
                "timing": "bad",
                "skew_ms": "Infinity",
                "calibration": "bad",
                "boxes": {"top": [0, 1, 2]},
            },
        }
    )

    multi = frame["multi"]
    assert multi["label"] == "未知"
    assert multi["reason"] == "unknown"
    assert multi["message"] == "无法判断"
    assert multi["views"] == []
    assert multi["slot"] == "unknown"
    assert multi["height_mm"] is None and multi["approx_height_mm"] is None
    assert multi["uncertainty_mm"] is None and multi["skew_ms"] is None
    assert multi["timing"] == "unverified"
    assert multi["calibration"] == "uncalibrated"
    assert multi["boxes"] == {}


def test_render_report_contains_offline_multi_view_controls_and_safe_wording(tmp_path):
    out = render_report(
        [{
            "seq": 2,
            "quality": "ok",
            "views": {view: "data:image/jpeg;base64,ZmFrZQ==" for view in VIEW_ORDER},
            "multi": {
                "label": "未知",
                "reason": "relative_height",
                "message": "请对照三路原图",
                "views": list(VIEW_ORDER),
                "slot": "C2",
                "approx_height_mm": 86,
                "timing": "unverified",
                "calibration": "relative_only",
                "boxes": {view: [0.1, 0.2, 0.3, 0.4] for view in VIEW_ORDER},
            },
        }],
        tmp_path / "multi.html",
    )
    text = Path(out).read_text(encoding="utf-8")

    assert '"views"' in text and '"multi"' in text
    assert "多视角判断" in text
    assert "相对台面粗估 · 未用尺核实" in text
    assert "点此放大" in text and "lightbox" in text
    assert "不测高度" not in text
    assert "fetch(" not in text and "XMLHttpRequest" not in text
