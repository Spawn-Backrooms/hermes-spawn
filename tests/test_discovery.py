import copy
import unittest

from tests.support import load

discovery = load("discovery")


def identity():
    return {"installation_id": "install", "grant_epoch": 1, "scopes": ["jobs:read_assigned"],
            "workflow_readiness": {"schema_version": "spawn.external-work-readiness.v1",
                "installation_id": "install", "grant_epoch": 1, "observed_at_ms": 1,
                "features": {name: {"state": "ready", "reasons": [], "required_scopes": ["jobs:read_assigned"],
                                   "missing_scopes": []} for name in discovery.GROUPS},
                "limits": {"max_artifacts": 10, "max_file_bytes": 5242880,
                           "max_game_package_bytes": 2097152, "max_child_brief_bytes": 16384}}}


def shape(spec):
    fields = dict(item.split(":") for item in spec.split())
    properties = {key: {"type": kind.rstrip("?")} for key, kind in fields.items()}
    for key in properties.keys() & discovery.NESTED.keys():
        properties[key] = shape(discovery.NESTED[key])
    return {"type": "object", "properties": properties,
            "required": [key for key, kind in fields.items() if not kind.endswith("?")]}


def tools():
    return [{"name": name, "inputSchema": shape(spec)} for name, spec in sorted(discovery.ARGUMENTS.items())]


class Client:
    def __init__(self, pages, after=None, before=None):
        self.pages, self.calls, self.after = list(pages), [], after
        self.before = identity() if before is None else before

    def call_tool(self, name):
        assert name == "spawn_identity"
        self.calls.append(name)
        return copy.deepcopy(self.after if self.after is not None and self.calls.count(name) > 1 else self.before)

    def _rpc(self, name, args):
        assert name == "tools/list"
        self.calls.append((name, args))
        return self.pages.pop(0)


class DiscoveryTests(unittest.TestCase):
    def test_paginated_catalog_with_bound_identity(self):
        all_tools = tools()
        client = Client([{"tools": all_tools[:3], "nextCursor": "page2"}, {"tools": all_tools[3:]}])
        result = discovery.discover(client)
        self.assertTrue(result["full_workflow_discovery_ready"])
        self.assertEqual({"complete": False, "missing": list(discovery.ROOM_POLICY_FIELDS), "invalid": []},
                         result["room_policy_evidence"])
        self.assertEqual(["spawn_identity", ("tools/list", {}), ("tools/list", {"cursor": "page2"}), "spawn_identity"], client.calls)

    def test_distinguishes_complete_and_invalid_room_policy_types(self):
        before = dict(identity(), room_policy_revision=0, room_access="selected",
                      room_creation_allowed=False, home_room_id=None)
        result = discovery.discover(Client([{"tools": tools()}], before=before))
        self.assertEqual({"complete": True, "missing": [], "invalid": []}, result["room_policy_evidence"])
        before["room_creation_allowed"] = 0
        result = discovery.discover(Client([{"tools": tools()}], before=before))
        self.assertTrue(result["ok"])
        self.assertEqual({"complete": False, "missing": [], "invalid": ["room_creation_allowed"]},
                         result["room_policy_evidence"])

    def test_changed_home_or_room_creation_rejects_catalog(self):
        before = dict(identity(), room_creation_allowed=False)
        for change in ({"home_room_id": None}, {"room_creation_allowed": True}, {"room_creation_allowed": 0}):
            with self.subTest(change=change):
                after = dict(before, **change)
                result = discovery.discover(Client([{"tools": tools()}], before=before, after=after))
                self.assertEqual("discovery_authority_changed", result["error"])

    def test_missing_delivery_tool_blocks_narrow(self):
        client = Client([{"tools": [t for t in tools() if t["name"] != "spawn_submit_result"]}])
        result = discovery.discover(client)
        self.assertFalse(result["ok"])
        self.assertEqual(["spawn_submit_result"], result["features"]["delivery"]["missing"])

    def test_child_unavailable_does_not_block_narrow(self):
        after = identity()
        after["workflow_readiness"]["features"]["children"]["state"] = "unavailable"
        result = discovery.discover(Client([{"tools": tools()}], after=after))
        self.assertTrue(result["ok"])
        self.assertFalse(result["full_workflow_discovery_ready"])

    def test_changed_epoch_or_scope_rejects_catalog(self):
        for change in ("epoch", "scopes", "room"):
            after = identity()
            if change == "epoch":
                after["grant_epoch"] = after["workflow_readiness"]["grant_epoch"] = 2
            elif change == "scopes":
                after["scopes"] = []
            else:
                after["room_policy_revision"] = 2
            result = discovery.discover(Client([{"tools": tools()}], after=after))
            self.assertEqual("discovery_authority_changed", result["error"])

    def test_contradictory_scope_does_not_claim_ready(self):
        after = identity()
        after["workflow_readiness"]["features"]["delivery"]["required_scopes"].append("artifacts:write_job")
        result = discovery.discover(Client([{"tools": tools()}], after=after))
        self.assertFalse(result["ok"])
        self.assertEqual(["artifacts:write_job"], result["features"]["delivery"]["missing_scopes"])

    def test_duplicate_cursor_and_name_reject(self):
        for pages in ([{"tools": [], "nextCursor": "x"}, {"tools": [], "nextCursor": "x"}],
                      [{"tools": [tools()[0], tools()[0]]}]):
            self.assertEqual("discovery_invalid", discovery.discover(Client(pages))["error"])

    def test_malformed_required_schema_rejects(self):
        catalog = tools()
        next(t for t in catalog if t["name"] == "spawn_submit_result")["inputSchema"] = {"type": "string"}
        result = discovery.discover(Client([{"tools": catalog}]))
        self.assertFalse(result["ok"])
        self.assertEqual(["spawn_submit_result"], result["features"]["delivery"]["malformed"])

    def test_empty_or_wrong_argument_shapes_cannot_report_ready(self):
        for mutation in ("empty", "missing", "unexpected", "wrong_type", "nested"):
            with self.subTest(mutation=mutation):
                catalog = tools()
                tool = next(t for t in catalog if t["name"] == "spawn_submit_result")
                schema = tool["inputSchema"]
                if mutation == "empty":
                    tool["inputSchema"] = {"type": "object"}
                elif mutation == "missing":
                    del schema["properties"]["manifest_hash"]
                elif mutation == "unexpected":
                    schema["properties"]["other"] = {"type": "string"}
                    schema["required"].append("other")
                elif mutation == "wrong_type":
                    schema["properties"]["upload_ids"] = {"type": "string"}
                else:
                    del schema["properties"]["envelope"]["properties"]["idempotency_key"]
                result = discovery.discover(Client([{"tools": catalog}]))
                self.assertFalse(result["ok"])
                self.assertEqual(["spawn_submit_result"], result["features"]["delivery"]["malformed"])

    def test_optional_fields_used_by_host_must_be_advertised(self):
        catalog = tools()
        tool = next(t for t in catalog if t["name"] == "spawn_list_jobs")
        del tool["inputSchema"]["properties"]["cursor"]
        result = discovery.discover(Client([{"tools": catalog}]))
        self.assertFalse(result["ok"])
        self.assertEqual(["spawn_list_jobs"], result["features"]["assigned_work"]["malformed"])

    def test_page_bound_and_no_effects(self):
        client = Client([{"tools": [], "nextCursor": str(i)} for i in range(discovery.MAX_PAGES)])
        result = discovery.discover(client)
        self.assertEqual("discovery_limit", result["error"])
        self.assertEqual(discovery.MAX_PAGES + 1, len(client.calls))


if __name__ == "__main__":
    unittest.main()
