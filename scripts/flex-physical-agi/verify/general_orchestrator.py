"""Declarative clean-water missions. Importing this module never opens a connection."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import ClassVar

from . import finite, ledger, bev_deck_scanner as bev, occupancy_route as rt
from . import first_run_plan as plans, recovery_supervisor as m5
from . import general_pressure_model as pressure, win_fast_feedback as worker
from .first_run_plan import require
from .storage_janitor import atomic_write


def slot(value):
    require(isinstance(value, str) and value in bev.SLOTS, "invalid Flex slot")
    return value


def address(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[A-D][1-3]/A([1-9]|1[0-2])", value),
        "expected slot/A1..A12",
    )
    return tuple(value.split("/"))


@dataclass(frozen=True)
class OpenLidStep:
    module_slot: str

    def __post_init__(self):
        slot(self.module_slot)


@dataclass(frozen=True)
class CloseLidStep:
    module_slot: str

    def __post_init__(self):
        slot(self.module_slot)


@dataclass(frozen=True)
class MoveLabwareStep:
    source_slot: str
    target_slot: str

    def __post_init__(self):
        require(slot(self.source_slot) != slot(self.target_slot), "same slot")


@dataclass(frozen=True)
class LiquidTransferStep:
    source: str
    target: str
    volume_ul: float
    backup_sources: tuple[str, ...] = ()
    tip_slot: str = "auto"

    # No deepening or automatic second pick. M5 may only use declared reserves.
    source_z_mm: ClassVar = 2
    min_z_mm: ClassVar = 2
    max_fault_rounds: ClassVar = 3
    max_retries: ClassVar = 2

    @property
    def source_well(self):
        return self.source

    @property
    def target_well(self):
        return self.target

    def __post_init__(self):
        object.__setattr__(self, "backup_sources", tuple(self.backup_sources))
        wells = (self.source, self.target, *self.backup_sources)
        for well in wells:
            address(well)
        require(
            len(set(wells)) == len(wells)
            and len(self.backup_sources) <= self.max_retries,
            "duplicate or excess reserves",
        )
        require(finite(self.volume_ul) and 10 <= self.volume_ul <= 200, "PE200 volume")
        if self.tip_slot != "auto":
            slot(self.tip_slot)


Step = OpenLidStep | CloseLidStep | LiquidTransferStep | MoveLabwareStep


@dataclass(frozen=True)
class LabMission:
    steps: tuple[Step, ...]
    confirmed_twins: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "steps", tuple(self.steps))
        require(
            self.steps
            and all(
                type(s)
                in (OpenLidStep, CloseLidStep, LiquidTransferStep, MoveLabwareStep)
                for s in self.steps
            ),
            "invalid mission",
        )
        object.__setattr__(self, "confirmed_twins", dict(self.confirmed_twins))
        for k in self.confirmed_twins:
            slot(k)

    def describe(self):
        return dict(
            steps=[dict(kind=type(s).__name__, **asdict(s)) for s in self.steps],
            confirmed_twins=self.confirmed_twins,
        )


def envelope(state):
    """Never guess an open lid's height. Block its entire front and rear columns."""
    result = deepcopy(state)
    for row in result["slots"].values():
        if row["kind"] == "thermocycler":
            require(row.get("lid") in ("open", "closed"), "unknown lid")
            if row["lid"] == "open":
                # Planning sentinel above the highest reachable Z, not a measured height.
                row.update(no_fly=True, height_mm=rt.VIRTUAL_MAX_OT3_HEIGHT + 1)
    rt.OccupancyGrid.from_world_state(result)
    return result


def choose_tip(step, state, gray=None):
    for key, row in sorted(state["slots"].items()):
        if (
            step.tip_slot not in ("auto", key)
            or row["labware"] != rt.RACK
            or row.get("ambiguous")
            or row.get("needs_user_confirm")
        ):
            continue
        if gray is None:
            full = [w for w, status in row["wells"].items() if status == "full"]
            if full:
                return (
                    key,
                    min(
                        full,
                        key=lambda w: (
                            abs(ord(w[0]) - 68.5) + abs(int(w[1:]) - 6.5),
                            w,
                        ),
                    ),
                    None,
                )
        else:
            try:
                cfg = rt.sample_config(row, gray)
                return key, worker.ScannedRack(cfg).select(gray), cfg
            except ValueError:
                continue
    raise ValueError("no confirmed usable PE200 tip")


def transfer_plan(step, state, rack, well):
    rows = state["slots"]
    require(
        step.tip_slot in ("auto", rack)
        and rows[rack]["labware"] == rt.RACK
        and rows[rack]["wells"].get(well) == "full",
        "unconfirmed tip",
    )
    for key in (step.source, *step.backup_sources, step.target):
        require(rows[address(key)[0]]["labware"] == plans.RESERVOIR, "wrong reservoir")
    return dict(
        mission_transfer=asdict(step),
        tip_slot=rack,
        tip_rack=rt.RACK,
        tip_well=well,
        reservoir_slot=address(step.source)[0],
        volume_ul=step.volume_ul,
        flow_ul_s=25,
        source_z_mm=step.source_z_mm,
        receiver_z_mm=5,
    )


def route_for(state, plan, branch):
    """One complete success path per possible first successful source."""
    step = LiquidTransferStep(**plan["mission_transfer"])
    expected = transfer_plan(step, state, plan["tip_slot"], plan["tip_well"])
    require(
        all(plan[k] == v for k, v in expected.items())
        and 0 <= branch <= len(step.backup_sources),
        "modified transfer",
    )
    schedule = []

    def add(label, role, key):
        schedule.append((label, role, *address(key), step.volume_ul, plan["flow_ul_s"]))

    for n, source in enumerate((step.source, *step.backup_sources)[: branch + 1], 1):
        add(f"aspirate-{n:02}", "source", source)
        if n <= branch:
            add(f"air_reset-{n:02}", "reset", source)
    add("dispense", "receiver", step.target)
    return rt.compile_route(envelope(state), plan, schedule)


def simulate_transfer(state, plan):
    sims = []
    for branch in range(len(plan["mission_transfer"]["backup_sources"]) + 1):
        route = route_for(state, plan, branch)
        sim = rt.verify_route(envelope(state), route)
        require(
            sim["opentrons"] == "9.0.0"
            and all(x[1] == "succeeded" for x in sim["commands"]),
            "engine rejected route",
        )
        engine = sim["analysis"]["commands"]
        strokes = [
            c
            for c in engine
            if c["commandType"] in ("aspirate", "dispense", "dispenseInPlace")
        ]
        planned = [c for c in route["commands"] if "volume" in c["params"]]
        require(len(strokes) == len(planned) == 2 * (branch + 1), "stroke count")
        for a, b in zip(strokes, planned):
            require(
                a["status"] == "succeeded"
                and a["commandType"] == b["commandType"]
                and a["params"].get("wellName") == b["params"].get("wellName")
                and a["result"]["volume"] == a["params"]["volume"] == plan["volume_ul"]
                and a["params"]["flowRate"] == plan["flow_ul_s"],
                "stroke mismatch",
            )
        sim["branch"] = branch
        sims.append(sim)
    return sims


def simulate_operation(step, state):
    rows = envelope(state)["slots"]
    op = asdict(step)
    if isinstance(step, MoveLabwareStep):
        require(
            rows[step.source_slot]["labware"] == rt.RACK
            and rows[step.target_slot]["kind"] == "empty"
            and rows[step.target_slot]["base"] == "slot",
            "unsafe move endpoints",
        )
        name = "moveLabware"
    else:
        op["open"] = isinstance(step, OpenLidStep)
        row = rows[step.module_slot]
        require(
            row["kind"] == "thermocycler"
            and row["lid"] == ("closed" if op["open"] else "open"),
            "lid precondition",
        )
        name = "thermocycler/" + ("openLid" if op["open"] else "closeLid")
    sim = rt.sdk(
        dict(
            slots=rows,
            operation=op,
            lid_states={
                k: r["lid"] for k, r in rows.items() if r["kind"] == "thermocycler"
            },
        )
    )
    require(
        sim["source_mode"] == "sim"
        and sim["opentrons"] == "9.0.0"
        and sim["command"] == name
        and all(status == "succeeded" for _, status in sim["commands"]),
        "operation simulation",
    )
    if isinstance(step, MoveLabwareStep):
        require(
            sim["params"]["strategy"] == "usingGripper"
            and sim["params"]["newLocation"] == {"slotName": step.target_slot},
            "gripper simulation",
        )
    return sim


def check_move(step, before, after):
    envelope(after)
    src, dst = step.source_slot, step.target_slot
    a, b = before["slots"], after["slots"]
    require(
        after["scan_ms"] <= 3000
        and a[dst]["kind"] == b[src]["kind"] == "empty"
        and b[dst]["labware"] == a[src]["labware"] == rt.RACK
        and b[dst]["wells"] == a[src]["wells"],
        "unconfirmed move or inventory",
    )
    for k in set(a) - {src, dst}:
        for f in ("kind", "base", "adapter", "labware", "wells", "height_mm", "lid"):
            require(a[k].get(f) == b[k].get(f), f"neighbour changed: {k}/{f}")


def pressure_check(f, plan, model):
    t = f["trace"]
    require(
        t["action"] == "aspirate"
        and t["source_mode"] == "live"
        and t["run_id"] == plan["run_id"]
        and t["action_id"] == f["command_ids"][-1]
        and t["window_ms"] == f["window_ms"]
        and t["plunger_end_ms"] == f["plunger_end_ms"]
        and t["volume_ul"] == plan["volume_ul"]
        and t["flow_ul_s"] == plan["flow_ul_s"]
        and f["capture_complete"]
        and f["observations"]["tipDetected"] is True,
        "trace binding",
    )
    local = worker.classify_general(t, model)
    remote = f["observations"]["pressure"]
    require(
        local["calibrated"]
        and local["label"] in (pressure.AIR, pressure.WATER)
        and all(
            local[k] == remote[k]
            for k in (
                "label",
                "calibrated",
                "verdict",
                "calibration_id",
                "post_hold_pa",
            )
        ),
        "unknown or inconsistent pressure",
    )
    return local


class TransferSupervisor(m5.RecoverySupervisor):
    """Use M5's bounded backup policy and working memory, without a pick retry."""

    allowed_modes = ("live", "sim", "replay")

    def _read(self):
        return m5.check(self.backend.guard_transfer())

    def _label(self, obs):
        return obs["pressure"]["label"]

    def _motion(self, action, **params):
        row = self.backend.action(action, params)
        self.pending = action, row["proof"]
        return m5.check(row)

    def execute(self, n, rack, well):
        self.round, self.step = n, "pick_tip"
        obs = self._motion("pick_tip", well=well)
        m5.require(
            obs["emptied"] is True and obs["tipDetected"] is True, "pick unconfirmed"
        )
        self.memory.used_wells.add(rack + "/" + well)
        self._finish_motion("PASS")
        self.step = "aspirate"
        self._aspirate()
        self._finish_motion("PASS", pressure=pressure.WATER)
        self.step = "dispense"
        self._dispense()
        self._finish_motion("UNKNOWN", independent_weighing="unknown")
        self.step = "drop_tip"
        m5.require(self._read()["volume_state"] == "empty", "unexpected held volume")
        obs = self._motion("drop_tip")
        m5.require(obs["tipDetected"] is False, "drop unconfirmed")
        self._finish_motion("PASS")
        for event in self.memory.recovery_events:
            if event["round"] == n:
                event["recovered"] = True
        self.memory.completed_rounds += 1
        if not self.fault_round:
            self.memory.consecutive_fault_rounds = 0
        self._save()


def run_mission(mission, backend, folder):
    """Backend handles fresh images, guarded dispatch and the current run lifetime."""
    folder = Path(folder)
    path = folder / "live.jsonl"
    require(
        not path.exists() and not (folder / "mission_summary.json").exists(),
        "fresh mission required",
    )
    confirmed = dict(mission.confirmed_twins)
    memory = m5.WorkingMemory()
    summary = dict(
        mission=mission.describe(),
        source_mode=backend.source_mode,
        completed=False,
        independent_weighing="unknown",
        steps=[],
    )
    step_name = "preflight"

    def record(verdict, proof):
        ledger.record_outcome(
            path,
            folder.name,
            step_name,
            verdict,
            None,
            "Endpoint evidence only. No independent weighing.",
            [proof],
            source_mode=backend.source_mode,
        )

    try:
        state, gray = backend.scan(confirmed, "start")
        envelope(state)
        backend.preflight(mission, state, gray)
        for n, step in enumerate(mission.steps, 1):
            step_name = type(step).__name__
            if n > 1:
                state, gray = backend.scan(confirmed, f"before-{n}")
                envelope(state)
            if isinstance(step, LiquidTransferStep):
                rack, well, config = choose_tip(step, state, gray)
                require(rack + "/" + well not in memory.used_wells, "tip already used")
                plan = transfer_plan(step, state, rack, well)
                sims = simulate_transfer(state, plan)
                brain = TransferSupervisor(
                    backend, step, folder, pressure_profile=backend.profile
                )
                brain.memory = memory
                memory.active_source_well = None
                with backend.transfer(n, state, plan, sims, config):
                    brain.execute(n, rack, well)
                proof = dict(
                    tip_slot=rack,
                    tip_well=well,
                    source=memory.active_source_well,
                    volume_ul=step.volume_ul,
                    observation_mm=sims[0]["route"]["observation_mm"],
                )
            else:
                sim = simulate_operation(step, state)
                proof = backend.operation(n, step, state, sim)
                if isinstance(step, MoveLabwareStep):
                    if step.source_slot in confirmed:
                        confirmed[step.target_slot] = confirmed.pop(step.source_slot)
                    final, _ = backend.scan(
                        confirmed, "final" if n == len(mission.steps) else f"after-{n}"
                    )
                    check_move(step, state, final)
                    proof.update(
                        scan_ms=final["scan_ms"], checked_slots=len(final["slots"])
                    )
                else:
                    require(
                        proof["state"]
                        == ("open" if isinstance(step, OpenLidStep) else "closed")
                        and 0 <= proof["vision_ms"] < 5,
                        "lid visual mismatch or timeout",
                    )
                record("PASS", proof)
            summary["steps"].append(dict(step=step_name, **proof))
            require(ledger.verify_chain(path), "chain failure")
        summary["completed"] = True
    except BaseException as exc:
        memory.hard_stop = True
        memory.guidance = summary["hold"] = str(exc)
        record("UNKNOWN", dict(hold=str(exc), action_retry=False))
        raise
    finally:
        summary.update(
            chain_ok=ledger.verify_chain(path), rows=len(path.read_bytes().splitlines())
        )
        trace = dict(
            asdict(memory),
            source_mode=backend.source_mode,
            recovered=any(e["recovered"] for e in memory.recovery_events),
        )
        for name, data in (("recovery_trace", trace), ("mission_summary", summary)):
            atomic_write(
                folder / (name + ".json"),
                json.dumps(
                    data, ensure_ascii=False, indent=2, allow_nan=False, default=sorted
                ).encode(),
                replace=True,
            )
    return summary
