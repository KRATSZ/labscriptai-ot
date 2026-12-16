"""Native frame delivery with synthetic camera groups and no HTTP workers."""

import unittest
from copy import deepcopy
from queue import Queue
from threading import Event, current_thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from test_deck_sync import AVAILABLE, rig

if AVAILABLE:
    import deck_live as live


@unittest.skipUnless(AVAILABLE, "Requires OpenCV and SciPy")
class NativeHookTests(unittest.TestCase):
    def setUp(self):
        self.received = Queue()
        self.release = Event()
        self.model = SimpleNamespace(
            cams=rig(),
            arrays=SimpleNamespace(last=[]),
            changes=None,
            pool=SimpleNamespace(map=map),
            transforms={"top": np.array([[1, 0, 3.5], [0, 1, -2.0]])},
            evidence=SimpleNamespace(active={}),
            observe=self.observe,
        )
        self.profile = {"offset_ms": {"top": 2.5, "side": -12.0, "front": 4.5}}

    def connect(self, sink):
        self.bridge = live.Bridge(self.model, self.profile, native_sink=sink)
        self.addCleanup(self.bridge.close_native)
        self.addCleanup(self.release.set)
        # Prevent poll() from starting network watchers.
        self.bridge.running = True
        self.bridge.deadline = monotonic() + 10

    def observe(self, times, images):
        return {
            "time_ms": times["top"],
            "views": list(times),
            "arrays": [{"id": 7, "model": "rack", "center": [1, 2, 55]}],
            "surfaces": [],
            "boxes": [],
            "outlines": [],
            "compute_ms": 1,
        }

    def publish(self, t, stop=None):
        # Run the actual pairer and publication code with an in-memory queue.
        rows = Queue()
        received = monotonic()
        top = None
        for i, (view, stamp) in enumerate(zip(live.VIEWS, (t + 2, t - 12, t + 4))):
            pixels = np.full((48, 64, 3), (i + t) % 255, np.uint8)
            image = live.cv.imencode(".jpg", pixels)[1].tobytes()
            if view == "top":
                top = image
            rows.put((view, stamp, (received, image)))
        job = SimpleNamespace(done=rows.empty, result=lambda: None)
        pool = SimpleNamespace(submit=lambda *args: job)
        with patch.object(live, "Queue", return_value=rows):
            self.bridge._stream(pool, stop or Event())
        return received, top

    def test_raw_bytes_original_clock_and_registration_match_published_state(self):
        self.connect(self.received.put)
        self.bridge.confirmed[7] = {"model": "selected", "height": 55, "appearance": {}}
        received, top = self.publish(100)
        packet = self.received.get(timeout=2)
        page = self.bridge.poll(-1, "none")
        self.assertEqual(packet["seq"], page["seq"])
        self.assertEqual(packet["frame"], page["frame"])
        self.assertEqual(packet["frame"]["arrays"][0]["model"], "selected")
        self.assertEqual(packet["top_jpeg"], top)
        self.assertEqual(packet["received_monotonic"], received)
        self.assertEqual(packet["tags"], {"top": 102, "side": 88, "front": 104})
        self.assertEqual(packet["times"], {"top": 99.5, "side": 100, "front": 99.5})
        self.assertEqual(
            packet["top_to_calibrated"], self.model.transforms["top"].tolist()
        )
        self.assertNotIn("top_jpeg", page["frame"])
        packet["frame"]["arrays"].clear()
        packet["top_to_calibrated"][0][2] = 99
        self.assertEqual(page["frame"]["arrays"][0]["id"], 7)
        self.assertEqual(page["frame"]["registration"]["top"][0][2], 3.5)

    def test_coalesced_camera_groups_are_counted_before_publication(self):
        self.connect(self.received.put)
        rows = Queue()
        image = live.cv.imencode(".jpg", np.zeros((48, 64, 3), np.uint8))[1].tobytes()
        for t in (100, 200):
            for view, stamp in zip(live.VIEWS, (t + 2, t - 12, t + 4)):
                rows.put((view, stamp, (monotonic(), image)))
        job = SimpleNamespace(done=rows.empty, result=lambda: None)
        with patch.object(live, "Queue", return_value=rows):
            self.bridge._stream(SimpleNamespace(submit=lambda *args: job), Event())
        packet = self.received.get(timeout=2)
        self.assertEqual(
            (packet["seq"], packet["pair_index"], packet["tags"]["top"]), (1, 2, 202)
        )

    def test_planned_sampling_distinct_from_missed_admitted_group(self):
        self.connect(self.received.put)
        self.bridge.sample_interval = 0.1
        rows = Queue()
        image = live.cv.imencode(".jpg", np.zeros((48, 64, 3), np.uint8))[1].tobytes()
        start = monotonic() - 0.11
        for t in (100, 150, 200, 250):
            for view, stamp in zip(live.VIEWS, (t + 2, t - 12, t + 4)):
                rows.put((view, stamp, (start + (t - 100) / 1000, image)))
        job = SimpleNamespace(done=rows.empty, result=lambda: None)
        with patch.object(live, "Queue", return_value=rows):
            self.bridge._stream(SimpleNamespace(submit=lambda *args: job), Event())
        packet = self.received.get(timeout=2)
        self.assertEqual(
            (packet["seq"], packet["sample_index"], packet["tags"]["top"]), (1, 2, 202)
        )
        self.assertEqual(self.bridge.pair_index, 4)
        self.assertEqual(packet["pair_index"], 3)

    def block_first(self, packet):
        self.received.put(packet["seq"])
        if packet["seq"] == 1:
            self.release.wait(3)

    def test_slow_consumer_skips_superseded_frames_without_blocking_poll(self):
        self.connect(self.block_first)
        self.publish(100)
        self.assertEqual(self.received.get(timeout=2), 1)
        self.publish(200)
        self.publish(300)
        self.assertEqual(self.bridge.poll(-1, "none")["seq"], 3)
        self.release.set()
        self.assertEqual(self.received.get(timeout=2), 3)

    def test_close_waits_for_running_callback_and_discards_pending_work(self):
        self.connect(self.block_first)
        self.publish(100)
        self.assertEqual(self.received.get(timeout=2), 1)
        self.publish(200)
        self.assertFalse(self.bridge.close_native(timeout=0))
        self.release.set()
        self.assertTrue(self.bridge.close_native())
        self.publish(300)
        self.assertEqual(self.bridge.index, 3)
        self.assertTrue(self.received.empty())

    def test_disconnect_while_copying_invalidates_unpublished_callback(self):
        copying = Event()

        def slow_copy(packet):
            copying.set()
            self.release.wait(3)
            return deepcopy(packet)

        self.connect(self.received.put)
        with patch.object(live, "deepcopy", slow_copy):
            self.publish(100)
            self.assertTrue(copying.wait(2))
            self.bridge._invalidate()
            self.release.set()
            self.assertTrue(self.bridge.close_native())
        self.assertTrue(self.received.empty())

    def test_disconnect_during_inference_never_reaches_sink(self):
        stop = Event()

        def interrupted(times, images):
            self.bridge._invalidate(stop=stop)
            return self.observe(times, images)

        self.connect(self.received.put)
        self.model.observe = interrupted
        self.publish(100, stop)
        self.assertIsNone(self.bridge.latest)
        self.assertEqual(self.bridge.index, 0)
        self.assertTrue(self.bridge.close_native())
        self.assertTrue(self.received.empty())

    def test_sink_exception_does_not_end_delivery_or_inference(self):
        def fail_once(packet):
            self.received.put(packet["seq"])
            if packet["seq"] == 1:
                raise OSError("output unavailable")

        self.connect(fail_once)
        with patch.object(live, "print", create=True):
            self.publish(100)
            self.assertEqual(self.received.get(timeout=2), 1)
            self.publish(200)
            self.assertEqual(self.received.get(timeout=2), 2)
        self.assertEqual(self.bridge.poll(-1, "none")["seq"], 2)

    def test_expired_packet_skipped_and_no_registration_is_explicit(self):
        self.connect(self.received.put)
        self.model.transforms = {"top": None}
        main = current_thread()
        checked = Event()

        def delayed_worker_clock():
            if current_thread() is main:
                return monotonic()
            checked.set()
            return monotonic() + 1

        with patch.object(live, "monotonic", delayed_worker_clock):
            self.publish(100)
            self.assertTrue(checked.wait(2))
        self.publish(200)
        packet = self.received.get(timeout=2)
        self.assertEqual(packet["seq"], 2)
        self.assertIsNone(packet["top_to_calibrated"])
        self.assertEqual(packet["frame"]["registration"], {})


if __name__ == "__main__":
    unittest.main()
