"""A customer's "delete my data" is carried out by a timer. It was written but never installed on a server."""

import re
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def read(*parts):
    return SERVER.joinpath(*parts).read_text(encoding="utf-8")


class ErasureTimer(unittest.TestCase):
    def test_both_ways_to_set_up_a_server_turn_it_on(self):
        for script in (("bootstrap.sh",), ("aws", "fresh-start.sh")):
            enabled = " ".join(re.findall(r"^systemctl enable (?:[^\n]*\\\n)*[^\n]*", read(*script), re.M))
            self.assertIn("ekido-erasure.timer", enabled, script)

    def test_it_uses_the_coordinators_own_store_and_database(self):
        def places(unit):
            return set(re.findall(r"^Environment=(?:DATABASE_URL|ARTIFACT_DIR)=.+$", read("systemd", unit), re.M))

        self.assertEqual(len(places("ekido-coordinator.service")), 2)
        self.assertEqual(places("ekido-erasure.service"), places("ekido-coordinator.service"))
        for optional in ("storage.env", "database.env"):
            self.assertIn(f"EnvironmentFile=-/etc/ekido/{optional}", read("systemd", "ekido-erasure.service"))

    def test_it_never_gets_the_wallet_key(self):
        self.assertIn("env -u COORDINATOR_PRIVATE_KEY", read("systemd", "ekido-erasure.service"))

    def test_it_repeats(self):
        self.assertRegex(read("systemd", "ekido-erasure.timer"), r"(?m)^OnUnitActiveSec=")


if __name__ == "__main__":
    unittest.main()
