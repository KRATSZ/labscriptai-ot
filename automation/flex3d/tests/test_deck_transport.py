"""Offline tests for the optional camera stream codec."""

import unittest
import zlib

import numpy as np
from test_deck_sync import AVAILABLE

if AVAILABLE:
    import cv2 as cv
    from deck_transport import decode_delta, encode_delta


@unittest.skipUnless(AVAILABLE, "OpenCV required")
class TransportTests(unittest.TestCase):
    def test_changes_against_original_key_do_not_accumulate(self):
        tx, rx = {}, {}
        a = np.full((960, 1280, 3), 120, np.uint8)

        def send(frame, t):
            return encode_delta("top", frame, tx, t, cv, np)

        def receive(kind, data):
            return cv.imdecode(
                np.frombuffer(decode_delta("top", data, kind, rx), np.uint8), cv.IMREAD_COLOR
            )

        key, data = send(a, 0)
        self.assertEqual(key, "I")
        receive(key, data)
        b = a.copy()
        b[100:200, 100:200] = 235
        kind, diff = send(b, 0.1)
        self.assertEqual(kind, "Z")
        self.assertGreater(receive(kind, diff)[130, 130, 0], 225)
        # Lose an intermediate exposure. The next delta must still clear the patch.
        send(b, 0.2)
        self.assertLess(abs(int(receive(*send(a, 0.3))[130, 130, 0]) - 120), 4)
        self.assertEqual(send(a, 19)[0], "I")
        self.assertEqual(send(255 - a // 3, 20)[0], "I")
        with self.assertRaises(ValueError):
            decode_delta("top", diff, "Z", {})

    def test_invalid_payloads_do_not_poison_references(self):
        for payload in [
            zlib.compress(b"bad"),
            zlib.compress(bytes(3000001)),
            zlib.compress(b"abc")[:-1],
        ]:
            refs = {}
            with self.assertRaises(ValueError):
                decode_delta("top", payload, "Z", refs)
            self.assertFalse(refs)
