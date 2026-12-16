"""Offline fixtures for the visual evidence viewer. No camera dependencies."""

import json
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .tip_report import write_report
else:
    from tip_report import write_report


def rack(state="unknown", slot="C1"):
    return {
        "id": 5,
        "slot": slot,
        "model": "test_rack",
        "crop": "crops/0000-0.png",
        "grid": [[[10 * c, 10 * r] for c in range(1, 13)] for r in range(1, 9)],
        "states": [[state] * 12 for _ in range(8)],
        "scores": [[0.85] * 12 for _ in range(8)],
        "unused": "private metadata",
    }


def sample(seq, racks, epoch=0):
    return {
        "seq": seq,
        "tracking_epoch": epoch,
        "time_ms": (0 if epoch else 9000) + seq * 25,
        "racks": racks,
        "rejected": [],
        "extra": "private metadata",
    }


class TestTipReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.crop = self.folder / "crops/0000-0.png"
        self.crop.parent.mkdir()
        self.crop.write_bytes(b"placeholder")

    def generate(self, *rows):
        (self.folder / "tips.jsonl").write_text(
            "\n".join(map(json.dumps, rows)), encoding="utf8"
        )
        path = write_report(self.folder)
        self.assertEqual(path, self.folder / "index.html")
        self.page = path.read_text(encoding="utf8")
        payload = self.page.split('id="samples">')[1].split("</script>")[0]
        return json.loads(payload)

    def test_sorted_epoch_restart_and_missing_views(self):
        stable = rack("ring", None)
        stable["states"][3][4] = "dark"
        a, b, c = self.generate(
            sample(8, [rack(slot="跨区")], 1), sample(6, [stable]), sample(7, [])
        )
        self.assertEqual(a["racks"][0]["states"][3][4], "dark")
        self.assertEqual(a["racks"][0]["grid"][3][4], [50, 40])
        self.assertEqual(b["racks"], [])
        self.assertLess(c["time_ms"], a["time_ms"])
        self.assertNotIn("private metadata", self.page)
        self.assertIn("Tip presence and prior use remain unknown", self.page)
        self.assertIn("10.1101/2025.09.30.679666", self.page)
        self.assertIn("https://github.com/bioinfo-tsukuba/ot2eye", self.page)

    def test_sparse_recording_and_explicit_reset(self):
        rejected = [{"slot": "D2", "model": None, "reason": "occluded"}]
        _, sparse, reset = self.generate(
            sample(1, []),
            sample(5, []),
            dict(sample(9, []), skipped=3, rejected=rejected),
        )
        self.assertNotIn("skipped", sparse)
        self.assertEqual(reset["skipped"], 3)
        self.assertEqual(reset["rejected"], rejected)

    def test_escaped_fields_and_absent_image(self):
        self.crop.unlink()
        attack = '</script><img src="https://example.invalid/">'
        row = sample(1, [dict(rack(), model=attack)])
        row["rejected"] = [{"slot": "D2", "model": None, "reason": attack}]
        saved = self.generate(row)[0]
        self.assertNotIn(attack, self.page)
        self.assertNotIn("innerHTML", self.page)
        self.assertIn("default-src 'none'", self.page)
        self.assertIsNone(saved["racks"][0]["crop"])
        self.assertEqual(saved["rejected"], row["rejected"])

    def test_reject_ambiguous_or_malformed_evidence(self):
        for items in [
            [rack(), rack()],
            [rack("present")],
            [dict(rack(), scores=[[1.5] * 12] * 8)],
            [dict(rack(), grid=[[[0, float("nan")]] * 12] * 8)],
            [dict(rack(), states=[["dark"] * 8] * 12)],
        ]:
            with self.assertRaises(ValueError):
                self.generate(sample(3, items))
        with self.assertRaises(ValueError):
            self.generate(sample(2, []), sample(2, []))
        with self.assertRaises(ValueError):
            self.generate(sample(1, []), dict(sample(2, []), time_ms=1))

    def test_only_local_crop_files(self):
        for link in [
            "../x.png",
            "crops/../a.png",
            "https://example.invalid/x.png",
            "crops/a.svg",
        ]:
            with self.subTest(link=link), self.assertRaises(ValueError):
                self.generate(sample(1, [dict(rack(), crop=link)]))
        self.crop.unlink()
        self.crop.symlink_to(self.folder / "tips.jsonl")
        with self.assertRaises(ValueError):
            self.generate(sample(1, [rack()]))
