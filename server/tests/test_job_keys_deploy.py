"""The deploy files must carry what the job-key change needs (ticket A12): pyrage installed, and a KMS wrapper chosen. A guard against losing either."""

import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


class JobKeyDeploy(unittest.TestCase):
    def test_pyrage_is_pinned_in_the_server_requirements(self):
        text = (SERVER / "requirements.txt").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^pyrage==\d+\.\d+\.\d+$")

    def test_a_new_server_wraps_job_keys_with_kms_before_the_coordinator_starts(self):
        text = (SERVER / "aws" / "fresh-start.sh").read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if "JOB_KEY_WRAP" in line and not line.lstrip().startswith("#")]
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"\bJOB_KEY_WRAP=kms\b")  # exactly this value: never empty, never local
        self.assertLess(text.index("JOB_KEY_WRAP=kms"), text.index("ready ekido-coordinator"))

    def test_the_runbook_tells_the_operator_what_to_do_and_what_not_to_promise(self):
        text = (SERVER.parent / "RUNBOOK.md").read_text(encoding="utf-8")
        for needle in ("pip install 'pyrage==", "JOB_KEY_WRAP=kms", "kms:Decrypt", "older database backups"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()