"""Guards for the Google Cloud setup: what is public, who may delete, where secrets go, and what the server's packages must hold."""

import re
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return SERVER.joinpath(*parts).read_text(encoding="utf-8")


class CreateScript(unittest.TestCase):
    def setUp(self):
        self.script = read("gcp", "create.sh")

    def test_only_the_web_ports_are_open_to_everyone(self):
        rules = re.findall(r"--allow=(\S+) --source-ranges=(\S+)", self.script)
        self.assertEqual(sorted(rules), [("tcp:22", "35.235.240.0/20"), ("tcp:80,tcp:443", "0.0.0.0/0")])

    def test_the_server_account_gets_four_narrow_roles_and_cannot_delete_backups(self):
        roles = set(re.findall(r"roles/[A-Za-z.]+", self.script))
        self.assertEqual(roles, {"roles/cloudkms.cryptoKeyEncrypterDecrypter", "roles/storage.objectCreator", "roles/storage.objectViewer", "roles/secretmanager.secretAccessor"})
        self.assertNotIn("projects add-iam-policy-binding", self.script)  # never a role on the whole project

    def test_nothing_is_ever_deleted_and_the_server_is_protected(self):
        self.assertNotRegex(self.script, r"(run|g) [a-z -]*\b(delete|destroy|remove)\b")
        for needle in ("--deletion-protection", "--public-access-prevention", "enable-oslogin=TRUE"):
            self.assertIn(needle, self.script)

    def test_a_secret_is_only_ever_piped(self):
        self.assertIn("--data-file=-", self.script)
        self.assertNotRegex(self.script, r"--data-file=[^-]")


class FreshStart(unittest.TestCase):
    def setUp(self):
        self.script = read("gcp", "fresh-start.sh")

    def test_job_keys_use_google_kms_and_it_is_tried_before_the_start(self):
        self.assertIn("JOB_KEY_WRAP=gcp-kms", self.script)
        self.assertLess(self.script.index("another-job"), self.script.index("ready ekido-coordinator"))

    def test_secret_files_are_made_private_first(self):
        first_secret = self.script.index("declare -A S")
        self.assertLess(self.script.index("umask 077"), first_secret)
        self.assertGreater(self.script.index("umask 022"), self.script.index("/etc/ekido/backup.env"))

    def test_no_secret_is_echoed_and_the_token_is_not_an_argument(self):
        self.assertNotRegex(self.script, r"(?m)^\s*echo[^\n]*\$\{?(S\[|API_TOKEN|INTERNAL_TOKEN)")
        self.assertNotRegex(self.script, r"curl[^\n]*Bearer \$")
        self.assertNotIn("set -x", self.script)

    def test_sign_in_links_never_go_to_the_log_and_only_test_payments_are_accepted(self):
        self.assertNotIn("EMAIL_SENDER=log", self.script)
        self.assertIn("rzp_test_*", self.script)


class Packages(unittest.TestCase):
    def test_what_the_services_import_is_pinned_for_a_new_server(self):
        pinned = {line.split("==")[0].lower() for line in read("requirements.txt").splitlines() if "==" in line and not line.startswith("#")}
        for name in ("fpdf2", "redis", "google-cloud-kms", "pyrage", "alembic", "psycopg-binary"):
            self.assertIn(name, pinned)

    def test_the_backup_copies_to_google_without_needing_to_delete(self):
        script = read("ops", "ekido-backup.sh")
        self.assertIn("CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_ENABLED=False", script)
        self.assertNotRegex(script, r'storage (rsync|cp)[^\n]*--delete')


if __name__ == "__main__":
    unittest.main()
