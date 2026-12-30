"""Cross-service COM port lease tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common import com_lease  # noqa: E402


class ComLeaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omni-com-lease-")
        self.addCleanup(self.temp.cleanup)
        self.patch = mock.patch.dict(os.environ, {"OMNI_COM_LEASE_DIR": self.temp.name})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_acquire_conflict_and_release(self):
        owner = com_lease.acquire("COM23", "bus:cli:test", "bus", "serial")
        self.assertEqual(owner["port"], "COM23")
        self.assertEqual(com_lease.status("COM23")["owner"], "bus:cli:test")
        with self.assertRaises(com_lease.ComLeaseError) as ctx:
            com_lease.acquire("COM23", "link:esp:test", "link", "flash")
        self.assertIn("bus", str(ctx.exception))
        self.assertFalse(com_lease.release("COM23", "link:other"))
        self.assertIsNotNone(com_lease.status("COM23"))
        self.assertTrue(com_lease.release("COM23", "bus:cli:test"))
        self.assertIsNone(com_lease.status("COM23"))
        com_lease.acquire("COM23", "link:esp:test", "link", "flash")
        self.assertTrue(com_lease.release("COM23"))
        self.assertIsNone(com_lease.status("COM23"))

    def test_stale_pid_is_reclaimed(self):
        com_lease.acquire("COM23", "old:owner", "bus", "serial")
        path = com_lease._lease_path("COM23")
        import json
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        data["pid"] = 99999999
        Path(path).write_text(json.dumps(data), encoding="utf-8")
        owner = com_lease.acquire("COM23", "new:owner", "link", "flash")
        self.assertEqual(owner["owner"], "new:owner")
        com_lease.release("COM23")


if __name__ == "__main__":
    unittest.main()
