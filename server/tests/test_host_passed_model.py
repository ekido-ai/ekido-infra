"""Which model is hosted, when, and that a deleted one goes (server/inference/host_passed_model.py)."""
import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "inference"))
import host_passed_model  # noqa: E402
import make_gguf  # noqa: E402

SMALL = "Qwen/Qwen2.5-0.5B-Instruct"


def job(state="SETTLED", *, template="llm-lora/v1", model=SMALL, erased=False):
    return {"state": state, "spec": {"template": template, "model": {"id": model}}, "data_erased": erased}


class Api:
    def __init__(self, **jobs):
        self.jobs = jobs  # newest first

    def json(self, path):
        if path.startswith("/jobs?"):
            return [{"job_id": k, "state": v["state"]} for k, v in self.jobs.items()]
        job_id = path.rsplit("/", 1)[1]
        if job_id not in self.jobs:
            raise urllib.error.HTTPError(path, 404, "no", {}, io.BytesIO())
        return self.jobs[job_id]

    def save_model(self, job_id, target):
        target.write_bytes(b"zip of " + job_id.encode())


class Hosting(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.models, self.registry = self.root / "customers", self.root / "registry"
        self.models.mkdir()
        self.registry.mkdir()
        self.log = []

    def listed(self, name, job_id=None):
        (self.models / f"{name}.gguf").write_bytes(b"GGUF")
        (self.registry / f"{name}.json").write_text(json.dumps({"job_id": job_id or name}))

    def host(self, api, **changes):
        def publish(model_id, job_id, gguf, sha256, mode):
            self.log.append(("publish", model_id, mode))
            self.assertEqual(hashlib.sha256(gguf.read_bytes()).hexdigest(), sha256)
            self.listed(model_id)

        def unpublish(model_id):
            self.log.append(("unpublish", model_id))
            path = self.registry / f"{model_id}.json"
            if path.exists():
                path.replace(self.registry / f"{model_id}.json.disabled")

        options = {"convert": lambda bundle, out: out.write_bytes(b"GGUF" + bundle.read_bytes()), "publish": publish, "unpublish": unpublish,
                   "give": lambda path, user: None, "memory": lambda: 6000, "disk": lambda path: 40 << 30, **changes}
        return host_passed_model.Host(api, root=self.root, models=self.models, registry=self.registry, **options)

    def test_the_newest_passed_model_replaces_the_one_before(self):
        self.listed("old")
        host = self.host(Api(failed=job("REFUNDED"), new=job(), old=job()))
        self.assertEqual(host.next_job(), ("new", "ready"))
        host.host("new")
        self.assertEqual(self.log, [("publish", "new", "test"), ("unpublish", "old")])  # the old one answers until the new one does
        self.assertEqual([f.name for f in self.models.glob("*.gguf")], ["new.gguf"])
        self.assertEqual(list(self.root.glob("work-*")), [])
        self.assertIsNone(host.next_job()[0])

    def test_it_waits_while_a_model_is_checked(self):
        self.assertEqual(self.host(Api(b=job("VALIDATING"), a=job())).next_job(), (None, "a final check is running"))

    def test_reasons_not_to_host(self):
        for api, changes in ((Api(a=job("REFUNDED")), {}), (Api(a=job(template="distilbert-lora-agnews/v1")), {}), (Api(a=job(erased=True)), {}),
                             (Api(a=job(model="Qwen/Qwen2.5-1.5B-Instruct")), {}), (Api(a=job()), {"memory": lambda: 3999}),
                             (Api(a=job()), {"disk": lambda path: 1 << 30})):
            with self.subTest(jobs=api.jobs, changes=list(changes)):
                self.assertIsNone(self.host(api, **changes).next_job()[0])

    def test_a_model_switched_off_by_hand_stays_off(self):
        (self.registry / "a.json.disabled").write_text("{}")
        self.assertIsNone(self.host(Api(a=job())).next_job()[0])

    def test_a_failure_keeps_the_old_model_and_is_not_tried_again(self):
        self.listed("old")

        def convert(bundle, out):
            raise RuntimeError("no memory")

        host = self.host(Api(new=job(), old=job()), convert=convert)
        with self.assertRaises(RuntimeError):
            host.host("new")
        self.assertTrue((self.registry / "old.json").exists())
        self.assertEqual(list(self.root.glob("work-*")), [])
        self.assertIn("failed before", host.next_job()[1])

    def test_deleted_data_takes_the_hosted_model_with_it(self):
        self.listed("a")
        self.listed("named-by-hand", job_id="b")
        self.listed("no-job")
        (self.registry / "a.json").replace(self.registry / "a.json.disabled")  # not served any more, but the copy is still there
        host = self.host(Api(a=job(erased=True), b=job(erased=True), check=job("VALIDATING")))
        self.assertEqual(host.remove_erased(), ["a", "named-by-hand"])
        self.assertEqual([f.name for f in self.models.glob("*.gguf")], ["no-job.gguf"])
        self.assertEqual(host.remove_erased(), [])


class Bundle(unittest.TestCase):
    def bundle(self, weights, entry):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "m.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("trainable.safetensors", weights)
            archive.writestr("manifest.json", json.dumps({"files": {"trainable.safetensors": entry}}))
            archive.writestr("workload.json", json.dumps({"seed": 1}))
        return path

    def test_only_the_accepted_weights_are_used(self):
        good, other = hashlib.sha256(b"w").hexdigest(), "0" * 64
        for entry in ({"sha256": good}, {"sha256": other, "plaintext_sha256": good}):  # stored plain, stored encrypted
            self.assertEqual(make_gguf.open_bundle(self.bundle(b"w", entry)), ({"seed": 1}, b"w"))
        for entry in ({"sha256": other}, {"sha256": good, "plaintext_sha256": other}):
            with self.assertRaises(ValueError):
                make_gguf.open_bundle(self.bundle(b"w", entry))

    def test_the_chat_template_adds_nothing(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "tokenizer_config.json").write_text(json.dumps({"keep": "é", "chat_template": "<|im_start|>"}), encoding="utf-8")
            (folder / "chat_template.jinja").write_text("<|im_start|>")
            make_gguf.use_plain_template(folder)
            self.assertFalse((folder / "chat_template.jinja").exists())
            saved = json.loads((folder / "tokenizer_config.json").read_text(encoding="utf-8"))
            self.assertEqual(saved, {"keep": "é", "chat_template": make_gguf.PLAIN_TEMPLATE})


if __name__ == "__main__":
    unittest.main()
