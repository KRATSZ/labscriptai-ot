"""Offline housekeeping for completed Flex runs. Read-only unless --apply is explicit.

Run between acquisitions. Sizes are logical file bytes (MiB), including locked data.
Windows imports only the inventory and protection helpers; no Pillow needed there.
"""
import argparse
import gzip
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

MB = 1024 ** 2
RESERVED = {"refs", "calibration_kit", "keep.lock", "active.lock", "pending.lock"}
META = {"live.jsonl", "events.json", "validation.json", "archived.json"}
FAULT = re.compile(r"\b(?:FAIL(?:ED|URE)?|ABNORMAL|ANOMALY|RECOVERED|EXCEPTION|HOLD|ERROR|NEEDS_REVIEW|PENDING_REVIEW)\b|待复盘|异常", re.I)
FLAGS = {"recovered", "abnormal", "anomaly", "anomalous", "needs_review", "review_required",
         "pending_review", "requires_review", "flagged", "exception", "error", "failed",
         "manual_review", "review_pending", "is_anomaly", "is_abnormal", "review", "flagged_for_review",
         "fail", "failures", "anomaly_detected", "requires_manual_review", "needs_replay"}
ACTIVE = {"ACTIVE", "RUNNING", "PENDING", "IN_PROGRESS"}
DECISION = {"verdict", "status", "result", "decision", "outcome"}


def linked(path):
    if path.is_symlink():
        return True
    # Windows Python < 3.12 lacks Path.is_junction(). Skip every reparse point.
    if os.name == "nt":
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def inventory(folder):
    """Don't descend through links, junctions, mounts or protected names for action."""
    files, locked = {}, False
    stack = [folder]
    while stack:
        directory = stack.pop()
        for path in directory.iterdir():
            info = path.lstat()
            if path.name.lower() in RESERVED:
                locked = True
            if linked(path):
                locked = True
            elif stat.S_ISDIR(info.st_mode):
                if os.path.ismount(path):
                    locked = True
                else:
                    stack.append(path)
            elif stat.S_ISREG(info.st_mode):
                files[path] = (info.st_size, info.st_mtime_ns, info.st_ino)
                if info.st_nlink > 1:
                    locked = True
            else:
                locked = True
    return files, locked


def signals(value):
    if isinstance(value, dict):
        for key, item in value.items():
            k = re.sub(r"([a-z])([A-Z])", r"\1_\2", key).lower().replace("-", "_")
            if k in FLAGS and item and str(item).lower() not in ("false", "none", "0"):
                yield "fault"
            if k in DECISION and isinstance(item, str):
                yield item.upper()
            if k == "event" and item in ("intervention", "preflight_hold"):
                yield "fault"
            yield from signals(item)
    elif isinstance(value, list):
        for item in value:
            yield from signals(item)
    elif isinstance(value, str) and FAULT.search(value):
        yield "fault"


def decision(row):
    """Nested PASS values alone cannot authorize removal of their parent run."""
    if not isinstance(row, dict):
        return set()
    return {v.upper() for k, v in row.items() if k.lower() in DECISION and isinstance(v, str)}


def classify(folder, files, *, cache=False):
    passed = archived = uncertain = False
    for path in files:
        name = path.name.lower()
        if name not in META:
            continue
        with path.open("rb") as stream:
            if name == "live.jsonl":
                last = None
                chained = False
                for line in stream:
                    last = json.loads(line)
                    if not isinstance(last, dict):
                        return "unknown"
                    chained |= bool({"seq", "hash", "prev_hash"} & last.keys())
                    marks = set(signals(last))
                    if "fault" in marks:
                        return "abnormal"
                    if decision(last) & ACTIVE:
                        return "active"
                    if path.parent == folder:
                        passed |= "PASS" in decision(last)
                    uncertain |= "UNKNOWN" in marks
                if last is None or last.get("event") == "prediction":
                    return "unknown"
                if chained:
                    if cache:
                        return "ledger"
                    from verify.ledger import verify_chain
                    if not verify_chain(path):
                        return "invalid ledger"
            else:
                data = json.load(stream)
                marks = set(signals(data))
                if "fault" in marks:
                    return "abnormal"
                uncertain |= "UNKNOWN" in marks
                if not isinstance(data, (dict, list)):
                    return "unknown"
                if path.parent == folder:
                    if name == "archived.json":
                        if not isinstance(data, dict) or not (
                            data.get("archived") is True or data.get("compressed") is True
                            or "ARCHIVED" in decision(data)
                        ):
                            return "unknown"
                        archived = True
                    else:
                        final = data[-1] if isinstance(data, list) and data else data
                        passed |= "PASS" in decision(final)
                        archived |= "ARCHIVED" in decision(final)
                if marks & ACTIVE:
                    return "active"
    if uncertain:
        return "unknown"
    if archived or passed:
        return "ordinary"
    return "unknown"


def read_json(path):
    """Keep pressure-report readers compatible with lossless archives."""
    if path.is_file():
        return json.loads(path.read_bytes())
    with gzip.open(path.with_suffix(".json.gz"), "rb") as stream:
        return json.load(stream)


def replacement(path, size):
    if path.suffix.lower() in {".jpg", ".jpeg"}:
        from PIL import Image
        with Image.open(path) as image:
            if image.format != "JPEG" or image.width <= 640:
                return
            image.thumbnail((640, image.height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=72)
            return path, out.getvalue()
    if size > 100 * 1024 and path.suffix == ".json" and path.name not in META:
        dest = path.with_suffix(".json.gz")
        if dest.exists() or linked(dest):
            return
        raw = path.read_bytes()
        data = json.loads(raw)
        if (isinstance(data, dict) and any(isinstance(data.get(k), list)
                                           for k in ("readings", "pressure", "samples", "pressure_pa"))
                or isinstance(data, list) and "pressure" in path.stem.lower()):
            return dest, gzip.compress(raw, mtime=0)


def atomic_write(dest, raw, *, replace=False):
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if replace:
            os.replace(tmp, dest)
        else:
            os.link(tmp, dest)  # exclusive, even if another archiver raced us
    finally:
        tmp.unlink(missing_ok=True)


def size_of(files):
    return sum(s[0] for s in files.values())


def protected(folder):
    return folder.name.lower() in RESERVED or linked(folder) or (folder / "keep.lock").exists()


class StorageJanitor:
    def __init__(self, root, compress_after_hours=24, max_total_mb=2048, target_ratio=.85):
        self.root = Path(root).absolute()
        if (not self.root.is_dir() or linked(self.root) or not 0 < target_ratio <= 1
                or not math.isfinite(max_total_mb) or max_total_mb <= 0
                or not math.isfinite(compress_after_hours) or compress_after_hours < 0):
            raise ValueError("需要有效目录、正数配额、非负小时数和 0 到 1 的目标水位")
        self.age = compress_after_hours * 3600
        self.limit = max_total_mb * MB
        self.target = self.limit * target_ratio

    def _folders(self):
        for p in self.root.iterdir():
            if linked(p) or not p.is_dir() or os.path.ismount(p):
                continue
            if p.name in {"fast", "live"} and not protected(p) and not any((p / n).exists() for n in META):
                yield from (d for d in p.iterdir() if not linked(d) and d.is_dir() and not os.path.ismount(d))
            else:
                yield p

    def run(self, *, dry_run=True):
        if dry_run:
            return self._scan(True)
        # Reuse the acquisition lock held by all four live runners. Never create a lock on a scan.
        import fcntl
        base = self.root.parent if self.root.name in {"fast", "live"} else self.root
        lock = base / "live/.lock"
        if lock.is_file() and not linked(lock) and not linked(lock.parent):
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self._scan(False)
        return self._scan(False)

    def _scan(self, dry_run):
        before = total = size_of(inventory(self.root)[0])
        report = dict(dry_run=dry_run, before_bytes=before, images=0, gzip=0,
                      protected={}, evicted=[], errors=[], ordinary=0)
        ordinary = []
        root_lock = any(protected(p) for p in (self.root, *self.root.parents))
        now = time.time()
        for folder in self._folders():
            key = str(folder.relative_to(self.root))
            try:
                entries, locked = inventory(folder)
                reason = ("locked" if root_lock or locked or protected(folder)
                          else classify(folder, entries))
                if reason != "ordinary":
                    report["protected"][key] = reason
                    continue
                report["ordinary"] += 1
                stamp = folder.stat().st_mtime_ns
                marker = folder / "archived.json"
                previous = json.loads(marker.read_bytes()) if marker.exists() else {}
                original = size_of(entries)
                saved = 0
                if now - stamp / 1e9 > self.age and previous.get("compressed") is not True:
                    for src, (size, mtime, ino) in entries.items():
                        change = replacement(src, size)
                        if not change or len(change[1]) >= size:
                            continue
                        dest, raw = change
                        if not dry_run:
                            info = src.lstat()
                            if (any(protected(p) for p in (folder, folder.parent, self.root)) or linked(src)
                                    or (info.st_mtime_ns, info.st_ino) != (mtime, ino)):
                                raise OSError("文件或锁已变化")
                            atomic_write(dest, raw, replace=dest == src)
                            if dest != src:
                                src.unlink()
                        saved += size - len(raw)
                        report["images" if dest == src else "gzip"] += 1
                    if saved:
                        note = json.dumps(dict(previous, compressed=True, original_mtime_ns=stamp)).encode()
                        if not dry_run:
                            atomic_write(marker, note, replace=marker in entries)
                            os.utime(folder, ns=(folder.stat().st_atime_ns, stamp))
                        saved += entries.get(marker, (0,))[0] - len(note)
                total -= saved
                ordinary.append((stamp, folder, original - saved))
            except (OSError, ValueError, TypeError, RecursionError) as exc:
                report["protected"][key] = "unreadable"
                report["errors"].append(f"{key}: {exc}")
        if not dry_run:
            total = size_of(inventory(self.root)[0])
        report["after_compression_bytes"] = total
        if total > self.limit:
            for stamp, folder, size in sorted(ordinary):
                if total <= self.target:
                    break
                key = str(folder.relative_to(self.root))
                try:
                    if not dry_run:
                        entries, locked = inventory(folder)
                        if (locked or any(protected(p) for p in (self.root, folder.parent, folder))
                                or folder.stat().st_mtime_ns != stamp or size_of(entries) != size
                                or classify(folder, entries) != "ordinary"):
                            report["protected"][key] = "changed"
                            continue
                        shutil.rmtree(folder)
                    total -= size
                    report["evicted"].append(key)
                except (OSError, ValueError, TypeError, RecursionError) as exc:
                    report["errors"].append(f"{key}: {exc}")
        if not dry_run:
            total = size_of(inventory(self.root)[0])
        report.update(after_bytes=total, released_bytes=before-total,
                      target_unmet=report["after_compression_bytes"] > self.limit and total > self.target,
                      abnormal=list(report["protected"].values()).count("abnormal"),
                      target_bytes=int(self.target), over_quota=total > self.limit)
        return report


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Flex 存储体检。默认只估算，采集停止后才可执行清理。")
    parser.add_argument("directory", type=Path, nargs="?")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--compress-after-hours", type=float, default=24)
    parser.add_argument("--max-total-mb", type=float, default=2048)
    parser.add_argument("--target-ratio", type=float, default=.85)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.directory and args.root:
        parser.error("只需指定一个目录")
    root = args.directory or args.root or Path(__file__).resolve().parents[3] / ".agent-runs/flex-physical-agi/first-run-live"
    try:
        r = StorageJanitor(root, args.compress_after_hours, args.max_total_mb,
                           args.target_ratio).run(dry_run=not args.apply)
    except BlockingIOError:
        parser.error("当前有采集或清理任务，请结束后再清理")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print("实际清理" if args.apply else "只读估算，未改原件",
          f"占用 {r['before_bytes']/MB:.3f} → {r['after_bytes']/MB:.3f} MiB，释放 {r['released_bytes']/MB:.3f} MiB，"
          f"压缩 {r['images']} 张图、{r['gzip']} 条曲线，淘汰 {len(r['evicted'])} 个目录，"
          f"保护 {len(r['protected'])} 个目录（含异常 {r['abnormal']} 个）。")
    if r["target_unmet"]:
        print("未降至目标水位，请检查受保护目录与错误记录。")
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return int(bool(r["errors"] or r["target_unmet"]))


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
