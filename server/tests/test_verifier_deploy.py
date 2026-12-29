"""The verifier must keep its state folder, and the RUNBOOK must carry the quorum rule (ekido-internal#182). A guard against losing either."""

import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


class VerifierDeploy(unittest.TestCase):
    def test_each_verifier_keeps_a_private_state_folder_across_restarts(self):
        unit = (SERVER / "systemd" / "ekido-verifier@.service").read_text(encoding="utf-8")
        self.assertIn("StateDirectory=ekido-verifier-%i", unit)  # one per instance, kept by systemd
        self.assertIn("StateDirectoryMode=0700", unit)
        self.assertIn("Environment=VERIFIER_STATE_DIR=/var/lib/ekido-verifier-%i", unit)  # the same folder the verifier reads

    def test_the_two_verifiers_do_not_fight_over_the_two_cpus(self):
        unit = (SERVER / "systemd" / "ekido-verifier@.service").read_text(encoding="utf-8")
        self.assertIn("Environment=OMP_NUM_THREADS=1", unit)

    def test_the_runbook_states_the_majority_rule_and_who_it_is_for(self):
        text = (SERVER.parent / "RUNBOOK.md").read_text(encoding="utf-8")
        for needle in ("## Verifiers: keep the quorum a majority", "`quorum * 2 > number of verifiers`", "`setVerifiers`", "VERIFIER_STATE_DIR"):
            self.assertIn(needle, text)

    def test_the_monitor_watches_that_a_quorum_of_verifiers_polls_and_skips_units_that_run_elsewhere(self):
        script = (SERVER / "ops" / "ekido-monitor.sh").read_text(encoding="utf-8")
        self.assertIn("/verifiers/status", script)
        self.assertIn("verifiers-low", script)  # two bad reads in a row
        self.assertIn("systemctl is-enabled", script)  # a verifier unit not enabled here is not "down"
        self.assertIn("no final check can finish", script)

    def test_the_runbook_says_where_the_verifiers_run_and_never_twice(self):
        text = (SERVER.parent / "RUNBOOK.md").read_text(encoding="utf-8")
        for needle in ("## Where the verifiers run", "`ekido-verifier@1`", "Never run two copies at once", "/verifiers/status"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
