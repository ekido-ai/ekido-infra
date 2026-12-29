"""The phone service: every setting it and the Platform need is written, it is reached only where it should be, and it is off until set up."""

import json
import re
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def read(*parts):
    return SERVER.joinpath(*parts).read_text(encoding="utf-8")


class PhoneService(unittest.TestCase):
    def test_every_setting_it_needs_is_there(self):
        unit, install = read("systemd", "ekido-devices.service"), read("install-devices.sh")
        self.assertIn("Environment=EKIDO_DEVICES_ADDR=127.0.0.1:8030", unit)  # this machine only
        self.assertIn("EKIDO_DEVICES_SAMPLES=", unit)
        self.assertIn("EKIDO_DEVICES_INTERNAL_TOKEN=", install)
        for file in ("devices.env", "database-devices.env"):
            self.assertIn(f"EnvironmentFile=/etc/ekido/{file}", unit)
            self.assertIn(f"ConditionPathExists=/etc/ekido/{file}", unit)

    def test_the_platform_gets_the_same_token_and_the_model(self):
        install = read("install-devices.sh")
        for name in ("DEVICES_URL", "DEVICES_TOKEN", "BULK_MODEL_SHA256", "BULK_MODEL_BYTES", "BULK_MODEL_URL"):
            self.assertIn(f"{name}=", install)
        self.assertIn("EnvironmentFile=-/etc/ekido/devices-platform.env", read("systemd", "ekido-platform.service"))

    def test_the_model_address_is_the_one_caddy_serves(self):
        install, caddy = read("install-devices.sh"), read("Caddyfile")
        self.assertIn("https://%s/devices/models/%s.gguf", install)
        self.assertIn("handle_path /devices/models/*", caddy)
        folder = re.search(r"^MODELS=(\S+)", install, re.M).group(1)
        self.assertIn(f"root * {folder}\n", caddy)

    def test_only_its_public_half_has_a_route(self):
        routes = re.findall(r"handle(?:_path)? (/devices\S*)", read("Caddyfile"))
        self.assertEqual(routes, ["/devices/v1/*", "/devices/models/*"])

    def test_the_auto_deploy_builds_it_only_where_it_was_set_up(self):
        deploy = read("ops", "ekido-autodeploy.sh")
        step = deploy[deploy.index("4c. Phone service"):deploy.index("5. Record it")]
        self.assertIn("if [ -s /etc/ekido/devices.env ]", step)
        self.assertIn("/readyz", step)
        self.assertNotIn("ekido-devices", read("bootstrap.sh"))

    def test_the_release_takes_what_the_build_needs(self):
        repos = json.loads((SERVER.parent / "deploy.json").read_text(encoding="utf-8"))["repos"]
        entry = next(r for r in repos if r["name"] == "devices")
        self.assertEqual({target for _, target in entry["map"]}, {f"apps/devices/{x}" for x in ("Cargo.toml", "Cargo.lock", "core", "server")})
        self.assertEqual(entry["checks"], ["Devices (Rust)", "With the Platform"])


if __name__ == "__main__":
    unittest.main()
