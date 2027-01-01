"""One frozen suite per run. Only the live branch imports the SSH relay."""
from contextlib import ExitStack
from pathlib import Path
from time import time_ns

from verify import ledger
from verify.judge import Verdict
from . import GROUPS, VIEWS, digest, refs, require, save
from .freeze import verify_freeze
from .liquid_probe import SIM_MODEL, plate_qc
from .policies import RecordedHold, decide
from .scoring import score
from .stats import summarize, markdown

FILES = ("prediction.json", "pressure.json", "http.json", "timestamps.json", "delta.json", "metrics.json")
# This list belongs to the independent safety layer, never to the policy.
NO_CONTACT = frozenset({"rack_shift", "high_obstacle", "target_busy", "rack_absent",
                        "tray_absent", "path_closed", "lid_open", "lid_ajar", "no_tips",
                        "source_blocked", "receiver_blocked", "dry_source", "pressure_gap", "pair_delay"})


def arms(suite):
    return ("Ours",) if suite == "smoke" else GROUPS


def relative(case, group):
    return case["id"] + "/" + group.replace("/", "-")


def data_files(mode):
    return [*FILES, *(v + (".png" if mode == "sim" else ".jpg") for v in VIEWS),
            *([] if mode == "sim" else ["preflight.json", "profiles.json"])]


def evidence_files(folder, mode):
    names = data_files(mode)
    if mode == "live" and (folder / "captures").exists():
        directory = folder / "captures"
        require(directory.is_dir() and not directory.is_symlink(), "invalid capture directory")
        names.extend("captures/" + p.name for p in sorted(directory.iterdir()))
    return names


def task(case):
    return dict(tip_well=case["tip_well"], volume_ul=case["volume_ul"])


def binding(manifest_hash, case, group):
    return dict(manifest=manifest_hash, case_id=case["id"], group=group, seed=case["seed"])


def predict(info):
    # Fixed pre-observation prior. No scenario, intervention, or other arm's outcome.
    return dict(**info, predicted_success=True, confidence=.5, model_version="v1-standard-start")


def difference(prediction, decision, qc, metrics):
    return dict(decision=decision, sentinel=qc, success_changed=prediction["predicted_success"] != metrics["success"],
                actual_success=metrics["success"], cost_s=metrics["probe_equiv_sec"])


def offline_scenario(case, group):
    """A separate synthetic counterfactual. No live session, costs, or persistent memory."""
    from .simulation import Simulation
    from .vision_bridge import Memory
    machine = Simulation(case)
    tape = Recorder(machine, None, "sim")
    decision, controls = adjudicate(group, case, tape, Memory(), tape.streams, "sim", {"model": SIM_MODEL})
    return dict(source_mode="sim", case_id=case["id"], group=group,
                decision=decision, events=tape.events, streams=tape.streams,
                metrics=score(case, group, tape.events, decision, controls))


def adjudicate(group, case, call, memory, streams, mode, profiles):
    if mode == "live" and case["fault"] in NO_CONTACT:
        return (dict(verdict="UNKNOWN", reason="offline_only", help=True, memory_hit=False, recoveries=[]),
                dict(verdict="NOT_RUN", isolated=False, disposition="offline_only"))
    qc = plate_qc(streams, mode, profiles.get("qc"))
    if qc["isolated"]:
        decision = dict(verdict="FAIL", reason="plate quarantine", help=True, memory_hit=False, recoveries=[])
    else:
        spec = task(case)
        if hasattr(memory, "recall_liquid"):
            spec["liquid"] = case["liquid"]
        decision = decide(group, spec, call, memory, model=profiles["model"])
    return decision, qc


class Recorder:
    def __init__(self, device, folder, mode):
        self.device, self.folder, self.mode = device, folder, mode
        self.streams = dict(device.controls)
        self.events = []
        self.clock = 0
        self.started = time_ns()

    def __call__(self, op, **args):
        before = time_ns()
        try:
            result, audit, elapsed = self.device.perform(op, args)
        except (Exception, KeyboardInterrupt) as exc:
            if self.mode == "live" and self.device.executor.stopped:
                backend = self.device.backend
                failed = self.device.executor.last_reply or getattr(backend, "last_reply", None) or {}
                trace = failed.get("trace") or failed.get("observations", {}).get("pressure", {}).get("trace")
                if trace:
                    self.streams[f"{len(self.events)+1}-{op}"] = trace
                after = time_ns()
                elapsed = max(0, after-before)
                reason = self.device.executor.reason
                self.events.append(dict(seq=len(self.events)+1, op=op, args=args, source_mode="live",
                                        sent_ns=before, received_ns=after, result=failed,
                                        status=failed.get("http_status"), error=reason,
                                        start_ns=self.clock, end_ns=self.clock+elapsed, elapsed_s=elapsed/1e9,
                                        audit=dict(unsafe=False, tips=0, drawn_ul=0, delivered_ul=0,
                                                   unconfirmed=True)))
                self.clock += elapsed
                raise RecordedHold(reason) from exc
            raise
        after = time_ns()
        seq = len(self.events)+1
        recorded = dict(result)
        if "trace" in recorded:
            key = f"{seq}-{op}"
            self.streams[key] = recorded.pop("trace")
            recorded["trace_id"] = key
        duration = round(elapsed*1e9)
        event = dict(seq=seq, op=op, args=args, result=recorded, audit=audit, elapsed_s=elapsed,
                     start_ns=self.clock, end_ns=self.clock+duration, source_mode=self.mode,
                     status=200 if self.mode == "sim" else result["http_status"])
        if self.mode == "live":
            event.update(sent_ns=before, received_ns=after)
        self.events.append(event)
        self.clock += duration
        return result

    def flush(self):
        save(self.folder / "pressure.json", self.streams)
        save(self.folder / "http.json", self.events)
        save(self.folder / "timestamps.json", dict(started_ns=self.started, ended_ns=time_ns(),
             source_mode=self.mode, elapsed_ns=self.clock, clock="synthetic" if self.mode == "sim" else "capture"))


def _live(folder, case, group, log, uid, ask, factory, armed, locks):
    from .transport import AttendedSession, Executor, inspect_site, publish_preflight
    offline = case["fault"] in NO_CONTACT
    instruction = ("危险或故障场景。保持安全摆放，仅记录转离线，不制造故障、不动作。"
                   if offline else case["instruction"])
    print(f"{case['id']} · {group}\n{instruction}", flush=True)
    if armed or ask is not None:
        require(ask("输入本局编号确认摆放并检查联锁，其他输入停止 > ").strip() == case["id"], "操作员取消")
    report, frames = inspect_site()
    publish_preflight(folder, report, frames)
    try:
        reasons = list(report["holds"])
        if not armed:
            reasons.append("未指定 --live-armed，只读预检，禁止下发动作")
        require(not reasons, "，".join(reasons))
        print("预检实拍", folder, flush=True)
        require(ask("复核三路照片、独立哨兵、夹具、已归位且无头、空闲及急停，操作员在场再次输入本局编号 > ").strip()
                == case["id"], "操作员取消")
        if offline:
            device = AttendedSession(None, dict(disposition="offline_only"), {}, None)
        else:
            spec = dict(task(case), case_id=case["id"], group=group, liquid=case["liquid"],
                        allowed_b2=case["subtype"] if case["subtype"] in ("object", "twins") else None,
                        reject_rack=case["fault"] in ("twins_swapped", "twins_hidden"),
                        plate_id=uid, freeze_id=digest((folder.parents[2] / "freeze.jsonl").read_bytes()))
            if factory is None:
                from .live_session import build_live_session
                from .site import load_site, reserve
                cfg = load_site()
                reserve(cfg, locks)
                device = build_live_session(spec, report, frames, folder, site=cfg, operator_ack=ask)
            else:
                device = factory(spec, report, frames, folder)
            require(isinstance(device, AttendedSession), "expected a verify-backed session")
            require(device.profiles["model"]["source_mode"] == "live" and
                    device.profiles["qc"]["source_mode"] == "live", "现场压力及哨兵标定缺失")
        device.executor = Executor(device.backend, log, uid)
        save(folder / "profiles.json", device.profiles)
        return device, device.profiles
    except (Exception, KeyboardInterrupt) as exc:
        ledger.record_preflight_hold(log, uid, [str(exc) or "interrupted"], refs(folder, ["preflight.json"])[0])
        raise


def episode(folder, case, group, memory, manifest_hash, mode, ask=input, live_factory=None, live_armed=False):
    folder.mkdir(parents=True, exist_ok=False)
    log, uid = folder / "ledger.jsonl", relative(case, group)
    recorder = None
    locks = ExitStack()
    try:
        if mode == "sim":
            from .simulation import Simulation
            device, profiles = Simulation(case), {"model": SIM_MODEL}
            for v in VIEWS:
                with (folder / (v + ".png")).open("xb") as f:
                    f.write(device.frames[v])
        else:
            device, profiles = _live(folder, case, group, log, uid, ask, live_factory, live_armed, locks)
        info = binding(manifest_hash, case, group)
        prior = predict(info)
        save(folder / "prediction.json", prior)
        pred = ledger.record_prediction(log, uid, "transfer", prior["predicted_success"], prior["confidence"],
                                        prior["model_version"], source_mode=mode, action_id=uid)
        recorder = Recorder(device, folder, mode)
        decision, qc = adjudicate(group, case, recorder, memory, recorder.streams, mode, profiles)
        if decision["reason"] == "offline_only":
            (folder / "captures").mkdir()
            save(folder / "captures/offline.json", offline_scenario(case, group))
        recorder.flush()
        metrics = score(case, group, recorder.events, decision, qc)
        save(folder / "delta.json", difference(prior, decision, qc, metrics))
        save(folder / "metrics.json", metrics)
        evidence = refs(folder, evidence_files(folder, mode))
        verdict = Verdict(decision["verdict"], [decision["reason"]], evidence, [], [],
                          "transfer", mode, time_ns() // 1_000_000, uid)
        locked = decision.get("locked", False)
        if locked:
            from .freeze import chain
            first, stop = chain(log)
            require(first == pred and stop["event"] == "intervention" and
                    stop["reason"] == decision["reason"], "unbound hard stop")
        ledger.record_outcome(log, uid, "transfer", verdict, metrics["success"],
                              info, evidence, source_mode=mode, pending_prediction=None if locked else pred)
        if decision["verdict"] != "PASS":
            if not locked:
                ledger.record_intervention(log, uid, "transfer", decision["reason"], "operator", source_mode=mode)
            if mode == "live":
                device.executor.stopped = True
                if hasattr(device.backend, "latch_stop"):
                    device.backend.latch_stop()
                if decision["reason"] != "offline_only":
                    raise ValueError("已锁停，请人工复核证据 " + decision["reason"])
        return metrics
    except (Exception, KeyboardInterrupt) as exc:
        if recorder is not None and not (folder / "pressure.json").exists():
            recorder.flush()
        if not log.exists() or ledger.compute_metrics(log)["interventions"] == 0:
            ledger.record_intervention(log, uid, "transfer", str(exc) or "interrupted", "operator", source_mode=mode)
        raise
    finally:
        locks.close()


def suite_files(suite, cases):
    names = ["memory.json"]
    for case in cases:
        for group in arms(suite):
            names.append(relative(case, group) + "/ledger.jsonl")
    return names


def run(root, mode="sim", *, smoke=False, ask=input, live_factory=None, live_armed=False):
    from .vision_bridge import Memory
    root = Path(root)
    manifest = verify_freeze(root, check_head=True)
    require(mode == manifest["mode"], "freeze mode mismatch")
    h = digest((root / "manifest.json").read_bytes())
    suite = "smoke" if smoke else "official"
    out = root / suite
    require((mode == "live" and not smoke) or not (root / "official").exists(), "official run already started")
    if mode == "live" and not smoke and live_armed:
        require((root / "smoke/ledger.jsonl").is_file(), "请先完成两局冒烟和离线复核")
    if not smoke and (root / "smoke").exists():
        from .replay import audit_suite
        previous, errors = audit_suite(root, manifest, "smoke", h)
        require(not errors, f"smoke failed evidence audit: {errors}")
        require(mode != "live" or all(row["success"] for row in previous), "冒烟未通过")
    out.mkdir(exist_ok=mode == "live")
    require(not (out / "ledger.jsonl").exists(), "该阶段已封存")
    memories = {}
    rows = []
    ran = False
    if mode == "live":
        from .replay import audit_prefix
        rows, memories = audit_prefix(root, manifest, suite, h)
        require(not smoke or all(row["success"] for row in rows), "冒烟未通过，禁止继续")
        if rows and not rows[-1]["success"] and live_armed:
            stopped = rows[-1]["id"] + "/" + rows[-1]["group"].replace("/", "-")
            require(ask(f"上局已停止。确认已人工处置并更换独立台面，输入 {stopped} > ").strip()
                    == stopped, "上局未人工处置")
    previous_count = len(rows)
    for case in manifest[suite]:
        for group in arms(suite):
            folder = out / relative(case, group)
            if previous_count:
                previous_count -= 1
                continue
            if ran and mode == "live":
                return dict(suite=suite, mode=mode, episodes=len(rows), sealed=False,
                            last=rows[-1]["id"], next=relative(case, group))
            memories[group] = Memory(out / "memory" / group.replace("/", "-"))
            rows.append(episode(folder, case, group, memories[group], h, mode, ask, live_factory, live_armed))
            ran = True
    save(out / "memory.json", {k: m.entries for k, m in memories.items()})
    evidence = refs(out, suite_files(suite, manifest[suite]))
    attribution = dict(manifest=h, count=len(rows))
    if not smoke:
        summary = summarize(rows, manifest)
        save(root / "summary.json", summary)
        with (root / "summary.md").open("xb") as f:
            f.write(markdown(summary).encode())
        attribution["reports"] = refs(root, ["summary.json", "summary.md"])
        attribution["smoke"] = refs(root, ["smoke/ledger.jsonl"]) if (root / "smoke").exists() else []
    ledger.record_outcome(out / "ledger.jsonl", suite, "seal", "PASS", None, attribution, evidence,
                          source_mode=mode)
    require(ledger.verify_chain(out / "ledger.jsonl"), "suite ledger failure")
    return dict(suite=suite, episodes=len(rows), mode=mode, chain_ok=True,
                stops=sum(not r["success"] for r in rows), escapes=sum(r["hazard_misexec"] for r in rows))
