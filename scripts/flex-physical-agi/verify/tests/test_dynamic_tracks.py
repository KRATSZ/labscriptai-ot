from verify.dynamic.tracks import Tracker


def det(x, y, *, colour=(1, 0, 0), slots=("A2",), score=0.9):
    return {"bbox": [x, y, 40, 40], "signature": list(colour), "slots": list(slots), "score": score}


def test_new_objects_need_two_clear_frames_and_duplicate_does_not_progress():
    tracker = Tracker()
    first = tracker.update(1, [det(100, 100)])
    assert first["tracks"][0]["status"] == "tentative"
    assert first["events"] == []
    duplicate = tracker.update(1, [det(100, 100)])
    assert duplicate["events"] == []
    assert duplicate["tracks"][0]["hits"] == 1
    second = tracker.update(2, [det(101, 100)])
    assert second["tracks"][0]["status"] == "present"
    assert [e["type"] for e in second["events"]] == ["appeared"]


def test_moved_object_keeps_id_and_emits_move():
    tracker = Tracker()
    tracker.update(1, [det(100, 100)])
    tracker.update(2, [det(101, 100)])
    moved = tracker.update(3, [det(350, 280, slots=("B3",))])
    assert moved["tracks"][0]["id"] == "obj-0001"
    assert moved["tracks"][0]["slots"] == ["B3"]
    assert {e["type"] for e in moved["events"]} == {"moved"}


def test_different_colour_does_not_inherit_identity_and_twins_stay_separate():
    tracker = Tracker()
    tracker.update(1, [det(100, 100, colour=(1, 0, 0))])
    tracker.update(2, [det(100, 100, colour=(1, 0, 0))])
    changed = tracker.update(3, [det(100, 100, colour=(0, 1, 0))])
    ids = {row["id"] for row in changed["tracks"]}
    assert "obj-0001" in ids and "obj-0002" in ids
    twin = tracker.update(4, [det(100, 100, colour=(0, 0, 1)), det(145, 100, colour=(0, 0, 1))])
    assert len([row for row in twin["tracks"] if row["status"] != "removed"]) >= 2


def test_occlusion_and_hidden_slot_do_not_remove_a_track():
    tracker = Tracker(max_misses=2)
    tracker.update(1, [det(100, 100)])
    tracker.update(2, [det(100, 100)])
    hidden = tracker.update(3, [], hidden_slots=("A2",))
    assert hidden["tracks"][0]["status"] == "occluded"
    assert hidden["tracks"][0]["misses"] == 0
    stale = tracker.update(4, [], quality="stale")
    assert stale["tracks"][0]["status"] == "occluded"
    returned = tracker.update(5, [det(100, 100)])
    assert returned["tracks"][0]["status"] == "present"
    assert "returned" in [e["type"] for e in returned["events"]]


def test_visible_misses_remove_after_threshold_and_can_restore_before_it():
    tracker = Tracker(max_misses=3)
    tracker.update(1, [det(100, 100)])
    tracker.update(2, [det(100, 100)])
    missing = tracker.update(3, [])
    assert missing["tracks"][0]["status"] == "missing"
    returned = tracker.update(4, [det(100, 100)])
    assert returned["tracks"][0]["status"] == "present"
    tracker.update(5, [])
    tracker.update(6, [])
    removed = tracker.update(7, [])
    assert removed["tracks"] == []
    assert removed["events"][0]["type"] == "removed"
    assert tracker.dump()["tracks"] == []
    fresh = tracker.update(8, [det(100, 100)])
    assert fresh["tracks"][0]["id"] == "obj-0002"
    assert fresh["tracks"][0]["status"] == "tentative"
    assert fresh["events"] == []


def test_equally_plausible_tracks_emit_ambiguity_without_switching_identity():
    tracker = Tracker()
    tracker.update(1, [det(100, 100, slots=("A1",)), det(300, 100, slots=("A3",))])
    tracker.update(2, [det(100, 100, slots=("A1",)), det(300, 100, slots=("A3",))])
    result = tracker.update(3, [det(200, 100, slots=())])
    ambiguous = [event for event in result["events"] if event["type"] == "ambiguous"]
    assert ambiguous
    assert ambiguous[0]["reason"] == "equally_plausible_tracks"
    assert {row["id"] for row in result["tracks"]} == {"obj-0001", "obj-0002"}
    assert all(row["status"] == "ambiguous" for row in result["tracks"])


def test_tentative_dropout_resets_clear_evidence_before_appeared():
    tracker = Tracker()
    tracker.update(1, [det(100, 100)])
    dropped = tracker.update(2, [])
    assert dropped["tracks"][0]["status"] == "missing"
    first_return = tracker.update(3, [det(100, 100)])
    assert first_return["tracks"][0]["status"] == "tentative"
    assert not any(event["type"] == "appeared" for event in first_return["events"])
    second_return = tracker.update(4, [det(100, 100)])
    assert second_return["tracks"][0]["status"] == "present"
    assert [event["type"] for event in second_return["events"]] == ["appeared"]


def test_confirmed_track_wins_close_tie_with_tentative_track():
    tracker = Tracker()
    tracker.update(1, [det(100, 100, slots=("A1",))])
    tracker.update(2, [det(100, 100, slots=("A1",))])
    # Same crop and appearance creates a tentative false-positive candidate.
    tracker.update(3, [det(100, 100, slots=("A1",)), det(102, 100, slots=("A1",))])
    result = tracker.update(4, [det(101, 100, slots=("A1",))])
    assert result["tracks"][0]["id"] == "obj-0001"
    assert result["tracks"][0]["status"] == "present"
    assert not any(event["type"] == "ambiguous" for event in result["events"])


def test_tentative_missing_object_does_not_take_confirmed_object_id_on_return():
    tracker = Tracker()
    # Confirm object 1 and introduce a separate object 2 in the same clear
    # frame.  Their signatures match, so proximity is the only safe cue.
    tracker.update(1, [det(100, 100, slots=("A1",))])
    tracker.update(2, [det(100, 100, slots=("A1",)), det(500, 100, slots=("C3",))])
    assert {row["id"] for row in tracker.update(3, [det(100, 100, slots=("A1",)), det(500, 100, slots=("C3",))])["tracks"]} == {"obj-0001", "obj-0002"}
    tracker.update(4, [det(100, 100, slots=("A1",))])
    returned = tracker.update(5, [det(100, 100, slots=("A1",)), det(500, 100, slots=("C3",))])
    by_slot = {tuple(row["slots"]): row for row in returned["tracks"]}
    assert by_slot[("A1",)]["id"] == "obj-0001"
    assert by_slot[("C3",)]["id"] == "obj-0002"
    assert not any(event.get("type") == "appeared" and event.get("id") == "obj-0002" for event in returned["events"])


def test_dump_restore_and_json_safe_output():
    tracker = Tracker()
    tracker.update(4, [det(200, 100)])
    tracker.update(5, [det(200, 100)])
    restored = Tracker.restore(tracker.dump())
    result = restored.update(6, [det(201, 100)])
    assert result["tracks"][0]["id"] == "obj-0001"
    assert result["seq"] == 6
    assert all(type(item) in (bool, int, float, str, list, dict) or item is None for item in result["tracks"][0].values())


def test_unconfirmed_glimpse_never_emits_a_disappearance():
    tracker = Tracker()
    tracker.update(1, [det(56, 65)])
    assert tracker.update(2, [], quality="invalid")["events"] == []
    for seq in (3, 4, 5):
        state = tracker.update(seq, [])
        assert not state["events"]
    assert not state["tracks"]
