"""Payments are compared with Razorpay by a timer. The code existed, but nothing on the server ever ran it (ekido-internal#11)."""

import re
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def read(*parts):
    return SERVER.joinpath(*parts).read_text(encoding="utf-8")


class ReconcileTimer(unittest.TestCase):
    def test_both_ways_to_set_up_a_server_turn_it_on(self):
        for script in (("bootstrap.sh",), ("aws", "fresh-start.sh")):
            enabled = " ".join(re.findall(r"^systemctl enable (?:[^\n]*\\\n)*[^\n]*", read(*script), re.M))
            self.assertIn("ekido-reconcile.timer", enabled, script)

    def test_it_reads_the_same_money_as_the_platform(self):
        def same(unit, name):
            return set(re.findall(rf"^{name}=.+$", read("systemd", unit), re.M))

        for name in ("User", "StateDirectory", "WorkingDirectory", "Environment"):
            self.assertEqual(same("ekido-reconcile.service", name), same("ekido-platform.service", name), name)
        for file in ("platform.env", "database-platform.env"):
            self.assertIn(f"EnvironmentFile=-/etc/ekido/{file}", read("systemd", "ekido-reconcile.service"))

    def test_it_repeats(self):
        self.assertRegex(read("systemd", "ekido-reconcile.timer"), r"(?m)^OnUnitActiveSec=")


if __name__ == "__main__":
    unittest.main()
