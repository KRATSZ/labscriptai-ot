from pathlib import Path

from verify.dynamic.viewer import SLOT_ORDER, normalise_frame, normalise_frames, render_report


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
