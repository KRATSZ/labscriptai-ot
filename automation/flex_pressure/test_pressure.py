"""Offline regressions only. All transport and hardware responses are synthetic."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from acquire import Flex, can_rows, record
from report import align, audit
from timing import pair


def response(data=None, status=200):
    r = MagicMock(status_code=status)
    r.json.return_value = data
    return r


def packet(kind, **kw):
    return json.dumps(
        {
            "header": {"msg_type": kind},
            "parent_header": {"msg_id": "test"},
            "content": kw,
        }
    )


class TestCapture(unittest.TestCase):
    def setUp(self):
        self.http = MagicMock()
        self.flex = Flex(self.http, "10.0.0.1", "TEST")
        self.state = {
            "/health": response(
                {"robot_serial": "TEST", "api_version": "9.0.0", "fw_version": 68}
            ),
            "/runs": response({"meta": {"current": None}, "data": []}),
            "/maintenance_runs/current_run": response(status=404),
            "/instruments": response(
                {
                    "data": [
                        {
                            "mount": "left",
                            "ok": True,
                            "instrumentName": "p1000_single_flex",
                            "state": {"tipDetected": False},
                        }
                    ]
                }
            ),
        }
        self.http.get.side_effect = lambda url, **kwargs: self.state[
            url.removeprefix(self.flex.api)
        ]

    def test_fail_closed_before_notebook_creation(self):
        self.flex.require_idle()
        for key, bad in [
            (
                "/health",
                response(
                    {"robot_serial": "other", "api_version": "9.0.0", "fw_version": 68}
                ),
            ),
            (
                "/health",
                response(
                    {"robot_serial": "TEST", "api_version": "9.0.0", "fw_version": 69}
                ),
            ),
            ("/runs", response({"meta": {"current": "busy"}, "data": []})),
            ("/maintenance_runs/current_run", response(status=503)),
            (
                "/instruments",
                response(
                    {
                        "data": [
                            {
                                "mount": "left",
                                "ok": True,
                                "instrumentName": "p1000_single_flex",
                                "state": {"tipDetected": True},
                            }
                        ]
                    }
                ),
            ),
        ]:
            with (
                self.subTest(endpoint=key),
                patch.dict(self.state, {key: bad}),
                self.assertRaises(RuntimeError),
            ):
                list(self.flex.readings())
        self.http.request.assert_not_called()

    def test_busy_kernel_untouched(self):
        self.http.request.return_value = response({"kernels": 1})
        with self.assertRaisesRegex(RuntimeError, "busy"):
            list(self.flex.readings())
        self.assertEqual(self.http.request.call_count, 1)

    def test_cleanup_on_disconnect(self):
        kid = "11111111-1111-1111-1111-111111111111"
        self.http.cookies = {"_xsrf": "mock"}
        self.http.request.side_effect = [
            response({"kernels": 0}),
            response(),
            response({"id": kid}),
            response(status=204),
        ]
        with patch("acquire.connect", side_effect=OSError), self.assertRaises(OSError):
            list(self.flex.readings())
        self.assertEqual(
            self.http.request.call_args.args,
            ("DELETE", self.flex.notebook + "/api/kernels/" + kid),
        )

    def test_split_packets_and_pressure_only_report(self):
        ws = MagicMock()
        ws.recv.side_effect = [
            packet("stream", name="stdout", text="PRESSURE_ON"),
            packet(
                "stream",
                name="stdout",
                text="LY [[1000000,2000000,1],[31000000,32000000,0]]\n",
            ),
            packet("status", execution_state="idle"),
            packet("execute_reply", status="ok"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "new"
            with (
                patch.object(
                    self.flex, "readings", return_value=self.flex.receive(ws, "test")
                ),
                patch.object(
                    self.flex,
                    "get",
                    side_effect=lambda path, **kw: self.state.get(
                        path, response(status=503)
                    ),
                ),
            ):
                record(self.flex, dest, None)
            stats = json.loads((dest / "stats.json").read_text())
            self.assertEqual(stats["n"], 2)
            self.assertIsNone(stats["can_matches"])
            self.assertNotIn("camera_groups", stats)
            self.assertFalse((dest / "matched.csv").exists())
            self.assertNotIn(
                "/*DATA*/ null", (dest / "report.html").read_text(encoding="utf8")
            )

    def test_partial_capture_is_not_a_success(self):
        ws = MagicMock()
        ws.recv.side_effect = [
            packet("stream", name="stdout", text="PRESSURE_ONLY [[10,20,0]]\n"),
            packet("error"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "new"
            with (
                patch.object(
                    self.flex, "readings", return_value=self.flex.receive(ws, "test")
                ),
                self.assertRaises(RuntimeError),
            ):
                record(self.flex, dest, None)
            self.assertTrue((dest / "pressure.partial").exists())
            self.assertFalse((dest / "pressure.jsonl").exists())


class TestTiming(unittest.TestCase):
    def test_pair_without_reuse_or_large_skew(self):
        tags = {
            "top": [[10], [12], [80], [200]],
            "side": [[20], [90], [400]],
            "front": [[10], [81], [200]],
        }
        rows = list(pair(tags, {"top": 0, "side": 10, "front": 0}))
        self.assertEqual([r["top"][0] for r in rows], [10, 80])

    def test_intersection_and_clock_jump(self):
        doc = {
            "probes": [[0, 4, 1002], [50, 54, 1052], [100, 104, 1102]],
            "offset": {"top": 0, "side": 0, "front": 0},
            "triples": [
                {"top": [i], "side": [i + 1], "front": [i + 2]} for i in (20, 80)
            ],
        }
        mid = np.array([1019, 1050, 1083])
        _ids, _ts, near, radius = align(doc, mid)
        self.assertEqual(near.tolist(), [0, 2])
        self.assertEqual(radius, 2)
        doc["probes"][1][2] += 500
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            align(doc, mid)

    def test_can_window_and_signed_value(self):
        start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1e6)
        prefix = "Jan 01 00:00:00.000001 opentrons-api-serial-can"
        sensor = (
            "sensor=SensorTypeField(value=pressure), sensor_id=SensorIdField(value=S0)"
        )
        lines = [
            prefix,
            f"payload: ReadFromSensorRequestPayload({sensor})",
            prefix,
            f"payload: ReadFromSensorResponsePayload({sensor}, sensor_data=Int32Field(value=-65536))",
            prefix.replace("00:00:00", "00:00:06"),
            "payload: pressure",
        ]
        events = list(can_rows(lines, start, start + 100))
        self.assertEqual(len(events), 2)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "can.json").write_text(json.dumps({"pressure": events}))
            self.assertEqual(audit(dest, [[0, 0, -1]]).tolist(), [start + 1])
            self.assertIsNone(audit(dest, [[0, 0, 1]]))


if __name__ == "__main__":
    unittest.main()
