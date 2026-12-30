"""When the server runs out of memory, the kernel must stop a service that can simply start again before one that holds the money's state."""

import re
import unittest
from pathlib import Path

SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"
KEEP = {"ekido-coordinator", "ekido-platform"}
STOP_EARLY = {"ekido-verifier@", "ekido-smoke-provider", "ekido-engine@"}
STOP_FIRST = {"ekido-assistant", "ekido-assistant-guard"}


def setting(unit, name):
    found = re.findall(rf"^{name}=(.+)$", (SYSTEMD / f"{unit}.service").read_text(encoding="utf-8"), re.M)
    return found[0].strip() if len(found) == 1 else None


class MemoryOrder(unittest.TestCase):
    def test_services_that_hold_state_are_stopped_last(self):
        for unit in KEEP:
            self.assertEqual(setting(unit, "OOMScoreAdjust"), "-500", unit)
        for unit in STOP_EARLY:
            self.assertEqual(setting(unit, "OOMScoreAdjust"), "500", unit)
        for unit in STOP_FIRST:  # before a customer's final check or model
            self.assertEqual(setting(unit, "OOMScoreAdjust"), "900", unit)

    def test_each_of_them_starts_again_by_itself(self):
        for unit in KEEP | STOP_EARLY | STOP_FIRST:
            self.assertIn(setting(unit, "Restart"), ("on-failure", "always"), unit)


if __name__ == "__main__":
    unittest.main()
