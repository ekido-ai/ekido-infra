"""Going back to older code: the database keeps its newer migrations, so their files must stay on the server."""
import re
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / "ops" / "ekido-autodeploy.sh").read_text(encoding="utf-8")


class RollbackMigrationsTests(unittest.TestCase):
    def test_migration_files_are_added_but_never_removed(self):
        loop = re.search(r'for d in "\$\{DIRS\[@\]\}"; do\n    mkdir -p.*?\n  done', SCRIPT, re.S).group(0)
        self.assertIn('CLEAN=(--delete); [[ "$d" == */alembic ]] && CLEAN=()', loop)
        self.assertIn('rsync -a "${CLEAN[@]}"', loop)
        self.assertEqual(loop.count("--delete"), 1)

    def test_both_services_migrations_are_deployed_by_that_loop(self):
        dirs = re.search(r"^DIRS=\((.*)\)", SCRIPT, re.M).group(1).split()
        self.assertEqual([d for d in dirs if d.endswith("/alembic")], ["apps/coordinator/alembic", "apps/platform/alembic"])


if __name__ == "__main__":
    unittest.main()
