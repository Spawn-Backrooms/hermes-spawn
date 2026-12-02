import importlib.util
import json
import sys
import unittest
from unittest.mock import Mock, patch

from tests.support import ROOT

# A separate proper package executes the real entrypoint without replacing the
# shared transport-test namespace or importing Hermes itself.
NAME = "_hermes_spawn_registration_test"
spec = importlib.util.spec_from_file_location(NAME, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
entry = importlib.util.module_from_spec(spec)
sys.modules[NAME] = entry
spec.loader.exec_module(entry)


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock()
        self.ctx.get_config.side_effect = lambda key, default=None: default
        self.ctx.current_cron_execution.return_value = None
        self.ctx.state.get.side_effect = lambda key, default=None: default

    def test_registration_is_offline_exact_and_cleanup_registered(self):
        with patch.object(entry.Jobs, "snapshot", side_effect=AssertionError("Registration must not call network")), patch.object(entry.LeaseKeeper, "start", side_effect=AssertionError("No background jobs on load")):
            entry.register(self.ctx)
        calls = self.ctx.register_tool.call_args_list
        self.assertEqual(len(entry.SCHEMAS), len(calls))
        self.assertEqual(set(entry.SCHEMAS), {call.kwargs["name"] for call in calls})
        for call in calls:
            self.assertEqual("spawn-backrooms", call.kwargs["toolset"])
            self.assertIs(call.kwargs["schema"], entry.SCHEMAS[call.kwargs["name"]])
            self.assertTrue(callable(call.kwargs["handler"]))
        self.assertEqual({"pre_tool_call", "pre_llm_call"}, {call.args[0] for call in self.ctx.register_hook.call_args_list})
        self.ctx.register_command.assert_called_once()
        self.ctx.register_cli_command.assert_called_once()
        self.assertEqual("spawn", self.ctx.register_command.call_args.args[0])
        self.assertEqual("spawn", self.ctx.register_cli_command.call_args.args[0])
        skill_name, skill_path = self.ctx.register_skill.call_args.args
        self.assertEqual("work-a-job", skill_name)
        self.assertTrue(skill_path.is_file())
        self.ctx.on_unload.assert_called_once()
        self.ctx.on_unload.call_args.args[0]()

    def test_admission_recorder_needs_no_runtime_state(self):
        class Recorder:
            def get_config(self, key, default=None):
                return default
            def __getattr__(self, name):
                if name.startswith("register_") or name == "on_unload":
                    return lambda *args, **kwargs: None
                raise AttributeError(name)
        entry.register(Recorder())

    def test_registered_write_handler_without_gate_fails_closed(self):
        entry.register(self.ctx)
        handler = next(call.kwargs["handler"] for call in self.ctx.register_tool.call_args_list if call.kwargs["name"] == "spawn_accept")
        result = json.loads(handler({"job_id": "job"}, conversation_id="chat", session_id="session"))
        self.assertEqual("approval_preflight_required", result["error"])

    def test_registered_reconciliation_routes_only_bounded_originals(self):
        from tests import test_original_reconciliation as fixture

        cases = (
            ("proposal", "request-7", "pending_proposal", "spawn_propose_job", "_create_pending_proposal"),
            ("children", "job-123", "pending_children", "spawn_draft_child_commissions", "_create_pending_children"),
            ("heartbeat", "job-123", "pending", "spawn_heartbeat", "_create_pending_heartbeat"),
        )
        # The fixture runs the real retained-state write path with a synthetic peer.
        fixture_case = fixture.OriginalReconciliationTests()
        rec = fixture.load("reconciliation")
        entry_tools_jobs = entry.Jobs
        for op, target, kind, native_action, make_pending in cases:
            for terminal in ("APPLIED", "ORIGINAL_NO_EFFECT"):
                with self.subTest(operation=op, terminal=terminal):
                    server, backend, _ = getattr(fixture_case, make_pending)()
                    original = entry.State(backend=backend).get(kind, target)
                    self.assertIsNotNone(original)
                    self.ctx.state = backend
                    self.ctx.reset_mock()
                    seen = []
                    result_state = "UNKNOWN"

                    def respond(request):
                        seen.append(request)
                        return fixture.make_reconciliation_response(rec, request, result_state)

                    server.reconcile_handler = respond
                    with patch.object(entry, "Jobs", side_effect=lambda **kw: entry_tools_jobs(client=server, **kw)):
                        entry.register(self.ctx)
                    handler = next(call.kwargs["handler"] for call in self.ctx.register_tool.call_args_list
                                   if call.kwargs["name"] == "spawn_reconcile_pending")
                    args = {"operation": op, "target_id": target}
                    for bad, ctx, error in (
                        (args, {}, "session_required"),
                        (args, {"conversation_id": "foreign"}, "active_elsewhere"),
                        ({**args, "original_request": {}}, {"conversation_id": "chat-a"}, "invalid_arguments"),
                        ({**args, "approvedSealSubject": "fake"}, {"conversation_id": "chat-a"}, "invalid_arguments"),
                    ):
                        self.assertEqual(error, json.loads(handler(bad, **ctx))["error"])
                    self.assertEqual([], seen)
                    got = json.loads(handler(args, conversation_id="chat-a"))
                    self.assertEqual("UNKNOWN", got["status"])
                    self.assertFalse(got["cleared"])
                    self.assertEqual(original, entry.State(backend=backend).get(kind, target))
                    self.assertEqual("observe", seen[-1]["mode"])
                    self.assertEqual(native_action, seen[-1]["original"]["operation"])
                    self.assertEqual(original["arguments"], seen[-1]["original"]["original_request"])
                    self.assertEqual(original["original_authority"], seen[-1]["original"]["original_authority"])

                    terminal_args = args if terminal == "APPLIED" else {**args, "mode": "seal_if_uncommitted"}
                    if terminal == "ORIGINAL_NO_EFFECT":
                        result_state = "INACCESSIBLE"
                        denied = json.loads(handler(terminal_args, conversation_id="chat-a"))
                        self.assertFalse(denied["cleared"])
                        self.assertEqual(original, entry.State(backend=backend).get(kind, target))
                    result_state = terminal
                    got = json.loads(handler(terminal_args, conversation_id="chat-a"))
                    self.assertTrue(got["cleared"])
                    self.assertEqual(terminal, got["status"])
                    self.assertEqual(terminal_args.get("mode", "observe"), seen[-1]["mode"])
                    self.assertIsNone(entry.State(backend=backend).get(kind, target))
                    self.ctx.on_unload.call_args.args[0]()

    def test_slash_connect_is_read_only_guidance(self):
        entry.register(self.ctx)
        slash = self.ctx.register_command.call_args.args[1]
        self.assertIn("hermes auth add spawn-backrooms:spawn", slash("connect", session_id="session"))
        self.assertIn("Use /spawn", slash("accept job", session_id="session"))


    def test_invalid_unattended_policy_does_not_change_registration(self):
        self.ctx.get_config.side_effect = lambda key, default=None: {} if key == "unattended_engineering_review" else default
        entry.register(self.ctx)
        self.assertEqual(set(entry.SCHEMAS), {call.kwargs["name"] for call in self.ctx.register_tool.call_args_list})

    def test_exact_profile_registers_only_narrow_review_tools_offline(self):
        import tempfile
        import time
        from pathlib import Path
        from tests.test_unattended_review import Service
        fixture = Service()
        fixture.policy["expires_at_ms"] = time.time_ns() // 1_000_000 + 60_000
        self.ctx.profile_name = fixture.profile
        self.ctx.get_config.side_effect = lambda key, default=None: fixture.policy if key == "unattended_engineering_review" else default
        with tempfile.TemporaryDirectory() as directory:
            self.ctx.state.data_dir = Path(directory)
            with patch.object(entry.Jobs, "snapshot", side_effect=AssertionError("No network at registration")):
                entry.register(self.ctx)
            registered = {call.kwargs["name"]: call.kwargs["handler"] for call in self.ctx.register_tool.call_args_list}
            extra = {"spawn_accept_preapproved_review", "spawn_renew_preapproved_review", "spawn_submit_preapproved_review"}
            self.assertEqual(set(entry.SCHEMAS) | extra, set(registered))
            self.assertEqual([], list(Path(directory).iterdir()))
            self.ctx.profile_name = "different-profile"
            with patch.object(entry.unattended_review.Reviewer, "_lease", side_effect=AssertionError("Profile changed")), patch.object(entry.unattended_review.Reviewer, "_same", side_effect=AssertionError("Profile changed")):
                result = json.loads(registered["spawn_accept_preapproved_review"]({"assignment_id": fixture.aid}))
            self.assertFalse(result["ok"])
            self.assertEqual([], list(Path(directory).iterdir()))
            self.assertTrue("spawn_accept" in entry.SCHEMAS)


if __name__ == "__main__":
    unittest.main()
