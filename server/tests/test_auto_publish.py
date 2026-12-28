"""Tests for server/inference/auto_publish.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "inference"))
import auto_publish  # noqa: E402


class AutoPublishTests(unittest.TestCase):
    def test_missing_queue_is_a_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            counts = auto_publish.run_once(Path(tmp) / "nope", done_dir=Path(tmp) / "done", failed_dir=Path(tmp) / "failed")
            self.assertEqual(counts, {"published": 0, "failed": 0})

    def test_valid_spec_publishes_and_moves_to_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending, done, failed = root / "pending", root / "done", root / "failed"
            pending.mkdir()
            calls = []

            def fake_publish(model_id, job_id, gguf, sha256, mode):
                calls.append((model_id, job_id, str(gguf), sha256, mode))
                return 8100

            spec = pending / "m1.json"
            spec.write_text(json.dumps({
                "model_id": "m1",
                "job_id": "job-1",
                "gguf": str(root / "m1.gguf"),
                "sha256": "a" * 64,
                "mode": "test",
            }), encoding="utf-8")
            counts = auto_publish.run_once(pending, done_dir=done, failed_dir=failed, publish_fn=fake_publish)
            self.assertEqual(counts, {"published": 1, "failed": 0})
            self.assertEqual(len(calls), 1)
            self.assertFalse(spec.exists())
            self.assertTrue((done / "m1.json").is_file())

    def test_invalid_or_failing_spec_moves_to_failed_without_stopping_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending, done, failed = root / "pending", root / "done", root / "failed"
            pending.mkdir()
            (pending / "1_bad.json").write_text(json.dumps({"model_id": "x", "extra": 1}), encoding="utf-8")
            (pending / "2_good.json").write_text(json.dumps({
                "model_id": "m2", "job_id": "job-2", "gguf": str(root / "m2.gguf"), "sha256": "b" * 64,
            }), encoding="utf-8")
            counts = auto_publish.run_once(pending, done_dir=done, failed_dir=failed, publish_fn=lambda *a: 8101)
            self.assertEqual(counts, {"published": 1, "failed": 1})
            self.assertTrue((failed / "1_bad.json").is_file())
            self.assertTrue((done / "2_good.json").is_file())


if __name__ == "__main__":
    unittest.main()
