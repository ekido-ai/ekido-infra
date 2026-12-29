"""The monitor must look at every service and timer a customer depends on, and be able to say what is wrong."""
import re
import subprocess
import sys
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
SCRIPT = (SERVER / "ops" / "ekido-monitor.sh").read_text(encoding="utf-8")


class MonitorTests(unittest.TestCase):
    def test_both_apis_are_asked_whether_they_are_ready(self):
        self.assertIn("services=(coordinator:8003 platform:8010)\n", SCRIPT)
        self.assertIn("is-enabled --quiet ekido-devices 2>/dev/null && services+=(devices:8030)", SCRIPT)  # only where phones are served
        self.assertIn('for service in "${services[@]}"; do', SCRIPT)

    def test_the_timers_whose_failure_nobody_would_see_are_watched(self):
        tasks = re.search(r"^for task in (.+); do$", SCRIPT, re.M).group(1).split()
        self.assertEqual(tasks, ["ekido-backup", "ekido-retention", "ekido-erasure", "ekido-reconcile"])
        for task in tasks:
            self.assertTrue((SERVER / "systemd" / f"{task}.timer").is_file(), task)

    def test_the_python_in_the_script_parses(self):
        for code in re.findall(r"python3 -c '([^']+)'", SCRIPT):
            compile(code, "ekido-monitor.sh", "exec")

    def test_the_reason_names_only_what_is_wrong(self):
        code = next(c for c in re.findall(r"python3 -c '([^']+)'", SCRIPT) if '"checks"' in c)
        body = '{"checks": {"database": {"ok": false, "detail": "unreachable"}, "chain": {"ok": true, "detail": "fine"}}}'
        out = subprocess.run([sys.executable, "-c", code], input=body, capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "database: unreachable")

    def test_optional_webhook_is_https_only_and_deduplicated(self):
        self.assertIn("[ -f /etc/ekido/monitor.env ]", SCRIPT)
        self.assertIn("https://*)", SCRIPT)
        self.assertIn('"$OUT/alerted"', SCRIPT)
        self.assertNotIn("logger -t ekido-monitor -p user.warning \"$ALERT_WEBHOOK_URL", SCRIPT)


if __name__ == "__main__":
    unittest.main()
