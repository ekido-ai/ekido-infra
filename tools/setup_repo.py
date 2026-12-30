"""Every Ekido repo set up the same way: settings, security, branch rules, teams and the standard files.

    python tools/setup_repo.py --all                    # report what differs in every repo, change nothing
    python tools/setup_repo.py ekido-models             # the same for one repo
    python tools/setup_repo.py ekido-models --apply     # set what differs (settings, security, teams, branch rules)

Files (the shared workflows, the pull request template, CODEOWNERS, Dependabot) are only reported, never written: they
go through a pull request like any other change. ekido-internal is private and has no CI, so its branch rules differ;
.github holds the org's own files. Both are checked only for settings and security.

It uses the gh command line and its own login (an org owner's for --apply). No token is stored or read here.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

ORG = "ekido-ai"
SHARED_CHECKS = ["Dependency review", "gate / PR report", "gate / Conventional PR title"]
# The repo's own CI checks that must pass before a merge, next to the shared ones.
OWN_CHECKS = {
    "ekido-core": ["Python (core)", "Python (experiments)"],
    "ekido-coordinator": ["Python (coordinator)", "Postgres"],
    "ekido-platform": ["Python (platform)", "Postgres"],
    "ekido-workers": ["Python (agent)", "Python (runtime)", "Python (verifier)"],
    "ekido-inference": ["Inference (Rust)"],
    "ekido-devices": ["Devices (Rust)", "Fake API (Node)", "Windows app"],
    "ekido-web": ["Web app", "Web e2e", "PII remover (Rust)"],
    "ekido-contracts": ["Contracts", "Slither"],
    "ekido-infra": ["Scripts"],
    "ekido-models": ["Models (Python)"],
}
TEAM_OF = {"ekido-core": "models-gpus", "ekido-workers": "models-gpus", "ekido-inference": "models-gpus",
           "ekido-devices": "models-gpus", "ekido-models": "models-gpus", "ekido-platform": "backend",
           "ekido-coordinator": "backend", "ekido-contracts": "backend", "ekido-web": "web-app", "ekido-infra": "infra"}
# ekido-core defines the shared checks itself, so there they run under their own names, not "gate / ...".
CORE_SHARED = ["Dependency review", "PR report", "Conventional PR title"]
FILES = [".github/workflows/gate.yml", ".github/workflows/review-order.yml", ".github/workflows/dependency-review.yml",
         ".github/pull_request_template.md", ".github/CODEOWNERS", ".github/dependabot.yml"]
SETTINGS = {"allow_merge_commit": False, "allow_rebase_merge": False, "allow_squash_merge": True,
            "delete_branch_on_merge": True, "squash_merge_commit_title": "PR_TITLE",
            "squash_merge_commit_message": "PR_BODY", "has_wiki": False, "has_projects": False}
SECURITY = {"secret_scanning": "enabled", "secret_scanning_push_protection": "enabled",
            "dependabot_security_updates": "enabled"}


def gh_json(*args: str, ok_missing: bool = False):
    done = subprocess.run(["gh", "api", *args], capture_output=True, text=True)
    if done.returncode:
        if ok_missing and ("404" in done.stderr or "Not Found" in done.stderr):
            return None
        raise RuntimeError(f"gh api {' '.join(args)}: {done.stderr.strip()[:200]}")
    return json.loads(done.stdout) if done.stdout.strip() else {}


def shared_checks(name: str) -> list[str]:
    return CORE_SHARED if name == "ekido-core" else SHARED_CHECKS


def files_for(name: str) -> list[str]:
    return [f for f in FILES if not (name == "ekido-core" and f.endswith("gate.yml"))]


def settings_diff(repo: dict) -> dict:
    """The settings that differ from the standard, as {name: wanted}."""
    return {k: v for k, v in SETTINGS.items() if repo.get(k) != v}


# On a private repo GitHub charges for secret scanning, so there only Dependabot is expected.
PAID_ON_PRIVATE = ("secret_scanning", "secret_scanning_push_protection")


def security_diff(repo: dict) -> dict:
    found = repo.get("security_and_analysis") or {}
    wanted = {k: v for k, v in SECURITY.items() if not (repo.get("private") and k in PAID_ON_PRIVATE)}
    return {k: v for k, v in wanted.items() if (found.get(k) or {}).get("status") != v}


def protection_diff(name: str, protection: dict | None) -> list[str]:
    """What the main branch's rules lack, in plain words."""
    if name not in OWN_CHECKS:
        return []
    if protection is None:
        return ["main is not protected"]
    problems = []
    have = set((protection.get("required_status_checks") or {}).get("contexts") or [])
    for check in OWN_CHECKS[name] + shared_checks(name):
        if check not in have:
            problems.append(f"required check missing: {check}")
    reviews = protection.get("required_pull_request_reviews") or {}
    if reviews.get("required_approving_review_count", 0) < 2:
        problems.append("fewer than 2 approvals required")
    if not reviews.get("require_code_owner_reviews"):
        problems.append("code owner review not required")
    if (protection.get("allow_force_pushes") or {}).get("enabled"):
        problems.append("force pushes allowed")
    if (protection.get("allow_deletions") or {}).get("enabled"):
        problems.append("main can be deleted")
    if not (protection.get("required_conversation_resolution") or {}).get("enabled"):
        problems.append("open review conversations don't block a merge")
    return problems


def protection_body(name: str) -> dict:
    return {"required_status_checks": {"strict": False, "contexts": OWN_CHECKS[name] + shared_checks(name)},
            "enforce_admins": False,
            "required_pull_request_reviews": {"dismiss_stale_reviews": False, "require_code_owner_reviews": True,
                                              "required_approving_review_count": 2},
            "restrictions": None, "required_conversation_resolution": True,
            "allow_force_pushes": False, "allow_deletions": False}


def check(name: str, apply: bool) -> list[str]:
    repo = gh_json(f"repos/{ORG}/{name}")
    report = []
    wrong = settings_diff(repo)
    report += [f"setting {k} should be {v}" for k, v in wrong.items()]
    sec = security_diff(repo)
    if repo.get("private") and "dependabot_security_updates" in sec:
        # Private repos on our plan don't report it in security_and_analysis; its own endpoint does.
        fixes = gh_json(f"repos/{ORG}/{name}/automated-security-fixes", ok_missing=True) or {}
        if fixes.get("enabled"):
            del sec["dependabot_security_updates"]
    report += [f"security {k} is off" for k in sec]
    teams = {t["slug"]: t["permission"] for t in gh_json(f"repos/{ORG}/{name}/teams")}
    wanted_teams = ["ekido"] + ([TEAM_OF[name]] if name in TEAM_OF else [])
    missing_teams = [t for t in wanted_teams if teams.get(t) not in ("push", "maintain", "admin")]
    report += [f"team {t} can't write" for t in missing_teams]
    protection = gh_json(f"repos/{ORG}/{name}/branches/main/protection", ok_missing=True) if name in OWN_CHECKS else None
    rules = protection_diff(name, protection)
    report += rules
    if name in OWN_CHECKS:
        for path in files_for(name):
            if gh_json(f"repos/{ORG}/{name}/contents/{path}", ok_missing=True) is None:
                report.append(f"file missing: {path} (add it by pull request)")
    if apply:
        args = [arg for k, v in wrong.items() for arg in (("-F" if isinstance(v, bool) else "-f"), f"{k}={str(v).lower() if isinstance(v, bool) else v}")]
        if args:
            gh_json("-X", "PATCH", f"repos/{ORG}/{name}", *args)
        if any(k != "dependabot_security_updates" for k in sec):
            body = json.dumps({"security_and_analysis": {k: {"status": "enabled"} for k in sec if k != "dependabot_security_updates"}})
            subprocess.run(["gh", "api", "-X", "PATCH", f"repos/{ORG}/{name}", "--input", "-"], input=body, text=True,
                           check=True, capture_output=True)
        if "dependabot_security_updates" in sec:
            gh_json("-X", "PUT", f"repos/{ORG}/{name}/vulnerability-alerts")
            gh_json("-X", "PUT", f"repos/{ORG}/{name}/automated-security-fixes")
        for team in missing_teams:
            gh_json("-X", "PUT", f"orgs/{ORG}/teams/{team}/repos/{ORG}/{name}", "-f", "permission=push")
        if rules:
            subprocess.run(["gh", "api", "-X", "PUT", f"repos/{ORG}/{name}/branches/main/protection", "--input", "-"],
                           input=json.dumps(protection_body(name)), text=True, check=True, capture_output=True)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", nargs="?")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.repo) == args.all:
        parser.error("name one repo or use --all")
    names = [args.repo] if args.repo else sorted(r["name"] for r in gh_json(f"orgs/{ORG}/repos?per_page=100") if not r.get("archived"))
    differs = 0
    for name in names:
        report = check(name, args.apply)
        differs += bool(report)
        print(f"{name}: {'as it should be' if not report else ''}")
        for line in report:
            print(f"  - {line}")
    if args.apply:
        print("\nSettings, security, teams and branch rules were set where they differed. Files are only reported.")
    return 1 if differs and not args.apply else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.CalledProcessError) as error:
        print(f"setup_repo: {error}", file=sys.stderr)
        sys.exit(2)
