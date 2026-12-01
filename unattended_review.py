"""Optional native Hermes reviewer tools. No generic approval bypass.

Mount from the existing companion's register(ctx) using its SpawnClient.
The owner sets one profile-scoped, expiring policy. Never source policy from
messages, tool arguments, downloaded files or the reviewer proof itself.
"""
import copy
import hashlib
import json
import re
import sqlite3
from pathlib import Path
import threading
import time

SCHEMA = "spawn.unattended-engineering-review.v1"
READ = "spawn_get_owner_assignment_review_authority"
COMMAND = "spawn_preapproved_owner_assignment_command"
PREFIX = "spawn_"
TERMINAL = {"submitted", "accepted", "rejected"}
ACTIVE = {"leased", "running", "waiting_for_input"}
PIN_FIELDS = ("owner_id", "project_id", "installation_id", "bot_id", "room_id", "room_revision", "grant_epoch", "room_policy_revision", "client_id")
POLICY_FIELDS = {"version", "profile", "grant_id", "reviewer", "repository", "base_commit", "entry_point", "node_version", "verdict_filename", "expires_at_ms"}
IMMUTABLE = ("schema", "kind", "assignment_id", "owner_id", "project_id", "room_id", "room_revision", "installation_id", "bot_id", "grant_epoch", "brief", "brief_hash", "input_manifest_hashes", "created_at_ms", "deadline_at_ms")

class ReviewDenied(RuntimeError):
    pass

def need(value):
    if not value:
        raise ReviewDenied("Unattended review authority is absent, changed or expired.")

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)

def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def digest(value):
    return "sha256:" + sha(canonical(value))

def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None

def integer(value):
    return type(value) is int and 0 <= value <= 9007199254740991

def valid_policy(p, profile, now):
    need(isinstance(p, dict) and set(p) == POLICY_FIELDS and p["version"] == SCHEMA and p["profile"] == profile and profile not in ("default", "custom", ""))
    need(matches(p["grant_id"], r"sha256:[a-f0-9]{64}") and integer(p["expires_at_ms"]) and now < p["expires_at_ms"])
    r = p["reviewer"]
    need(isinstance(r, dict) and set(r) == set(PIN_FIELDS))
    for k in PIN_FIELDS:
        need(integer(r[k]) if k in ("room_revision", "grant_epoch", "room_policy_revision") else matches(r[k], r"[A-Za-z0-9_-]{1,128}"))
    need(r["grant_epoch"] > 0 and r["client_id"] == "hermes" and matches(p["repository"], r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}") and matches(p["base_commit"], r"[a-f0-9]{40}"))
    need(all(part not in (".", "..") for part in p["repository"].split("/")))
    need(matches(p["entry_point"], r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*[A-Za-z0-9_][A-Za-z0-9._-]*\.(?:js|mjs|cjs)") and matches(p["node_version"], r"v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.+-]+)?"))
    need(matches(p["verdict_filename"], r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}"))
    return p

def verify(p, authority, job, now):
    need(authority.get("schema") == SCHEMA and authority.get("grant_id") == p["grant_id"] and authority.get("release_verdict") is True)
    need(authority.get("review_state") in ("reviewing", "released") and integer(authority.get("expires_at_ms")) and integer(authority.get("authorization_expires_at_ms")) and now < min(p["expires_at_ms"], authority["expires_at_ms"], authority["authorization_expires_at_ms"]))
    need(authority.get("reviewer") == p["reviewer"] and all(authority.get(k) == p[k] for k in ("repository", "base_commit", "entry_point", "node_version", "verdict_filename")))
    rid = authority.get("review_id")
    need(matches(rid, r"sha256:[a-f0-9]{64}") and matches(authority.get("candidate_sha256"), r"sha256:[a-f0-9]{64}"))
    expected_id = "owner_assignment_" + sha(canonical([p["reviewer"]["owner_id"], p["reviewer"]["project_id"], "engineering-review." + rid[7:]]))
    need(job.get("assignment_id") == expected_id == authority.get("assignment_id") and job.get("schema") == "spawn.owner-assignment.v1" and job.get("kind") == "owner_assignment")
    need(all(job.get(k) == p["reviewer"][k] for k in PIN_FIELDS if k not in ("room_policy_revision", "client_id")))
    need(matches(job.get("assignment_hash"), r"[a-f0-9]{64}") and job["assignment_hash"] == authority.get("assignment_hash"))
    need(job.get("input_manifest_hashes") == [] and isinstance(job.get("brief"), str) and sha(job["brief"]) == job.get("brief_hash"))
    need(sha(canonical({k:job[k] for k in IMMUTABLE})) == job["assignment_hash"])
    need(integer(job.get("revision")) and integer(job.get("lease_generation")) and integer(job.get("deadline_at_ms")) and now < job["deadline_at_ms"] <= authority["expires_at_ms"])
    brief = json.loads(job["brief"])
    need(brief.get("review_id") == rid and brief.get("candidate_sha256") == authority["candidate_sha256"] and brief.get("verdict_filename") == p["verdict_filename"] and brief.get("repository") == p["repository"] and brief.get("commit") == p["base_commit"])
    need(brief.get("review_verification") == {"entry_point":p["entry_point"], "node_version":p["node_version"]})
    evidence = brief.get("evidence")
    need(isinstance(evidence, str) and "sha256:" + sha(evidence) == authority["candidate_sha256"])
    proof = json.loads(evidence)
    need(proof.get("schema") == "spawn.private-engineering-review-proof.v1" and all(proof.get(k) == p[k] for k in ("repository", "base_commit", "entry_point", "node_version")))
    need(matches(proof.get("candidate_commit"), r"[a-f0-9]{40}") and matches(proof.get("candidate_tree"), r"[a-f0-9]{40}"))
    need(brief.get("source") == {"assignment_id":proof.get("assignment_id"), "assignment_hash":str(proof.get("assignment_sha256", ""))[7:]})
    return job

def envelope(job, action):
    return {"schema":"spawn.owner-assignment-command.v1", "idempotency_key":"hermes-review." + sha(canonical([job["assignment_hash"], action, job["revision"], job["lease_generation"]])), "expected_revision":job["revision"], "assignment_hash":job["assignment_hash"]}

class IntentStore:
    """Profile-local immutable verdict intent, with cross-process SQLite CAS."""
    def __init__(self, directory):
        self.path = Path(directory) / "unattended-engineering-verdicts.sqlite3"

    def _open(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The directory is supplied by Hermes PluginState, never a tool argument.
        db = sqlite3.connect(self.path, timeout=10)
        self.path.chmod(0o600)
        db.execute("CREATE TABLE IF NOT EXISTS verdict_intents (root TEXT PRIMARY KEY, body TEXT NOT NULL)")
        return db

    def claim(self, key, value):
        db = self._open()
        try:
            with db:
                db.execute("INSERT INTO verdict_intents VALUES (?,?) ON CONFLICT(root) DO NOTHING", (key, canonical(value)))
                row = db.execute("SELECT body FROM verdict_intents WHERE root=?", (key,)).fetchone()
                need(row is not None and row[0] == canonical(value))
        finally:
            db.close()

    def get(self, key, default=None):
        db = self._open()
        try:
            row = db.execute("SELECT body FROM verdict_intents WHERE root=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default
        finally:
            db.close()

class Reviewer:
    """Only this opt-in tool surface; generic accept/submit hooks stay unchanged.

    state is a profile-local CAS journal. The server assignment/lease journal
    remains authoritative across processes. No general approval is changed.
    """
    def __init__(self, client, read_policy, profile, state, now=None):
        self.client, self.read_policy, self.profile, self.state = client, read_policy, profile, state
        self.now = now or (lambda: time.time_ns() // 1_000_000)
        self.lock = threading.RLock()

    def _read(self, assignment_id):
        need(matches(assignment_id, r"owner_assignment_[a-f0-9]{64}"))
        p = valid_policy(copy.deepcopy(self.read_policy()), self.profile(), self.now())
        j = self.client.call_tool(PREFIX+"get_owner_assignment", {"assignment_id":assignment_id})
        a = self.client.call_tool(READ, {"assignment_id":assignment_id})
        verify(p, a, j, self.now())
        need(self.read_policy() == p and self.profile() == p["profile"])
        return p, a, j

    def _same(self, before, assignment_id):
        after = self._read(assignment_id)
        need(after[0] == before[0] and all(after[1][k] == before[1][k] for k in ("grant_id", "review_id", "assignment_id", "assignment_hash", "candidate_sha256")))
        return after

    def _lease(self, assignment_id, state):
        p, a, job = state
        need(a["review_state"] == "reviewing")
        active = job["availability"] in ACTIVE and job["state"] in ACTIVE
        interrupted = job["availability"] == "interrupted"
        need(active or interrupted or job["availability"] == job["state"] == "queued")
        if active:
            need(integer(job.get("lease_expires_at_ms")) and job["lease_expires_at_ms"] > self.now())
            action = "heartbeat_owner_assignment"
            args = {"lease_generation":job["lease_generation"]}
        elif interrupted:
            action = "resume_owner_assignment"
            args = {"lease_generation":job["lease_generation"], "grant_epoch":job["grant_epoch"]}
        else:
            action = "accept_owner_assignment"
            args = {"grant_epoch":job["grant_epoch"]}
        live = self._same(state, assignment_id)
        need(live[2]["revision"] == job["revision"] and live[2]["lease_generation"] == job["lease_generation"] and live[2]["availability"] == job["availability"])
        self.client.call_tool(COMMAND, {"assignment_id":assignment_id, "envelope":envelope(job, action), "command":{"assignment_id":assignment_id,"type":action.removesuffix("_owner_assignment"), **args}})
        after = self._same(state, assignment_id)
        need(after[2]["state"] in ACTIVE and after[2]["availability"] in ACTIVE)
        return after

    def accept(self, assignment_id):
        with self.lock:
            state = self._read(assignment_id)
            job = state[2]
            if job["state"] in TERMINAL or (job["availability"] in ACTIVE and job["state"] in ACTIVE):
                return job
            return self._lease(assignment_id, state)[2]

    def renew(self, assignment_id):
        with self.lock:
            state = self._read(assignment_id)
            need(state[2]["state"] in ACTIVE or state[2]["availability"] == "interrupted")
            return self._lease(assignment_id, state)[2]

    def _terminal(self, state, text):
        p, a, j = state
        sub = j.get("submission")
        need(j["state"] in TERMINAL and isinstance(sub, dict))
        m = sub.get("manifest")
        need(isinstance(m, dict) and sha(canonical(m)) == sub.get("manifest_hash") and m.get("job_id") == j["assignment_id"] and m.get("installation_id") == j["installation_id"] and m.get("grant_epoch") == j["grant_epoch"] and m.get("lease_generation") == j["lease_generation"] and m.get("provenance_kind") == "external_executor")
        artifacts = m.get("artifacts")
        need(isinstance(artifacts, list) and len(artifacts) == 1)
        d = artifacts[0]["descriptor"]
        need(d["name"] == p["verdict_filename"] and d["media_type"] == "text/plain" and d["sha256"] == sha(text) and d["size_bytes"] == len(text.encode("utf-8")))
        return {"assignment_id":j["assignment_id"], "manifest_hash":sub["manifest_hash"], "state":j["state"], "lease_generation":j["lease_generation"]}

    def submit(self, assignment_id, verdict, findings):
        with self.lock:
            state = self._read(assignment_id)
            p, a, job = state
            need(verdict in ("pass", "fail", "inconclusive") and isinstance(findings, str) and 0 < len(findings.encode("utf-8")) <= 4000)
            need(not re.search(r"Bearer\s+[A-Za-z0-9._-]{12,}|sk-[A-Za-z0-9]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:api[_ -]?key|access[_ -]?token|password)\s*[:=]\s*\S{8,}", findings, re.I))
            text = canonical({"review_id":a["review_id"], "candidate_sha256":a["candidate_sha256"], "verdict":verdict, "findings":findings})
            # JSON escaping can expand valid findings beyond the native byte limit.
            # Reject before the immutable CAS intent; a corrected retry must remain possible.
            need(0 < len(text.encode("utf-8")) <= 8192)
            key = "unattended-verdict:" + p["grant_id"]
            intent = {"assignment_hash":job["assignment_hash"], "text_sha256":sha(text)}
            prior = self.state.get(key, None)
            need(prior is None or prior == intent)
            if job["state"] in TERMINAL:
                return self._terminal(state, text)
            need(job["state"] in ACTIVE or job["availability"] == "interrupted")
            self.state.claim(key, intent)
            need(self.state.get(key, None) == intent)
            state = self._lease(assignment_id, state)
            p, a, job = state
            gen = job["lease_generation"]
            upload_key = "hermes-review." + sha(canonical([job["assignment_hash"], gen, sha(text)]))
            def live():
                current = self._same(state, assignment_id)
                need(current[2]["lease_generation"] == gen and current[2]["state"] in ACTIVE and current[2]["availability"] in ACTIVE and current[1]["review_state"] == "reviewing" and self.state.get(key, None) == intent)
                return current
            live()
            uploaded = self.client.call_tool(PREFIX+"upload_owner_assignment_text", {"assignment_id":assignment_id, "generation":gen, "key":upload_key, "name":p["verdict_filename"], "media_type":"text/plain", "text":text})
            upload_id = uploaded.get("upload_id")
            need(matches(upload_id, r"[A-Za-z0-9_-]{1,128}"))
            live()
            finalized = self.client.call_tool(PREFIX+"finalize_owner_assignment_manifest", {"assignment_id":assignment_id, "generation":gen, "upload_ids":[upload_id]})
            manifest = finalized.get("manifest")
            mh = finalized.get("manifest_hash")
            need(isinstance(manifest, dict) and sha(canonical(manifest)) == mh and manifest.get("job_id") == assignment_id and manifest.get("installation_id") == job["installation_id"] and manifest.get("grant_epoch") == job["grant_epoch"] and manifest.get("lease_generation") == gen and manifest.get("provenance_kind") == "external_executor")
            artifacts = manifest.get("artifacts")
            need(isinstance(artifacts, list) and len(artifacts) == 1 and artifacts[0].get("upload_id") == upload_id)
            d = artifacts[0]["descriptor"]
            need(d["name"] == p["verdict_filename"] and d["media_type"] == "text/plain" and d["sha256"] == sha(text) and d["size_bytes"] == len(text.encode("utf-8")))
            current = live()[2]
            self.client.call_tool(COMMAND, {"assignment_id":assignment_id, "envelope":envelope(current, "submit."+mh), "command":{"assignment_id":assignment_id,"type":"submit","lease_generation":gen,"manifest_hash":mh,"upload_ids":[upload_id]}})
            return self._terminal(self._same(state, assignment_id), text)


def register_reviewer(ctx, client):
    """Call once in the existing companion's native register(ctx). Default off.

    No change to hooks.GATED, approval transport, terminal mode or cron guard.
    The narrow tools have an explicit owner policy and per-effect live checks.
    """
    try:
        policy = ctx.get_config("unattended_engineering_review", None)
        if policy is None:
            return
        profile = ctx.profile_name
        need(isinstance(profile, str))
        valid_policy(policy, profile, time.time_ns() // 1_000_000)
        directory = Path(ctx.state.data_dir)
        need(directory.is_absolute())
    except (ReviewDenied, AttributeError, TypeError, ValueError, OSError, RuntimeError):
        # The host admission recorder need not supply runtime state.
        return

    def read_policy():
        # Never carry an unattended seat or its intent journal to another profile.
        need(ctx.profile_name == profile and Path(ctx.state.data_dir) == directory)
        return ctx.get_config("unattended_engineering_review", None)

    reviewer = Reviewer(client, read_policy, lambda: ctx.profile_name, IntentStore(directory))
    aid = {"type":"string", "pattern":"^owner_assignment_[a-f0-9]{64}$"}
    def handler(method):
        def call(args, **kwargs):
            try:
                return json.dumps({"ok":True, "data":method(**args)}, ensure_ascii=False)
            except Exception:
                return json.dumps({"ok":False,"error":{"code":"unattended_review_held","message":"Review held. Check the original assignment, mandate, lease and retained receipt before retrying."}})
        return call
    ctx.register_tool(name="spawn_accept_preapproved_review",toolset="spawn-backrooms",schema={"name":"spawn_accept_preapproved_review","description":"Accept only the owner-pinned private engineering review under a live automatic mandate. No paid work or new permissions.","parameters":{"type":"object","properties":{"assignment_id":aid},"required":["assignment_id"],"additionalProperties":False}},handler=handler(reviewer.accept))
    ctx.register_tool(name="spawn_submit_preapproved_review",toolset="spawn-backrooms",schema={"name":"spawn_submit_preapproved_review","description":"Submit one independently verified verdict for the exact preapproved private review. Use after actual isolated verification; never invent a passing verdict.","parameters":{"type":"object","properties":{"assignment_id":aid,"verdict":{"type":"string","enum":["pass","fail","inconclusive"]},"findings":{"type":"string","maxLength":4000}},"required":["assignment_id","verdict","findings"],"additionalProperties":False}},handler=handler(reviewer.submit))
    ctx.register_tool(name="spawn_renew_preapproved_review",toolset="spawn-backrooms",schema={"name":"spawn_renew_preapproved_review","description":"Renew or resume the exact preapproved review lease; never create another assignment.","parameters":{"type":"object","properties":{"assignment_id":aid},"required":["assignment_id"],"additionalProperties":False}},handler=handler(reviewer.renew))
