"""Promote to live: write deploy.live.json from the newest commit of every repo whose checks passed.

    python tools/promote.py            # deploy.json's branches and tags -> deploy.live.json, with a summary
    python tools/promote.py --check    # exit 1 if live's file differs from them (nothing is written)
    python tools/promote.py --allow-unpaired   # release even though a linked pull request is missing (say why in the PR)

The server runs the exact commits listed in deploy.live.json (see ekido-release.sh), and nothing else. This tool asks
GitHub for the newest commit of every branch or tag in deploy.json, refuses if any check listed there has not passed on
that commit, and pins them, keeping each repo's checks and file map. The change goes through a pull request that Piyush
reviews (CODEOWNERS), so "live changes" always means "Piyush said haan", with the list of what moves in the pull
request. It prints a GitHub compare link for every repo that moves.

Linked pull requests: a change that needs a pull request in another repo says so in its description with a line
"Goes with ekido-ai/<repo>#<number>". Before anything is written, every pull request merged into a moving repo is read,
and the release is refused while a pull request it names is not merged, or is merged but not yet in the commit live
would run for that repo. So the two halves of one change always go live together.

Everything it reads is public. GITHUB_TOKEN is used when it is set, only to raise GitHub's rate limit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.github.com"
SHA = re.compile(r"^[0-9a-f]{40}$")


def github(path: str) -> dict:
    headers = {"User-Agent": "ekido-promote", "Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    with urllib.request.urlopen(urllib.request.Request(API + path, headers=headers), timeout=30) as response:
        return json.loads(response.read())


def not_passed(entry: dict, runs: list[dict]) -> list[str]:
    """The checks in deploy.json that did not succeed on this commit. A check that never ran counts as not passed."""
    problems = []
    for name in entry["checks"]:
        results = [run.get("conclusion") or run.get("status") for run in runs if run.get("name") == name]
        if not results or any(result != "success" for result in results):
            problems.append(f"{entry['repo']}: {name} is {', '.join(map(str, results)) or 'missing'}")
    return problems


def newest(deploy: dict, get=github) -> dict[str, str]:
    """Each repo's newest commit, or ValueError naming every check that has not passed."""
    commits, problems = {}, []
    for entry in deploy["repos"]:
        # The full refs/ form: GitHub finds "heads/main" without it, but not "tags/v0.4.7".
        sha = get(f"/repos/{entry['repo']}/commits/refs/{entry['ref']}").get("sha")
        if not isinstance(sha, str) or not SHA.match(sha):
            raise ValueError(f"GitHub gave no commit for {entry['repo']} {entry['ref']}")
        commits[entry["repo"]] = sha
        if entry["checks"]:
            problems += not_passed(entry, get(f"/repos/{entry['repo']}/commits/{sha}/check-runs?per_page=100")["check_runs"])
    if problems:
        raise ValueError("not ready for live:\n  " + "\n  ".join(problems))
    return commits


LINK = re.compile(r"goes\s+with\s+(ekido-ai/[A-Za-z0-9_.-]+)#(\d+)", re.I)


def links(body: str | None) -> list[tuple[str, int]]:
    """The pull requests a description says it goes with, as (repo, number), without duplicates, in order."""
    found = []
    for repo, number in LINK.findall(body or ""):
        if (repo, int(number)) not in found:
            found.append((repo, int(number)))
    return found


def unpaired(old: dict | None, new: dict, get=github) -> list[str]:
    """Every linked pull request that would be missing from live after this promotion, in plain words."""
    before = {e["repo"]: e["ref"] for e in (old or {}).get("repos", [])}
    after = {e["repo"]: e["ref"] for e in new["repos"]}
    problems, seen = [], set()
    for repo, sha in after.items():
        was = before.get(repo)
        if not was or was == sha or not SHA.match(was):
            continue
        for commit in get(f"/repos/{repo}/compare/{was}...{sha}").get("commits", []):
            for pr in get(f"/repos/{repo}/commits/{commit['sha']}/pulls"):
                if pr.get("number") is None or (repo, pr["number"]) in seen:
                    continue
                seen.add((repo, pr["number"]))
                for other, number in links(pr.get("body")):
                    problem = _missing(other, number, after, get)
                    if problem:
                        problems.append(f"{repo}#{pr['number']} goes with {other}#{number}, which {problem}")
    return problems


def _missing(repo: str, number: int, after: dict[str, str], get) -> str | None:
    partner = get(f"/repos/{repo}/pulls/{number}")
    if not partner.get("merged_at"):
        return "is not merged"
    live_sha, merged = after.get(repo), partner.get("merge_commit_sha")
    if live_sha is None:  # a repo live doesn't run (docs, models): merged is enough
        return None
    status = get(f"/repos/{repo}/compare/{merged}...{live_sha}").get("status")
    return None if status in ("ahead", "identical") else f"is merged but not in the commit live would run ({live_sha[:7]})"


def build_live_manifest(deploy: dict, commits: dict[str, str]) -> dict:
    """deploy.json's repos, each pinned to its commit."""
    live = {"_about": ("What live runs: exact commits, moved only by a reviewed promotion (tools/promote.py). "
                       "Same checks and file map as deploy.json."),
            "repos": []}
    for entry in deploy["repos"]:
        sha = commits.get(entry["repo"])
        if not isinstance(sha, str) or not SHA.match(sha):
            raise ValueError(f"no commit for {entry['repo']}")
        live["repos"].append({**entry, "ref": sha})
    return live


def summary(old: dict | None, new: dict) -> list[str]:
    before = {e["repo"]: e["ref"] for e in (old or {}).get("repos", [])}
    lines = []
    for entry in new["repos"]:
        repo, sha = entry["repo"], entry["ref"]
        was = before.get(repo)
        if was == sha:
            lines.append(f"  {repo}: unchanged ({sha[:7]})")
        elif was and SHA.match(was):
            lines.append(f"  {repo}: {was[:7]} -> {sha[:7]}  https://github.com/{repo}/compare/{was[:12]}...{sha[:12]}")
        else:
            lines.append(f"  {repo}: new at {sha[:7]}")
    return lines


OVERLAY = ROOT / "k8s" / "overlays" / "live" / "kustomization.yaml"
IMAGE_OF = {"ekido-coordinator": "ekido-coordinator", "ekido-platform": "ekido-platform", "ekido-inference": "ekido-inference",
            "ekido-web": "ekido-web", "ekido-workers": "ekido-verifier"}


def pin_images(text: str, live: dict) -> str:
    """The Kubernetes overlay with every image at the commit live runs. An image missing from the overlay is an error."""
    for entry in live["repos"]:
        image = IMAGE_OF.get(entry["repo"].split("/")[1])
        if image is None:
            continue
        text, found = re.subn(rf"(name: ghcr\.io/ekido-ai/{image}\n\s+newTag: )[0-9a-f]{{40}}", rf"\g<1>{entry['ref']}", text)
        if found != 1:
            raise ValueError(f"{OVERLAY.name} has {found} tags for {image}, expected 1")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--allow-unpaired", action="store_true", help="release even though a linked pull request is missing")
    args = parser.parse_args(argv)
    deploy = json.loads((ROOT / "deploy.json").read_text(encoding="utf-8"))
    path = ROOT / "deploy.live.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    new = build_live_manifest(deploy, newest(deploy))
    same = old is not None and [(e["repo"], e["ref"]) for e in old["repos"]] == [(e["repo"], e["ref"]) for e in new["repos"]]
    print("Live already has the newest commits:" if same else "Live would move to:")
    print("\n".join(summary(old, new)))
    if args.check:
        return 0 if same else 1
    if same:
        print("Nothing to promote.")
        return 0
    missing = unpaired(old, new)
    if missing:
        print("\nLinked pull requests that would be missing from live:\n  " + "\n  ".join(missing))
        if not args.allow_unpaired:
            print("Merge them first, or run again with --allow-unpaired and say why in the release pull request.")
            return 3
    path.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    OVERLAY.write_text(pin_images(OVERLAY.read_text(encoding="utf-8"), new), encoding="utf-8", newline="\n")
    print(f"\nWrote {path.name} and the image tags of k8s/overlays/live. Open a pull request with both; Piyush's approval is the 'haan'.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print(f"promote: {error}", file=sys.stderr)
        sys.exit(2)
