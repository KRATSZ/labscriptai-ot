"""Read-only native top crops and per-position evidence from the PR15 camera bridge."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from time import monotonic

import numpy as np

if __package__:
    from .tip_detector import WEIGHTS_SHA256, Detector
    from .tip_projection import candidates
    from .tip_votes import Consensus, visual_votes
else:
    from tip_detector import WEIGHTS_SHA256, Detector
    from tip_projection import candidates
    from tip_votes import Consensus, visual_votes


def native_crop(image, grid):
    """Slice before resizing or warping. Keep enough context for rectification."""
    pitch = [np.linalg.norm(np.diff(grid, axis=a), axis=2) for a in (0, 1)]
    if min(np.median(p) for p in pitch) < 7:
        raise ValueError("Insufficient native grid resolution")
    pad = int(np.ceil(max(p.max() for p in pitch) * 1.7)) + 2
    start = np.floor(grid.min(axis=(0, 1))).astype(int) - pad
    end = np.ceil(grid.max(axis=(0, 1))).astype(int) + pad + 1
    if np.any(start < 0) or np.any(end > image.shape[1::-1]):
        raise ValueError("Cropped or incomplete grid")
    x, y = start
    return image[y : end[1], x : end[0]].copy(), start


def edges_supported(scores):
    return all(np.all(scores.max(axis=axis)[[0, -1]] >= 0.25) for axis in (0, 1))


class Recorder:
    def __init__(self, output, stream, model, detector):
        self.output = output
        self.stream = stream
        self.camera = model.cams["top"]
        self.catalog = model.catalog
        self.detector = detector
        self.history = Consensus()
        self.count = self.n_crops = self.usable = 0
        self.last_seq = self.last_pair = self.last_sample = -1
        self.error = None

    def __call__(self, packet):
        # A detached sink cannot surface exceptions directly to the bridge owner.
        if self.error is not None:
            return
        try:
            self.process(packet)
        except Exception as exc:
            self.error = exc
            raise

    def process(self, packet):
        import cv2 as cv

        start = monotonic()
        frame = packet["frame"]
        seq = packet["seq"]
        pair = packet.get("pair_index", seq)
        sample = packet.get("sample_index", pair)
        epoch = frame["tracking_epoch"]
        stamp = frame["time_ms"]
        if (
            type(seq) is not int
            or seq <= self.last_seq
            or type(pair) is not int
            or pair <= self.last_pair
            or type(sample) is not int
            or sample <= self.last_sample
            or sample > pair
            or not np.isfinite(stamp)
            or stamp != packet["times"]["top"]
            or (self.history.epoch is not None and epoch < self.history.epoch)
            or (self.history.epoch == epoch and stamp <= self.history.time)
        ):
            raise ValueError("Repeated or inconsistent source frame")
        skipped = (
            max(sample - self.last_sample, seq - self.last_seq) - 1
            if self.last_seq >= 0
            else 0
        )
        self.last_pair = pair
        self.last_sample = sample
        self.last_seq = seq
        if skipped:
            self.history = Consensus()
        self.history.begin(epoch, stamp)
        recovered = {o["id"] for o in frame["arrays"] if o.get("reacquired")}
        recovered.update(
            t["id"]
            for t in frame.get("tracking") or ()
            if t.get("state") == "recovered"
        )
        mapping = packet["top_to_calibrated"]
        row = {
            "seq": seq,
            "skipped": skipped,
            "pair_index": pair,
            "sample_index": sample,
            "tracking_epoch": epoch,
            "time_ms": stamp,
            "times": packet["times"],
            "tags": packet["tags"],
            "top_to_calibrated": mapping,
            "top_sha256": hashlib.sha256(packet["top_jpeg"]).hexdigest(),
            "racks": [],
            "rejected": [],
        }
        proposals = candidates(frame, self.camera, mapping, catalog=self.catalog)
        accepted = {item["id"] for item in proposals}
        for obj in [*frame["arrays"], *frame.get("continued", [])]:
            if obj["id"] not in accepted:
                spec = self.catalog.get(obj.get("model")) or {}
                reason = (
                    "No direct, unambiguous rack grid"
                    if spec.get("volume")
                    else "Not a confirmed tip rack"
                )
                row["rejected"].append(
                    {
                        "slot": obj.get("slot"),
                        "model": obj.get("model"),
                        "reason": reason,
                    }
                )
        if proposals:
            image = cv.imdecode(
                np.frombuffer(packet["top_jpeg"], np.uint8), cv.IMREAD_COLOR
            )
            if image is None or image.shape[1::-1] != tuple(self.camera.size):
                raise ValueError("Native JPEG does not match the calibrated top camera")
            for i, item in enumerate(proposals):
                try:
                    crop, origin = native_crop(image, item["grid"])
                    grid = item["grid"] - origin
                    scores = self.detector.scores(crop, grid)
                    votes = visual_votes(crop, grid, scores)
                except ValueError as e:
                    row["rejected"].append(
                        {"slot": item["slot"], "model": item["model"], "reason": str(e)}
                    )
                    continue
                path = f"crops/{seq:07d}-{i}.png"
                if not cv.imwrite(
                    str(self.output / path), crop, [cv.IMWRITE_PNG_COMPRESSION, 1]
                ):
                    raise OSError("Could not write native crop")
                self.n_crops += 1
                # A lattice shifted by one pitch may still match 84 circles.
                # Keep the native photo for review but suppress all cell indices
                # when the image detector cannot corroborate an entire edge.
                if not edges_supported(scores):
                    row["rejected"].append(
                        {
                            "slot": item["slot"],
                            "model": item["model"],
                            "crop": path,
                            "origin_px": origin.tolist(),
                            "reason": "Unverified outer row or column",
                        }
                    )
                    continue
                states = self.history.add(item, votes, restart=item["id"] in recovered)
                row["racks"].append(
                    {
                        **item,
                        "grid": grid.round(4).tolist(),
                        "crop": path,
                        "origin_px": origin.tolist(),
                        "states": states,
                        "scores": np.asarray(scores, dtype=float).round(4).tolist(),
                    }
                )
        self.history.finish()
        row["processing_ms"] = round((monotonic() - start) * 1000, 2)
        print(
            json.dumps(row, allow_nan=False, separators=(",", ":")),
            file=self.stream,
            flush=True,
        )
        self.count += 1
        if any(
            v != "unknown"
            for rack in row["racks"]
            for line in rack["states"]
            for v in line
        ):
            self.usable += 1


def replay(model, folder, sink):
    """Replay only original captured triplets. Never request a camera in this path."""
    from deck_calibration import VIEWS

    # Some sparse calibration recordings kept timestamps for unsaved groups.
    files = {int(p.stem.split("-")[0]): p for p in folder.glob("[0-9]*-top.jpg")}
    if not files:
        raise ValueError("No native camera triplets")
    with (folder / "frames.jsonl").open(encoding="utf8") as source:
        for line in source:
            meta = json.loads(line)
            seq = meta["index"]
            if seq not in files:
                continue
            top = files[seq]
            images = {
                k: top.with_name(top.name.replace("-top.", "-" + k + ".")).read_bytes()
                for k in VIEWS
            }
            times = meta["times"]
            frame = model.observe(times, images)
            frame["tracking_epoch"] = 0
            matrix = model.transforms.get("top")
            sink(
                {
                    "frame": frame,
                    "seq": seq,
                    "times": times,
                    "tags": None,
                    "top_to_calibrated": None if matrix is None else matrix.tolist(),
                    "top_jpeg": images["top"],
                }
            )


def live(model, profile, sink, seconds):
    from deck_live import Bridge

    def consume(packet):
        try:
            before = sink.usable
            sink(packet)
            if sink.count == 1 or sink.count % 50 == 0 or (not before and sink.usable):
                print(
                    f"Received {sink.count} groups, saved {sink.n_crops} crops, "
                    f"{sink.usable} groups with stable image evidence",
                    flush=True,
                )
        except Exception:
            # This bridge is owned by the recorder. Stop a failed recording
            # promptly without changing behavior of any independent viewer.
            bridge.deadline = 0
            raise

    bridge = Bridge(model, profile, native_sink=consume, sample_interval=0.1)
    try:
        bridge.deadline = monotonic() + seconds
        bridge.run()
    finally:
        bridge.deadline = 0
        bridge.close_native(timeout=None)
    if sink.error:
        raise sink.error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--world-model", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--weights", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--replay",
        type=Path,
        help="Directory with frames.jsonl and native JPEG triplets",
    )
    mode.add_argument(
        "--live-seconds",
        type=int,
        help="Opt in to a timed camera-only run via the local PR15 bridge",
    )
    args = parser.parse_args()
    if args.live_seconds is not None and not 1 <= args.live_seconds <= 600:
        parser.error("Expected 1 to 600 seconds")
    if args.output.exists():
        parser.error("Choose a new private output directory")
    import cv2 as cv
    import torch

    sys.path.insert(0, str(args.world_model.resolve()))
    from deck_live import from_config

    if __package__:
        from .tip_report import write_report
    else:
        from tip_report import write_report

    cv.setNumThreads(2)
    torch.set_num_threads(3)
    detector = Detector(args.weights, compact=True)
    model, profile, _ = from_config(args.config.resolve())
    try:
        folder = args.output
        folder.mkdir(parents=True, mode=0o700)
        (folder / "crops").mkdir()
        meta = {
            "schema": "flex.tip-evidence.v0.1",
            "observation_only": True,
            "source": "live" if args.live_seconds else "replay",
            "detector_size": [384, 288],
            "requested_sample_hz": 10 if args.live_seconds else None,
            "recording": args.replay.name if args.replay else None,
            "top_size": model.cams["top"].size,
            "weights_sha256": WEIGHTS_SHA256,
            "config_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
            "physical_occupancy": "unknown",
            "orientation": "unknown",
        }
        (folder / "source.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf8"
        )
        with (folder / "tips.jsonl").open("x", encoding="utf8") as stream:
            recorder = Recorder(folder, stream, model, detector)
            if args.replay:
                replay(model, args.replay, recorder)
            else:
                live(model, profile, recorder, args.live_seconds)
    finally:
        model.close()
    if not recorder.count:
        parser.error("No synchronized samples were received")
    write_report(folder)
    if not recorder.usable:
        print(
            "No stable image evidence. Do not score this recording as an empty rack.",
            file=sys.stderr,
        )
    print(
        f"{recorder.count} samples, {recorder.n_crops} native crops. Review {folder / 'index.html'}"
    )


if __name__ == "__main__":
    main()
