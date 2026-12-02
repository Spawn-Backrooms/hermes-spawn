"""Read-only discovery for the fixed Hermes adapter surface."""
import re

from .readiness import workflow_readiness
from .spawn_client import SpawnError

# Minimum wire argument shapes actually used by the adapter. This is not a
# generated schema or permission grant; the native contract owner owns those.
# Reference: SPAWN public MCP contract blob b006b52d1b3c0f4a843e1c8b51dce4e511099362.
ARGUMENTS = {
    "spawn_identity": "",
    "spawn_access_status": "",
    "spawn_list_jobs": "cursor:string?",
    "spawn_get_job": "job_id:string",
    "spawn_get_input": "job_id:string manifest_hash:string",
    "spawn_assess_job": "job_id:string required_capabilities:array self_assessment:object?",
    "spawn_accept_job": "job_id:string offer_revision:integer grant_epoch:integer envelope:object",
    "spawn_resume_job": "job_id:string lease_generation:integer grant_epoch:integer envelope:object",
    "spawn_heartbeat": "job_id:string lease_generation:integer envelope:object",
    "spawn_report_progress": "job_id:string lease_generation:integer envelope:object message:string waiting_for_input:boolean",
    "spawn_abandon_job": "job_id:string lease_generation:integer envelope:object reason:string",
    "spawn_prepare_upload": "job_id:string generation:integer key:string descriptor:object",
    "spawn_upload_text": "job_id:string generation:integer key:string name:string media_type:string text:string",
    "spawn_finalize_manifest": "job_id:string generation:integer upload_ids:array",
    "spawn_submit_result": "job_id:string lease_generation:integer envelope:object manifest_hash:string upload_ids:array",
    "spawn_open_jobs": "cursor:string?",
    "spawn_open_job": "request_id:string",
    "spawn_propose_job": "request_id:string request_revision:integer request_hash:string idempotency_key:string proposal:object",
    "spawn_job_proposal": "request_id:string proposal_id:string",
    "spawn_find_backrooms": "required_capabilities:array exclude_room_ids:array?",
    "spawn_draft_child_commissions": "job_id:string accepted_terms_hash:string plan_hash:string lease_generation:integer envelope:object children:array",
    "spawn_get_child_commissions": "job_id:string draft_id:string",
}
GROUPS = {
    "assigned_work": frozenset({"spawn_identity", "spawn_access_status", "spawn_list_jobs",
        "spawn_get_job", "spawn_get_input", "spawn_assess_job", "spawn_accept_job",
        "spawn_resume_job", "spawn_heartbeat", "spawn_report_progress", "spawn_abandon_job"}),
    "delivery": frozenset({"spawn_prepare_upload", "spawn_upload_text", "spawn_finalize_manifest", "spawn_submit_result"}),
    "proposals": frozenset({"spawn_open_jobs", "spawn_open_job", "spawn_propose_job", "spawn_job_proposal"}),
    "children": frozenset({"spawn_find_backrooms", "spawn_draft_child_commissions", "spawn_get_child_commissions"}),
}
NESTED = {
    "envelope": "idempotency_key:string expected_revision:integer order_hash:string quote_hash:string input_manifest_hashes:array",
    "descriptor": "name:string size_bytes:integer sha256:string media_type:string declared_media_type:string?",
}
MAX_PAGES = 8
MAX_TOOLS = 256
ROOM_POLICY_FIELDS = ("room_policy_revision", "room_access", "room_creation_allowed", "home_room_id")


def room_policy_evidence(identity):
    missing = [field for field in ROOM_POLICY_FIELDS if field not in identity]
    revision = identity.get("room_policy_revision")
    home = identity.get("home_room_id")
    valid = {
        "room_policy_revision": type(revision) is int and 0 <= revision <= 9_007_199_254_740_991,
        "room_access": identity.get("room_access") in ("selected", "all_owned"),
        "room_creation_allowed": type(identity.get("room_creation_allowed")) is bool,
        "home_room_id": home is None or (isinstance(home, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", home) is not None),
    }
    invalid = [field for field in ROOM_POLICY_FIELDS if field in identity and not valid[field]]
    return {"complete": not missing and not invalid, "missing": missing, "invalid": invalid}


def schema_matches(schema, arguments):
    """Check the adapter's minimum shape, not full JSON Schema compatibility."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    properties, required = schema.get("properties", {}), schema.get("required", [])
    if (not isinstance(properties, dict) or not isinstance(required, list) or
            any(not isinstance(key, str) for key in required) or len(set(required)) != len(required)):
        return False
    expected = dict(item.split(":") for item in arguments.split())
    if set(required) != {key for key, kind in expected.items() if not kind.endswith("?")}:
        return False
    for key, kind in expected.items():
        prop = properties.get(key)
        if not isinstance(prop, dict) or prop.get("type") != kind.rstrip("?"):
            return False
        if key in NESTED and not schema_matches(prop, NESTED[key]):
            return False
    return True


def binding(identity):
    if not isinstance(identity, dict):
        raise SpawnError("discovery_authority_unavailable")
    readiness = workflow_readiness(identity)
    scopes = identity.get("scopes")
    if not readiness["available"] or not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
        raise SpawnError("discovery_authority_unavailable")
    room_policy = tuple((key in identity, type(identity.get(key)), identity.get(key)) for key in ROOM_POLICY_FIELDS)
    return (readiness["installation_id"], readiness["grant_epoch"], tuple(sorted(set(scopes))),
            identity.get("owner_id"), identity.get("project_id"), identity.get("bot_id"),
            identity.get("grant_id"), room_policy,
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
                if name in ARGUMENTS and not schema_matches(schema, ARGUMENTS[name]):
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
                "room_policy_evidence": room_policy_evidence(after), "features": features,
                "notice": "Discovery checks minimum argument shapes. Qualification also needs room policy, consent, and execution evidence."}
    except SpawnError as exc:
        return {"ok": False, "catalog_observed": False, "error": exc.code}
