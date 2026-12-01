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
    def property_shape(kind):
        if kind.endswith("[]"):
            return {"type": "array", "items": property_shape(kind[:-2])}
        if kind in discovery.NESTED:
            return shape(discovery.NESTED[kind])
        return {"type": kind}

    properties = {key: property_shape(kind.rstrip("?")) for key, kind in fields.items()}
    return {"type": "object", "properties": properties,
            "required": [key for key, kind in fields.items() if not kind.endswith("?")]}


def tools():
    return [{"name": name, "inputSchema": shape(spec)} for name, spec in sorted(discovery.ARGUMENTS.items())]


class Client:
    def __init__(self, pages, after=None):
        self.pages, self.calls, self.after = list(pages), [], after

    def call_tool(self, name):
        assert name == "spawn_identity"
        self.calls.append(name)
        return copy.deepcopy(self.after if self.after is not None and self.calls.count(name) > 1 else identity())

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
        self.assertEqual(["spawn_identity", ("tools/list", {}), ("tools/list", {"cursor": "page2"}), "spawn_identity"], client.calls)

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

    def test_nested_shape_and_array_items(self):
        cases = (
            ("spawn_assess_job", "assigned_work", ("required_capabilities", "items")),
            ("spawn_assess_job", "assigned_work", ("self_assessment", "properties", "capabilities")),
            ("spawn_submit_result", "delivery", ("envelope", "properties", "input_manifest_hashes", "items")),
            ("spawn_finalize_manifest", "delivery", ("upload_ids", "items")),
            ("spawn_propose_job", "proposals", ("proposal", "properties", "estimate", "properties", "sources", "items", "properties", "reference")),
            ("spawn_propose_job", "proposals", ("proposal", "properties", "estimate", "properties", "children", "items", "properties", "reviewer", "properties", "owner_id")),
            ("spawn_propose_job", "proposals", ("proposal", "properties", "estimate", "properties", "children", "items", "properties", "source", "properties", "expires_at_ms")),
            ("spawn_draft_child_commissions", "children", ("children", "items", "properties", "reviewer", "properties", "project_id")),
            ("spawn_draft_child_commissions", "children", ("children", "items", "properties", "service_hash")),
        )
        for tool_name, group, path in cases:
            with self.subTest(tool=tool_name, path=path):
                catalog = tools()
                node = next(t for t in catalog if t["name"] == tool_name)["inputSchema"]["properties"]
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = {"type": "boolean"}
                result = discovery.discover(Client([{"tools": catalog}]))
                self.assertEqual([tool_name], result["features"][group]["malformed"])
                self.assertFalse(result["features"][group]["ready"])
                self.assertFalse(result["full_workflow_discovery_ready"])
                self.assertEqual(group in ("proposals", "children"), result["ok"])

    def test_page_bound_and_no_effects(self):
        client = Client([{"tools": [], "nextCursor": str(i)} for i in range(discovery.MAX_PAGES)])
        result = discovery.discover(client)
        self.assertEqual("discovery_limit", result["error"])
        self.assertEqual(discovery.MAX_PAGES + 1, len(client.calls))


if __name__ == "__main__":
    unittest.main()
