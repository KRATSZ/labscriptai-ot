import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from replay import library
from timeline import _observations


class TestIsolation(unittest.TestCase):
    def test_restarted_library_rejects_prior_session_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pressure.jsonl").write_text("[1,2,0]\n[3,4,1]\n")
            first = library([root], None)
            second = library([root], None)
            prefix = json.loads(first["/library.json"])["prefix"]
            self.assertIn(prefix + "/session/0.json", first)
            self.assertNotIn(prefix + "/session/0.json", second)

    def test_skipped_recording_exposes_no_files(self):
        bad = {"frames": [{"images": {"top": "first.jpg", "side": "../outside.jpg"}}]}
        good = {"kind": "actions", "duration": 1, "frames": []}
        with patch("replay.load", side_effect=[bad, good]):
            files = library([Path("alpha"), Path("beta")], None)
        self.assertFalse(any("/media/" in k for k in files))
        self.assertEqual(len(json.loads(files["/library.json"])["sessions"]), 1)

    def test_wrong_recording_sidecar_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "inferred.jsonl"
            row = {"index": 0, "objects": [], "tags": {"top": 1, "side": 2, "front": 3}}
            doc = {"triples": [{"top": [1], "side": [2], "front": [3]}]}
            src.write_text(json.dumps(row))
            self.assertEqual(_observations(src, doc)[0], row)
            row["tags"]["side"] = 4
            src.write_text(json.dumps(row))
            with self.assertRaises(ValueError):
                _observations(src, doc)
