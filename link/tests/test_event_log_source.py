"""WS log event source contract: explicit source, no message inference."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import events
from core.events import EventManager


class EventLogSourceTest(unittest.TestCase):
    def setUp(self):
        self.manager = EventManager()
        self.captured = []
        self.manager.emit = lambda event, data: self.captured.append((event, data))

    def test_log_emits_explicit_source(self):
        for source in ("system", "flash", "zone", "commander", "rtt", "monitor"):
            with self.subTest(source=source):
                self.captured.clear()
                self.manager.log("info", "message", source)
                self.assertEqual(
                    self.captured,
                    [("log", {
                        "timestamp": self.captured[0][1]["timestamp"],
                        "level": "info",
                        "message": "message",
                        "source": source,
                    })],
                )
                self.assertTrue(self.captured[0][1]["timestamp"])

    def test_source_is_required(self):
        with self.assertRaises(TypeError):
            self.manager.log("info", "message")

    def test_message_inference_removed(self):
        self.assertFalse(hasattr(events, "_infer_log_source"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
