"""Read-only discovery for the fixed Hermes adapter surface."""
from .readiness import workflow_readiness
from .spawn_client import SpawnError

GROUPS = {
    "assigned_work": frozenset({"spawn_identity", "spawn_access_status", "spawn_list_jobs",
        "spawn_get_job", "spawn_get_input", "spawn_assess_job", "spawn_accept_job",
        "spawn_resume_job", "spawn_heartbeat", "spawn_report_progress", "spawn_abandon_job"}),
    "delivery": frozenset({"spawn_prepare_upload", "spawn_upload_text", "spawn_finalize_manifest", "spawn_submit_result"}),
    "proposals": frozenset({"spawn_open_jobs", "spawn_open_job", "spawn_propose_job", "spawn_job_proposal"}),
    "children": frozenset({"spawn_find_backrooms", "spawn_draft_child_commissions", "spawn_get_child_commissions"}),
}
MAX_PAGES = 8
MAX_TOOLS = 256


def binding(identity):
    if not isinstance(identity, dict):
        raise SpawnError("discovery_authority_unavailable")
    readiness = workflow_readiness(identity)
    scopes = identity.get("scopes")
    if not readiness["available"] or not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
        raise SpawnError("discovery_authority_unavailable")
    return (readiness["installation_id"], readiness["grant_epoch"], tuple(sorted(set(scopes))),
            identity.get("owner_id"), identity.get("project_id"), identity.get("bot_id"),
            identity.get("grant_id"), identity.get("room_policy_revision"), identity.get("room_access"),
            identity.get("room_ids"), identity.get("job_ids"))


def discover(client):
    """Check live tool names and reported authority; never call discovered tools."""
    try:
        before = client.call_tool("spawn_identity")
        expected = binding(before)
        names, cursors, invalid = set(), set(), set()
        cursor = None
        for _ in range(MAX_PAGES):
            page = client._rpc("tools/list", {"cursor": cursor} if cursor else {})
            if not isinstance(page, dict) or not isinstance(page.get("tools"), list):
                raise SpawnError("discovery_invalid")
            for tool in page["tools"]:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not 0 < len(name) <= 160 or name in names:
                    raise SpawnError("discovery_invalid")
                names.add(name)
                schema = tool.get("inputSchema")
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    invalid.add(name)
                if len(names) > MAX_TOOLS:
                    raise SpawnError("discovery_limit")
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not 0 < len(cursor) <= 1024 or cursor in cursors:
                raise SpawnError("discovery_invalid")
            cursors.add(cursor)
        else:
            raise SpawnError("discovery_limit")
        after = client.call_tool("spawn_identity")
        if binding(after) != expected:
            raise SpawnError("discovery_authority_changed")
        readiness = workflow_readiness(after)
        scopes = set(after["scopes"])
        features = {}
        for name, required in GROUPS.items():
            feature = readiness["features"][name]
            missing = sorted(required - names)
            malformed = sorted(required & invalid)
            scope_missing = sorted(set(feature["required_scopes"]) - scopes)
            features[name] = {"present": sorted(required & names), "missing": missing,
                "malformed": malformed, "missing_scopes": scope_missing,
                "server_state": feature["state"], "ready": feature["state"] == "ready"
                and not missing and not malformed and not scope_missing}
        narrow = features["assigned_work"]["ready"] and features["delivery"]["ready"]
        return {"ok": narrow, "catalog_observed": True, "tool_count": len(names),
                "installation_id": readiness["installation_id"], "grant_epoch": readiness["grant_epoch"],
                "assigned_delivery_discovery_ready": narrow,
                "full_workflow_discovery_ready": all(f["ready"] for f in features.values()),
                "features": features, "notice": "Discovery is not consent, funding, execution, upload or review evidence."}
    except SpawnError as exc:
        return {"ok": False, "catalog_observed": False, "error": exc.code}
