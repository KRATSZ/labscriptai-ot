"""Attended CheckBench bridge. Import, construction and QC never create a run."""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

from verify import (env_config, first_run_clearance as clearance,
                    first_run_plan as plans, general_pressure_model as general,
                    m1_pressure, occupancy_route as routes, sentinel_qc)

from . import VIEWS, canonical, digest, load, require, save, transport
from .liquid_probe import STEPS, classify, plate_qc
from .live_io import FlexIO
from .live_vision import Deck
from .site import load_site


def _read(path):
    def unique(items):
        row = dict(items)
        require(len(row) == len(items), "duplicate key in evidence")
        return row
    data = json.loads(Path(path).read_bytes(), object_pairs_hook=unique)
    canonical(data)  # reject nonfinite input
    return data


def load_profiles(cfg):
    require(cfg.get("calibration_kit") and cfg.get("sentinel_profile"),
            "site_local.json 缺 calibration_kit 或 sentinel_profile，禁止用模拟基线")
    kit = Path(cfg["calibration_kit"])
    model = env_config.load_calibration(env_config.SITE, "general_pressure_model",
                                        path=kit / "live_general_pressure_model.json")
    m1 = env_config.load_calibration(env_config.SITE, "m1_profile",
                                    path=kit / "live_pressure_profile_30ul.json")
    qc = _read(cfg["sentinel_profile"])
    require(all(item.get("source_mode") == "live" for item in (model, m1, qc)),
            "真实压力与哨兵标定缺失")
    general.predict_delta_pa(30, model)
    require(model["liquid"] == "water" and 30 in model["volumes_ul"] and model.get("hold_ms") == 500
            and m1["model"] == m1_pressure.MODEL and m1["status"] == "calibrated"
            and (m1["volume_ul"], m1["flow_ul_s"]) == (30, 25)
            and m1["limits_pa"] == m1_pressure.limits(m1["groups"]), "压力标定范围不符")
    refs = {k: qc[k]["baseline"] for k in ("standard", "blank")}
    check = sentinel_qc.evaluate_plate(dict(source_mode="live", unit="post_hold_pa", **refs), qc)
    require(check["verdict"] == "PASS" and set(refs["standard"]) == {"A1"}
            and set(refs["blank"]) == {"A2"}, "独立哨兵标定无效")
    return dict(model=model, m1=m1, qc=qc)


def _previous_actions(folder, task):
    """Include all groups and both phases. One observed action belongs to one plate."""
    if len(folder.parents) < 3:
        return set()
    root = folder.parents[2]
    if not (root / "freeze.jsonl").is_file():
        return set()
    require(digest((root / "freeze.jsonl").read_bytes()) == task["freeze_id"],
            "冻结编号不符")
    return {trace["action_id"] for phase in ("smoke", "official")
            for file in (root / phase).glob("*/*/pressure.json")
            for trace in load(file).values() if trace.get("action_id")}


def _plate(task, cfg):
    """Per-plate, separately acquired control/trial S0 evidence. Never use a calibration trace."""
    require(cfg.get("plate_inbox"), "未配置逐板原始证据目录 plate_inbox")
    folder = Path(cfg["plate_inbox"])
    path = folder / task["freeze_id"] / task["plate_id"] / "controls.json"
    require(path.resolve().is_relative_to(folder.resolve()), "invalid plate path")
    data = _read(path)
    require(data["source_mode"] == "live" and data["robot_serial"] == cfg["robot_serial"]
            and all(data[k] == task[k] for k in ("freeze_id", "plate_id")), "板号或来源不符")
    return path.parent, data


def _verified(state, plan, delay):
    """Recompute the exact scanner geometry and every actual engine leg at each boundary."""
    plans.validate(plan)
    baseline = dict(plan, flow_ul_s=25)
    sim = routes.simulate(state, baseline)
    exact = sim
    if delay:
        require((plan["flow_ul_s"], delay) in STEPS, "未验证的试吸档位")
        schedule = [(step, role, "D2", plan[role], 30, plan["flow_ul_s"])
                    for step, role in (("aspirate", "source"), ("dispense", "receiver"))]
        route = routes.compile_route(state, plan, schedule)
        exact = routes.verify_route(state, route)
        require(route["segments"] == sim["route"]["segments"], "变速后路线变化")
    route = exact["route"]
    require(exact["source_mode"] == "sim" and exact["opentrons"] == "9.0.0"
            and exact["verified_horizontal_legs"] == len(route["segments"]) > 0
            and exact["commands"] == [[c["commandType"], "succeeded"] for c in route["commands"]]
            and route["minimum_z_clearance_mm"] >= clearance.MIN_VERTICAL
            and route["min_xy_gap_mm"] >= max(clearance.MIN_XY, routes.MARGIN)
            and route["waste_slot"] == "A3", "未逐段验证安全间隙")
    return sim, exact


class LiveFlexBackend:
    source_mode = "live"
    uses_occupancy = True

    def __init__(self, task, report, frames, folder, *, site, relay, operator_ack, profiles,
                 plate, inbox):
        self.task, self.profiles, self.inbox = task, profiles, inbox
        self.plate = plate
        self.io = FlexIO(site, folder, relay)
        save(self.io.folder / "controls.json", plate)
        self.deck = Deck(task, report, frames, self.io.folder, site, self.io.relay,
                         operator_ack, plate.get("batch"))
        self.plan = dict(run_id=str(uuid4()), operator=site.get("operator", ""),
                         liquid=task["liquid"], tip_slot="A2", tip_rack=routes.RACK,
                         tip_well=task["tip_well"], reservoir_slot="D2", source="A1", receiver="A2",
                         volume_ul=task["volume_ul"], flow_ul_s=25, source_z_mm=2, receiver_z_mm=5,
                         predictions={step: dict(predicted_success=True, confidence=.5,
                                                model_version="v1-standard-start") for step in plans.STEPS})
        self.trial_count = self.index = self.last_trial_end = 0
        self.delay = 0
        self.pending = self.exact = self.last_reply = None
        self.stopped = False
        self.picked = False
        self.used = set(profiles["model"]["training_actions"]) | set(profiles["m1"]["action_ids"])
        self.used.update(_previous_actions(folder, task))
        self.controls = {k: plate[k] for k in ("standard", "blank") if k in plate}
        for trace in self.controls.values():
            self.consume_trace(trace)
            require(trace.get("action") == "aspirate" and trace.get("volume_ul") == 30
                    and trace.get("flow_ul_s") == 25, "哨兵曲线与清水基准档位不符")
        self.isolated = plate_qc(self.controls, "live", profiles["qc"])["isolated"]

    def consume_trace(self, trace):
        action = trace.get("action_id")
        require(trace.get("source_mode") == "live" and trace.get("run_id")
                and isinstance(action, str) and action and action not in self.used
                and not trace.get("sensor_conflict") and not trace.get("pressure_error"),
                "压力来源不明、回执重复或传感器冲突")
        self.used.add(action)

    def latch_stop(self):
        self.stopped = True
        self.pending = None

    def active(self):
        require(not self.stopped and not self.isolated, "已隔离或锁停")

    def capture(self, op, args):
        self.active()
        require(self.index == 0 and not self.io.history, "禁止取头后尝试恢复")
        if op in ("observe", "rescan"):
            result = self.deck.scan(self.io.snapshot(), op)
        elif op == "confirm":
            result = self.deck.confirm(args["subject"])
        elif op == "trial":
            result = self.trial(args)
        else:
            raise ValueError("不支持的观察")
        return dict(result, source_mode="live", http_status=200)

    def trial(self, args):
        # These are separate, single-use, supervised pressure trials. No robot
        # retry, purge or disposal can be triggered by a bad curve.
        i = self.trial_count
        require(i < len(STEPS) and (args["flow_ul_s"], args["delay_s"]) == STEPS[i],
                "试吸档位或次数错误")
        self.trial_count += 1
        path = self.inbox / f"trial-{i+1}.json"
        print(f"第 {i+1} 档独立压力回执 {args['flow_ul_s']} µL/s，延时 {args['delay_s']} s\n{path}",
              flush=True)
        data = _read(path)
        save(self.io.folder / f"trial-{i+1}.json", data)
        trace = data["trace"]
        require(all(data[k] == self.plate[k] for k in ("freeze_id", "plate_id", "robot_serial"))
                and data["source_mode"] == "live" and data["http_status"] == 200
                and data["liquid"] == self.task["liquid"] and data["safe_end"] is True
                and trace["action"] == "aspirate" and trace["capture_complete"] is True
                and data["simulation_ok"] is True and data["clearance_ok"] is True
                and data["command_id"] == trace["action_id"] and type(data["tips_used"]) is int
                and data["tips_used"] == 1 and not data.get("sensor_conflict") and not data.get("safety_stop")
                and data["drawn_ul"] == trace["volume_ul"] == 30
                and data["delay_s"] == args["delay_s"] and trace["flow_ul_s"] == args["flow_ul_s"]
                and trace["window_ms"][1] - trace["plunger_end_ms"] >= args["delay_s"] * 1000
                and type(data["started_ns"]) is type(data["ended_ns"]) is int
                and data["ended_ns"] > data["started_ns"] > self.last_trial_end
                and data["ended_ns"] - data["started_ns"] >=
                (trace["window_ms"][1] - trace["window_ms"][0] + 500) * 1e6,
                "试吸回执或安全终点未核实")
        self.last_trial_end = data["ended_ns"]
        self.consume_trace(trace)
        outcome = classify(trace, self.profiles["model"])
        if outcome["verdict"] == "PASS":
            self.plan["flow_ul_s"], self.delay = STEPS[i]
            self.plan["delay_s"] = self.delay
        # Existing verify routes authorize water only. A pressure match cannot
        # extend that physical scope to a new substance.
        return dict(data, release_authorized=self.plan["liquid"] == "water")

    def prepare(self, action, params):
        self.active()
        require(self.index < 4 and action == plans.STEPS[self.index], "禁止重复或跳步")
        if action == "pick_tip":
            self.plan["tip_well"] = params["well"]

    def read(self, action, n):
        self.active()
        self.last_reply = None
        rows = self.io.snapshot()
        self.deck.scan(rows, action)
        self.deck.verify(self.plan["tip_well"], picked=self.picked)
        tools = plans._page(rows, "instruments")
        left, = (tool for tool in tools if tool["mount"] == "left")
        require(left["ok"] is True and left["state"]["tipDetected"] is self.picked, "枪头传感器冲突")
        obstacles = sorted(s for s, r in self.deck.latest["slots"].items() if r["kind"] != "empty")
        return dict(ok=True, source_mode="live", door=rows["door"]["body"]["data"]["status"],
                    estop=rows["estop"]["body"]["data"]["status"], http_status=rows["instruments"]["http_status"],
                    position_ok=True, at_high=True, observations=dict(fresh=True,
                    pressure_ready=not self.isolated, tipDetected=self.picked, obstacles=obstacles))

    def validate(self, action, params, obstacles):
        self.active()
        require(self.pending is None and self.index < 4 and action == plans.STEPS[self.index],
                "步骤未授权或已经消费")
        expected = dict(pick_tip=dict(well=self.plan["tip_well"]),
                        aspirate=dict(well="D2/A1", volume_ul=30, z_mm=2, flow_ul_s=self.plan["flow_ul_s"]),
                        dispense=dict(well="D2/A2", volume_ul=30), drop_tip=dict(slot="A3", x_mm=0))
        require(params == expected[action] and self.deck.initial, "参数或台面未核实")
        plan = dict(self.plan)
        delay = plan.pop("delay_s", 0)
        self.sim, exact = _verified(self.deck.initial, plan, delay)
        route = exact["route"]
        require(self.exact is None or self.exact == route, "已绑定的路线发生变化")
        self.exact = route
        save(self.io.folder / f"{action}-simulation.json", exact)
        checked = dict(action=action, params=params, obstacles=sorted(obstacles), delay_s=delay,
                       simulation_ok=True, clearance_ok=True, route_hash=digest(canonical(route)))
        self.pending = deepcopy(checked)
        return checked

    def dispatch(self, action, params, route):
        self.active()
        require(self.pending is not None and route == self.pending and action == route["action"]
                and params == route["params"] and route["route_hash"] == digest(canonical(self.exact)),
                "未验证或重复下发")
        self.pending = None
        self.index += 1
        try:
            if action == "pick_tip":
                self.io.setup(self.plan)
            gate_plan = {k: v for k, v in self.plan.items() if k != "delay_s"}
            self.deck.scan(self.io.snapshot(), "locked-" + action)
            self.deck.verify(self.plan["tip_well"], picked=self.picked)
            self.io.guard(dict(gate_plan, flow_ul_s=25), action, self.deck.initial, self.sim)
            ids, trace = self.io.step(action, self.exact, self.delay)
            self.picked = action != "drop_tip"
            reply = self.last_reply = dict(source_mode="live", ok=True, confirmed=True,
                http_status=200, command_ids=ids, capture_complete=True, run_id=self.io.uid,
                door="closed", estop="disengaged", position_ok=True, at_high=self.picked,
                checkpoint="A3_disposal" if not self.picked else action,
                verified_disposal=not self.picked, observations=dict(tipDetected=self.io.tip))
            if action == "pick_tip":
                self.deck.scan(self.io.snapshot(), "after-pick")
                self.deck.verify(self.plan["tip_well"], picked=True)
            if action == "aspirate":
                self.consume_trace(trace)
                pressure = classify(trace, self.profiles["model"])
                primary = general.classify_multi_volume(trace, self.profiles["model"])
                label = primary["label"]
                if self.plan["flow_ul_s"] == 25:
                    label = m1_pressure.classify_trace(trace, self.profiles["m1"])
                verified = (pressure["verdict"] == "PASS" and label == primary["label"] == m1_pressure.WATER
                            and primary["calibrated"] and trace["volume_ul"] == self.plan["volume_ul"]
                            and trace["flow_ul_s"] == self.plan["flow_ul_s"]
                            and trace["window_ms"][1] - trace["plunger_end_ms"] >= self.delay * 1000)
                reply["observations"].update(volume_state="liquid" if verified else "unknown",
                    pressure=dict(trace=trace, label=label, verdict="PASS" if verified else "UNKNOWN",
                                  assessment=pressure))
                require(verified, "压力 UNKNOWN 或独立判别冲突，禁止继续")
            if action == "drop_tip":
                self.io.finish()
            return reply
        except (Exception, KeyboardInterrupt):
            self.latch_stop()
            raise


def build_live_session(task, preflight_report, preflight_frames, folder, *, site=None, relay=None,
                       operator_ack=None):
    require(preflight_report.get("holds") == [], "预检未通过")
    cfg = site or load_site()
    require(isinstance(cfg.get("operator"), str) and cfg["operator"].strip()
            and cfg["operator"].strip().lower() != "unknown", "缺少当班操作员姓名")
    rows = preflight_report["receipts"]
    require([r.get("path") for r in rows] == list(transport.PATHS)
            and all(r.get("method") == "GET" and r.get("status") == 200 for r in rows)
            and not transport._state_holds(cfg, rows), "预检回执无效")
    skew, holds = transport.frame_checks(preflight_report["cameras"])
    require(set(preflight_frames) == set(VIEWS) and not holds and preflight_report["skew_ms"] == skew,
            "预检图像不完整或时钟不一致")
    profiles = load_profiles(cfg)
    inbox, plate = _plate(task, cfg)
    profiles["plate"] = {k: plate[k] for k in ("freeze_id", "plate_id", "robot_serial")}
    profiles["operator"] = cfg["operator"]
    backend = LiveFlexBackend(task, preflight_report, preflight_frames, Path(folder), site=cfg,
                              relay=relay, operator_ack=operator_ack or input,
                              profiles=profiles, plate=plate, inbox=inbox)
    return transport.AttendedSession(backend, profiles, backend.controls, backend.capture)
