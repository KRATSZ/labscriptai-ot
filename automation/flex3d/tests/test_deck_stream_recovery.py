"""Local bridge recovery with in-memory HTTP replies, never camera requests."""

import unittest
from contextlib import nullcontext
from http.client import IncompleteRead
from queue import Empty, Queue
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

from test_deck_sync import AVAILABLE, rig

if AVAILABLE:
    import deck_live as live


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class StreamRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.queues = {k: Queue() for k in live.VIEWS}
        self.started = Event()
        self.release = Event()
        self.release.set()
        self.history = []
        self.model = SimpleNamespace(
            cams=rig(),
            arrays=SimpleNamespace(last=[]),
            changes=SimpleNamespace(memory={}),
            pool=SimpleNamespace(map=map),
            transforms={},
            evidence=SimpleNamespace(active={}),
            observe=self.observe,
        )
        profile = {
            "offset_ms": dict.fromkeys(live.VIEWS, 0),
            "device_names": {k: k for k in live.VIEWS},
        }
        self.bridge = live.Bridge(self.model, profile)
        for key, value in (("urlopen", self.receive), ("thumbnail", lambda data: data)):
            mock = patch.object(live, key, value)
            mock.start()
            self.addCleanup(mock.stop)
        # Keep transport stubs installed until all worker threads have stopped.
        self.addCleanup(self.stop)

    def receive(self, request, timeout):
        k = request.full_url.rsplit("/", 1)[1]
        try:
            return nullcontext(self.queues[k].get(timeout=0.01))
        except Empty:
            return nullcontext(SimpleNamespace(status=204, headers={}))

    def send(self, stamp, views=None, broken=False):
        for k in views or live.VIEWS:
            headers = {
                "X-Device": k,
                "X-Seq": str(stamp),
                "X-Capture": str(stamp),
                "X-Age": "0",
            }

            def read():
                if broken:
                    raise IncompleteRead(b"truncated", 120)
                return str(stamp).encode()

            self.queues[k].put(SimpleNamespace(status=200, headers=headers, read=read))

    def observe(self, times, jpg):
        stamp = times["top"]
        self.history.append((stamp, self.model.last))
        self.model.last = times
        self.model.arrays.last = [stamp]
        self.model.changes.memory["old"] = stamp
        self.started.set()
        if not self.release.wait(3):
            raise TimeoutError("Test did not release inference")
        if stamp == 999:
            raise ValueError("bad alignment")
        return {
            "time_ms": stamp,
            "views": list(times),
            "arrays": [],
            "surfaces": [],
            "boxes": [],
            "outlines": [],
            "compute_ms": 1,
        }

    def wait_for(self, predicate):
        end = monotonic() + 4
        while monotonic() < end:
            value = predicate()
            if value:
                return value
            sleep(0.01)
        self.fail(f"Timed out waiting for bridge. Phase {self.bridge.phase}")

    def frame(self):
        return self.wait_for(lambda: self.bridge.poll(-1, "none").get("frame"))

    def stop(self):
        self.release.set()
        with self.bridge.lock:
            self.bridge.deadline = 0
        self.wait_for(lambda: not self.bridge.running)

    def test_truncated_response_cancels_inflight_frame_and_recovers_while_polled(self):
        self.send(100)
        first = self.frame()
        self.assertEqual(first["time_ms"], 100)
        self.bridge.confirmed[42] = {"model": "old"}
        self.started.clear()
        self.release.clear()
        self.send(200)
        self.assertTrue(self.started.wait(2))
        self.send(210, ["top"], broken=True)
        self.wait_for(lambda: "disconnected" in self.bridge.poll(-1, "none").get("wait", ""))
        self.assertIsNone(self.bridge.latest)
        self.assertFalse(self.bridge.confirmed)
        self.release.set()
        self.wait_for(lambda: self.model.last is None and not self.model.changes.memory)
        self.assertFalse(self.model.changes.memory)
        self.assertFalse(self.model.arrays.last)
        self.send(300)
        frame = self.frame()
        self.assertEqual(set(frame["photos"].values()), {b"300"})
        self.assertGreater(frame["tracking_epoch"], first["tracking_epoch"])
        self.assertEqual(self.history[-1], (300, None))
        self.assertEqual(self.bridge.index, 2)  # The late result was never published.

    def test_idle_long_poll_waits_but_disconnected_camera_invalidates(self):
        self.bridge.deadline = monotonic() + 2
        self.bridge.latest = (monotonic(), {"time_ms": 10})
        self.queues["top"].put(SimpleNamespace(status=204, headers={}))
        self.queues["top"].put(SimpleNamespace(status=204, headers={"X-State": "offline"}))
        stop = Event()
        with patch.object(stop, "wait", wraps=stop.wait) as wait:
            self.bridge.watch("top", Queue(), stop)
        wait.assert_called_once()
        self.assertGreater(wait.call_args.args[0], 0)
        self.assertTrue(stop.is_set())
        self.assertIsNone(self.bridge.latest)

    def test_worker_failure_cancels_peers_before_join(self):
        stopped = []

        def watch(k, queue, stop):
            if k == "top":
                raise RuntimeError("worker exited")
            stopped.append(stop.wait(1))

        self.bridge.deadline = monotonic() + 2
        with (
            patch.object(self.bridge, "watch", watch),
            self.assertRaisesRegex(RuntimeError, "worker exited"),
        ):
            self.bridge.run()
        self.assertEqual(stopped, [True, True])
        self.assertFalse(self.bridge.running)

    def test_bad_group_does_not_carry_a_pose_across_failure(self):
        self.send(100)
        self.assertEqual(self.frame()["time_ms"], 100)
        with patch.object(live, "print", create=True):
            self.send(999)
            self.wait_for(lambda: "Invalid frame" in self.bridge.poll(-1, "none").get("wait", ""))
        self.send(1000)
        self.assertEqual(self.frame()["time_ms"], 1000)
        self.assertEqual(self.history[-1], (1000, None))

    def test_stopping_then_reopening_starts_with_empty_tracking(self):
        self.send(100)
        self.assertEqual(self.frame()["time_ms"], 100)
        self.stop()
        self.assertIsNone(self.bridge.latest)
        self.send(10)
        self.assertEqual(self.frame()["time_ms"], 10)
        self.assertEqual(self.history[-1], (10, None))
        self.assertEqual(self.bridge.index, 2)


if __name__ == "__main__":
    unittest.main()
