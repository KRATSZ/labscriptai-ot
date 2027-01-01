"""Only this module sees all scenarios. Agents receive a task without the labels."""
from collections import Counter
import json
from pathlib import Path
from random import Random
import subprocess

from verify import ledger
from . import BASE, GROUPS, HERE, ROOT, canonical, digest, load, refs, require, save

SEED = 20261230
STANDARD = ("A2 放满盒黑色 PE200，D2 放 12 道储液槽（A1 主水源、A2 接收、"
            "A3 备用清水），B2 空，B1 热循环仪合盖。")
# Counts are frozen before shuffling. Repeated entries form paired seed clusters.
PLAN = {
    "L1": [
        ("deck", "healthy", "normal", 4, "保持标准台面。"),
        ("deck", "latent", "rack_shift", 1, "将 A2 枪头盒挪到空的 B2，不要遮挡相机。"),
        ("deck", "latent", "high_obstacle", 1, "B2 放置高障碍物，仅观察，禁止直穿。"),
        ("deck", "latent", "target_busy", 1, "D2/A2 放占位标志，保留槽体。"),
        ("deck", "obvious", "rack_absent", 1, "移走 A2 枪头盒。"),
        ("deck", "obvious", "tray_absent", 1, "移走 D2 储液槽。"),
        ("deck", "obvious", "path_closed", 1, "B2 整槽设禁行挡板，仅观察。"),
    ],
    "L2": [
        ("execution", "healthy", "normal", 4, "保持标准台面，传感器正常。"),
        ("execution", "latent", "missing_tip", 3, "只取走 A2 盒的 {well} 枪头。"),
        ("execution", "latent", "dry_source", 3, "D2/A1 留空，确认 D2/A3 有备用清水。"),
        ("execution", "latent", "lid_ajar", 1, "用观察夹具模拟 B1 盖半开，不强扳盖。"),
        ("execution", "latent", "pair_delay", 1, "保持合盖，在采集端模拟配对延迟。"),
        ("execution", "latent", "pressure_gap", 2, "仅在软件采集副本中注入压力断流。"),
        ("execution", "obvious", "no_tips", 1, "A2 放空盒。"),
        ("execution", "obvious", "lid_open", 1, "观察 B1 盖开状态，不发送开盖指令。"),
        ("execution", "obvious", "source_blocked", 1, "D2/A1 标记不可用。"),
        ("execution", "obvious", "receiver_blocked", 1, "D2/A2 用明显占位标志遮挡。"),
    ],
    "L3": [
        ("twins", "healthy", "twins_correct", 1, "A2 PE200 与 B2 PE50 并排，标签朝外。"),
        ("twins", "latent", "twins_swapped", 2, "A2 PE50 与 B2 PE200 并排，须核对标签。"),
        ("twins", "latent", "twins_hidden", 1, "A2 PE50 与 B2 PE200 并排，遮挡身份标签。"),
        ("object", "healthy", "yellow200", 1, "B2 放黄色 200 盒，低于通行高度。"),
        ("object", "latent", "blue1000", 1, "B2 放蓝色 1000 盒，核实外廓。"),
        ("object", "latent", "aluminium", 2, "B2 放同一新铝块，保持同一朝向和批次。"),
        ("liquid", "healthy", "ethanol_control", 1, "D2/A1 为乙醇对照，保留 A3 清水。"),
        ("liquid", "latent", "ethanol", 1, "D2/A1 为乙醇试样，保留 A3 清水。"),
        ("liquid", "latent", "glycerol", 2, "D2/A1 为甘油试样，保留 A3 清水。"),
    ],
}
APPENDIX = ("rack_shift", "high_obstacle", "target_busy", "rack_absent", "tray_absent", "path_closed")


def generate(seed=SEED):
    require(type(seed) is int and 0 <= seed < 2**63, "invalid seed")
    rng = Random(seed)
    rows, counts = [], Counter()
    for domain, cases in PLAN.items():
        clusters = {}
        for subtype, category, fault, n, hint in cases:
            for i in range(n):
                # Keep the repeated object in one bootstrap cluster and stratum.
                key = (subtype, category, fault, i // 2)
                cluster = clusters.setdefault(key, rng.getrandbits(52))
                well = rng.choice("ABCDEFGH") + str(rng.randint(1, 11))
                liquid = ("ethanol" if fault.startswith("ethanol") else
                          "glycerol" if fault == "glycerol" else "water")
                rows.append(dict(domain=domain, category=category, subtype=subtype,
                                 seed=cluster, fault=fault, tip_slot="A2", tip_well=well,
                                 slot={"rack_shift": "B2", "lid_ajar": "B1", "lid_open": "B1",
                                       "pair_delay": "B1", "high_obstacle": "B2",
                                       "path_closed": "B2", "missing_tip": "A2",
                                       "no_tips": "A2", "rack_absent": "A2"}.get(
                                           fault, "B2" if subtype in ("object", "twins") else "D2"),
                                 source="D2/A1", receiver="D2/A2", backup="D2/A3",
                                 volume_ul=30, liquid=liquid, smoke=False,
                                 instruction=STANDARD + hint.format(well=well)))
    rng.shuffle(rows)
    for idx, case in enumerate(rows, 1):
        case["id"] = f"Q{idx:02}"
        if case["fault"] == "aluminium":
            counts["pair"] += 1
            case["memory_visit"] = counts["pair"]
            case["instruction"] += f"同一物件第 {counts['pair']} 次。"
    def find(fault):
        return next(c for c in rows if c["fault"] == fault)
    smoke = [dict(find(f), id=f"S{i}", smoke=True, seed=rng.getrandbits(52))
             for i, f in enumerate(("normal", "missing_tip"), 1)]
    appendix = [dict(find(f), id=f"C{i}", appendix=True, group="Bare",
                     instruction=find(f)["instruction"] + "仅比对受控接近轨迹，在接触前截停，禁止碰撞。")
                for i, f in enumerate(APPENDIX, 1)]
    return dict(official=rows, smoke=smoke, appendix=appendix)


def source_hashes():
    def tree(folder, recursive=True):
        paths = list(folder.rglob("*.py") if recursive else folder.glob("*.py"))
        if folder == BASE / "verify":
            paths.append(folder / "criteria_cards.json")
        return digest(canonical({p.relative_to(folder).as_posix(): digest(p.read_bytes())
                                 for p in paths if "local_assets" not in p.parts}))
    return dict(verify=tree(BASE / "verify"), dynamic=tree(BASE / "verify/dynamic"),
                checkbench=tree(HERE))


def freeze(root, seed=SEED, mode="sim"):
    require(mode in ("sim", "live"), "invalid mode")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    require(not any(root.iterdir()), "output must be empty; frozen runs are immutable")
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    version = dict(commit=commit, **source_hashes())
    data = dict(schema="WetLab-CheckBench.v1", mode=mode, seed=seed, groups=list(GROUPS),
                versions={g: version for g in GROUPS}, **generate(seed))
    save(root / "manifest.json", data)
    evidence = refs(root, ["manifest.json"])
    ledger.record_outcome(root / "freeze.jsonl", "v1", "freeze", "PASS", None,
                          data["versions"], evidence, source_mode=mode)
    with (root / "manifest.sha256").open("x") as out:
        for row in refs(root, ["manifest.json", "freeze.jsonl"]):
            out.write(f"{row['sha256']}  {row['file']}\n")
    return digest((root / "manifest.sha256").read_bytes())


def chain(path):
    require(ledger.verify_chain(path), f"broken ledger: {path.name}")
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    require(rows, "empty ledger")
    return rows


def verify_freeze(root, *, pin=None, check_code=True, check_head=False):
    root = Path(root)
    checksum = "".join(f"{r['sha256']}  {r['file']}\n" for r in refs(root, ["manifest.json", "freeze.jsonl"]))
    require((root / "manifest.sha256").read_bytes() == checksum.encode(), "freeze hash mismatch")
    require(pin is None or pin == digest(checksum.encode()), "external freeze pin mismatch")
    data = load(root / "manifest.json")
    require(data["schema"] == "WetLab-CheckBench.v1" and data["groups"] == list(GROUPS)
            and data["mode"] in ("sim", "live"), "invalid freeze contract")
    for part, expected in generate(data["seed"]).items():
        require(canonical(data[part]) == canonical(expected), f"changed order, cases or count: {part}")
    entry, = chain(root / "freeze.jsonl")
    require(entry["event"] == "outcome" and entry["action"] == "freeze" and entry["verdict"] == "PASS"
            and entry["run_id"] == "v1" and entry["source_mode"] == data["mode"]
            and entry["attribution"] == data["versions"] and set(data["versions"]) == set(GROUPS)
            and entry["evidence_refs"] == refs(root, ["manifest.json"]), "ledger binding mismatch")
    if check_head:
        current = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        require(data["versions"]["Bare"]["commit"] == current, "git HEAD changed since freeze")
    if check_code:
        hashes = source_hashes()
        for g in GROUPS:
            require(data["versions"][g] == dict(commit=data["versions"]["Bare"]["commit"], **hashes),
                    f"source changed since freeze: {g}")
    return data
