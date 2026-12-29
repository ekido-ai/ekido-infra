import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / "ops" / "ekido-backup.sh").read_text(encoding="utf-8")


class BackupIsPrivate(unittest.TestCase):
    """A dump holds every customer's data, so no service account on the server may read it."""

    def test_umask_is_set_before_anything_is_written(self):
        umask = SCRIPT.index("umask 077")
        for write in ('mkdir -p "$DEST/db"', "pg_dump --format", 'cp -rn "$SRC_ART/."'):
            self.assertLess(umask, SCRIPT.index(write), write)

    def test_folders_that_already_exist_are_locked_before_the_dump(self):
        self.assertLess(SCRIPT.index('chmod 700 "$DEST" "$DEST/db" "$DEST/artifacts"'), SCRIPT.index("pg_dump --format"))

    def test_old_copies_go_after_a_good_snapshot_and_before_the_upload(self):
        prune = SCRIPT.index("KEEP_DAYS=30")
        self.assertLess(SCRIPT.index('sha256sum < "$SNAP"'), prune)
        self.assertLess(prune, SCRIPT.index("aws s3 sync"))
        self.assertIn('[ -e "$SRC_ART/$f" ] || rm -f', SCRIPT)
        create = (Path(__file__).resolve().parents[1] / "aws" / "create.sh").read_text(encoding="utf-8")
        for rule in ("db", "artifacts"):
            self.assertIn(f'"ID":"{rule}-30d","Status":"Enabled","Filter":{{"Prefix":"{rule}/"}},"Expiration":{{"Days":30}}', create)


if __name__ == "__main__":
    unittest.main()
