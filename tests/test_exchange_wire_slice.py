"""Synthetic wire slice using the real delivery, state, and MCP client modules.

Run with SPAWN_EXCHANGE_VECTORS and SPAWN_EXCHANGE_PEER from public Core #110.
No real host, native authority, or production effects are exercised here.
"""
import base64
import copy
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tests.support import load

FileDelivery = load("file_delivery").FileDelivery
State = load("state").State
SpawnClient, SpawnError, MCP_URL = (getattr(load("spawn_client"), name)
                                    for name in ("SpawnClient", "SpawnError", "MCP_URL"))
terms = load("envelopes").terms


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class Journal:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT)")

    def get(self, key, default=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))


class Response:
    def __init__(self, value, status=200):
        self.status, self.text = status, json.dumps(value)
        self.headers = {"Content-Type": "application/json"}


class Wire:
    """Independent fixture transport; accepts only the bounded delivery calls."""
    def __init__(self, selected, retained):
        self.retained = retained
        self.selected = selected
        self.job = {"job_id": "job", "installation_id": "install", "grant_epoch": 1,
                    "lease_generation": 1, "order_hash": "1" * 64, "quote_hash": "2" * 64,
                    "quote": {"input_manifest_hashes": [selected["manifest_sha256"].removeprefix("sha256:")]}}
        self.calls, self.reservations, self.manifests = [], {}, {}
        self.lose, self.denial, self.revoked = None, None, False

    def receipt(self, record):
        return {**record, "job_id": self.job["job_id"], "installation_id": self.job["installation_id"],
                "grant_epoch": self.job["grant_epoch"], "lease_generation": self.job["lease_generation"]}

    def interrupt(self, operation):
        if self.lose == operation:
            self.lose = None
            raise OSError("synthetic lost response after commit")

    def __call__(self, provider, method, url, *, json, headers, timeout):
        assert provider == "spawn" and timeout == 30.0 and "Authorization" not in headers
        if self.revoked:
            return Response({}, 401)
        if method == "PUT":
            assert url == "https://spawnbackrooms.com/api/v1/external-work/uploads/upload_1/file"
            self.calls.append(("put", copy.deepcopy(json)))
            record = next(iter(self.reservations.values()))[1]
            raw = base64.b64decode(json["content_base64"], validate=True)
            assert digest(raw) == record["descriptor"]["sha256"] and len(raw) == record["descriptor"]["size_bytes"]
            if self.retained.exists():
                assert self.retained.read_bytes() == raw
            else:
                self.retained.write_bytes(raw)
            record["state"] = "verified"
            self.interrupt("put")
            return Response({"data": self.receipt(record)})
        assert method == "POST" and url == MCP_URL and json["method"] == "tools/call"
        name, args = json["params"]["name"], json["params"]["arguments"]
        self.calls.append((name, copy.deepcopy(args)))
        if name == "spawn_get_job":
            assert args == {"job_id": "job"}
            data = self.job
        elif name == "spawn_prepare_upload":
            if self.denial:
                return Response({"jsonrpc": "2.0", "id": json["id"], "result": {
                    "isError": True, "structuredContent": {"error": {"code": self.denial}}}})
            assert args["job_id"] == "job" and args["generation"] == self.job["lease_generation"]
            descriptor = args["descriptor"]
            assert descriptor["sha256"] == self.selected["sha256"].removeprefix("sha256:")
            assert descriptor["size_bytes"] == self.selected["size_bytes"]
            assert descriptor["media_type"] == "application/octet-stream"
            key = args["key"]
            if key not in self.reservations:
                self.reservations[key] = (copy.deepcopy(args), {"upload_id": "upload_1", "descriptor": descriptor, "state": "reserved"})
            saved, record = self.reservations[key]
            assert saved == args
            self.interrupt("prepare")
            data = self.receipt(record)
        elif name == "spawn_finalize_manifest":
            assert args["job_id"] == "job" and args["generation"] == self.job["lease_generation"]
            assert args["upload_ids"] == ["upload_1"]
            record = next(iter(self.reservations.values()))[1]
            assert record["state"] == "verified"
            manifest = {"version": 1, "job_id": "job", "installation_id": "install",
                        "grant_epoch": self.job["grant_epoch"], "lease_generation": self.job["lease_generation"],
                        "provenance_kind": "external_executor", "artifacts": [{"upload_id": "upload_1", "descriptor": record["descriptor"]}]}
            h = digest(canonical(manifest))
            self.manifests.setdefault(h, copy.deepcopy(manifest))
            self.interrupt("finalize")
            data = {"manifest": self.manifests[h], "manifest_hash": h}
        else:
            raise AssertionError("Unexpected tool")
        return Response({"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": {"data": data}}})


class JobPort:
    """Synthetic job boundary; not an implementation of native admission or review."""
    def __init__(self, client, state, cwd):
        self.client, self.state, self.cwd = client, state, cwd

    def snapshot(self, job_id):
        return self.client.call_tool("spawn_get_job", {"job_id": job_id})

    def require_active(self, conversation, job):
        if conversation != "chat" or job["installation_id"] != "install" or job["lease_generation"] != 1:
            raise SpawnError("lease_changed")

    def delivery_snapshot(self, job_id, conversation, pins):
        job = self.snapshot(job_id)
        self.require_active(conversation, job)
        if pins != {"terms": terms(job), "generation": job["lease_generation"]}:
            raise SpawnError("authority_changed")
        return job


class WireSliceTests(unittest.TestCase):
    def setUp(self):
        vector_path, peer_path = os.getenv("SPAWN_EXCHANGE_VECTORS"), os.getenv("SPAWN_EXCHANGE_PEER")
        if not vector_path or not peer_path:
            self.skipTest("Set SPAWN_EXCHANGE_VECTORS and SPAWN_EXCHANGE_PEER")
        self.vector_path, self.peer_path = Path(vector_path).resolve(), Path(peer_path).resolve()
        vectors = json.loads(self.vector_path.read_text(encoding="utf-8"))
        self.raw = vectors["bytes"].encode("utf-8")
        selected = vectors["selected"]["envelope"]["payload"]["input"]
        self.assertEqual(selected, vectors["candidate"]["envelope"]["payload"]["candidate"]["source"])
        self.assertEqual(selected["sha256"], "sha256:" + digest(self.raw))
        self.assertEqual(selected["size_bytes"], len(self.raw))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.source = self.workspace / "proof.lean"
        self.source.write_bytes(self.raw)
        self.retained = root / "retained.bin"
        self.wire, self.journal = Wire(selected, self.retained), root / "journal.sqlite"
        self.restart()

    def restart(self):
        self.state = State(backend=Journal(self.journal))
        self.delivery = FileDelivery(JobPort(SpawnClient(request=self.wire), self.state, self.workspace))

    def deliver(self):
        return self.delivery.deliver({"job_id": "job", "files": [{"path": "proof.lean"}]}, "chat")

    def interrupted(self, operation):
        self.wire.lose = operation
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertTrue(caught.exception.uncertain)
        self.restart()
        self.assertIsNotNone(self.state.get("pending_files", "job"))

    def assert_rejected(self, code):
        with self.assertRaises(SpawnError) as caught:
            self.deliver()
        self.assertEqual(code, caught.exception.code)

    def test_exact_bytes_after_interrupted_transfer(self):
        self.interrupted("put")
        self.source.write_bytes(self.raw + b"changed")
        self.assert_rejected("pending_outcome")
        self.source.write_bytes(self.raw)
        result = self.deliver()
        self.assertFalse(result["submitted"])
        self.assertEqual(1, len(self.wire.reservations))
        self.assertEqual(1, len(self.wire.manifests))
        self.assertIsNone(self.state.get("pending_files", "job"))
        self.assertEqual(self.raw, self.retained.read_bytes())
        prepares = [args for name, args in self.wire.calls if name == "spawn_prepare_upload"]
        self.assertEqual(2, len(prepares))
        self.assertEqual(prepares[0], prepares[1])
        self.source.unlink()
        self.workspace.rmdir()
        check = subprocess.run([sys.executable, str(self.peer_path), str(self.vector_path), "--downloaded", str(self.retained)],
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(0, check.returncode, check.stderr)
        self.assertIn("independently read and hashed retained adapter bytes", check.stdout)
        self.retained.write_bytes(self.raw + b"tamper")
        check = subprocess.run([sys.executable, str(self.peer_path), str(self.vector_path), "--downloaded", str(self.retained)],
                               capture_output=True, text=True, timeout=20)
        self.assertNotEqual(0, check.returncode)
        self.assertIn("DOWNLOADED_BYTES", check.stderr)

    def test_recover_original_manifest_after_lost_finalize(self):
        self.interrupted("finalize")
        original = next(iter(self.wire.manifests))
        result = self.deliver()
        self.assertEqual(original, result["manifest_hash"])
        self.assertEqual(1, len(self.wire.reservations))
        self.assertEqual(1, len(self.wire.manifests))
        self.assertFalse(result["submitted"])

    def test_recover_reservation_after_lost_prepare(self):
        self.interrupted("prepare")
        self.assertEqual(1, len(self.wire.reservations))
        self.assertFalse(self.retained.exists())
        self.deliver()
        self.assertEqual(1, len(self.wire.reservations))
        self.assertEqual(self.raw, self.retained.read_bytes())

    def test_revocation_and_changed_grant_block_transfer(self):
        self.interrupted("put")
        before = len(self.wire.calls)
        self.wire.revoked = True
        self.assert_rejected("not_signed_in")
        self.assertEqual(before, len(self.wire.calls))
        self.wire.revoked = False  # independent synthetic changed-grant case, not live reauthorization
        self.wire.job["grant_epoch"] += 1
        self.assert_rejected("authority_changed")
        self.assertIsNotNone(self.state.get("pending_files", "job"))
        self.assertEqual(1, sum(name == "put" for name, _ in self.wire.calls))

    def test_expired_lease_or_cancelled_job_cannot_retry_transfer(self):
        self.interrupted("put")
        self.wire.denial = "JOB_LEASE_STATE_CONFLICT"
        self.assert_rejected("JOB_LEASE_STATE_CONFLICT")
        self.assertIsNotNone(self.state.get("pending_files", "job"))
        self.wire.denial = "LEASE_EXPIRED"
        self.assert_rejected("LEASE_EXPIRED")
        self.assertIsNone(self.state.get("pending_files", "job"))
        self.assertEqual(1, sum(name == "put" for name, _ in self.wire.calls))
        self.assertEqual(0, len(self.wire.manifests))


if __name__ == "__main__":
    unittest.main()
