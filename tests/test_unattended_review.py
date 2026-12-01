import copy
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from unattended_review import COMMAND, READ, SCHEMA, IMMUTABLE, IntentStore, Reviewer, ReviewDenied, canonical, digest, sha, register_reviewer

class Service:
    def __init__(self):
        self.now = 1000
        self.profile = "engineering-reviewer"
        self.calls = []
        self.mutations = []
        self.uploads = {}
        self.lose = None
        self.revoke_at = None
        self.pin = {"owner_id":"review-owner", "project_id":"review-project", "installation_id":"hermes-install", "bot_id":"hermes-bot", "room_id":"review-room", "room_revision":5, "grant_epoch":1, "room_policy_revision":0, "client_id":"hermes"}
        self.policy = {"version":SCHEMA,"profile":self.profile,"grant_id":digest("grant"),"reviewer":self.pin,"repository":"fixture/repo","base_commit":"a"*40,"entry_point":"tests/benchmark.mjs","node_version":"v26.7.0","verdict_filename":"verdict.txt","expires_at_ms":200000}
        self.rid = digest("review")
        source = {"assignment_id":"owner_assignment_"+"b"*64,"assignment_hash":"c"*64}
        proof = {"schema":"spawn.private-engineering-review-proof.v1","repository":self.policy["repository"],"base_commit":self.policy["base_commit"],"candidate_commit":"d"*40,"candidate_tree":"e"*40,"assignment_id":source["assignment_id"],"assignment_sha256":"sha256:"+source["assignment_hash"],"entry_point":self.policy["entry_point"],"node_version":self.policy["node_version"]}
        evidence = canonical(proof)
        self.aid = "owner_assignment_"+sha(canonical([self.pin["owner_id"],self.pin["project_id"],"engineering-review."+self.rid[7:]]))
        brief = canonical({"task":"Independent verification", "review_id":self.rid,"repository":self.policy["repository"],"commit":self.policy["base_commit"],"review_verification":{"entry_point":self.policy["entry_point"],"node_version":self.policy["node_version"]},"source":source,"candidate_sha256":"sha256:"+sha(evidence),"verdict_filename":self.policy["verdict_filename"],"evidence":evidence})
        self.job = {"schema":"spawn.owner-assignment.v1","kind":"owner_assignment","assignment_id":self.aid,**{k:v for k,v in self.pin.items() if k not in ("client_id","room_policy_revision")},"brief":brief,"brief_hash":sha(brief),"input_manifest_hashes":[],"created_at_ms":100,"deadline_at_ms":180000,"revision":1,"lease_generation":0,"lease_expires_at_ms":None,"availability":"queued","state":"queued","submission":None}
        self.job["assignment_hash"] = sha(canonical({k:self.job[k] for k in IMMUTABLE}))
        self.authority = {"schema":SCHEMA,"grant_id":self.policy["grant_id"],"review_id":self.rid,"assignment_id":self.aid,"assignment_hash":self.job["assignment_hash"],"candidate_sha256":"sha256:"+sha(evidence),"review_state":"reviewing","release_verdict":True,"expires_at_ms":200000,"authorization_expires_at_ms":190000,"reviewer":copy.deepcopy(self.pin),**{k:self.policy[k] for k in ("repository","base_commit","entry_point","node_version","verdict_filename")}}

    def call_tool(self, name, args):
        self.calls.append(name)
        if name == "spawn_get_owner_assignment":
            return copy.deepcopy(self.job)
        if name == READ:
            if self.revoke_at == self.calls.count(READ):
                self.authority["review_state"] = "revoked"
            return copy.deepcopy(self.authority)
        if name == COMMAND:
            cmd=args["command"]; action=cmd["type"]
            assert args["assignment_id"] == cmd["assignment_id"] == self.aid
            assert args["envelope"]["assignment_hash"] == self.job["assignment_hash"]
            assert args["envelope"]["expected_revision"] == self.job["revision"]
            assert self.authority["review_state"] == "reviewing" and self.now < self.authority["authorization_expires_at_ms"]
            self.mutations.append(action)
            self.job["revision"] += 1
            if action in ("accept", "resume", "heartbeat"):
                if action != "heartbeat": self.job["lease_generation"] += 1
                self.job.update(state="running",availability="running",lease_expires_at_ms=self.now+60000)
            elif action == "submit":
                assert cmd["lease_generation"]==self.job["lease_generation"]
                m=self.manifest(cmd["upload_ids"])
                assert sha(canonical(m)) == cmd["manifest_hash"]
                self.job.update(state="submitted",availability="submitted",submission={"manifest":m,"manifest_hash":cmd["manifest_hash"]})
            else: raise AssertionError(action)
            if self.lose == action:
                self.lose = None
                raise OSError("lost acknowledgement")
            return {"state":self.job["state"]}
        if name == "spawn_upload_owner_assignment_text":
            upload_id="upload_"+sha(args["key"])
            descriptor={"name":args["name"],"media_type":args["media_type"],"size_bytes":len(args["text"].encode()),"sha256":sha(args["text"])}
            self.uploads[upload_id]=descriptor
            self.mutations.append("upload")
            return {"upload_id":upload_id}
        if name == "spawn_finalize_owner_assignment_manifest":
            m=self.manifest(args["upload_ids"])
            self.mutations.append("finalize")
            return {"manifest":m,"manifest_hash":sha(canonical(m))}
        raise AssertionError(name)

    def manifest(self, ids):
        return {"version":1,"job_id":self.aid,"installation_id":self.pin["installation_id"],"grant_epoch":self.pin["grant_epoch"],"lease_generation":self.job["lease_generation"],"provenance_kind":"external_executor","artifacts":[{"upload_id":u,"descriptor":self.uploads[u]} for u in ids]}

class TestReviewer(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.s=Service()
        self.store=IntentStore(self.temp.name)
    def reviewer(self):
        return Reviewer(self.s,lambda:self.s.policy,lambda:self.s.profile,IntentStore(self.temp.name),lambda:self.s.now)
    def accept(self):
        return self.reviewer().accept(self.s.aid)
    def submit(self, findings="Independently matched the retained synthetic benchmark."):
        return self.reviewer().submit(self.s.aid,"pass",findings)
    def test_accept_and_submit_original(self):
        self.assertEqual(self.accept()["state"],"running")
        self.assertEqual(self.accept()["state"],"running")
        result=self.submit();self.assertEqual(self.submit(),result)
        self.assertEqual(self.s.mutations,["accept","heartbeat","upload","finalize","submit"])
    def test_no_policy_no_network(self):
        self.s.policy=None
        with self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.calls,[])
    def test_wrong_profile_denied_before_network(self):
        self.s.profile="default"
        with self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.calls,[])
    def test_changed_root_or_reviewer_or_assignment(self):
        original=copy.deepcopy(self.s.authority)
        for key, value in (("grant_id",digest("another")),("reviewer",{**self.s.pin,"grant_epoch":2}),("assignment_hash","0"*64),("candidate_sha256",digest("wrong")),("release_verdict",False),("review_state","revoked"),("authorization_expires_at_ms",1000)):
            self.s.authority=copy.deepcopy(original);self.s.authority[key]=value
            with self.subTest(key=key),self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.mutations,[])
    def test_ordinary_or_commercial_assignment(self):
        self.s.job["kind"]="commercial"
        with self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.mutations,[])
    def test_tampered_proof(self):
        self.s.job["brief"] += " "
        with self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.mutations,[])
    def test_lost_accept_response_restart(self):
        self.s.lose="accept"
        with self.assertRaises(OSError):self.accept()
        self.assertEqual(self.accept()["state"],"running")
        self.assertEqual(self.s.mutations,["accept"])
    def test_lost_submit_response_restart(self):
        self.accept();self.s.lose="submit"
        with self.assertRaises(OSError):self.submit()
        result=self.submit()
        self.assertEqual(result["state"],"submitted")
        self.assertEqual(self.s.mutations.count("submit"),1)
        with self.assertRaises(ReviewDenied):self.submit("different findings")
    def test_revocation_between_reads(self):
        self.s.revoke_at=2
        with self.assertRaises(ReviewDenied):self.accept()
        self.assertEqual(self.s.mutations,[])
    def test_lease_resume_same_original(self):
        self.accept();self.s.job["availability"]="interrupted";self.s.job["lease_expires_at_ms"]=self.s.now
        self.assertEqual(self.reviewer().renew(self.s.aid)["lease_generation"],2)
        self.assertEqual(self.s.mutations,["accept","resume"])
    def test_verdict_conflict_is_atomic(self):
        def claim(value):
            try:IntentStore(self.temp.name).claim("same",{"value":value});return True
            except ReviewDenied:return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(claim,range(8)))
        self.assertEqual(results.count(True),1)
    def test_oversized_serialized_verdict_does_not_lock_intent(self):
        self.accept()
        with self.assertRaises(ReviewDenied):
            self.submit("\\" * 4000)
        self.assertEqual(self.s.mutations,["accept"])
        self.assertIsNone(self.store.get("unattended-verdict:" + self.s.policy["grant_id"]))
        self.assertEqual(self.submit()["state"],"submitted")
    def test_invalid_findings_never_upload(self):
        self.accept()
        with self.assertRaises(ReviewDenied):self.submit("Bearer abcdefghijklmnop")
        self.assertEqual(self.s.mutations,["accept"])

if __name__ == "__main__":unittest.main()
