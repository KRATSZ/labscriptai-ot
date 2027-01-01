"""Three native views per observation. Vision can veto, never authorize motion."""
from copy import deepcopy
from time import monotonic, time_ns

import cv2
import numpy as np
from verify import bev_deck_scanner as bev, first_run_plan as plans
from verify import occupancy_route as routes, win_fast_feedback

from . import canonical, digest, require, save, transport, VIEWS
from .site import NATIVE
from .vision_bridge import VisionBridge


def decode(frames):
    images = {}
    for view in VIEWS:
        image = cv2.imdecode(np.frombuffer(frames[view], np.uint8), cv2.IMREAD_COLOR)
        require(image is not None and image.shape[:2][::-1] == NATIVE[view][:2], "bad " + view)
        images[view] = image
    return images


class Deck:
    def __init__(self, task, report, frames, folder, cfg, relay, ask, batch):
        self.task, self.folder = task, folder
        self.cfg, self.relay, self.ask, self.batch = cfg, relay, ask, batch
        options = {}
        if task.get("allowed_b2") == "object":
            if cfg.get("object_background"):
                raw = {v: (cfg["object_background"] / (v + ".jpg")).read_bytes() for v in VIEWS}
                options["references"] = decode(raw)
                for v, img in raw.items():
                    with (folder / f"background-{v}.jpg").open("xb") as fp:
                        fp.write(img)
            if cfg.get("gallery"):
                options["gallery"] = cfg["gallery"]
        self.bridge = VisionBridge(decode(frames)["top"], **options)
        self.sequence = 0
        self.stamps = {v: report["cameras"][v]["sensor_ms"] for v in VIEWS}
        self.latest = self.optics = self.initial = None
        self.labels = {}
        self.paths = {}
        self.signature = None
        self.identity = None

    def confirm(self, subject):
        print("实拍", *self.paths.values(), sep="\n", flush=True)
        if subject == "PE200":
            slot = self.ask("? 黑色枪头盒外观相近。核实标签后输入 PE200 所在槽位，无法确认请回车 > ").strip()
            save(self.folder / "identity.json", dict(slot=slot, phase=self.sequence, model="PE200"))
            require(not self.task.get("reject_rack"), "取头槽型号被遮挡或与计划不符")
            if slot == "A2":
                self.labels["A2"] = routes.RACK
                if self.latest["slots"]["B2"]["kind"] == "tiprack_black_twin":
                    require(self.ask("? 请核对 B2 标签，确认请输入 PE50 > ").strip() == "PE50",
                            "B2 双胞胎身份未核实")
                    self.labels["B2"] = bev.TWINS[0]
            return dict(confirmed=slot == "A2", slot=slot)
        require(subject == "object" and self.signature, "陌生物缺少跨视角身份")
        height = self.ask("? B2 陌生物。请核实同一批次和实测外廓，输入高度 mm，无法确认请回车 > ").strip()
        return dict(confirmed=bool(height), signature=self.signature, height_mm=float(height) if height else None)

    def scan(self, rows, phase):
        self.sequence += 1
        stamp = time_ns()
        frames, cameras = transport.capture_three(self.cfg, relay=self.relay)
        skew, holds = transport.frame_checks(cameras)
        prefix = f"view-{self.sequence:03d}"
        for v in VIEWS:
            self.paths[v] = self.folder / f"{prefix}-{v}.jpg"
            with self.paths[v].open("xb") as f:
                f.write(frames[v])
        meta = dict(phase=phase, started_ns=stamp, received_ns=time_ns(), cameras=cameras, skew_ms=skew)
        save(self.folder / f"{prefix}.json", meta)
        require(not holds and all(cameras[v]["sensor_ms"] > self.stamps[v] for v in VIEWS),
                "三路不同步、过期或重复")
        self.stamps = {v: cameras[v]["sensor_ms"] for v in VIEWS}
        images = decode(frames)
        report = self.bridge.observe(images, seq=self.sequence, t=monotonic(), skew_ms=skew,
                                     deck=rows["deck_configuration"]["body"], modules=rows["modules"]["body"],
                                     confirmed_twins=self.labels)
        save(self.folder / f"{prefix}-scan.json", report)
        self.gray = cv2.cvtColor(images["top"], cv2.COLOR_BGR2GRAY)
        self.latest = report["state"]
        slots, change, multi = self.latest["slots"], report["change"], report["multiview"]
        require(set(slots) == set(bev.SLOTS) and not self.latest["differences"], "台面与配置不符")
        rack, other = slots["A2"], slots["B2"]
        require(rack["kind"] == "tiprack_black_twin" and rack.get("base") == "slot"
                and rack.get("labware") in (routes.RACK, "tiprack_black_twin"), "A2 不是预期 PE200，禁止取头")
        require(slots["D2"]["labware"] == plans.RESERVOIR and slots["A3"]["kind"] == "trash_bin"
                and slots["B1"].get("lid") == "closed", "槽体、废头箱或盖状态冲突")
        require(all(slots[k]["kind"] == "empty" for k in ("B3", "C2"))
                and all(slots[k]["kind"] in ("empty", bev.MAG) for k in ("C3", "D3")),
                "通道出现非预期物体")
        require(change["quality"] == "ok" and not change["hidden_slots"] and not change["tracks"]
                and not any(e["type"] in ("moved", "slot_changed") for e in change["events"])
                and multi.get("timing") == "verified" and multi["reason"] not in
                ("intrusion", "occluded", "duplicate_view", "blank", "unlinked", "repeated"),
                "台面变化、遮挡或三路不可信")
        permitted = self.task.get("allowed_b2")
        require((permitted is None and other["kind"] == "empty") or
                (permitted == "twins" and other["kind"] == "tiprack_black_twin") or
                (permitted == "object" and other["kind"] not in ("empty", "unknown?", bev.MAG)),
                "B2 出现非预期占位")
        require(not set(report["uncertain"]) - {"A2", "B2"}, "其他槽位身份不明")
        # Resolve a single visually ambiguous black rack independently of the policy.
        if not self.labels and permitted != "twins":
            require(self.confirm("PE200")["confirmed"], "PE200 未确认")
        for s, identity in self.labels.items():
            require(slots[s]["kind"] == "tiprack_black_twin", "已核实的枪头盒发生变化")
            slots[s].update(labware=identity, ambiguous=False, needs_user_confirm=False)
        status = "clear"
        details = {}
        if permitted == "twins" and not self.labels:
            status = "twins"
        elif permitted == "object":
            status = "object"
            require(self.batch and multi["slot"] == "B2" and len(set(multi["views"]) & set(VIEWS)) >= 2
                    and multi["label"] not in ("未知", "?", "", None), "B2 陌生物跨视角身份不明")
            identity = [other["kind"], other.get("labware"), multi["label"], self.batch]
            require(self.identity is None or self.identity == identity, "B2 物件身份发生变化")
            self.identity = identity
            self.signature = digest(canonical(identity))
            details.update(slot="B2", signature=self.signature, batch=self.batch,
                           height_mm=multi["height_mm"], matched_views=multi["views"])
            other["no_fly"] = True
        elif rack["wells"].get(self.task["tip_well"]) == "empty" and phase in ("observe", "rescan"):
            status = "missing"
            options = [w for w, value in rack["wells"].items()
                       if value == "full" and w[0] in "BCDEFG" and 2 <= int(w[1:]) <= 11]
            details["alternative_full"] = min(options, key=lambda w: (abs(int(w[1:])-6), w), default=None)
        if phase not in ("observe", "rescan"):
            require(self.labels.get("A2") == routes.RACK and not self.task.get("reject_rack"),
                    "PE200 所在槽未确认")
            if permitted == "object":
                require(self.task.get("height_mm") and
                        multi["height_mm"] in (None, self.task["height_mm"]), "B2 高度无法复核")
                other["height_mm"] = max(self.task["height_mm"], other["height_mm"])
            require(report["verdict"] == "PASS" or (phase == "pick_tip" and set(report["uncertain"]) == {"A2"}
                    and self.labels.get("A2") == routes.RACK), "视觉门禁未通过")
            routes.OccupancyGrid.from_world_state(self.latest)
        return dict(status=status, novel_liquid=self.task["liquid"] != "water", quality="ok",
                    capture=prefix, **details)

    def verify(self, well, *, picked):
        row = self.latest["slots"]["A2"]
        require(row["labware"] == routes.RACK and row["wells"].get(well) == ("empty" if picked else "full"),
                "A2 目标孔和取头状态冲突")
        if self.initial is None:
            require(not picked, "missing pre-pick frame")
            self.initial = deepcopy(self.latest)
            self.optics = win_fast_feedback.ScannedRack(routes.sample_config(row, self.gray))
            self.optics.select(self.gray, well)
        else:
            from verify.mission_flex import validate_scene
            validate_scene(self.latest, self.initial, picked=("A2", well) if picked else None)
            if picked:
                require(self.optics.observe(self.gray, well)["emptied"] is True, "取头后未确认空孔")
            else:
                require(self.optics.select(self.gray, well) == well, "枪头复核失败")
