"""Unit tests for capture condition wakeups used by Monitor."""

import os
import sys
import threading
import time
import unittest

LINK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, LINK_DIR)

import core.rtt_backend as rb  # noqa: E402


class RttCaptureWaitTest(unittest.TestCase):
    def test_capture_wait_wakes_on_append(self):
        capture = rb.RttCapture(start_seq=5)
        self.assertFalse(capture.wait_for_new(5, 0.01))

        def writer():
            time.sleep(0.03)
            capture.append(0, b"x")

        t = threading.Thread(target=writer)
        t.start()
        started = time.monotonic()
        self.assertTrue(capture.wait_for_new(5, 1.0))
        t.join()
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(capture.wait_for_new(5, 0.0))

    def test_wait_capture_missing_session_returns_false(self):
        self.assertFalse(rb.RTTBackend().wait_capture("missing", 0, 0.01))


if __name__ == "__main__":
    unittest.main(verbosity=2)
