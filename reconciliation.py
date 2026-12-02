"""Exact original-request reconciliation against SPAWN's reconciliation contract."""
import copy
import hashlib
import json
import re

from .spawn_client import SpawnError

ORIGINAL_RECONCILIATION_VERSION = "spawn.external-original-reconciliation.v1"
ORIGINAL_RECONCILIATION_TOOL = "spawn_reconcile_original"

OPERATIONS = frozenset({"spawn_propose_job", "spawn_draft_child_commissions", "spawn_heartbeat"})
MODES = frozenset({"observe", "seal_if_uncommitted"})
AUTHORITY_ID_FIELDS = ("owner_id", "project_id", "bot_id", "installation_id", "grant_id")
AUTHORITY_FIELDS = (*AUTHORITY_ID_FIELDS, "grant_epoch", "room_policy_revision")
BINDING_FIELDS = ("schema_version", "operation", "target_id", "idempotency_key", "subject_sha256", "original_authority")
EXECUTION_STATES = frozenset({
    "offered", "leased", "running", "submitted", "delivered",
    "waiting_for_input", "interrupted", "cancelled", "failed", "outcome_unknown",
})
REVIEW_STATES = frozenset({
    "awaiting_submission", "native_outcome_recorded", "awaiting_review",
    "accepted", "revision_requested", "disputed", "rejected",
})
FUNDING_STATES = frozenset({
    "pending", "held", "settlement_pending", "settled",
    "release_pending", "released", "disputed_hold", "reconciliation_required",
})
UNKNOWN_REASONS = frozenset({"NO_FINAL_EVIDENCE", "EFFECT_PENDING", "NATIVE_JOURNAL_UNAVAILABLE"})

MAX_SAFE_INT = (1 << 53) - 1
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_KEY_RE = re.compile(r"^[\x21-\x7e]{1,160}$")
_HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
_PROPOSAL_ID_RE = re.compile(r"^proposal_[a-f0-9]{64}$")
_DRAFT_ID_RE = re.compile(r"^external_children_[a-f0-9]{40}$")
_COMMAND_ID_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_SEAL_ID_RE = re.compile(r"^original_no_effect_[a-f0-9]{64}$")


def _is_id(value):
    return type(value) is str and _ID_RE.fullmatch(value) is not None


def _is_key(value):
    return type(value) is str and _KEY_RE.fullmatch(value) is not None


def _is_uint(value):
    return type(value) is int and 0 <= value <= MAX_SAFE_INT


def _is_hex64(value):
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _check_canonical(value, depth=0):
    if depth > 32:
        raise ValueError("canonical depth exceeded")
    if value is None or type(value) in (str, bool):
        return
    if type(value) is int:
        if abs(value) > MAX_SAFE_INT:
            raise ValueError("integer out of safe JSON range")
        return
    if type(value) is list:
        for item in value:
            _check_canonical(item, depth + 1)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or not key.isascii():
                raise ValueError("non-ASCII object key")
            _check_canonical(item, depth + 1)
        return
    raise ValueError("unsupported canonical JSON type")


def canonical_json(value):
    """Serialize value using SPAWN's canonical JSON wire rules."""
    try:
        _check_canonical(value)
    except ValueError as exc:
        raise SpawnError("invalid_reconciliation_payload", str(exc), uncertain=True) from None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def extract_original_authority(identity, *, expected_installation_id=None, expected_grant_epoch=None):
    """Extract the 7-field original_authority snapshot from authenticated spawn_identity."""
    if type(identity) is not dict:
        return None
    if expected_installation_id is not None and "installation_id" in identity and identity["installation_id"] != expected_installation_id:
        raise SpawnError("authority_changed", "SPAWN identity installation changed before dispatch. Read the job again.")
    if expected_grant_epoch is not None and "grant_epoch" in identity and (
            type(identity["grant_epoch"]) is bool or identity["grant_epoch"] != expected_grant_epoch):
        raise SpawnError("authority_changed", "SPAWN grant epoch changed before dispatch. Read the job again.")
    for field in AUTHORITY_ID_FIELDS:
        if not _is_id(identity.get(field)):
            return None
    grant_epoch = identity.get("grant_epoch")
    if not _is_uint(grant_epoch):
        return None
    if "room_policy_revision" in identity:
        room_policy_revision = identity["room_policy_revision"]
        if room_policy_revision is not None and not _is_uint(room_policy_revision):
            return None
    else:
        room_policy_revision = None
    return {
        "owner_id": identity["owner_id"],
        "project_id": identity["project_id"],
        "bot_id": identity["bot_id"],
        "installation_id": identity["installation_id"],
        "grant_id": identity["grant_id"],
        "grant_epoch": grant_epoch,
        "room_policy_revision": room_policy_revision,
    }


def validate_original_authority(value):
    """Fail closed if a pending record lacks any of the 7 required authority fields."""
    if type(value) is not dict or set(value.keys()) != set(AUTHORITY_FIELDS):
        raise SpawnError(
            "legacy_original_authority_missing",
            "This pending record lacks complete original authority provenance and cannot be reconciled safely.",
            uncertain=True,
        )
    for field in AUTHORITY_ID_FIELDS:
        if not _is_id(value[field]):
            raise SpawnError(
                "legacy_original_authority_missing",
                "This pending record has an invalid original authority identifier and cannot be reconciled safely.",
                uncertain=True,
            )
    if not _is_uint(value["grant_epoch"]):
        raise SpawnError(
            "legacy_original_authority_missing",
            "This pending record has an invalid original grant epoch and cannot be reconciled safely.",
            uncertain=True,
        )
    room_policy_revision = value["room_policy_revision"]
    if room_policy_revision is not None and not _is_uint(room_policy_revision):
        raise SpawnError(
            "legacy_original_authority_missing",
            "This pending record has an invalid original room policy revision and cannot be reconciled safely.",
            uncertain=True,
        )
    return copy.deepcopy(value)


def subject_sha256(original):
    return canonical_digest({"schema_version": ORIGINAL_RECONCILIATION_VERSION, "original": original})


def _extract_target_and_key(operation, original_request):
    if type(original_request) is not dict:
        raise SpawnError("invalid_reconciliation_payload", "Original request must be an object.", uncertain=True)
    if operation == "spawn_propose_job":
        target_id = original_request.get("request_id")
        idempotency_key = original_request.get("idempotency_key")
        if not _is_uint(original_request.get("request_revision")):
            raise SpawnError("invalid_reconciliation_payload", "Original proposal request revision is missing.", uncertain=True)
    else:
        target_id = original_request.get("job_id")
        envelope = original_request.get("envelope")
        idempotency_key = envelope.get("idempotency_key") if type(envelope) is dict else None
        if not _is_uint(original_request.get("lease_generation")):
            raise SpawnError("invalid_reconciliation_payload", "Original job lease generation is missing.", uncertain=True)
    if not _is_id(target_id) or not _is_key(idempotency_key):
        raise SpawnError("invalid_reconciliation_payload", "Original request target or idempotency key is invalid.", uncertain=True)
    return target_id, idempotency_key


def build_reconciliation_request(operation, original_authority, original_request, *, mode="observe"):
    if type(operation) is not str or operation not in OPERATIONS:
        raise SpawnError("invalid_arguments", "Unsupported reconciliation operation.")
    if type(mode) is not str or mode not in MODES:
        raise SpawnError("invalid_arguments", "Reconciliation mode must be observe or seal_if_uncommitted.")
    authority = validate_original_authority(original_authority)
    _extract_target_and_key(operation, original_request)
    original = {
        "operation": operation,
        "original_authority": authority,
        "original_request": copy.deepcopy(original_request),
    }
    return {
        "schema_version": ORIGINAL_RECONCILIATION_VERSION,
        "mode": mode,
        "original": original,
        "subject_sha256": subject_sha256(original),
    }


def expected_binding(request):
    if type(request) is not dict or set(request.keys()) != {"schema_version", "mode", "original", "subject_sha256"}:
        raise SpawnError("reconciliation_unverified", "Reconciliation request envelope is invalid.", uncertain=True)
    if request["schema_version"] != ORIGINAL_RECONCILIATION_VERSION or type(request["mode"]) is not str or request["mode"] not in MODES:
        raise SpawnError("reconciliation_unverified", "Reconciliation request schema version or mode is invalid.", uncertain=True)
    original = request["original"]
    if type(original) is not dict or set(original.keys()) != {"operation", "original_authority", "original_request"}:
        raise SpawnError("reconciliation_unverified", "Reconciliation subject is invalid.", uncertain=True)
    operation = original["operation"]
    if type(operation) is not str or operation not in OPERATIONS:
        raise SpawnError("reconciliation_unverified", "Reconciliation operation is unsupported.", uncertain=True)
    authority = validate_original_authority(original["original_authority"])
    try:
        target_id, idempotency_key = _extract_target_and_key(operation, original["original_request"])
        sha = subject_sha256(original)
    except (SpawnError, TypeError, ValueError, UnicodeEncodeError):
        raise SpawnError("reconciliation_unverified", "Reconciliation subject cannot be hashed.", uncertain=True) from None
    if not _is_hex64(request["subject_sha256"]) or request["subject_sha256"] != sha:
        raise SpawnError("reconciliation_unverified", "Reconciliation subject digest mismatch.", uncertain=True)
    return {
        "schema_version": ORIGINAL_RECONCILIATION_VERSION,
        "operation": operation,
        "target_id": target_id,
        "idempotency_key": idempotency_key,
        "subject_sha256": sha,
        "original_authority": authority,
    }


def expected_receipt_id(request, binding):
    operation = binding["operation"]
    target_id = binding["target_id"]
    key = binding["idempotency_key"]
    installation_id = binding["original_authority"]["installation_id"]
    if operation == "spawn_propose_job":
        req_rev = request["original"]["original_request"]["request_revision"]
        return "proposal_" + canonical_digest([target_id, req_rev, installation_id, key])
    digest_value = canonical_digest({"installation": installation_id, "job": target_id, "key": key})
    if operation == "spawn_draft_child_commissions":
        return "external_children_" + digest_value[:40]
    return "sha256:" + digest_value


def _unverified(message):
    raise SpawnError("reconciliation_unverified", message, uncertain=True)


def verify_reconciliation_response(request, response):
    """Verify exact binding, receipt, or durable terminal fence before trusting a disposition."""
    binding = expected_binding(request)
    if type(response) is not dict:
        _unverified("SPAWN did not return a reconciliation object.")
    status = response.get("status")
    extra_keys = {
        "APPLIED": "receipt",
        "ORIGINAL_NO_EFFECT": "fence",
        "UNKNOWN": "reason",
        "INACCESSIBLE": "reason",
    }
    if type(status) is not str or status not in extra_keys:
        _unverified("SPAWN returned an unrecognized reconciliation disposition.")
    expected_keys = set(BINDING_FIELDS) | {"status", extra_keys[status]}
    if set(response.keys()) != expected_keys:
        _unverified("SPAWN returned unexpected or incomplete reconciliation fields.")
    try:
        actual_binding = {field: response[field] for field in BINDING_FIELDS}
        if canonical_json(actual_binding) != canonical_json(binding):
            _unverified("SPAWN reconciliation response did not match the original request binding.")
    except (SpawnError, TypeError, ValueError, UnicodeEncodeError) as exc:
        if isinstance(exc, SpawnError) and exc.code == "reconciliation_unverified":
            raise
        _unverified("SPAWN reconciliation binding could not be canonicalized.")

    if status == "UNKNOWN":
        if type(response["reason"]) is not str or response["reason"] not in UNKNOWN_REASONS:
            _unverified("SPAWN returned an invalid UNKNOWN reconciliation reason.")
    elif status == "INACCESSIBLE":
        if response["reason"] != "CURRENT_AUTHORITY_REQUIRED":
            _unverified("SPAWN returned an invalid INACCESSIBLE reconciliation reason.")
    elif status == "ORIGINAL_NO_EFFECT":
        fence = response["fence"]
        if type(fence) is not dict or set(fence.keys()) != {"kind", "seal_id", "sealed_at_ms", "seal_sha256"}:
            _unverified("SPAWN returned an invalid ORIGINAL_NO_EFFECT fence.")
        if fence["kind"] != "durable_terminal_fence" or not _is_uint(fence["sealed_at_ms"]):
            _unverified("SPAWN returned an invalid durable terminal fence.")
        expected_seal_id = "original_no_effect_" + binding["subject_sha256"]
        if not (type(fence["seal_id"]) is str and _SEAL_ID_RE.fullmatch(fence["seal_id"]) and fence["seal_id"] == expected_seal_id):
            _unverified("SPAWN returned a mismatched ORIGINAL_NO_EFFECT seal_id.")
        try:
            expected_seal_sha = canonical_digest({
                "schema_version": ORIGINAL_RECONCILIATION_VERSION,
                "subject_sha256": binding["subject_sha256"],
                "seal_id": fence["seal_id"],
                "sealed_at_ms": fence["sealed_at_ms"],
            })
        except (SpawnError, TypeError, ValueError, UnicodeEncodeError):
            _unverified("SPAWN returned an uncanonicalizable ORIGINAL_NO_EFFECT fence.")
        if not _is_hex64(fence["seal_sha256"]) or fence["seal_sha256"] != expected_seal_sha:
            _unverified("SPAWN returned a mismatched ORIGINAL_NO_EFFECT seal_sha256.")
    else:
        receipt = response["receipt"]
        if type(receipt) is not dict:
            _unverified("SPAWN returned an invalid APPLIED receipt.")
        operation = binding["operation"]
        try:
            exp_id = expected_receipt_id(request, binding)
        except (SpawnError, TypeError, ValueError, UnicodeEncodeError):
            _unverified("SPAWN reconciliation receipt identity could not be canonicalized.")
        if operation == "spawn_propose_job":
            if set(receipt.keys()) != {"kind", "proposal_id", "proposal_hash", "receipt_sha256"}:
                _unverified("SPAWN returned an invalid proposal receipt shape.")
            if (receipt["kind"] != "proposal" or type(receipt["proposal_id"]) is not str or
                    not _PROPOSAL_ID_RE.fullmatch(receipt["proposal_id"]) or receipt["proposal_id"] != exp_id or
                    not _is_hex64(receipt["proposal_hash"]) or not _is_hex64(receipt["receipt_sha256"])):
                _unverified("SPAWN returned a mismatched proposal receipt.")
        elif operation == "spawn_draft_child_commissions":
            if set(receipt.keys()) != {"kind", "draft_id", "draft_hash", "receipt_sha256"}:
                _unverified("SPAWN returned an invalid child draft receipt shape.")
            if (receipt["kind"] != "child_draft" or type(receipt["draft_id"]) is not str or
                    not _DRAFT_ID_RE.fullmatch(receipt["draft_id"]) or receipt["draft_id"] != exp_id or
                    not _is_hex64(receipt["draft_hash"]) or not _is_hex64(receipt["receipt_sha256"])):
                _unverified("SPAWN returned a mismatched child draft receipt.")
        else:
            if set(receipt.keys()) != {"kind", "command_receipt", "receipt_sha256"}:
                _unverified("SPAWN returned an invalid heartbeat receipt shape.")
            cmd = receipt["command_receipt"]
            if (receipt["kind"] != "heartbeat" or type(cmd) is not dict or
                    set(cmd.keys()) != {"command_id", "revision", "execution", "review", "funding", "receipt_ids", "allowed_next_actions"}):
                _unverified("SPAWN returned an invalid heartbeat command_receipt.")
            if (type(cmd["command_id"]) is not str or not _COMMAND_ID_RE.fullmatch(cmd["command_id"]) or
                    cmd["command_id"] != exp_id or not _is_uint(cmd["revision"]) or
                    type(cmd["execution"]) is not str or cmd["execution"] not in EXECUTION_STATES or
                    type(cmd["review"]) is not str or cmd["review"] not in REVIEW_STATES or
                    type(cmd["funding"]) is not str or cmd["funding"] not in FUNDING_STATES or
                    type(cmd["receipt_ids"]) is not list or not all(type(x) is str for x in cmd["receipt_ids"]) or
                    type(cmd["allowed_next_actions"]) is not list or not all(type(x) is str for x in cmd["allowed_next_actions"])):
                _unverified("SPAWN returned a mismatched heartbeat command_receipt.")
            try:
                expected_receipt_sha = canonical_digest(cmd)
            except (SpawnError, TypeError, ValueError, UnicodeEncodeError):
                _unverified("SPAWN returned an uncanonicalizable heartbeat command_receipt.")
            if not _is_hex64(receipt["receipt_sha256"]) or receipt["receipt_sha256"] != expected_receipt_sha:
                _unverified("SPAWN returned a mismatched heartbeat receipt_sha256.")

    return copy.deepcopy(response)


def reconcile_original(client, operation, original_authority, original_request, *, mode="observe"):
    request = build_reconciliation_request(operation, original_authority, original_request, mode=mode)
    response = client.call_tool(ORIGINAL_RECONCILIATION_TOOL, request)
    return verify_reconciliation_response(request, response)
