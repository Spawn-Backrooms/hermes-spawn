"""Exact proposal/child-draft adapter regressions through a synthetic MCP server.

The approval arguments model host consent, not a live consent or grant. The
child parent port is synthetic; no funds are allocated and no child starts.
"""
import copy
from pathlib import Path
import tempfile
import time
import unittest

from tests.support import load
from tests.test_exchange_wire_slice import Journal, Response

State = load("state").State
Proposals = load("proposals").Proposals
Commissions = load("commissions").Commissions
SpawnClient, SpawnError, MCP_URL = (getattr(load("spawn_client"), name)
                                    for name in ("SpawnClient", "SpawnError", "MCP_URL"))


class Wire:
    def __init__(self):
        now = int(time.time() * 1000)
        hour = 3600000
        self.identity = {"installation_id": "install", "grant_epoch": 1}
        self.request = {"request_id": "request", "currency": "USDC", "revision": 1,
                        "request_hash": "a" * 64, "status": "open", "expires_at_ms": now + 3 * hour,
                        "buyer": {"owner_id": "buyer", "project_id": "buyer_project"}}
        self.proposal_args = {"request_id": "request", "proposal": {
            "scope": "Review the selected source", "deliverables": ["Report"],
            "acceptance_criteria": ["Check bytes"], "assumptions": [],
            "gross_micro_usdc": "10000", "expires_at_ms": now + hour,
            "deadline_at_ms": now + 4 * hour,
            "estimate": {"own_work_micro_usdc": "5000", "model_tools_micro_usdc": "0",
                         "contingency_micro_usdc": "0", "children": [],
                         "sources": [{"label": "fixture", "reference": "estimate", "expires_at_ms": now + 2 * hour}]}}}
        self.service = {"room_id": "room", "service_id": "service", "service_hash": "sha256:" + "b" * 64,
                        "capabilities": ["coding.diff_review"], "quote_required": True}
        self.job = {"job_id": "job", **self.identity, "revision": 3, "lease_generation": 1,
                    "order_hash": "c" * 64, "quote_hash": "d" * 64,
                    "state": {"execution": "running"},
                    "quote": {"input_manifest_hashes": [], "deadline_at_ms": now + 4 * hour},
                    "child_commission_plan": {"accepted_terms_hash": "e" * 64, "plan_hash": "f" * 64,
                        "slots": [{"step_id": "qa", "reviewer": self.request["buyer"], "result_contract": "text_v1",
                                   "deadline_at_ms": now + 3 * hour, "cap_micro_usdc": "1000"}],
                        "provider_billing": {"version": "spawn.accepted-provider-billing.v1",
                            "provider_currency": "USD", "customer_currency": "USDC", "scale": 6,
                            "rounding": "ceiling", "aggregation": "whole_job", "cost_recording": "automatic_verified_usage",
                            "unused_allocation_release": "after_verified_final_bill_or_unspent_cancellation",
                            "rate_numerator": "1", "rate_denominator": "1"}}}
        self.child_args = {"job_id": "job", "children": [{"step_id": "qa", "room_id": "room", "service_id": "service",
            "brief": "Check selected bytes", "deliverable": "Review", "deadline_at_ms": now + 2 * hour,
            "max_budget_micro_usd": "500"}]}
        self.calls, self.receipts = [], {}
        self.lost, self.denial = True, None

    def __call__(self, provider, method, url, *, json, headers, timeout):
        assert (provider, method, url, timeout) == ("spawn", "POST", MCP_URL, 30.0)
        assert "Authorization" not in headers and json["method"] == "tools/call"
        name, args = json["params"]["name"], json["params"]["arguments"]
        self.calls.append((name, copy.deepcopy(args)))
        if name == "spawn_identity":
            result = self.identity
        elif name == "spawn_open_job":
            assert args == {"request_id": "request"}
            result = self.request
        elif name == "spawn_get_job":
            assert args == {"job_id": "job"}
            result = self.job
        elif name == "spawn_find_backrooms":
            result = {"candidates": [self.service]}
        elif name in {"spawn_propose_job", "spawn_draft_child_commissions"}:
            if self.denial == "401":
                return Response({}, 401)
            if self.denial:
                return Response({"jsonrpc": "2.0", "id": json["id"], "result": {"isError": True,
                    "structuredContent": {"error": {"code": self.denial}}}})
            if name == "spawn_propose_job":
                key = args["idempotency_key"]
                record = {"proposal_id": "proposal", "proposal_hash": "1" * 64,
                          **{k: args[k] for k in ("request_id", "request_revision", "request_hash", "proposal")}}
                if key not in self.receipts:
                    assert args["request_revision"] == self.request["revision"]
                    assert args["request_hash"] == self.request["request_hash"]
            else:
                key = args["envelope"]["idempotency_key"]
                record = {"schema_version": "spawn.external-job-children.v1", "draft_id": "external_children_" + "2" * 40,
                          "draft_hash": "3" * 64, "installation_id": self.identity["installation_id"],
                          **{k: args[k] for k in ("job_id", "accepted_terms_hash", "plan_hash", "children")}}
                if key not in self.receipts:
                    assert args["lease_generation"] == self.job["lease_generation"]
                    assert args["envelope"]["expected_revision"] == self.job["revision"]
            self.receipts.setdefault(key, (copy.deepcopy(args), copy.deepcopy(record)))
            saved, result = self.receipts[key]
            assert saved == args
            if self.lost:
                self.lost = False
                raise OSError("synthetic response lost after commit")
        else:
            raise AssertionError(name)
        return Response({"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": {"data": result}}})

    def writes(self):
        return [args for name, args in self.calls if name in {"spawn_propose_job", "spawn_draft_child_commissions"}]


class ParentPort:
    def __init__(self, client, state):
        self.client, self.state = client, state

    def snapshot(self, job_id):
        job = self.client.call_tool("spawn_get_job", {"job_id": job_id})
        self.state.set("snapshot", job_id, job)
        return job

    def require_active(self, conversation, job):
        if conversation != "chat" or job["state"]["execution"] != "running":
            raise SpawnError("not_active_here")


class DelegationRecoveryTests(unittest.TestCase):
    def fixture(self, mode):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "journal.sqlite"
        self.wire, self.mode = Wire(), mode
        self.kind, self.key = ("pending_proposal", "request") if mode == "proposal" else ("pending_children", "job")
        self.args = self.wire.proposal_args if mode == "proposal" else self.wire.child_args
        self.restart()
        if mode == "proposal":
            self.adapter.detail("request")
        else:
            self.adapter.jobs.snapshot("job")
            self.adapter.discover({"required_capabilities": ["coding.diff_review"]})
        self.approved, notice = self.adapter.approval(self.args, "chat")
        self.assertIn("separately" if mode == "proposal" else "moves no funds", notice)

    def restart(self):
        self.state = State(backend=Journal(self.path))
        client = SpawnClient(request=self.wire)
        self.adapter = Proposals(client, self.state) if self.mode == "proposal" else Commissions(ParentPort(client, self.state))

    def execute(self, args=None, conversation="chat", approved=None):
        call = self.adapter.propose if self.mode == "proposal" else self.adapter.draft
        return call(self.args if args is None else args, conversation, self.approved if approved is None else approved)

    def assert_denial(self, code, **kwargs):
        with self.assertRaises(SpawnError) as caught:
            self.execute(**kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception

    def lose_original(self):
        self.assertTrue(self.assert_denial("transport_error").uncertain)
        self.assertEqual(1, len(self.wire.receipts))
        original = self.state.get(self.kind, self.key)
        self.assertIsNotNone(original)
        self.restart()
        self.assertEqual(original, self.state.get(self.kind, self.key))
        return original

    def test_denied_replays_retain_original_through_real_adapter_methods(self):
        cases = {"proposal": [("401", "not_signed_in"), ("EXTERNAL_SCOPE_REQUIRED", "scope_upgrade_required"),
                              ("OPEN_JOBS_DISABLED", "feature_unavailable"), ("OPEN_JOB_CHANGED", "OPEN_JOB_CHANGED")],
                 "child": [("401", "not_signed_in"), ("EXTERNAL_SCOPE_REQUIRED", "scope_upgrade_required"),
                           ("EXTERNAL_CHILD_DISABLED", "feature_unavailable"), ("LEASE_EXPIRED", "LEASE_EXPIRED")]}
        for mode, denials in cases.items():
            for denial, code in denials:
                with self.subTest(mode=mode, denial=denial):
                    self.fixture(mode)
                    original = self.lose_original()
                    self.wire.denial = denial
                    self.assertTrue(self.assert_denial(code).uncertain)
                    self.restart()
                    self.assertEqual(original, self.state.get(self.kind, self.key))
                    before = len(self.wire.writes())
                    changed = copy.deepcopy(self.args)
                    if mode == "proposal":
                        changed["proposal"]["scope"] += " changed"
                    else:
                        changed["children"][0]["brief"] += " changed"
                    self.assert_denial("pending_outcome", args=changed)
                    self.assert_denial("active_elsewhere" if mode == "proposal" else "pending_outcome", conversation="other")
                    self.assertEqual(before, len(self.wire.writes()))
                    self.wire.denial = None
                    if mode == "proposal":
                        self.wire.request.update(revision=2, request_hash="4" * 64, status="closed")
                    else:
                        self.wire.job.update(revision=4, lease_generation=2, state={"execution": "cancelled"})
                    self.restart()
                    approved, notice = self.adapter.approval(self.args, "chat")
                    self.assertEqual(self.approved, approved)
                    self.assertIn("recover", notice)
                    result = self.execute(approved=approved)
                    self.assertEqual(next(iter(self.wire.receipts.values()))[1], result)
                    self.assertEqual([self.wire.writes()[0]] * 3, self.wire.writes())
                    self.assertEqual(1, len(self.wire.receipts))
                    self.assertIsNone(self.state.get(self.kind, self.key))

    def test_changed_grant_refuses_original_and_keeps_journal(self):
        for mode in ("proposal", "child"):
            with self.subTest(mode=mode):
                self.fixture(mode)
                original = self.lose_original()
                self.wire.identity["grant_epoch"] = 2
                self.wire.job["grant_epoch"] = 2
                self.assert_denial("authority_changed")
                self.assertEqual(original, self.state.get(self.kind, self.key))
                self.assertEqual(1, len(self.wire.writes()))

    def test_initial_definitive_denial_is_not_an_unknown_original(self):
        for mode in ("proposal", "child"):
            with self.subTest(mode=mode):
                self.fixture(mode)
                self.wire.denial = "EXTERNAL_SCOPE_REQUIRED"
                self.assertFalse(self.assert_denial("scope_upgrade_required").uncertain)
                self.assertIsNone(self.state.get(self.kind, self.key))
                self.assertFalse(self.wire.receipts)


if __name__ == "__main__":
    unittest.main()
