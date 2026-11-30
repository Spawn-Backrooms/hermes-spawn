"""Selected text inputs must be checked before preview or profile cache writes."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests.support import load

Jobs = load("jobs").Jobs
State = load("state").State
SpawnError = load("spawn_client").SpawnError

MANIFEST = "a" * 64
TEXT = "theorem harmless : ∀ p : Prop, p → p := fun _ h => h\n"


class InputServer:
    def __init__(self):
        self.job = {"job_id": "job", "installation_id": "install", "grant_epoch": 1,
                    "order_hash": "b" * 64, "quote_hash": "c" * 64,
                    "quote": {"input_manifest_hashes": [MANIFEST]}}
        self.value = {"manifest_hash": MANIFEST, "text": TEXT,
                      "descriptor": {"name": "proof.lean", "media_type": "text/plain",
                                     "size_bytes": len(TEXT.encode("utf-8")),
                                     "sha256": hashlib.sha256(TEXT.encode("utf-8")).hexdigest()}}
        self.calls = []
        self.after_read = None
        self.denied = False

    def call_tool(self, name, args):
        self.calls.append((name, copy.deepcopy(args)))
        if name == "spawn_get_job":
            if self.denied:
                raise SpawnError("not_signed_in")
            return copy.deepcopy(self.job)
        if name == "spawn_get_input":
            assert args == {"job_id": "job", "manifest_hash": MANIFEST}
            value = copy.deepcopy(self.value)
            if self.after_read:
                self.after_read()
            return value
        raise AssertionError(name)


class SelectedInputTests(unittest.TestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name) / "inputs"
        self.server = InputServer()
        self.jobs = Jobs(client=self.server, state=State(), cache_dir=self.cache)

    def read(self):
        return self.jobs.job("job", "chat")

    def assert_refused(self, code):
        with self.assertRaises(SpawnError) as caught:
            self.read()
        self.assertEqual(code, caught.exception.code)
        self.assertFalse(self.cache.exists())

    def test_exact_selected_bytes_cached_without_normalization(self):
        self.fixture()
        result = self.read()["inputs"][0]
        self.assertEqual(MANIFEST, result["manifest_hash"])
        cached = json.loads(Path(result["cache_path"]).read_text(encoding="utf-8"))
        self.assertEqual(self.server.value, cached)
        self.assertEqual(self.server.value["descriptor"]["sha256"], hashlib.sha256(cached["text"].encode("utf-8")).hexdigest())
        self.assertEqual([("spawn_get_input", {"job_id": "job", "manifest_hash": MANIFEST})],
                         [call for call in self.server.calls if call[0] == "spawn_get_input"])

    def test_invalid_response_is_never_previewed_or_cached(self):
        for mutation in ("manifest", "digest", "size", "bool_size", "text", "invalid_unicode", "extra", "mime", "bom_loss"):
            with self.subTest(mutation=mutation):
                self.fixture()
                value = self.server.value
                if mutation == "manifest":
                    value["manifest_hash"] = "d" * 64
                elif mutation == "digest":
                    value["descriptor"]["sha256"] = "d" * 64
                elif mutation == "size":
                    value["descriptor"]["size_bytes"] += 1
                elif mutation == "bool_size":
                    value["descriptor"]["size_bytes"] = True
                elif mutation == "text":
                    value["text"] = [TEXT]
                elif mutation == "invalid_unicode":
                    value["text"] = "\ud800"
                elif mutation == "extra":
                    value["unselected"] = "private fixture"
                elif mutation == "mime":
                    value["descriptor"]["media_type"] = "video/mp4"
                else:
                    raw = b"\xef\xbb\xbf" + TEXT.encode("utf-8")
                    value["descriptor"].update(size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
                self.assert_refused("input_unverified")

    def test_scope_changed_during_read_is_never_cached(self):
        for field in ("installation_id", "grant_epoch", "quote_hash", "selection", "revoked"):
            with self.subTest(field=field):
                self.fixture()
                def change():
                    if field == "revoked":
                        self.server.denied = True
                    elif field == "selection":
                        self.server.job["quote"]["input_manifest_hashes"] = []
                    else:
                        self.server.job[field] = {"installation_id": "other", "grant_epoch": 2, "quote_hash": "d" * 64}[field]
                self.server.after_read = change
                self.assert_refused("not_signed_in" if field == "revoked" else "authority_changed")

    def test_same_manifest_under_new_grant_has_distinct_cache_name(self):
        self.fixture()
        before = self.read()["inputs"][0]["cache_path"]
        self.server.job["grant_epoch"] += 1
        after = self.read()["inputs"][0]["cache_path"]
        self.assertNotEqual(before, after)
        self.assertTrue(Path(before).exists())
        self.assertTrue(Path(after).exists())

    def test_no_inputs_does_not_require_additional_reads(self):
        self.fixture()
        self.server.job["quote"]["input_manifest_hashes"] = []
        self.assertEqual([], self.read()["inputs"])
        self.assertEqual([("spawn_get_job", {"job_id": "job"})], self.server.calls)
        self.assertFalse(self.cache.exists())


if __name__ == "__main__":
    unittest.main()
