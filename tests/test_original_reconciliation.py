"""Red-first tests for original_authority capture and spawn_reconcile_original."""
import copy
import unittest

from tests.fake_proposals import MemoryBackend, ProposalServer, proposal_args
from tests.support import load
from tests.test_children import ChildServer, child_args

Jobs = load("jobs").Jobs
Proposals = load("proposals").Proposals
State = load("state").State
SpawnError = load("spawn_client").SpawnError
terms = load("envelopes").terms

VERSION = "spawn.external-original-reconciliation.v1"
AUTH = {
    "owner_id": "owner",
    "project_id": "project",
    "bot_id": "bot",
    "installation_id": "install",
    "grant_id": "grant",
    "grant_epoch": 2,
    "room_policy_revision": 3,
}
ENVELOPE = {
    "idempotency_key": "hermes:fixture",
    "expected_revision": 5,
    "order_hash": "a" * 64,
    "quote_hash": "b" * 64,
    "input_manifest_hashes": ["c" * 64],
}
REVIEWER = {"owner_id": "reviewer", "project_id": "review_project"}
S1_ARGS = {
    "spawn_heartbeat": {"job_id": "job", "lease_generation": 4, "envelope": ENVELOPE},
    "spawn_draft_child_commissions": {
        "job_id": "job",
        "accepted_terms_hash": "d" * 64,
        "plan_hash": "e" * 64,
        "lease_generation": 4,
        "envelope": ENVELOPE,
        "children": [{
            "step_id": "qa",
            "room_id": "room",
            "service_id": "service",
            "service_hash": "sha256:" + "f" * 64,
            "brief": "Check ∀ p.\nKeep 🧪.",
            "deliverable": "Proof review",
            "deadline_at_ms": 1000,
            "max_budget_micro_usd": "1",
            "result_contract": "text_v1",
            "reviewer": REVIEWER,
        }],
    },
    "spawn_propose_job": {
        "request_id": "request",
        "request_revision": 5,
        "request_hash": "a" * 64,
        "idempotency_key": "hermes:fixture",
        "proposal": {
            "scope": "Review ∀ p. 🧪",
            "deliverables": ["Report"],
            "acceptance_criteria": ["Exact bytes"],
            "deadline_at_ms": 1000,
            "expires_at_ms": 900,
            "gross_micro_usdc": "100",
            "assumptions": [],
            "estimate": {
                "own_work_micro_usdc": "90",
                "model_tools_micro_usdc": "0",
                "contingency_micro_usdc": "0",
                "children": [],
                "sources": [{"label": "fixture", "reference": "source", "expires_at_ms": 950}],
            },
        },
    },
}
S1_REFERENCE = {
    "spawn_heartbeat": (
        "97c9f2fcb686f2e883fa3b4cbba417e8d89b412592ad324573a7825424e7bcb9",
        "sha256:6e1b9d32e2a8dcac5232eca569835c2dcb1e479b9117e8721cd16a3fb565f37b",
        "c08dacadf6d3cf2d63da538e9bf907f7b1c0391b314b18f7fb0221719f7b8be9",
    ),
    "spawn_draft_child_commissions": (
        "34f42f88bae8ca60e58c055773a7395462561754b9d9d70e154fedbd40877b9d",
        "external_children_6e1b9d32e2a8dcac5232eca569835c2dcb1e479b",
        "8be30bc53d53cd50485fb1f9eaa036155e30c981d0fb894542369c0d3b59b22b",
    ),
    "spawn_propose_job": (
        "b05cfde298dc98c37f729510e06d7fffb486ccdcbd3af9e9ff166a3214c2dd79",
        "proposal_d07e6ce1ddbe4e60919236e47cdb50a6cea95920d23ecd9755b5cb349ccdbf06",
        "899a31a9b0bd149f34fe98392ad7c850912ca7ac016ebd32b74275c3a23555b9",
    ),
}


def make_reconciliation_response(rec, request, status, *, execution="running", reason=None, sealed_at_ms=100):
    binding = rec.expected_binding(request)
    if status == "ORIGINAL_NO_EFFECT":
        seal_id = "original_no_effect_" + binding["subject_sha256"]
        seal_sha256 = rec.canonical_digest({
            "schema_version": VERSION,
            "subject_sha256": binding["subject_sha256"],
            "seal_id": seal_id,
            "sealed_at_ms": sealed_at_ms,
        })
        return {
            **binding,
            "status": "ORIGINAL_NO_EFFECT",
            "fence": {
                "kind": "durable_terminal_fence",
                "seal_id": seal_id,
                "sealed_at_ms": sealed_at_ms,
                "seal_sha256": seal_sha256,
            },
        }
    if status == "APPLIED":
        op = binding["operation"]
        rid = rec.expected_receipt_id(request, binding)
        if op == "spawn_propose_job":
            receipt = {"kind": "proposal", "proposal_id": rid, "proposal_hash": "a" * 64, "receipt_sha256": "b" * 64}
        elif op == "spawn_draft_child_commissions":
            receipt = {"kind": "child_draft", "draft_id": rid, "draft_hash": "a" * 64, "receipt_sha256": "b" * 64}
        else:
            cmd = {
                "command_id": rid,
                "revision": request["original"]["original_request"]["envelope"]["expected_revision"] + 1,
                "execution": execution,
                "review": "awaiting_submission",
                "funding": "held",
                "receipt_ids": ["order"],
                "allowed_next_actions": [] if execution in {"cancelled", "submitted"} else ["heartbeat", "progress"],
            }
            receipt = {"kind": "heartbeat", "command_receipt": cmd, "receipt_sha256": rec.canonical_digest(cmd)}
        return {**binding, "status": "APPLIED", "receipt": receipt}
    if status == "UNKNOWN":
        return {**binding, "status": "UNKNOWN", "reason": reason or "NO_FINAL_EVIDENCE"}
    if status == "INACCESSIBLE":
        return {**binding, "status": "INACCESSIBLE", "reason": reason or "CURRENT_AUTHORITY_REQUIRED"}
    raise ValueError(status)


class ReconcilingProposalServer(ProposalServer):
    def __init__(self, *, include_room_policy=True):
        super().__init__()
        self.authority = {
            "owner_id": "owner-1",
            "project_id": "project-1",
            "bot_id": "bot-1",
            "installation_id": self.job["installation_id"],
            "grant_id": "grant-1",
            "grant_epoch": self.job["grant_epoch"],
            "room_policy_revision": 7,
        }
        self.include_room_policy = include_room_policy
        self.reconcile_handler = None

    def call_tool(self, name, arguments=None):
        if name == "spawn_identity":
            self.calls.append((name, copy.deepcopy(arguments or {})))
            identity = {**self.authority, "client_id": "hermes"}
            if not self.include_room_policy:
                identity.pop("room_policy_revision")
            return identity
        if name == "spawn_reconcile_original":
            args = copy.deepcopy(arguments or {})
            self.calls.append((name, args))
            return self.reconcile_handler(args)
        return super().call_tool(name, arguments)


class ReconcilingChildServer(ChildServer):
    def __init__(self, *, include_room_policy=True):
        super().__init__()
        self.authority = {
            "owner_id": "owner-1",
            "project_id": "project-1",
            "bot_id": "bot-1",
            "installation_id": self.job["installation_id"],
            "grant_id": "grant-1",
            "grant_epoch": self.job["grant_epoch"],
            "room_policy_revision": 9,
        }
        self.include_room_policy = include_room_policy
        self.reconcile_handler = None

    def call_tool(self, name, arguments=None):
        if name == "spawn_identity":
            self.calls.append((name, copy.deepcopy(arguments or {})))
            identity = {**self.authority, "client_id": "hermes"}
            if not self.include_room_policy:
                identity.pop("room_policy_revision")
            return identity
        if name == "spawn_reconcile_original":
            args = copy.deepcopy(arguments or {})
            self.calls.append((name, args))
            return self.reconcile_handler(args)
        return super().call_tool(name, arguments)


class FakeKeeper:
    def __init__(self):
        self.stopped = []

    def start(self, job_id, conversation):
        pass

    def stop(self, job_id):
        self.stopped.append(job_id)


class OriginalReconciliationTests(unittest.TestCase):
    def test_s1_native_digest_parity_and_strict_verification(self):
        rec = load("reconciliation")
        for op, (expected_subject, expected_rid, expected_seal_hash) in S1_REFERENCE.items():
            with self.subTest(op=op):
                req = rec.build_reconciliation_request(op, AUTH, S1_ARGS[op], mode="observe")
                self.assertEqual(expected_subject, req["subject_sha256"])
                binding = rec.expected_binding(req)
                self.assertEqual(expected_rid, rec.expected_receipt_id(req, binding))
                req_seal = rec.build_reconciliation_request(op, AUTH, S1_ARGS[op], mode="seal_if_uncommitted")
                self.assertEqual(binding, rec.expected_binding(req_seal))

                no_effect = make_reconciliation_response(rec, req, "ORIGINAL_NO_EFFECT", sealed_at_ms=100)
                self.assertEqual(expected_seal_hash, no_effect["fence"]["seal_sha256"])
                self.assertEqual(no_effect, rec.verify_reconciliation_response(req, no_effect))

                applied = make_reconciliation_response(rec, req, "APPLIED")
                self.assertEqual(applied, rec.verify_reconciliation_response(req, applied))

                for key in binding:
                    with self.assertRaises(SpawnError) as caught:
                        rec.verify_reconciliation_response(req, {**no_effect, key: "tampered"})
                    self.assertEqual("reconciliation_unverified", caught.exception.code)
                    self.assertTrue(caught.exception.uncertain)

                for field in AUTH:
                    bad = copy.deepcopy(applied)
                    bad["original_authority"][field] = True if field == "grant_epoch" else "foreign"
                    with self.assertRaises(SpawnError) as caught:
                        rec.verify_reconciliation_response(req, bad)
                    self.assertEqual("reconciliation_unverified", caught.exception.code)
                    self.assertTrue(caught.exception.uncertain)

                bad_fence = copy.deepcopy(no_effect)
                bad_fence["fence"]["sealed_at_ms"] += 1
                with self.assertRaises(SpawnError) as caught:
                    rec.verify_reconciliation_response(req, bad_fence)
                self.assertEqual("reconciliation_unverified", caught.exception.code)
                self.assertTrue(caught.exception.uncertain)

                bad_receipt = copy.deepcopy(applied)
                if op == "spawn_heartbeat":
                    bad_receipt["receipt"]["command_receipt"]["revision"] += 1
                elif op == "spawn_propose_job":
                    bad_receipt["receipt"]["proposal_id"] += "a"
                else:
                    bad_receipt["receipt"]["draft_id"] += "a"
                with self.assertRaises(SpawnError) as caught:
                    rec.verify_reconciliation_response(req, bad_receipt)
                self.assertEqual("reconciliation_unverified", caught.exception.code)
                self.assertTrue(caught.exception.uncertain)

                unknown = make_reconciliation_response(rec, req, "UNKNOWN", reason="EFFECT_PENDING")
                self.assertEqual(unknown, rec.verify_reconciliation_response(req, unknown))
                with self.assertRaises(SpawnError) as caught:
                    rec.verify_reconciliation_response(req, {**unknown, "fence": no_effect["fence"]})
                self.assertEqual("reconciliation_unverified", caught.exception.code)
                self.assertTrue(caught.exception.uncertain)

                inaccessible = make_reconciliation_response(rec, req, "INACCESSIBLE")
                self.assertEqual(inaccessible, rec.verify_reconciliation_response(req, inaccessible))
                with self.assertRaises(SpawnError) as caught:
                    rec.verify_reconciliation_response(req, {**binding, "status": "NOT_FOUND"})
                self.assertEqual("reconciliation_unverified", caught.exception.code)
                self.assertTrue(caught.exception.uncertain)

    def _create_pending_proposal(self, *, include_room_policy=True):
        server = ReconcilingProposalServer(include_room_policy=include_room_policy)
        backend = MemoryBackend()
        proposals = Proposals(server, State(backend=backend))
        proposals.snapshot("request-7")
        args = proposal_args()
        pins, _ = proposals.approval(args, "chat-a")
        server.fail_once["spawn_propose_job"] = SpawnError("transport_error", uncertain=True)
        with self.assertRaises(SpawnError) as caught:
            proposals.propose(args, "chat-a", pins)
        self.assertTrue(caught.exception.uncertain)
        return server, backend, proposals

    def test_proposal_captures_authority_and_reconciles_all_dispositions(self):
        rec = load("reconciliation")
        for disposition in ("ORIGINAL_NO_EFFECT", "APPLIED", "UNKNOWN", "INACCESSIBLE"):
            with self.subTest(disposition=disposition):
                server, backend, _ = self._create_pending_proposal()
                pending = State(backend=backend).get("pending_proposal", "request-7")
                self.assertEqual(server.authority, pending["original_authority"])

                # Rotate current identity after restart; reconciliation must send captured original_authority.
                captured = copy.deepcopy(server.authority)
                server.authority["grant_epoch"] += 5
                server.authority["room_policy_revision"] += 1
                seen = []
                def handle(req):
                    seen.append(req)
                    return make_reconciliation_response(rec, req, disposition)
                server.reconcile_handler = handle

                restarted = Proposals(server, State(backend=backend))
                with self.assertRaises(SpawnError) as caught:
                    restarted.reconcile_pending_proposal("request-7", "chat-other")
                self.assertEqual("active_elsewhere", caught.exception.code)
                self.assertEqual([], seen)

                before_writes = len(server.proposal_writes())
                outcome = restarted.reconcile_pending_proposal("request-7", "chat-a", mode="seal_if_uncommitted")
                self.assertEqual(before_writes, len(server.proposal_writes()))
                self.assertEqual(1, len(seen))
                self.assertEqual(captured, seen[0]["original"]["original_authority"])
                self.assertEqual("seal_if_uncommitted", seen[0]["mode"])
                self.assertEqual(disposition, outcome["status"])

                if disposition in {"ORIGINAL_NO_EFFECT", "APPLIED"}:
                    self.assertTrue(outcome["cleared"])
                    self.assertIsNone(restarted.state.get("pending_proposal", "request-7"))
                else:
                    self.assertFalse(outcome["cleared"])
                    self.assertEqual(pending, restarted.state.get("pending_proposal", "request-7"))

    def test_proposal_unverified_and_legacy_fail_closed(self):
        rec = load("reconciliation")
        server, backend, proposals = self._create_pending_proposal(include_room_policy=False)
        pending = proposals.state.get("pending_proposal", "request-7")
        self.assertIn("room_policy_revision", pending["original_authority"])
        self.assertIsNone(pending["original_authority"]["room_policy_revision"])

        def forged(req):
            resp = make_reconciliation_response(rec, req, "ORIGINAL_NO_EFFECT")
            resp["fence"]["seal_id"] = "original_no_effect_" + "0" * 64
            return resp
        server.reconcile_handler = forged
        with self.assertRaises(SpawnError) as caught:
            proposals.reconcile_pending_proposal("request-7", "chat-a")
        self.assertEqual("reconciliation_unverified", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(pending, proposals.state.get("pending_proposal", "request-7"))

        for missing_field in (None, *AUTH.keys()):
            with self.subTest(missing_field=missing_field):
                legacy = copy.deepcopy(pending)
                if missing_field is None:
                    legacy.pop("original_authority", None)
                else:
                    legacy["original_authority"].pop(missing_field)
                proposals.state.set("pending_proposal", "request-7", legacy)
                before_calls = len(server.calls)
                with self.assertRaises(SpawnError) as caught:
                    proposals.reconcile_pending_proposal("request-7", "chat-a")
                self.assertEqual("legacy_original_authority_missing", caught.exception.code)
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(before_calls, len(server.calls))
                self.assertEqual(legacy, proposals.state.get("pending_proposal", "request-7"))

    def _create_pending_children(self, *, include_room_policy=True):
        server = ReconcilingChildServer(include_room_policy=include_room_policy)
        backend = MemoryBackend()
        jobs = Jobs(client=server, state=State(backend=backend))
        jobs.accept({"job_id": "job-123"}, "chat-a", terms(server.job))
        jobs.commissions.discover({"required_capabilities": ["coding.diff_review"]})
        args = child_args()
        approved, _ = jobs.commissions.approval(args, "chat-a")
        server.fail_once["spawn_draft_child_commissions"] = SpawnError("transport_error", uncertain=True)
        with self.assertRaises(SpawnError) as caught:
            jobs.commissions.draft(args, "chat-a", approved)
        self.assertTrue(caught.exception.uncertain)
        return server, backend, jobs

    def test_children_captures_authority_and_reconciles_all_dispositions(self):
        rec = load("reconciliation")
        for disposition in ("ORIGINAL_NO_EFFECT", "APPLIED", "UNKNOWN", "INACCESSIBLE"):
            with self.subTest(disposition=disposition):
                server, backend, _ = self._create_pending_children()
                pending = State(backend=backend).get("pending_children", "job-123")
                self.assertEqual(server.authority, pending["original_authority"])

                captured = copy.deepcopy(server.authority)
                server.authority["grant_epoch"] += 3
                seen = []
                def handle(req):
                    seen.append(req)
                    return make_reconciliation_response(rec, req, disposition)
                server.reconcile_handler = handle

                restarted = Jobs(client=server, state=State(backend=backend))
                with self.assertRaises(SpawnError) as caught:
                    restarted.commissions.reconcile_pending_children("job-123", "chat-other")
                self.assertEqual("active_elsewhere", caught.exception.code)
                self.assertEqual([], seen)

                before_writes = len(server.child_writes())
                outcome = restarted.commissions.reconcile_pending_children("job-123", "chat-a")
                self.assertEqual(before_writes, len(server.child_writes()))
                self.assertEqual(1, len(seen))
                self.assertEqual(captured, seen[0]["original"]["original_authority"])
                self.assertEqual(disposition, outcome["status"])

                if disposition in {"ORIGINAL_NO_EFFECT", "APPLIED"}:
                    self.assertTrue(outcome["cleared"])
                    self.assertIsNone(restarted.state.get("pending_children", "job-123"))
                else:
                    self.assertFalse(outcome["cleared"])
                    self.assertEqual(pending, restarted.state.get("pending_children", "job-123"))

    def test_children_unverified_and_legacy_fail_closed(self):
        rec = load("reconciliation")
        server, backend, jobs = self._create_pending_children(include_room_policy=False)
        pending = jobs.state.get("pending_children", "job-123")
        self.assertIsNone(pending["original_authority"]["room_policy_revision"])

        def forged(req):
            resp = make_reconciliation_response(rec, req, "APPLIED")
            resp["receipt"]["draft_id"] = "external_children_" + "0" * 40
            return resp
        server.reconcile_handler = forged
        with self.assertRaises(SpawnError) as caught:
            jobs.commissions.reconcile_pending_children("job-123", "chat-a")
        self.assertEqual("reconciliation_unverified", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(pending, jobs.state.get("pending_children", "job-123"))

        legacy = copy.deepcopy(pending)
        legacy["original_authority"].pop("grant_id")
        jobs.state.set("pending_children", "job-123", legacy)
        before_calls = len(server.calls)
        with self.assertRaises(SpawnError) as caught:
            jobs.commissions.reconcile_pending_children("job-123", "chat-a")
        self.assertEqual("legacy_original_authority_missing", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(before_calls, len(server.calls))
        self.assertEqual(legacy, jobs.state.get("pending_children", "job-123"))

    def _create_pending_heartbeat(self, *, include_room_policy=True):
        server = ReconcilingChildServer(include_room_policy=include_room_policy)
        backend = MemoryBackend()
        jobs = Jobs(client=server, state=State(backend=backend))
        jobs.keeper = FakeKeeper()
        jobs.accept({"job_id": "job-123"}, "chat-a", terms(server.job))
        server.fail_once["spawn_heartbeat"] = SpawnError("transport_error", uncertain=True)
        with self.assertRaises(SpawnError) as caught:
            jobs.heartbeat("job-123", "chat-a")
        self.assertTrue(caught.exception.uncertain)
        return server, backend, jobs

    def test_heartbeat_captures_authority_and_reconciles_all_dispositions(self):
        rec = load("reconciliation")
        cases = (
            ("ORIGINAL_NO_EFFECT", "running", True, False),
            ("ORIGINAL_NO_EFFECT", "cancelled", True, True),
            ("APPLIED", "running", True, False),
            ("APPLIED", "cancelled", True, True),
            ("UNKNOWN", "running", False, False),
            ("INACCESSIBLE", "running", False, False),
        )
        for disposition, execution, expect_cleared, expect_released in cases:
            with self.subTest(disposition=disposition, execution=execution):
                server, backend, jobs = self._create_pending_heartbeat()
                pending = jobs.state.get("pending", "job-123")
                self.assertEqual(server.authority, pending["original_authority"])

                captured = copy.deepcopy(server.authority)
                server.authority["grant_epoch"] += 2
                server.job["state"]["execution"] = execution
                seen = []
                def handle(req):
                    seen.append(req)
                    return make_reconciliation_response(rec, req, disposition, execution=execution)
                server.reconcile_handler = handle

                restarted = Jobs(client=server, state=State(backend=backend))
                restarted.keeper = FakeKeeper()
                with self.assertRaises(SpawnError) as caught:
                    restarted.reconcile_pending_heartbeat("job-123", "chat-other")
                self.assertEqual("active_elsewhere", caught.exception.code)
                self.assertEqual([], seen)

                before_heartbeats = sum(name == "spawn_heartbeat" for name, _ in server.calls)
                outcome = restarted.reconcile_pending_heartbeat("job-123", "chat-a", mode="seal_if_uncommitted")
                self.assertEqual(before_heartbeats, sum(name == "spawn_heartbeat" for name, _ in server.calls))
                self.assertEqual(1, len(seen))
                self.assertEqual(captured, seen[0]["original"]["original_authority"])
                self.assertEqual(disposition, outcome["status"])
                self.assertEqual(expect_cleared, outcome["cleared"])
                self.assertEqual(expect_released, outcome["released_job"])

                if expect_cleared:
                    self.assertIsNone(restarted.state.get("pending", "job-123"))
                else:
                    self.assertEqual(pending, restarted.state.get("pending", "job-123"))

                if expect_released:
                    self.assertIsNone(restarted.state.get("active", "chat-a"))
                    self.assertIsNone(restarted.state.get("job_owner", "job-123"))
                    self.assertEqual(["job-123"], restarted.keeper.stopped)
                else:
                    self.assertIsNotNone(restarted.state.get("active", "chat-a"))
                    self.assertEqual("chat-a", restarted.state.get("job_owner", "job-123"))
                    self.assertEqual([], restarted.keeper.stopped)

                if disposition == "ORIGINAL_NO_EFFECT" and execution == "running":
                    server.authority = copy.deepcopy(captured)
                    progressed = restarted.progress(
                        {"job_id": "job-123", "message": "still working", "waiting_for_input": False},
                        "chat-a",
                    )
                    self.assertIn("receipt", progressed)
                    self.assertEqual("chat-a", restarted.state.get("job_owner", "job-123"))
                    self.assertIsNotNone(restarted.state.get("active", "chat-a"))

    def test_extract_original_authority_rejects_mismatches_and_callers_propagate(self):
        rec = load("reconciliation")
        with self.assertRaises(SpawnError) as caught:
            rec.extract_original_authority(AUTH, expected_installation_id="other-install", expected_grant_epoch=2)
        self.assertEqual("authority_changed", caught.exception.code)

        with self.assertRaises(SpawnError) as caught:
            rec.extract_original_authority(AUTH, expected_installation_id="install", expected_grant_epoch=99)
        self.assertEqual("authority_changed", caught.exception.code)

        with self.assertRaises(SpawnError) as caught:
            rec.extract_original_authority({"installation_id": "other-install"}, expected_installation_id="install")
        self.assertEqual("authority_changed", caught.exception.code)

        with self.assertRaises(SpawnError) as caught:
            rec.extract_original_authority({"grant_epoch": 99}, expected_grant_epoch=2)
        self.assertEqual("authority_changed", caught.exception.code)

        self.assertIsNone(rec.extract_original_authority({"installation_id": "install", "grant_epoch": 2},
                                                         expected_installation_id="install", expected_grant_epoch=2))
        self.assertIsNone(rec.extract_original_authority({}, expected_installation_id="install", expected_grant_epoch=2))

        for field, bad_value in (("installation_id", "install-other"), ("grant_epoch", 999)):
            with self.subTest(caller="heartbeat", field=field):
                server = ReconcilingChildServer()
                jobs = Jobs(client=server, state=State(backend=MemoryBackend()))
                jobs.accept({"job_id": "job-123"}, "chat-a", terms(server.job))
                server.authority[field] = bad_value
                before_heartbeats = sum(name == "spawn_heartbeat" for name, _ in server.calls)
                with self.assertRaises(SpawnError) as caught:
                    jobs.heartbeat("job-123", "chat-a")
                self.assertEqual("authority_changed", caught.exception.code)
                self.assertIsNone(jobs.state.get("pending", "job-123"))
                self.assertEqual(before_heartbeats, sum(name == "spawn_heartbeat" for name, _ in server.calls))

            with self.subTest(caller="commissions", field=field):
                server = ReconcilingChildServer()
                jobs = Jobs(client=server, state=State(backend=MemoryBackend()))
                jobs.accept({"job_id": "job-123"}, "chat-a", terms(server.job))
                jobs.commissions.discover({"required_capabilities": ["coding.diff_review"]})
                args = child_args()
                approved, _ = jobs.commissions.approval(args, "chat-a")
                orig_call = server.call_tool
                identity_calls = {"count": 0}
                def call_with_late_drift(name, arguments=None):
                    if name == "spawn_identity":
                        identity_calls["count"] += 1
                        if identity_calls["count"] >= 2:
                            res = orig_call(name, arguments)
                            res[field] = bad_value
                            return res
                    return orig_call(name, arguments)
                server.call_tool = call_with_late_drift
                before_drafts = len(server.child_writes())
                with self.assertRaises(SpawnError) as caught:
                    jobs.commissions.draft(args, "chat-a", approved)
                self.assertEqual("authority_changed", caught.exception.code)
                self.assertIsNone(jobs.state.get("pending_children", "job-123"))
                self.assertEqual(before_drafts, len(server.child_writes()))

    def test_unhashable_fields_and_lone_surrogates_fail_closed(self):
        rec = load("reconciliation")
        req = rec.build_reconciliation_request("spawn_heartbeat", AUTH, S1_ARGS["spawn_heartbeat"], mode="observe")

        with self.assertRaises(SpawnError) as caught:
            rec.build_reconciliation_request(["spawn_heartbeat"], AUTH, S1_ARGS["spawn_heartbeat"], mode="observe")
        self.assertEqual("invalid_arguments", caught.exception.code)

        with self.assertRaises(SpawnError) as caught:
            rec.build_reconciliation_request("spawn_heartbeat", AUTH, S1_ARGS["spawn_heartbeat"], mode=["observe"])
        self.assertEqual("invalid_arguments", caught.exception.code)

        for bad_req in (
            {**req, "mode": ["observe"]},
            {**req, "original": {**req["original"], "operation": ["spawn_heartbeat"]}},
        ):
            with self.assertRaises(SpawnError) as caught:
                rec.expected_binding(bad_req)
            self.assertEqual("reconciliation_unverified", caught.exception.code)
            self.assertTrue(caught.exception.uncertain)

        bad_unknown = make_reconciliation_response(rec, req, "UNKNOWN")
        bad_unknown["reason"] = ["NO_FINAL_EVIDENCE"]
        with self.assertRaises(SpawnError) as caught:
            rec.verify_reconciliation_response(req, bad_unknown)
        self.assertEqual("reconciliation_unverified", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)

        for field, val in (("execution", ["running"]), ("review", ["awaiting_submission"]), ("funding", ["held"])):
            bad_applied = make_reconciliation_response(rec, req, "APPLIED")
            bad_applied["receipt"]["command_receipt"][field] = val
            with self.assertRaises(SpawnError) as caught:
                rec.verify_reconciliation_response(req, bad_applied)
            self.assertEqual("reconciliation_unverified", caught.exception.code)
            self.assertTrue(caught.exception.uncertain)

        surrogate_applied = make_reconciliation_response(rec, req, "APPLIED")
        surrogate_applied["receipt"]["command_receipt"]["receipt_ids"] = ["\ud800"]
        with self.assertRaises(SpawnError) as caught:
            rec.verify_reconciliation_response(req, surrogate_applied)
        self.assertEqual("reconciliation_unverified", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)

    def test_heartbeat_unverified_and_legacy_fail_closed(self):
        rec = load("reconciliation")
        server, backend, jobs = self._create_pending_heartbeat(include_room_policy=False)
        pending = jobs.state.get("pending", "job-123")
        self.assertIsNone(pending["original_authority"]["room_policy_revision"])

        def forged(req):
            resp = make_reconciliation_response(rec, req, "APPLIED", execution="cancelled")
            resp["receipt"]["receipt_sha256"] = "0" * 64
            return resp
        server.reconcile_handler = forged
        with self.assertRaises(SpawnError) as caught:
            jobs.reconcile_pending_heartbeat("job-123", "chat-a")
        self.assertEqual("reconciliation_unverified", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(pending, jobs.state.get("pending", "job-123"))
        self.assertIsNotNone(jobs.state.get("active", "chat-a"))
        self.assertEqual("chat-a", jobs.state.get("job_owner", "job-123"))

        legacy = copy.deepcopy(pending)
        legacy.pop("original_authority")
        jobs.state.set("pending", "job-123", legacy)
        before_calls = len(server.calls)
        with self.assertRaises(SpawnError) as caught:
            jobs.reconcile_pending_heartbeat("job-123", "chat-a")
        self.assertEqual("legacy_original_authority_missing", caught.exception.code)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(before_calls, len(server.calls))
        self.assertEqual(legacy, jobs.state.get("pending", "job-123"))
        self.assertIsNotNone(jobs.state.get("active", "chat-a"))
        self.assertEqual("chat-a", jobs.state.get("job_owner", "job-123"))


if __name__ == "__main__":
    unittest.main()
