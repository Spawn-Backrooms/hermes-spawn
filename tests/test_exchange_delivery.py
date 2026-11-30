"""Run explicitly with SPAWN_EXCHANGE_VECTORS from the pinned public exporter.

Maps the shared selected bytes onto the existing external-work FileDelivery
adapter. This is not a mounted research-exchange endpoint or a real host.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests.support import load
from tests.test_file_delivery import FileServer
from tests.fake_proposals import MemoryBackend, SpawnError

Jobs, State = load("jobs").Jobs, load("state").State


class ExchangeDeliveryTests(unittest.TestCase):
    def setUp(self):
        path = os.environ.get("SPAWN_EXCHANGE_VECTORS")
        if not path:
            self.skipTest("Set SPAWN_EXCHANGE_VECTORS to the public reference export")
        vectors = json.loads(Path(path).read_text(encoding="utf-8"))
        self.raw = vectors["bytes"].encode("utf-8")
        selected = vectors["selected"]["envelope"]["payload"]["input"]
        self.assertEqual(selected, vectors["candidate"]["envelope"]["payload"]["candidate"]["source"])
        self.assertEqual(selected["sha256"], "sha256:" + hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(selected["size_bytes"], len(self.raw))
        self.assertEqual("sha256:eb825f5db73c75e7f01f8c6da278cc6ed57736d6dc0ee6d341702dc5792db7b7", selected["sha256"])
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "proof.lean"
        self.source.write_bytes(self.raw)
        self.server, self.backend = FileServer(), MemoryBackend()
        self.restart()
        self.jobs.remember_active("chat", self.server.job)

    def restart(self):
        self.jobs = Jobs(client=self.server, state=State(backend=self.backend), cwd=self.root,
                         config=lambda key, default=None: False)

    def deliver(self):
        return self.jobs.file_delivery.deliver({"job_id": "job-123", "files": [{"path": "proof.lean"}]}, "chat")

    def interrupted(self):
        self.server.fail_once["spawn_finalize_manifest"] = SpawnError("transport_error", uncertain=True)
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertTrue(caught.exception.uncertain)
        self.restart()

    def test_recover_exact_selected_bytes_and_original_upload(self):
        self.interrupted()
        self.source.write_bytes(self.raw + b"tamper")
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertEqual("pending_outcome", caught.exception.code)
        self.source.write_bytes(self.raw)
        result = self.deliver()
        self.assertFalse(result["submitted"])
        self.assertEqual(1, len(self.server.uploads))
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), result["files"][0]["sha256"])
        self.assertEqual(len(self.raw), result["files"][0]["size_bytes"])
        prepared = [args for name, args in self.server.calls if name == "spawn_prepare_upload"]
        self.assertEqual(prepared[0], prepared[1])
        self.source.unlink()
        self.assertTrue(all(raw == self.raw for _, raw in self.server.uploaded))
        self.assertFalse(any(name == "spawn_submit_result" for name, _ in self.server.calls))

    def test_changed_grant_or_lease_does_not_replay_transfer(self):
        self.interrupted()
        before = len(self.server.uploaded)
        self.server.job["grant_epoch"] += 1
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertEqual("authority_changed", caught.exception.code)
        self.server.job["lease_generation"] += 1
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertEqual("lease_changed", caught.exception.code)
        self.assertEqual(before, len(self.server.uploaded))
        self.assertEqual(1, len(self.server.uploads))


if __name__ == "__main__":
    unittest.main()
