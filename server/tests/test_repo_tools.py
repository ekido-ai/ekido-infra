"""The tools that keep the repos in step: linked pull requests at release, one core version everywhere, one setup."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


promote, bump_core, setup_repo = load("promote"), load("bump_core"), load("setup_repo")
OLD, NEW, MERGED, LATER = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def manifest(**refs):
    return {"repos": [{"repo": f"ekido-ai/{name}", "ref": sha} for name, sha in refs.items()]}


def fake(pulls, partner, compare_status="ahead"):
    """GitHub answers: one commit moves in ekido-web, merged through `pulls`; `partner` is the linked pull request."""
    def get(path):
        if path == f"/repos/ekido-ai/ekido-web/compare/{OLD}...{NEW}":
            return {"commits": [{"sha": "c" * 40}]}
        if path == "/repos/ekido-ai/ekido-web/commits/" + "c" * 40 + "/pulls":
            return pulls
        if path == "/repos/ekido-ai/ekido-platform/pulls/92":
            return partner
        if path.startswith("/repos/ekido-ai/ekido-platform/compare/"):
            return {"status": compare_status}
        raise AssertionError(f"unexpected call {path}")
    return get


WEB_PR = [{"number": 119, "body": "The page.\n\nGoes with ekido-ai/ekido-platform#92\n"}]


class LinkedPullRequests(unittest.TestCase):
    def test_links_are_read_whatever_the_case_and_only_once(self):
        body = "goes with ekido-ai/ekido-platform#92 and GOES WITH ekido-ai/ekido-platform#92, Goes with ekido-ai/.github#6"
        self.assertEqual(promote.links(body), [("ekido-ai/ekido-platform", 92), ("ekido-ai/.github", 6)])
        self.assertEqual(promote.links(None), [])

    def test_a_partner_that_is_merged_and_in_live_lets_the_release_go(self):
        old, new = manifest(**{"ekido-web": OLD, "ekido-platform": LATER}), manifest(**{"ekido-web": NEW, "ekido-platform": LATER})
        self.assertEqual(promote.unpaired(old, new, fake(WEB_PR, {"merged_at": "x", "merge_commit_sha": MERGED})), [])

    def test_a_partner_not_merged_stops_it(self):
        old, new = manifest(**{"ekido-web": OLD, "ekido-platform": LATER}), manifest(**{"ekido-web": NEW, "ekido-platform": LATER})
        problems = promote.unpaired(old, new, fake(WEB_PR, {"merged_at": None}))
        self.assertEqual(problems, ["ekido-ai/ekido-web#119 goes with ekido-ai/ekido-platform#92, which is not merged"])

    def test_a_partner_merged_after_the_commit_live_would_run_stops_it(self):
        old, new = manifest(**{"ekido-web": OLD, "ekido-platform": LATER}), manifest(**{"ekido-web": NEW, "ekido-platform": LATER})
        problems = promote.unpaired(old, new, fake(WEB_PR, {"merged_at": "x", "merge_commit_sha": MERGED}, "behind"))
        self.assertIn("is merged but not in the commit live would run", problems[0])

    def test_a_partner_in_a_repo_live_does_not_run_only_has_to_be_merged(self):
        pulls = [{"number": 119, "body": "Goes with ekido-ai/ekido-platform#92"}]
        old, new = manifest(**{"ekido-web": OLD}), manifest(**{"ekido-web": NEW})
        self.assertEqual(promote.unpaired(old, new, fake(pulls, {"merged_at": "x", "merge_commit_sha": MERGED})), [])

    def test_repos_that_dont_move_are_not_read(self):
        same = manifest(**{"ekido-web": OLD})
        self.assertEqual(promote.unpaired(same, same, lambda path: self.fail(path)), [])


class CoreVersion(unittest.TestCase):
    def test_only_lines_that_name_core_change(self):
        text = ("RUN git clone --depth 1 --branch v0.4.7 https://github.com/ekido-ai/ekido-core.git /core\n"
                "FROM node:v0.4.7\n"
                'pip install "ekido-core @ git+https://github.com/ekido-ai/ekido-core@v0.4.7#subdirectory=packages/ekido_core"\n')
        out, count = bump_core.bump_text(text, "v0.4.7", "v0.4.8")
        self.assertEqual(count, 2)
        self.assertIn("node:v0.4.7", out)
        self.assertEqual(out.count("v0.4.8"), 2)
        self.assertNotIn("v0.4.80", bump_core.bump_text("ekido-core v0.4.70", "v0.4.7", "v0.4.8")[0])

    def test_the_commit_a_dockerfile_checks_moves_with_the_tag(self):
        text = ("RUN git clone --depth 1 --branch v0.4.7 https://github.com/ekido-ai/ekido-core.git /core \\\n"
                '    && test "$(git -C /core rev-parse HEAD)" = ' + "a" * 40 + "\n")
        out, count = bump_core.bump_text(text, "v0.4.7", "v0.4.8", "a" * 40, "b" * 40)
        self.assertEqual(count, 2)
        self.assertNotIn("a" * 40, out)
        self.assertIn("--branch v0.4.8", out)

    def test_deploy_json_changes_only_the_core_ref_and_keeps_its_layout(self):
        text = (ROOT / "deploy.json").read_text(encoding="utf-8")
        old = bump_core.current_tag()
        out, count = bump_core.bump_deploy(text, old, "v9.9.9")
        self.assertEqual(count, 1)
        self.assertEqual(len(out.splitlines()), len(text.splitlines()))
        self.assertEqual([e["ref"] for e in json.loads(out)["repos"] if e["repo"] == "ekido-ai/ekido-core"], ["tags/v9.9.9"])

    def test_every_description_names_the_others(self):
        text = bump_core.body("v0.4.7", "v0.4.8", ["ekido-ai/ekido-platform#5", "ekido-ai/ekido-web#7"])
        self.assertEqual(promote.links(text), [("ekido-ai/ekido-platform", 5), ("ekido-ai/ekido-web", 7)])


class Setup(unittest.TestCase):
    def test_settings_and_security_that_differ_are_named(self):
        repo = {**setup_repo.SETTINGS, "allow_merge_commit": True,
                "security_and_analysis": {"secret_scanning": {"status": "enabled"}}}
        self.assertEqual(setup_repo.settings_diff(repo), {"allow_merge_commit": False})
        self.assertEqual(set(setup_repo.security_diff(repo)), {"secret_scanning_push_protection", "dependabot_security_updates"})

    def test_a_private_repo_is_not_asked_for_paid_secret_scanning(self):
        repo = {"private": True, "security_and_analysis": {}}
        self.assertEqual(set(setup_repo.security_diff(repo)), {"dependabot_security_updates"})

    def test_branch_rules_are_checked_against_the_repos_own_checks(self):
        good = {"required_status_checks": {"contexts": setup_repo.OWN_CHECKS["ekido-web"] + setup_repo.SHARED_CHECKS},
                "required_pull_request_reviews": {"required_approving_review_count": 2, "require_code_owner_reviews": True},
                "required_conversation_resolution": {"enabled": True}}
        self.assertEqual(setup_repo.protection_diff("ekido-web", good), [])
        self.assertEqual(setup_repo.protection_diff("ekido-web", None), ["main is not protected"])
        weak = {**good, "required_pull_request_reviews": {"required_approving_review_count": 1}}
        self.assertIn("fewer than 2 approvals required", setup_repo.protection_diff("ekido-web", weak))

    def test_core_runs_the_shared_checks_under_its_own_names(self):
        self.assertIn("PR report", setup_repo.shared_checks("ekido-core"))
        self.assertNotIn(".github/workflows/gate.yml", setup_repo.files_for("ekido-core"))
        self.assertIn(".github/workflows/gate.yml", setup_repo.files_for("ekido-web"))

    def test_the_rules_it_would_set_pass_its_own_check(self):
        for name in setup_repo.OWN_CHECKS:
            body = setup_repo.protection_body(name)
            as_read = {**body, "required_conversation_resolution": {"enabled": True},
                       "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}}
            self.assertEqual(setup_repo.protection_diff(name, as_read), [], name)


if __name__ == "__main__":
    unittest.main()
