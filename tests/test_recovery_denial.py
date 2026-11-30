"""A denial of a later attempt cannot resolve an earlier unknown effect."""
import copy
import unittest

from tests.support import load

State = load("state").State
Jobs = load("jobs").Jobs
SpawnError = load("spawn_client").SpawnError


class Store:
    def __init__(self):
        self.records = {}

    def get(self, key, default=None):
        return copy.deepcopy(self.records.get(key, default))

    def set(self, key, value):
        self.records[key] = copy.deepcopy(value)


class Server:
    def __init__(self):
        self.job = {"job_id": "job", "installation_id": "install", "grant_epoch": 1,
                    "lease_generation": 1, "revision": 7, "order_hash": "a" * 64,
                    "quote_hash": "b" * 64, "quote": {"input_manifest_hashes": [], "offer_revision": 1}}
        self.calls, self.receipts = [], {}
        self.denial = None
        self.lost = True

    def call_tool(self, name, arguments):
        self.calls.append((name, copy.deepcopy(arguments)))
        if self.denial:
            raise SpawnError(self.denial)
        key = arguments["envelope"]["idempotency_key"]
        if key not in self.receipts:
            assert arguments["envelope"]["expected_revision"] == self.job["revision"]
            self.job["revision"] += 1
            self.receipts[key] = {"receipt_id": "original", "revision": self.job["revision"]}
        if self.lost:
            self.lost = False
            raise SpawnError("transport_error", uncertain=True)
        return copy.deepcopy(self.receipts[key])


class RecoveryDenialTests(unittest.TestCase):
    def test_lost_receipt_then_denial_preserves_original_across_reconnect(self):
        for action, extras in (("accept", {}), ("resume", {}), ("heartbeat", {}),
                               ("progress", {"message": "working", "waiting_for_input": False}),
                               ("submit", {"manifest_hash": "c" * 64, "upload_ids": ["upload"]}),
                               ("abandon", {"reason": "stop"})):
            for denial in ("not_signed_in", "EXTERNAL_SCOPE_REQUIRED", "LEASE_EXPIRED", "JOB_REVISION_CONFLICT"):
                with self.subTest(action=action, denial=denial):
                    server, backend = Server(), Store()
                    def restart():
                        return Jobs(client=server, state=State(backend=backend))
                    jobs = restart()
                    with self.assertRaises(SpawnError) as caught:
                        jobs._command(server.job, action, extras)
                    self.assertTrue(caught.exception.uncertain)
                    original = jobs.state.get("pending", "job")
                    jobs = restart()
                    server.denial = denial
                    with self.assertRaises(SpawnError) as caught:
                        jobs._command(server.job, action, extras)
                    self.assertEqual(denial, caught.exception.code)
                    self.assertTrue(caught.exception.uncertain)
                    self.assertEqual(original, jobs.state.get("pending", "job"))
                    before = len(server.calls)
                    with self.assertRaises(SpawnError) as caught:
                        jobs._command(server.job, "progress", {"message": "replacement", "waiting_for_input": False})
                    self.assertEqual("pending_outcome", caught.exception.code)
                    self.assertEqual(before, len(server.calls))
                    server.denial = None
                    jobs = restart()
                    result = jobs._command(server.job, action, extras)
                    self.assertEqual("original", result["receipt_id"])
                    self.assertEqual(server.calls[0], server.calls[1])
                    self.assertEqual(server.calls[0], server.calls[2])
                    self.assertEqual(1, len(server.receipts))
                    if action in {"accept", "resume"}:
                        self.assertEqual(result, jobs.state.get("pending", "job")["receipt"])
                    else:
                        self.assertIsNone(jobs.state.get("pending", "job"))

    def heartbeat_fixture(self):
        server, backend = Server(), Store()
        server.job["state"] = {"execution": "running"}
        jobs = Jobs(client=server, state=State(backend=backend))
        jobs.snapshot = lambda job_id: copy.deepcopy(server.job)
        jobs.require_active = lambda conversation, job: None
        jobs.state.set("active", "chat", {"job_id": "job"})
        jobs.state.set("job_owner", "job", "chat")
        with self.assertRaises(SpawnError):
            jobs._command(server.job, "heartbeat")
        return jobs, server

    def test_terminal_cleanup_waits_for_original_heartbeat(self):
        jobs, server = self.heartbeat_fixture()
        server.job["state"]["execution"] = "cancelled"
        original = jobs.state.get("pending", "job")
        with self.assertRaises(SpawnError) as caught:
            jobs.heartbeat("job", "chat", background=True)
        self.assertEqual("pending_outcome", caught.exception.code)
        server.denial = "LEASE_EXPIRED"
        with self.assertRaises(SpawnError) as caught:
            jobs.heartbeat("job", "chat")
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(original, jobs.state.get("pending", "job"))
        self.assertEqual("chat", jobs.state.get("job_owner", "job"))
        server.denial = None
        result = jobs.heartbeat("job", "chat")
        self.assertEqual("cancelled", result["state"]["execution"])
        self.assertEqual(1, len(server.receipts))
        self.assertEqual([server.calls[0]] * 3, server.calls)
        self.assertIsNone(jobs.state.get("pending", "job"))
        self.assertIsNone(jobs.state.get("job_owner", "job"))

    def test_ambiguous_heartbeat_expiry_never_resumes(self):
        jobs, server = self.heartbeat_fixture()
        server.denial = "LEASE_EXPIRED"
        with self.assertRaises(SpawnError) as caught:
            jobs.progress({"job_id": "job", "message": "continue", "waiting_for_input": False}, "chat")
        self.assertEqual("LEASE_EXPIRED", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual([server.calls[0]] * 2, server.calls)
        self.assertIsNotNone(jobs.state.get("pending", "job"))

    def test_first_definitive_denial_can_release_unsent_intent(self):
        server = Server()
        server.denial = "LEASE_EXPIRED"
        jobs = Jobs(client=server, state=State(backend=Store()))
        with self.assertRaises(SpawnError) as caught:
            jobs._command(server.job, "heartbeat")
        self.assertFalse(caught.exception.uncertain)
        self.assertIsNone(jobs.state.get("pending", "job"))
        self.assertFalse(server.receipts)

    def test_proposal_and_child_recovery_policy_keeps_exact_intent(self):
        for kind in ("pending_proposal", "pending_children"):
            with self.subTest(kind=kind):
                backend = Store()
                state = State(backend=backend)
                retained = {"arguments": {"idempotency_key": "original"}, "pins": {"epoch": 1}}
                state.set(kind, "record", retained)
                state = State(backend=backend)
                error = SpawnError("scope_upgrade_required")
                state.reject_command(kind, "record", error, recovering=True)
                self.assertTrue(error.uncertain)
                self.assertEqual(retained, state.get(kind, "record"))
                error = SpawnError("feature_unavailable")
                state.reject_command(kind, "record", error, recovering=False)
                self.assertFalse(error.uncertain)
                self.assertIsNone(state.get(kind, "record"))


if __name__ == "__main__":
    unittest.main()
