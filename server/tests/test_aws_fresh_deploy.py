"""Guards for setting up a new AWS account: what is public, who may delete, where secrets go, and what the server's packages must hold."""

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return SERVER.joinpath(*parts).read_text(encoding="utf-8")


class CreateScript(unittest.TestCase):
    def setUp(self):
        self.script = read("aws", "create.sh")

    def test_only_the_web_ports_are_open(self):
        self.assertEqual(re.findall(r"FromPort=(\d+),ToPort=(\d+)", self.script), [("80", "80"), ("443", "443")])

    def test_it_stops_on_another_account_before_any_change(self):
        self.assertLess(self.script.index('[ "$signed_in" = "$ACCOUNT" ]'), self.script.index("s3api create-bucket"))

    def test_the_role_cannot_delete_a_backup_and_has_no_wildcards(self):
        backups = next(line for line in self.script.splitlines() if "BackupsNoDelete" in line)
        self.assertNotIn("Delete", backups.replace("BackupsNoDelete", ""))
        self.assertNotRegex(self.script, r'"(s3|ssm|kms|iam):\*"|"Action":"\*"|"Resource":"\*"')
        self.assertEqual(set(re.findall(r"arn:aws:iam::aws:policy/(\w+)", self.script)), {"AmazonSSMManagedInstanceCore"})

    def test_nothing_on_aws_is_ever_deleted_and_the_server_is_protected(self):
        self.assertNotRegex(self.script, r"\b(run|a|have) \w+ (delete|terminate|release|remove|rm)\b")
        for needle in ("--disable-api-termination", "HttpTokens=required", "RestrictPublicBuckets=true"):
            self.assertIn(needle, self.script)

    def test_the_budget_alert_counts_spending_that_credits_cover(self):
        self.assertIn(r'\"IncludeCredit\":false', self.script)
        self.assertIn("have budgets describe-budget --account-id", self.script)  # "None" once passed for an existing budget

    def test_a_wallet_key_is_never_an_argument(self):
        self.assertIn('--value "$(file "$TMP/key")"', self.script)
        self.assertNotRegex(self.script, r'--value "\$\(wallet_key')
        self.assertLess(self.script.index("umask 077"), self.script.index("mktemp"))


class FreshStart(unittest.TestCase):
    def setUp(self):
        self.script = read("aws", "fresh-start.sh")

    def test_job_keys_use_kms_and_it_is_tried_before_the_start(self):
        self.assertIn("JOB_KEY_WRAP=kms", self.script)
        self.assertLess(self.script.index("another-job"), self.script.index("ready ekido-coordinator"))

    def test_secret_files_are_made_private_first(self):
        first_secret = self.script.index("declare -A S")
        self.assertLess(self.script.index("umask 077"), first_secret)
        self.assertGreater(self.script.index("umask 022"), self.script.index("/etc/ekido/backup.env"))

    def test_no_secret_is_echoed(self):
        self.assertNotRegex(self.script, r"(?m)^\s*echo[^\n]*\$\{?(S\[|API_TOKEN|INTERNAL_TOKEN)")
        self.assertNotIn("set -x", self.script)

    def test_admin_emails_keep_internal_spaces_until_validation(self):
        self.assertIn("S[admin-emails]=$(raw_secret admin-emails)", self.script)
        self.assertIn("S[admin-emails]=''\n  missing+=(admin-emails)", self.script)
        self.assertIn('select(. != "")) as $entries', self.script)
        self.assertIn('''printf '%s' "${S[admin-emails]}" | admin_emails''', self.script)
        self.assertIn(r'''printf 'ADMIN_EMAILS=%s\n' "$admins"''', self.script)

    @unittest.skipIf(os.name == "nt", "a Windows laptop's bash could be WSL")
    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_missing_admin_emails_require_allow_missing_and_are_cleared(self):
        checks = self.script[self.script.index("if ! S[admin-emails]"):self.script.index('case "${S[razorpay-key-id]}"')]
        script = """set -euo pipefail
declare -A S
missing=()
raw_secret() { cat; }
ALLOW_MISSING=$1
""" + checks + """
printf '<%s>' "${S[admin-emails]}"
"""
        for value in ("unset", "", " \t ", " unset ", "bad-address"):
            for allow in ("0", "1"):
                with self.subTest(value=value, allow=allow):
                    run = subprocess.run(["bash", "-c", script, "test", allow], input=value, text=True, capture_output=True)
                    if value == "bad-address":
                        self.assertEqual(run.returncode, 0)
                        self.assertEqual(run.stdout, "<bad-address>")
                    else:
                        self.assertIn("no value yet for: admin-emails", run.stdout)
                        self.assertEqual(run.returncode, 1 if allow == "0" else 0)
                        if allow == "1":
                            self.assertTrue(run.stdout.endswith("<>"))

    def test_admin_email_pattern(self):
        # Check the pattern even on machines without jq.
        body = self.script.split("admin_emails() {", 1)[1]
        pattern = json.loads(re.search(r'test\(("[^"]+")\)', body).group(1))
        self.assertRegex("a@example.org", pattern)
        for bad in ("pasted-secret", "a@local", "a@b.c", "a@@example.org", "a b@example.org", ""):
            self.assertNotRegex(bad, pattern)

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_admin_emails_skip_bad_entries_without_logging_them(self):
        program = self.script.split("admin_emails() {", 1)[1].split("'", 2)[1]
        for value, expected, skipped in (
            ("a@example.org", ["a@example.org"], 0),
            ("a@example.org,", ["a@example.org"], 0),
            (",  ,", [], 0),
            ("bad-address, ,", [], 1),
            (" a@example.org , pasted-secret, b@example.org ", ["a@example.org", "b@example.org"], 1),
            ("pasted-secret,a@local,a@@example.org,a b@example.org", [], 4),
            ("", [], 0),
        ):
            with self.subTest(value=value):
                run = subprocess.run(["jq", "-Rsc", program], input=value, text=True, capture_output=True, check=True)
                self.assertEqual(json.loads(run.stdout), expected)
                if skipped:
                    self.assertEqual(len(run.stderr.splitlines()), 1)
                    self.assertIn(f"skipped {skipped}", run.stderr)
                    self.assertIn("/ekido/server/admin-emails", run.stderr)
                    for entry in value.split(","):
                        if entry.strip():
                            self.assertNotIn(entry.strip(), run.stderr)
                else:
                    self.assertEqual(run.stderr, "")

    def test_sign_in_links_never_go_to_the_log_and_only_test_payments_are_accepted(self):
        self.assertNotIn("EMAIL_SENDER=log", self.script)
        self.assertIn("rzp_test_*", self.script)


class Packages(unittest.TestCase):
    def test_verifier_libraries_are_pinned(self):
        lines = read("requirements.txt").splitlines()
        for pin in ("transformers==5.23.0", "peft==0.22.0"):
            self.assertEqual(lines.count(pin), 1)

    def test_what_the_services_import_is_pinned_for_a_new_server(self):
        pinned = {line.split("==")[0].lower() for line in read("requirements.txt").splitlines() if "==" in line and not line.startswith("#")}
        for name in ("fpdf2", "redis", "boto3", "pyrage", "alembic", "psycopg-binary"):
            self.assertIn(name, pinned)


if __name__ == "__main__":
    unittest.main()
