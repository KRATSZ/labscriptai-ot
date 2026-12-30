"""Join local files to one frame without borrowing evidence from adjacent times."""
from __future__ import annotations

from pathlib import Path

import cv2 as cv

from .manifest import capture_times
from .multiview import MultiView, no_result
from .pairs import VIEWS, match_views, parse_metadata
from .world import _image_uri


def thumbnails(images, width=600):
    result = {}
    for view, image in images.items():
        if image is not None:
            scale = min(1., width / max(image.shape[:2]))
            result[view] = _image_uri(cv.resize(image, None, fx=scale, fy=scale, interpolation=cv.INTER_AREA))
    return result


def _marker(path):
    info = path.stat()
    return info.st_mtime_ns, info.st_size, info.st_ino


def _points(path):
    file = path.with_name(path.name[:-8] + "-points.json")
    if not file.exists():
        return None
    if file.is_symlink() or file.stat().st_size > 16384:
        raise ValueError("bad annotation file")
    data = parse_metadata(file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not 2 <= len(data) <= 3 or not set(data) <= set(VIEWS):
        raise ValueError("bad annotations")
    return data


class PairedFeed:
    """A single recording session. Time is checked before deriving any geometry."""

    def __init__(self, *, profile=None, gallery=None, shape_reference=None, vision_model=None):
        from .feed import read_frame
        if profile is not None:
            profile = Path(profile).resolve()
            if not profile.is_file():
                raise ValueError("找不到指定的机位标定文件")
        if gallery is not None:
            from .identity import Gallery
            gallery = Gallery(gallery)
            if not gallery.labels:
                raise ValueError("参考库没有可用的物体特写，请用有纹理的清晰近照")
        references = None
        if shape_reference is not None:
            paths = match_views(shape_reference)
            references = {k: read_frame(paths[k]) if paths[k] else None for k in VIEWS}
            recorded = capture_times(Path(shape_reference), {k: paths[k] for k in VIEWS},
                                     captured_at=paths.get("captured_at"))
            timing = recorded["timing"] if recorded else paths["timing"]
            if (paths["timing"] == "rejected" or timing != "verified"
                    or any(v is None for v in references.values())):
                raise ValueError("测外形需要同一背景的三张完整基准图和配套时间记录")
        self.model = MultiView(profile=profile, gallery=gallery, references=references)
        self.vision = None
        if vision_model is not None:
            from .mlx_hint import MlxBackend
            from .visual_hint import LocalVision
            self.vision = LocalVision(MlxBackend(vision_model), timeout_s=42.)
        self.last_capture = {}
        self.previous = None

    def unavailable(self, frame):
        frame["multi"] = self.model.observe({}, quality=frame["quality"])
        return frame

    def attach(self, frame, path, top, *, now=None, since=None, fresh=None):
        from .feed import read_frame
        path = Path(path)
        images = {"top": top}
        try:
            result = self._fuse(frame, path, images, read_frame, now, since, fresh)
        except (OSError, ValueError, cv.error, RecursionError, OverflowError):
            self.model.observe({})
            result = no_result("invalid_files", "配套照片或标注读取失败，请检查同名文件", "rejected")
        if self.model.profile is not None and "top" not in result.get("registered", ()):
            # A picture of the room can be perfectly sharp. Never paint the
            # historical deck grid over a view whose registration failed.
            frame.update(image="", slots={}, tracks=[], events=[], hidden_slots=[],
                         changed_fraction=None, geometry="unregistered_top")
            frame.pop("evidence", None)
        if self.vision is not None and now is None and frame["quality"] == "ok":
            self._suggest(result, images, path)
        frame["views"] = thumbnails(images)
        frame["multi"] = result
        # Associate only an unambiguous visible track. A coarse archive slot
        # and a projected optical centre are independent observations.
        slot = result["slot"]
        if slot != "unknown" and frame["quality"] == "ok":
            tracks = [t for t in frame["tracks"] if slot in t["slots"]]
            if len(tracks) == 1 and tracks[0]["status"] == "present" and tracks[0]["slots"] == [slot]:
                result["track_candidate"] = tracks[0]["id"]
        state = (result["reason"], result["label"], result["slot"],
                 result.get("visual_hint", {}).get("label"))
        if state != self.previous:
            result["changed"] = True
        self.previous = state
        return frame

    def _suggest(self, result, images, path):
        if result["timing"] != "verified":
            return
        if result["reason"] in ("estimated", "reference_match", "stereo_candidate"):
            # The three-view fit marks only the mouth. Include the rest of
            # the object in both oblique views, without using the room view.
            boxes = dict(result.get("boxes") or {})
            if {"front", "side"} <= boxes.keys():
                boxes = {v: boxes[v] for v in ("front", "side")}
            lip = result["method"] == "双视角拟合 · 第三路复核"
            for v, (x, y, w, h) in boxes.items():
                dx, dy = (w, h*.75) if lip else (.24*w, .16*h)
                left, top = max(0., x-dx), max(0., y-dy)
                bottom = y + h + (w*2.6 if lip and v != "top" else dy)
                boxes[v] = [left, top, min(1., x+w+dx)-left, min(1., bottom)-top]
        elif result["reason"] in ("registration", "need_third", "unknown", "no_shape"):
            # Explicit paired human crops can ask an identity question even
            # where metric height is unavailable. They never supply a name.
            focus = path.with_name(path.name[:-8] + "-focus.json")
            if not focus.is_file() or focus.is_symlink() or focus.stat().st_size > 4096:
                return
            try:
                boxes = parse_metadata(focus.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                return
            if (not isinstance(boxes, dict) or len(boxes) < 2 or not boxes.keys() <= images.keys()
                    or any(not isinstance(box, list) or len(box) != 4 or
                           any(type(x) not in (float, int) for x in box) for box in boxes.values())):
                return
        else:
            return
        if len(boxes) < 2:
            return
        hint = self.vision.suggest({v: images[v] for v in boxes}, boxes=boxes)
        result["visual_hint"] = hint
        if hint["consistent"] and not result["views"]:
            result.update(views=hint["views"], boxes=boxes, method="手工圈选 · 本机模型猜测")

    def _fuse(self, frame, path, images, read, now, since, fresh):
        match = match_views(path, archived=now is None)
        paths = {v: Path(match[v]) for v in VIEWS if match[v]}
        before = {v: _marker(p) for v, p in paths.items()}
        for v, p in paths.items():
            if v != "top":
                images[v] = read(p)
        issues = list(match["issues"])
        timing, skew = match["timing"], match.get("skew_ms")
        source = "sidecar" if "captured_at" in match else "none"
        if now is None and timing != "rejected":
            recorded = capture_times(path, paths, captured_at=match.get("captured_at"))
            if recorded is not None:
                # A mismatch in the original log cannot be repaired by a sidecar.
                source = "frames.jsonl"
                issues = [i for i in issues if i != "timing_unverified"] + recorded.get("issues", [])
                timing, skew = recorded["timing"], recorded.get("skew_ms")
        if now is not None:
            for v, (stamp, _, _) in before.items():
                if not max(since, now - fresh) < stamp / 1e9 <= now:
                    timing = "rejected"
                    issues.append(v + "_stale")
            if timing == "verified":
                times = match["captured_at"]
                if any(times[v] <= self.last_capture.get(v, -1.) for v in paths):
                    timing = "rejected"
                    issues.append("clock_reversed")
                else:
                    self.last_capture.update({v: times[v] for v in paths})
        if any(im is None for im in images.values()) or any(_marker(p) != before[v] for v, p in paths.items()):
            timing = "rejected"
            issues.append("partial_image")
        if timing == "rejected":
            self.model.observe({})
            reason = ("多路采集时间差超过 50 毫秒" if "timing_skew" in issues else
                      "照片、时间或原始记录不一致，请复核这组文件")
            result = no_result("pair_rejected", reason, "rejected")
        else:
            points = _points(path) if timing == "verified" else None
            result = self.model.observe(images, skew_ms=skew if timing == "verified" else None,
                                        quality=frame["quality"], points=points)
        result.update(timing=timing, skew_ms=skew, timing_source=source, issues=issues)
        return result
