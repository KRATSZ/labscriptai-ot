"""Synthetic plate and corridor checks. Runs in memory on either host, no hardware."""

from types import SimpleNamespace

import cv2 as cv
import numpy as np

if __package__:
    from . import lid_and_gripper_vision as v
    from . import win_fast_feedback as win
else:
    import lid_and_gripper_vision as v
    import win_fast_feedback as win


def plate(empty, slot="B3", dx=0, dy=0, angle=0):
    # Independent nominal dimensions, 9 mm pitch, 6 mm holes. Synthetic contrast.
    a = np.deg2rad(angle)
    rot = np.array(
        [[np.cos(a), -np.sin(a), dx], [np.sin(a), np.cos(a), dy], [0, 0, 1.0]]
    )
    trans = v.slot_transform(slot) @ rot

    def poly(x, y):
        pts = np.float32(list(zip(x, y))).reshape(1, -1, 2)
        return np.rint(cv.perspectiveTransform(pts, trans)[0]).astype(np.int32)

    out = empty.copy()
    cv.fillConvexPoly(out, poly([-64, 64, 64, -64], [-43, -43, 43, 43]), 244)
    cv.polylines(out, [poly([-64, 64, 64, -64], [-43, -43, 43, 43])], True, 20, 2)
    t = np.arange(16) * np.pi / 8
    for i in range(12):
        for j in range(8):
            cv.fillConvexPoly(
                out,
                poly((i - 5.5) * 9 + 3 * np.cos(t), (j - 3.5) * 9 + 3 * np.sin(t)),
                50,
            )
    return out


def measure(empty, profile, n=40):
    cv.setNumThreads(1)
    start = plate(empty, "B2")
    end = plate(empty, "B3")
    cams = SimpleNamespace(errors={})
    service = win.Feedback(None, cams, win.TipSensor(), win.Pressure())
    service.empty_deck = empty
    service.lid_profile = profile
    metrics = {k: [] for k in ("seat", "surroundings", "release", "start", "lid_top")}
    boxes = [[485, 330, 966, 711]]

    def check(image, stamp, phase):
        frames = {k: (stamp, b"", image) for k in win.VIEWS}
        cams.snapshot = lambda after: (frames, dict.fromkeys(win.VIEWS, 1), True)
        return service.feedback(
            dict(
                action="gripper_transfer_labware",
                phase=phase,
                source="B2",
                target="B3",
                corridor_boxes=boxes,
                label=phase,
                side=False,
            )
        )["observations"]

    try:
        for i in range(n + 3):
            stamp = 1 + i * 160
            initial = check(start, stamp, "start")
            cams.on_top(stamp + 40, empty)
            cams.on_top(stamp + 80, end)
            release = check(end, stamp + 80, "release")
            if not release["monitor_ok"]:
                raise ValueError(str(release))
            lid = service.feedback(dict(action="thermocycler_lid", side=False))[
                "observations"
            ]
            if i >= 3:
                for k, value in zip(
                    metrics,
                    (
                        release["plate"]["vision_ms"],
                        release["max_surrounding_ms"],
                        release["vision_ms"],
                        initial["vision_ms"],
                        lid["vision_ms"],
                    ),
                ):
                    metrics[k].append(value)
        return dict(
            n=n,
            warmup=3,
            fixture="synthetic plate on empty deck reference",
            example=release,
            lid_reference_state=lid["state"],
            ms={
                k: dict(
                    median=round(float(np.median(a)), 4),
                    p95=round(float(np.percentile(a, 95)), 4),
                    maximum=max(a),
                )
                for k, a in metrics.items()
            },
        )
    finally:
        service.close()
