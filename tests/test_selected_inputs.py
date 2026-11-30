"""Selected text inputs must be checked before preview or profile cache writes."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.support import load

Jobs = load("jobs").Jobs
State = load("state").State
SpawnError = load("spawn_client").SpawnError

MANIFEST = "a" * 64
MANIFEST_TWO = "e" * 64
TEXT = "theorem harmless : ∀ p : Prop, p → p := fun _ h => h\n"
TEXT_TWO = "theorem second : True := trivial\n"


def _payload(manifest, text, name="proof.lean"):
    raw = text.encode("utf-8")
    return {
        "manifest_hash": manifest,
        "text": text,
        "descriptor": {
            "name": name,
            "media_type": "text/plain",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
    }


class InputServer:
    def __init__(self):
        self.job = {"job_id": "job", "installation_id": "install", "grant_epoch": 1,
                    "order_hash": "b" * 64, "quote_hash": "c" * 64,
                    "quote": {"input_manifest_hashes": [MANIFEST]}}
        self.value = _payload(MANIFEST, TEXT)
        self.values = None
        self.calls = []
        self.after_read = None
        self.after_manifest = {}
        self.denied = False

    def call_tool(self, name, args):
        self.calls.append((name, copy.deepcopy(args)))
        if name == "spawn_get_job":
            if self.denied:
                raise SpawnError("not_signed_in")
            return copy.deepcopy(self.job)
        if name == "spawn_get_input":
            if self.values is None:
                assert args == {"job_id": "job", "manifest_hash": MANIFEST}
                value = copy.deepcopy(self.value)
            else:
                assert args["job_id"] == "job"
                value = copy.deepcopy(self.values[args["manifest_hash"]])
            if self.after_read:
                self.after_read()
            hook = self.after_manifest.get(args["manifest_hash"])
            if hook:
                hook()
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

    def test_multi_manifest_verified_inputs_are_all_cached(self):
        self.fixture()
        self.server.job["quote"]["input_manifest_hashes"] = [MANIFEST, MANIFEST_TWO]
        first_payload = _payload(MANIFEST, TEXT)
        second_payload = _payload(MANIFEST_TWO, TEXT_TWO, name="second.lean")
        self.server.values = {MANIFEST: first_payload, MANIFEST_TWO: second_payload}
        inputs = self.read()["inputs"]
        self.assertEqual([MANIFEST, MANIFEST_TWO], [item["manifest_hash"] for item in inputs])
        self.assertEqual(first_payload, json.loads(Path(inputs[0]["cache_path"]).read_text(encoding="utf-8")))
        self.assertEqual(second_payload, json.loads(Path(inputs[1]["cache_path"]).read_text(encoding="utf-8")))

    def test_multi_manifest_later_verification_failure_writes_no_cache(self):
        self.fixture()
        self.server.job["quote"]["input_manifest_hashes"] = [MANIFEST, MANIFEST_TWO]
        bad = _payload(MANIFEST_TWO, TEXT_TWO, name="second.lean")
        bad["descriptor"]["sha256"] = "f" * 64
        self.server.values = {MANIFEST: _payload(MANIFEST, TEXT), MANIFEST_TWO: bad}
        self.assert_refused("input_unverified")

    def test_multi_manifest_later_authority_change_writes_no_cache(self):
        self.fixture()
        self.server.job["quote"]["input_manifest_hashes"] = [MANIFEST, MANIFEST_TWO]
        self.server.values = {
            MANIFEST: _payload(MANIFEST, TEXT),
            MANIFEST_TWO: _payload(MANIFEST_TWO, TEXT_TWO, name="second.lean"),
        }
        self.server.after_manifest[MANIFEST_TWO] = lambda: self.server.job.__setitem__("grant_epoch", 2)
        self.assert_refused("authority_changed")

    def test_write_failure_mid_stream_preserves_existing_valid_cache_file(self):
        self.fixture()
        first = self.read()["inputs"][0]
        path = Path(first["cache_path"])
        original = path.read_text(encoding="utf-8")
        real_fdopen = os.fdopen

        class FailingStream:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def write(self, data):
                self._inner.write(data[:10])
                raise OSError("disk full")

        with mock.patch("os.fdopen", side_effect=lambda fd, *a, **kw: FailingStream(real_fdopen(fd, *a, **kw))):
            with self.assertRaises(OSError):
                self.read()
        self.assertEqual(original, path.read_text(encoding="utf-8"))
        self.assertEqual([path], list(self.cache.iterdir()))

    def test_missing_o_nofollow_fails_closed_without_writing_cache(self):
        self.fixture()
        if hasattr(os, "O_NOFOLLOW"):
            self.addCleanup(setattr, os, "O_NOFOLLOW", os.O_NOFOLLOW)
            delattr(os, "O_NOFOLLOW")
        self.assert_refused("safe_cache_write_unavailable")


if __name__ == "__main__":
    unittest.main()
