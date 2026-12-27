"""A whole job with checkpoint encryption on: a real coordinator, two providers, a real kill, two verifiers.

CPU and the synthetic workload, no chain and no GPU. It shows that the encrypted path works from the first checkpoint to the
customer's download, not how fast it is or that it works on a GPU.
"""

import io
import json
import os
import subprocess
import sys
import unittest
import urllib.request
import zipfile

import pyrage
from eth_account import Account
from safetensors.numpy import load as load_tensors

from ekido_verifier.evaluate import load_eval_set
from tests.test_e2e_recovery import PYTHONPATH, Cluster, job_spec

VERIFIERS = ["0x" + c * 64 for c in "ab"]  # Test keys with no value anywhere.
AGE_HEADER = b"age-encryption.org/v1"


class EncryptedJob(Cluster):
    def setUp(self):
        self.server_env = {
            "JOB_KEY_WRAP": "local", "LOCAL_WRAP_IDENTITY": str(pyrage.x25519.Identity.generate()), "ENCRYPT_CHECKPOINTS": "1",
            "VERIFIER_ADDRESSES": ",".join(Account.from_key(key).address for key in VERIFIERS), "VERIFIER_QUORUM": "2",
        }
        super().setUp()
        for index, key in enumerate(VERIFIERS):
            log = open(self.root / f"verifier_{index}.log", "wb")
            self.addCleanup(log.close)
            self.processes[f"verifier_{index}"] = subprocess.Popen(
                [sys.executable, "-m", "ekido_verifier.worker", "--coordinator", self.base, "--key", key, "--device", "cpu", "--eval-examples", "512",
                 "--unsafe-local-demo-verdicts", "--state-dir", str(self.root / f"verifier_state_{index}")],
                env={**os.environ, "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"}, stdout=log, stderr=subprocess.STDOUT)

    def test_an_encrypted_job_survives_a_kill_and_its_model_can_be_opened(self):
        self.add_provider("a", 6144, "0.001", kind="REAL")
        self.add_provider("b", 6144, "0.002")
        spec = job_spec(total=400, every=25)
        policy = {
            "schema_version": 1, "metric": "accuracy", "min_absolute": 0.5, "non_inferiority_margin": 0.02, "confidence": 0.95, "bootstrap_resamples": 500,
            "eval_set_hash": load_eval_set(spec, 512).hash, "eval_version_hash": "e" * 64, "probation_steps": 50, "probation_margin": 0.05,
        }
        job = self.post("/jobs", {"workload": spec, "policy": policy, "budget_usdc": "5", "deadline_seconds": 1800})["job_id"]
        self.post(f"/jobs/{job}/activate")
        self.assertEqual(self.get(f"/jobs/{job}")["fencing_token"], 1, msg=json.dumps(self.events(job))[:2500])
        self.wait_for(lambda: len(self.committed(job)) >= 2, "two checkpoints before the kill")
        self.assertTrue(self.post("/demo/faults", {"job_id": job, "kind": "KILL_CONTAINER"})["delivered"])
        # The replacement can only go on if it was given the job's key and could open the first provider's checkpoint.
        self.wait_for(lambda: self.state(job) in ("COMPLETED", "SETTLED", "FAILED"), "the verifiers' final decision", 240)
        self.assertIn(self.state(job), ("COMPLETED", "SETTLED"), json.dumps(self.events(job)[-6:])[:3000] + self.agent_logs())
        checkpoints = self.committed(job)
        self.assertEqual(checkpoints[-1]["logical_step"], 400)
        self.assertEqual(len({c["signer"] for c in checkpoints}), 2, "both providers should have contributed checkpoints")

        # Nothing readable is stored: every blob the providers uploaded is an age file.
        blobs = [p for p in (self.root / "artifacts").rglob("*") if p.is_file() and p.stat().st_size]
        self.assertGreaterEqual(len(blobs), 2 * len(checkpoints))
        for blob in blobs:
            with open(blob, "rb") as handle:
                self.assertEqual(handle.read(len(AGE_HEADER)), AGE_HEADER, blob.name)

        # The customer gets the model itself, not the locked file.
        with urllib.request.urlopen(f"{self.base}/jobs/{job}/model", timeout=60) as response:
            archive = zipfile.ZipFile(io.BytesIO(response.read()))
        weights = archive.read("trainable.safetensors")
        self.assertFalse(weights.startswith(AGE_HEADER), "the customer was given an encrypted file")
        self.assertTrue(load_tensors(weights))


if __name__ == "__main__":
    unittest.main()
