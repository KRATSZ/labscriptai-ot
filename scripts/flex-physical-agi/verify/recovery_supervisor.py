"""M5 water-only supervisor. No transport, no replay of unconfirmed motion.

Backends normalize interlocks separately from observations. Each dispatch is ONE
bounded operation ending at a confirmed high checkpoint (or a monitored pause).
The adapter owns continuous interlocks and interruption, including during a move.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Protocol
from urllib.error import HTTPError

from . import finite, ledger, m1_pressure
from .lid_and_gripper_vision import inspect_thermocycler_lid
from .storage_janitor import atomic_write
from .calibration_identity import check as check_identity, check_pressure
from .env_config import SITE, load_calibration

MODULES = ("open_lid", "move_plate", "close_lid")
UNSAFE = {"clogged", "partial_unknown", "ambiguous_volume"}


@dataclass(frozen=True)
class TransferGoal:
    rounds: int = 1
    volume_ul: float = 30
    source_well: str = "D2/A1"
    target_well: str = "D2/A2"
    backup_sources: tuple[str, ...] = ()
    source_z_mm: float = 2.0
    min_z_mm: float = 1.0
    max_retries: int = 2
    module_steps: tuple[str, ...] = ()
    max_fault_rounds: int = 3

    def __post_init__(self):
        sources = (self.source_well, *self.backup_sources)
        if (type(self.rounds) is not int or self.rounds < 1
                or type(self.max_retries) is not int or not 0 <= self.max_retries <= 2
                or type(self.max_fault_rounds) is not int or self.max_fault_rounds < 1
                or not finite(self.volume_ul) or self.volume_ul != 30
                or not all(map(finite, (self.min_z_mm, self.source_z_mm)))
                or not 1 <= self.min_z_mm <= self.source_z_mm <= 10
                or len(set(sources)) != len(sources) or self.target_well in sources
                or any(not re.fullmatch(r"D2/A([1-9]|1[0-2])", w)
                       for w in (*sources, self.target_well))
                or any(step not in MODULES for step in self.module_steps)):
            raise ValueError("超出 M5 清水演练范围")
        object.__setattr__(self, "backup_sources", tuple(self.backup_sources))
        object.__setattr__(self, "module_steps", tuple(self.module_steps))


@dataclass
class WorkingMemory:
    blacklisted_wells: set[str] = field(default_factory=set)
    used_wells: set[str] = field(default_factory=set)
    learned_source_z_mm: dict[str, float] = field(default_factory=dict)
    active_source_well: str | None = None
    deck_obstacles: set[str] = field(default_factory=set)
    recovery_events: list[dict] = field(default_factory=list)
    completed_rounds: int = 0
    consecutive_fault_rounds: int = 0
    hard_stop: bool = False
    guidance: str = ""


class Backend(Protocol):
    """read/service never move. validate simulates the exact proposed command.
    dispatch must consume only that checked plan, with a final interlock check.
    latch_stop inhibits new commands, never sends a home/lift or a retry.
    """
    source_mode: str

    def read(self, step: str, round_no: int) -> dict: ...
    def service(self, operation: str, delay_s: float) -> dict: ...
    def validate(self, action: str, params: dict, obstacles: frozenset[str]) -> dict: ...
    def dispatch(self, action: str, params: dict, route: dict) -> dict: ...
    def latch_stop(self) -> None: ...


class Hold(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def check(row):
    """Hard faults always win, including simultaneous recoverable observations."""
    require(row.get("door") == "closed", "舱门未确认关闭，请检查舱门")
    require(row.get("estop") == "disengaged", "急停未解除，请现场检查")
    require(row.get("ok") is True and row.get("position_ok") is True
            and (row.get("at_high") is True or (row.get("checkpoint") == "A3_disposal"
                 and row.get("verified_disposal") is True and row.get("source_mode") == "live"))
            and not row.get("collision")
            and not row.get("error") and 200 <= row.get("http_status", 200) < 300,
            "硬件、通信或位置异常，请核对碰撞与实际高度")
    obs = row.get("observations", {})
    pressure = obs.get("pressure", {})
    for item in (row, obs, pressure):
        for key in ("label", "volume", "volume_state", "fault", "pressure_class"):
            if item.get(key) in UNSAFE:
                raise Hold(f"{item[key]}，请核对堵头和持液量，禁止重吸")
    require(not obs.get("sensor_error") and not obs.get("storage_error"),
            "传感器或证据存储异常")
    return obs


class RecoverySupervisor:
    allowed_modes = ("sim", "replay")

    def __init__(self, backend: Backend, goal: TransferGoal, folder, *,
                 pressure_profile=None, lid_profile=None):
        self.backend, self.goal, self.folder = backend, goal, Path(folder)
        self.memory = WorkingMemory()
        self.mode = backend.source_mode
        if self.mode not in self.allowed_modes:
            raise ValueError("M5 仅允许离线仿真或回放")
        if pressure_profile is None:
            pressure_profile = load_calibration(SITE, "m1_profile")
        elif self.mode != "sim":
            check_pressure(SITE, pressure_profile)
        if lid_profile is None:
            lid_profile = load_calibration(SITE, "m2_profile")
        elif self.mode != "sim":
            check_identity(SITE, "m2_profile", lid_profile)
        self.pressure, self.lid = pressure_profile, lid_profile
        self.path = self.folder / "live.jsonl"
        self.round = 0
        self.step = "preflight"
        self.retries = 0
        self.fault_round = False
        self.pending = None

    def _record(self, action, verdict, detail):
        ledger.record_outcome(self.path, self.folder.name, action, verdict, None,
                              "M5 清水演练，未独立计量",
                              [dict(round=self.round, step=self.step, **detail)],
                              source_mode=self.mode)

    def _finish_motion(self, verdict, **detail):
        if self.pending is not None:
            action, evidence = self.pending
            self._record(action, verdict, {**evidence, **detail})
            self.pending = None

    def _save(self):
        data = dict(asdict(self.memory), source_mode=self.mode, goal=asdict(self.goal),
                    recovered=any(e.get("recovered") for e in self.memory.recovery_events))
        atomic_write(self.folder / "recovery_trace.json",
                     json.dumps(data, ensure_ascii=False, indent=2, default=sorted,
                                allow_nan=False).encode(), replace=True)

    def _recover(self, reason, policy, **details):
        m = self.memory
        if not self.fault_round:
            self.fault_round = True
            m.consecutive_fault_rounds += 1
        require(m.consecutive_fault_rounds < self.goal.max_fault_rounds,
                f"连续 {m.consecutive_fault_rounds} 轮故障，{reason}")
        require(self.retries < self.goal.max_retries, f"单步自救预算用尽，{reason}")
        self.retries += 1
        event = dict(round=self.round, step=self.step, attempt=self.retries,
                     reason=reason, policy=policy, recovered=False, **details)
        m.recovery_events.append(event)
        self._save()
        self._record("recovery", "UNKNOWN", {"abnormal": True, "event_detail": event.copy()})

    def _service(self, operation):
        # Service operations are restricted to observation channels.
        result = self.backend.service(operation, .1 * 2 ** (self.retries - 1))
        check(result)
        require(result.get("ready") is True, "观察通道恢复失败")

    def _read(self, *, corridor=False, pause_id=None):
        while True:
            try:
                row = self.backend.read(self.step, self.round)
            except (ConnectionError, TimeoutError, HTTPError) as exc:
                if isinstance(exc, HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                    raise Hold(f"只读请求被拒绝 HTTP {exc.code}") from exc
                self._recover("read_disconnect", "reconnect")
                self._service("reconnect")
                continue
            obs = check(row)
            if pause_id is not None:
                require(obs.get("paused") is True and obs.get("pause_id") == pause_id,
                        "夹爪暂停状态不明")
            if corridor and obs.get("corridor_clear") is not True:
                self._recover("corridor_blocked", "wait_clear")
                self._service("wait_clear")
                continue
            if obs.get("fresh") is False:
                self._recover("stale_frame", "recapture")
                self._service("recapture")
                continue
            require(obs.get("fresh") is True, "缺少新鲜观测")
            if obs.get("drift") is True:
                self._recover("thermal_drift", "register_homography")
                self._service("register_homography")
                continue
            require(obs.get("drift") is False, "顶视配准未确认")
            if self.step == "aspirate" and obs.get("pressure_ready") is not True:
                self._recover("pressure_stream", "restart_pressure")
                self._service("restart_pressure")
                continue
            new = set(obs["obstacles"]) - self.memory.deck_obstacles
            if new:
                self.memory.deck_obstacles.update(new)
                self._recover("deck_changed", "replan", obstacles=sorted(new))
                continue
            return obs

    def _motion(self, action, **params):
        obstacles = frozenset(self.memory.deck_obstacles)
        route = self.backend.validate(action, params.copy(), obstacles)
        require(route.get("clearance_ok") is True and route.get("simulation_ok") is True,
                "无安全通路或模拟未通过，请检查台面及废料箱")
        require(route.get("action") == action and route.get("params") == params
                and route.get("obstacles") == sorted(obstacles), "模拟路线与待执行动作不一致")
        require(self.pending is None, "前一动作仍未核对")
        self.pending = action, dict(params=params, waypoints=route.get("waypoints", []))
        try:
            result = self.backend.dispatch(action, params.copy(), route)
        except Hold:
            raise
        except Exception as exc:
            raise Hold(f"{action} 执行状态不明，禁止重发，核对命令历史 ({type(exc).__name__})") from exc
        self.pending[1].update(confirmed=result.get("confirmed") is True,
                               command_ids=result.get("command_ids", []))
        require(result.get("confirmed") is True, f"{action} 运动未确认，禁止重发")
        obs = check(result)
        require(not obs.get("pressure_error") and result.get("capture_complete", True) is True,
                "动作后证据不全，持液量不明，禁止重发")
        if obs.get("fresh") is False:
            require(action in ("pick_tip", "drop_tip", "open_lid", "close_lid"),
                    "动作后观测过期，禁止重发")
            self._recover("stale_frame", "recapture")
            self._service("recapture")
            obs = self._read()
        return obs

    def _pick(self):
        m = self.memory
        while True:
            view = self._read()
            require(view.get("tipDetected") is False and view.get("volume_state") == "empty",
                    "枪嘴仍有头或状态不明，禁止叠取")
            pattern = r"[A-F](?:[2-9]|10)" if self.mode == "live" else r"[B-G][2-9]"
            candidates = [w for w in view["full_wells"] if re.fullmatch(pattern, w)
                          and w not in m.blacklisted_wells | m.used_wells]
            require(candidates, "没有可安全取用的满头孔，请检查枪头架")
            well = candidates[0]
            obs = self._motion("pick_tip", well=well)
            if obs.get("tipDetected") is True and obs.get("emptied") is True:
                m.used_wells.add(well)
                return
            require(obs.get("tipDetected") is False or obs.get("emptied") is False,
                    "取头结果不明，请检查枪嘴")
            m.blacklisted_wells.add(well)
            self._finish_motion("FAIL", well=well)
            self._recover("well_not_emptied" if obs.get("emptied") is False else "missing_tip",
                          "next_full_well", well=well)

    def _label(self, obs):
        pressure = obs.get("pressure", {})
        if "trace" in pressure:
            trace = pressure["trace"]
            require(trace.get("action") == "aspirate", "压力窗口动作不符")
            label = m1_pressure.classify_trace(trace, self.pressure)
            require(pressure.get("label", label) == label, "压力分类冲突")
            return label
        require(pressure.get("calibrated", True) is True, "压力判定未标定")
        if self.mode == "replay":
            require(pressure.get("calibrated") is True and
                    pressure.get("calibration_id") == self.pressure["model"] + "/" + self.pressure["run_id"],
                    "压力标定不匹配")
        return pressure.get("label")

    def _aspirate(self):
        m, g = self.memory, self.goal
        source = m.active_source_well or g.source_well
        sources = (g.source_well, *g.backup_sources)
        z = m.learned_source_z_mm.get(source, g.source_z_mm)
        deepened = False
        while True:
            view = self._read()
            require(view.get("tipDetected") is True and view.get("volume_state") == "empty",
                    "吸液前未确认空头，禁止重吸")
            require(g.min_z_mm <= z <= 10, "吸液深度越界")
            obs = self._motion("aspirate", well=source, z_mm=z, volume_ul=g.volume_ul, flow_ul_s=25)
            require(obs.get("tipDetected") is True, "吸液后枪头未确认")
            label = self._label(obs)
            if label == m1_pressure.WATER:
                require(obs.get("volume_state") == "liquid", "持液状态冲突，禁止分液")
                m.learned_source_z_mm[source] = z
                m.active_source_well = source
                return
            require(label == m1_pressure.AIR and obs.get("volume_state") == "empty",
                    "压力或持液量不明，禁止重吸及分液")
            self._finish_motion("FAIL", pressure=label)
            previous = source
            if not deepened and z > g.min_z_mm:
                z = max(g.min_z_mm, z - .5)
                deepened = True
                policy = "deepen"
            else:
                index = sources.index(source) + 1
                require(index < len(sources), "空吸且无可用备用清水槽")
                source = sources[index]
                z = m.learned_source_z_mm.get(source, g.source_z_mm)
                policy = "backup_source"
            self._recover(label, policy, previous=previous, source=source, z_mm=z)
            # The plunger may have moved even though no water was acquired.
            state = self._read()
            require(state.get("tipDetected") is True and state.get("volume_state") == "empty",
                    "空吸复核失败，禁止复位")
            reset = self._motion("reset_air", well=previous)
            require(reset.get("empty_confirmed") is True and reset.get("plunger_ready") is True,
                    "空吸后柱塞或空头未确认")
            self._finish_motion("PASS")

    def _dispense(self):
        state = self._read()
        require(state.get("tipDetected") is True and state.get("volume_state") == "liquid",
                "分液前持液未确认")
        obs = self._motion("dispense", well=self.goal.target_well, volume_ul=self.goal.volume_ul)
        require(obs.get("volume_state") == "empty" and obs.get("tipDetected") is True,
                "分液结果不明，禁止补打")

    def _drop(self):
        for offset in (0, 3):
            state = self._read()
            require(state.get("volume_state") == "empty" and state.get("tipDetected") is True,
                    "退头前枪头或持液异常")
            obs = self._motion("drop_tip", slot="A3", x_mm=offset)
            if obs.get("tipDetected") is False:
                return
            require(obs.get("tipDetected") is True and not offset, "退头未确认，请检查废料箱")
            self._finish_motion("FAIL", tipDetected=True)
            self._recover("tip_stuck", "offset_drop", x_mm=3)

    def _lid_state(self, obs):
        require(obs.get("module_idle") is True and obs.get("module_fault") is False,
                "热循环仪忙碌或故障")
        if "top_gray" in obs:
            return inspect_thermocycler_lid(obs["top_gray"], obs.get("side_gray"), self.lid)["state"]
        return obs.get("lid_state")

    def _lid(self):
        target = "open" if self.step == "open_lid" else "closed"
        state = self._lid_state(self._read())
        sent = 0
        while state != target:
            if state == "unknown":
                self._recover("occluded", "wait_lid")
                self._service("wait_lid")
                state = self._lid_state(self._read())
                continue
            require(state in ("open", "closed") and sent < 2, "盖未到位，请现场检查")
            if sent:
                self._recover("lid_not_seated", "retry_lid")
                # The lid may have arrived while waiting. Never reissue on a stale mismatch.
                state = self._lid_state(self._read())
                if state in (target, "unknown"):
                    continue
                require(state in ("open", "closed"), "盖状态未确认")
                self._finish_motion("FAIL", lid_state=state)
            state = self._lid_state(self._motion(self.step))
            sent += 1
        if not sent:
            self._record(self.step, "UNKNOWN", dict(already_at_target=True, recovered=self.retries > 0))

    def _plate(self):
        self._read(corridor=True)
        obs = self._motion("move_plate")
        resumed = set()
        while obs.get("corridor_clear") is not True:
            require(obs.get("paused") is True and obs.get("pause_id"), "夹爪未确认安全暂停")
            require(obs["pause_id"] not in resumed, "重复暂停回执，禁止重发")
            self._finish_motion("UNKNOWN", paused=True)
            self._recover("corridor_intrusion", "wait_clear")
            self._service("wait_clear")
            self._read(corridor=True, pause_id=obs["pause_id"])
            resumed.add(obs["pause_id"])
            obs = self._motion("resume_plate", pause_id=obs["pause_id"])
        require(obs.get("seated") is True and obs.get("released") is True, "搬板未确认")

    def _run_step(self, step):
        self.step, self.retries = step, 0
        m = self.memory
        start = len(m.recovery_events)
        handlers = dict(pick_tip=self._pick, aspirate=self._aspirate, dispense=self._dispense,
                        drop_tip=self._drop, move_plate=self._plate,
                        open_lid=self._lid, close_lid=self._lid)
        handlers[step]()
        for event in m.recovery_events[start:]:
            event["recovered"] = True
        self._finish_motion("PASS" if self.mode == "sim" else "UNKNOWN",
                            recovered=self.retries > 0, retries=self.retries)
        if self.retries:
            self._save()

    def run(self):
        m = self.memory
        self.folder.mkdir(parents=True, exist_ok=True)
        if any(self.folder.iterdir()) or m.hard_stop or m.completed_rounds:
            raise ValueError("须使用新的运行目录，禁止自动续发")
        lock = self.folder / "active.lock"
        lock.touch(exist_ok=False)
        try:
            for self.round in range(1, self.goal.rounds + 1):
                self.fault_round = False
                for step in (*self.goal.module_steps, "pick_tip", "aspirate", "dispense", "drop_tip"):
                    self._run_step(step)
                if not self.fault_round:
                    m.consecutive_fault_rounds = 0
                m.completed_rounds += 1
                if m.recovery_events:
                    self._save()
            require(ledger.verify_chain(self.path), "账本校验失败")
        except Exception as exc:
            m.hard_stop = True
            reason = str(exc) if isinstance(exc, Hold) else f"后端或记录异常 ({type(exc).__name__})"
            try:
                self.backend.latch_stop()
            except Exception:
                reason += "，未确认停机，请立即人工停机"
            (self.folder / "keep.lock").touch()
            m.guidance = f"第 {self.round} 轮 {self.step} 已禁止后续动作。{reason}。请人工接管，确认安全高度后再处理。"
            m.recovery_events.append(dict(round=self.round, step=self.step, hard_stop=True, reason=reason))
            self._save()
            try:
                if self.pending:
                    self._finish_motion("FAIL", hard_stop=True, reason=reason)
                else:
                    self._record(self.step, "FAIL", dict(hard_stop=True, reason=reason))
            except (OSError, ValueError, TypeError):
                # A broken chain must stay untouched. Preserve the stop independently.
                m.guidance += " 账本无法追加，请保留原件并复核。"
                self._save()
        lock.unlink()
        return m


def run_supervised_rounds(backend: Backend, goal: TransferGoal, folder) -> WorkingMemory:
    return RecoverySupervisor(backend, goal, folder).run()
