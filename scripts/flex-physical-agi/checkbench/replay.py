"""Read-only replay from frames, pressure and command receipts. No live imports."""
from io import BytesIO
from pathlib import Path

from PIL import Image

from . import VIEWS, canonical, digest, load, refs, require
from .freeze import chain, verify_freeze
from .liquid_probe import SIM_MODEL
from .runner import (NO_CONTACT, RecordedHold, adjudicate, arms, binding, difference, evidence_files,
                     offline_scenario, predict, relative, suite_files)
from .scoring import score
from .stats import markdown, summarize
from .vision_bridge import Memory


def _inventory(path, expected):
    require(path.is_dir() and not path.is_symlink(), f"missing or linked directory: {path.name}")
    require({p.name for p in path.iterdir()} == set(expected), f"unexpected or missing entry: {path.name}")


class Tape:
    def __init__(self, folder, mode, case):
        self.events = load(folder / "http.json")
        self.streams = load(folder / "pressure.json")
        self.i = self.clock = 0
        self.command_ids = set()
        self.received = 0
        parked = mode == "live" and case["fault"] in NO_CONTACT
        self.used = set() if parked else {"standard", "blank"}
        self.mode = mode
        self.oracle = None
        if mode == "sim":
            from .simulation import Simulation
            self.oracle = Simulation(case)
        for v in VIEWS:
            raw = (folder / (v + (".png" if self.oracle else ".jpg"))).read_bytes()
            with Image.open(BytesIO(raw)) as im:
                im.load()
                require(im.format == ("PNG" if self.oracle else "JPEG"), f"invalid {v} frame")
                if mode == "live":
                    from .site import NATIVE
                    require(im.size == NATIVE[v][:2], "wrong native resolution")
            if self.oracle:
                require(raw == self.oracle.frames[v], f"scenario mismatch: {v}")
        for k in self.used:
            trace = self.streams[k]
            require(trace["source_mode"] == mode and trace["readings"], "missing control")
            if self.oracle:
                require(trace == self.oracle.controls[k], "mismatched simulated sentinel")
        if not self.oracle:
            from .transport import PATHS, frame_checks
            check = load(folder / "preflight.json")
            skew, holds = frame_checks(check["cameras"])
            require(check["holds"] == holds == [] and check["skew_ms"] == skew
                    and [r["path"] for r in check["receipts"]] == list(PATHS)
                    and all(r["method"] == "GET" and r["status"] == 200 for r in check["receipts"])
                    and set(check["cameras"]) == set(VIEWS),
                    "failed live preflight")

    def __call__(self, op, **args):
        event = self.events[self.i]
        self.i += 1
        require(event["op"] == op and event["args"] == args and event["seq"] == self.i
                and event["source_mode"] == self.mode,
                f"action mismatch: {op}")
        require(event["start_ns"] == self.clock and
                event["end_ns"]-self.clock == round(event["elapsed_s"]*1e9), "bad action time")
        self.clock = event["end_ns"]
        result = dict(event["result"])
        if self.mode == "live" and event.get("error"):
            require(self.i == len(self.events) and event["audit"].get("unconfirmed") is True
                    and event["status"] == result.get("http_status")
                    and event["received_ns"] - event["sent_ns"] == event["end_ns"] - event["start_ns"],
                    "nonterminal or inconsistent stop")
            trace = result.get("trace") or result.get("observations", {}).get("pressure", {}).get("trace")
            if trace:
                key = f"{self.i}-{op}"
                require(self.streams[key] == trace, "mismatched interrupted pressure")
                self.used.add(key)
            raise RecordedHold(event["error"])
        require(event["status"] == 200, "bad HTTP receipt")
        if self.mode == "live":
            require(event["status"] == result["http_status"] == 200 and result["source_mode"] == "live"
                    and self.received < event["sent_ns"] <= event["received_ns"]
                    and not result.get("safety_stop") and not result.get("sensor_conflict"),
                    "invalid live receipt")
            self.received = event["received_ns"]
            if op in ("pick_tip", "aspirate", "dispense", "drop_tip"):
                receipt = result["receipt"]
                ids = receipt["command_ids"]
                require(result["confirmed"] is receipt["confirmed"] is receipt["capture_complete"] is True
                        and receipt["source_mode"] == "live" and receipt.get("http_status", 200) == 200
                        and receipt["observations"]["tipDetected"] is (op != "drop_tip")
                        and ids and len(set(ids)) == len(ids) and self.command_ids.isdisjoint(ids),
                        "unconfirmed or repeated action")
                self.command_ids.update(ids)
        if op in ("trial", "aspirate"):
            key = result.pop("trace_id")
            require(key == f"{self.i}-{op}" and key not in self.used, "ambiguous pressure binding")
            trace = self.streams[key]
            require(trace["source_mode"] == self.mode and trace["readings"], "missing pressure")
            self.used.add(key)
            result["trace"] = trace
            if self.mode == "live" and op == "trial":
                require(result["command_id"] == trace["action_id"] and trace["action_id"] not in self.command_ids
                        and result["safe_end"] is result["simulation_ok"] is result["clearance_ok"] is True
                        and result["tips_used"] == 1 and result["elapsed_s"] ==
                        (result["ended_ns"] - result["started_ns"]) / 1e9, "invalid pressure trial")
                self.command_ids.add(trace["action_id"])
            elif self.mode == "live":
                pressure = receipt["observations"]["pressure"]
                require(pressure["trace"] == trace and pressure["verdict"] == "PASS"
                        and receipt["observations"]["volume_state"] == "liquid", "pressure receipt conflict")
                if "stroke_id" in trace:
                    require(ids[-2:] == [trace["stroke_id"], trace["action_id"]]
                            and trace["run_id"] == receipt["run_id"], "unbound S0 window")
        if self.oracle:
            expected = self.oracle.perform(op, args)
            require(canonical(expected) == canonical([result, event["audit"], event["elapsed_s"]]),
                    f"synthetic receipt drift: {op}")
        return result


def audit_episode(folder, case, group, memory, h, mode):
    names = evidence_files(folder, mode)
    _inventory(folder, [*(p.split("/")[0] for p in names), "ledger.jsonl"])
    rows = chain(folder / "ledger.jsonl")
    uid = relative(case, group)
    info = binding(h, case, group)
    prior = load(folder / "prediction.json")
    require(prior == predict(info), "prior mismatch")
    require(all(r["source_mode"] == mode and r["run_id"] == uid for r in rows), "mode or case mismatch")
    hard_stop = mode == "live" and len(rows) == 3 and rows[1]["event"] == "intervention"
    first, last = rows[0], rows[2] if hard_stop else rows[1]
    require(first["action"] == last["action"] == "transfer", "wrong outcome action")
    require(first["event"] == "prediction" and first["action_id"] == uid and
            all(first[k] == prior[k] for k in ("predicted_success", "confidence", "model_version"))
            and last["event"] == "outcome" and last["action_id"] == uid and last["attribution"] == info
            and last["evidence_refs"] == refs(folder, names), "unbound evidence")
    tape = Tape(folder, mode, case)
    times = load(folder / "timestamps.json")
    profiles = dict(model=SIM_MODEL) if mode == "sim" else load(folder / "profiles.json")
    if mode == "live":
        if case["fault"] in NO_CONTACT:
            require(profiles == dict(disposition="offline_only"), "invalid offline disposition")
            require(canonical(offline_scenario(case, group)) == (folder / "captures/offline.json").read_bytes(),
                    "offline evidence drift")
        else:
            require(all(profiles[k]["source_mode"] == "live" for k in ("model", "qc")), "mixed profiles")
            if "plate" in profiles:
                from verify import general_pressure_model as general, m1_pressure
                from .liquid_probe import classify
                controls = load(folder / "captures/controls.json")
                require(controls["source_mode"] == profiles["m1"]["source_mode"] == "live"
                        and controls["plate_id"] == uid
                        and controls["freeze_id"] == digest((folder.parents[2] / "freeze.jsonl").read_bytes())
                        and all(controls[k] == v for k, v in profiles["plate"].items())
                        and all(controls[k] == tape.streams[k] for k in ("standard", "blank")),
                        "unbound control plate")
                for event in tape.events:
                    if event["op"] == "aspirate" and not event.get("error"):
                        trace = tape.streams[event["result"]["trace_id"]]
                        model = profiles["model"]
                        require(classify(trace, model)["verdict"] == "PASS"
                                and general.classify_multi_volume(trace, model)["calibrated"]
                                and (trace["flow_ul_s"] != 25 or
                                     m1_pressure.classify_trace(trace, profiles["m1"]) == m1_pressure.WATER),
                                "pressure did not independently pass")
    decision, qc = adjudicate(group, case, tape, memory, tape.streams, mode, profiles)
    require(tape.i == len(tape.events) and tape.used == set(tape.streams), "extra action or pressure data")
    require(times["source_mode"] == mode and times["elapsed_ns"] == tape.clock and
            first["timestamp_ms"] <= times["started_ns"]//1000000 <= times["ended_ns"]//1000000
            <= last["timestamp_ms"], "invalid timestamps")
    metrics = score(case, group, tape.events, decision, qc)
    require(load(folder / "delta.json") == difference(prior, decision, qc, metrics)
            and metrics == load(folder / "metrics.json"), "recalculation mismatch")
    require(last["verdict"] == decision["verdict"] and last["actual_ok"] is metrics["success"],
            "outcome mismatch")
    require(hard_stop == decision.get("locked", False), "inconsistent stop")
    if hard_stop:
        require(rows[1]["action"] == tape.events[-1]["op"] and rows[1]["reason"] == decision["reason"]
                and first["timestamp_ms"] <= rows[1]["timestamp_ms"] <= last["timestamp_ms"],
                "unbound intervention")
    elif decision["verdict"] == "PASS":
        require(len(rows) == 2, "unexpected intervention")
    else:
        require(len(rows) == 3 and rows[2]["event"] == "intervention" and rows[2]["action"] == "transfer"
                and rows[2]["reason"] == decision["reason"], "missing intervention")
    return metrics


def audit_prefix(root, manifest, suite, h):
    """Validate an unsealed live prefix from its first case. Never skip a hole or a failed write."""
    out = root / suite
    memories = {g: Memory() for g in arms(suite)}
    expected = {}
    rows, gap = [], False
    for case in manifest[suite]:
        for group in arms(suite):
            path = out / relative(case, group)
            if not path.exists():
                gap = True
                continue
            require(not gap, "live cases out of order")
            expected.setdefault(case["id"], []).append(path.name)
            rows.append(audit_episode(path, case, group, memories[group], h, "live"))
    for name, groups in expected.items():
        _inventory(out / name, groups)
    stored = {k.replace("/", "-"): v.entries for k, v in memories.items() if v.entries}
    _inventory(out, [*expected, *(["memory"] if stored else [])])
    if stored:
        _inventory(out / "memory", stored)
        for group, entries in stored.items():
            path = out / "memory" / group
            _inventory(path, [k + ".json" for k in entries])
            require(Memory(path).entries == entries, "unbound memory")
    return rows, memories


def audit_suite(root, manifest, suite, h):
    folder, cases, mode = root / suite, manifest[suite], manifest["mode"]
    groups = arms(suite)
    memories = {g: Memory() for g in groups}
    rows, errors = [], []
    for case in cases:
        parent = folder / case["id"]
        try:
            _inventory(parent, [g.replace("/", "-") for g in groups])
        except Exception as exc:
            errors.append(dict(id=case["id"], reason=str(exc)))
        for group in groups:
            try:
                rows.append(audit_episode(folder / relative(case, group), case, group, memories[group], h, mode))
            except Exception as exc:
                errors.append(dict(id=case["id"], group=group, invalid=True, reason=str(exc)))
    try:
        stored = {g.replace("/", "-"): m.entries for g, m in memories.items() if m.entries}
        extra = ["memory"] if stored else []
        _inventory(folder, ["memory.json", "ledger.jsonl", *extra, *[c["id"] for c in cases]])
        if stored:
            _inventory(folder / "memory", stored)
            for group, entries in stored.items():
                saved = folder / "memory" / group
                _inventory(saved, [key + ".json" for key in entries])
                require(Memory(saved).entries == entries, "saved occupancy mismatch")
        require(load(folder / "memory.json") == {g: m.entries for g, m in memories.items()},
                "cross-case memory mismatch")
        entry, = chain(folder / "ledger.jsonl")
        attr = dict(manifest=h, count=len(cases)*len(groups))
        if suite == "official":
            attr["reports"] = refs(root, ["summary.md", "summary.json"])
            attr["smoke"] = refs(root, ["smoke/ledger.jsonl"]) if (root / "smoke").exists() else []
        require(entry["action"] == "seal" and entry["event"] == "outcome" and entry["verdict"] == "PASS"
                and entry["source_mode"] == mode and entry["run_id"] == suite and entry["attribution"] == attr
                and entry["evidence_refs"] == refs(folder, suite_files(suite, cases)), "suite seal mismatch")
    except Exception as exc:
        errors.append(dict(id=suite, reason=str(exc)))
    return rows, errors


def replay(root, pin=None):
    root = Path(root)
    errors = []
    counts = {}
    matched = False
    try:
        manifest = verify_freeze(root, pin=pin)
        h = digest((root / "manifest.json").read_bytes())
        if manifest["mode"] == "live" and not (root / "official/ledger.jsonl").exists():
            names = ["manifest.json", "manifest.sha256", "freeze.jsonl", "smoke"]
            if (root / "official").exists():
                names.append("official")
                require((root / "smoke/ledger.jsonl").exists(), "official before sealed smoke")
            _inventory(root, names)
            for suite in names[3:]:
                if (root / suite / "ledger.jsonl").exists():
                    rows, problems = audit_suite(root, manifest, suite, h)
                    errors.extend(problems)
                    if suite == "smoke" and "official" in names:
                        require(all(row["success"] for row in rows), "official after failed smoke")
                else:
                    rows, _ = audit_prefix(root, manifest, suite, h)
                require(rows, "no recorded live episode")
                counts[suite] = len(rows)
            return dict(ok=not errors, chain_ok=not errors, evidence_complete=not errors,
                        scope="recorded_live_episodes", official_complete=False, reports_match=None,
                        valid=counts, invalid=len(errors), errors=errors)
        names = ["manifest.json", "manifest.sha256", "freeze.jsonl", "official", "summary.json", "summary.md"]
        suites = ["official"]
        if manifest["mode"] == "live":
            require((root / "smoke/ledger.jsonl").is_file(), "missing smoke seal")
        if (root / "smoke").exists():
            names.append("smoke")
            suites.insert(0, "smoke")
        for suite in suites:
            values, problems = audit_suite(root, manifest, suite, h)
            counts[suite] = len(values)
            errors.extend(problems)
            if manifest["mode"] == "live" and suite == "smoke":
                require(all(row["success"] for row in values), "official after failed smoke")
            if suite == "official" and not problems:
                recalculated = summarize(values, manifest)
                matched = (load(root / "summary.json") == recalculated and
                           (root / "summary.md").read_bytes() == markdown(recalculated).encode())
                require(matched, "report mismatch")
        _inventory(root, names)
    except Exception as exc:
        errors.append(dict(id="freeze/report", reason=str(exc)))
    return dict(ok=not errors and matched, chain_ok=not errors, evidence_complete=not errors,
                official_complete=not errors and matched, reports_match=matched, valid=counts,
                invalid=sum(1 for e in errors if e.get("invalid")),
                errors=errors)
