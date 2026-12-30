"""Move every repo to a new ekido-core tag at once: one pull request per repo, each naming the others.

    python tools/bump_core.py v0.4.8             # show what would change, write nothing
    python tools/bump_core.py v0.4.8 --apply     # branch, commit, push and open the pull requests

The services install ekido-core from a pinned tag in their CI, their Dockerfile and their README, and live takes it from
deploy.json here. Changing them by hand, repo by repo, is where one gets forgotten. This finds every pin of the old tag on
a line that names ekido-core, changes only those, and opens the pull requests with a "Goes with" line for each other one,
so tools/promote.py releases them together.

It uses the gh command line and its own login. No token is stored or read here.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORG = "ekido-ai"
TAG = re.compile(r"\bv\d+\.\d+\.\d+\b")
NAMES_CORE = re.compile(r"ekido[-_]core|ekido_core", re.I)
SERVICES = ("ekido-coordinator", "ekido-platform", "ekido-workers", "ekido-devices")
FILES = ("Dockerfile", ".github/workflows/ci.yml", "README.md")


def bump_text(text: str, old: str, new: str, old_commit: str | None = None, new_commit: str | None = None) -> tuple[str, int]:
    """Replace the old tag with the new one on lines that name ekido-core, and the old tag's commit with the new one's
    wherever it appears (the Dockerfiles check the commit a tag points to). Returns the text and the count of lines."""
    count, lines = 0, []
    for line in text.splitlines(keepends=True):
        changed = line
        if NAMES_CORE.search(changed) and old in TAG.findall(changed):
            changed = re.sub(rf"\b{re.escape(old)}\b", new, changed)
        if old_commit and new_commit and old_commit in changed:
            changed = changed.replace(old_commit, new_commit)
        count += changed != line
        lines.append(changed)
    return "".join(lines), count


def bump_deploy(text: str, old: str, new: str) -> tuple[str, int]:
    """deploy.json's ref for core, changed in place so the rest of the file keeps its layout."""
    pattern = re.compile(rf'("repo":\s*"{ORG}/ekido-core",\s*"ref":\s*"tags/){re.escape(old)}(")')
    return pattern.subn(rf"\g<1>{new}\g<2>", text)


def tag_commit(tag: str) -> str:
    """The commit a tag points to, through an annotated tag object if there is one."""
    kind, sha = gh("api", f"repos/{ORG}/ekido-core/git/ref/tags/{tag}", "-q", '.object.type+" "+.object.sha').split()
    while kind == "tag":
        kind, sha = gh("api", f"repos/{ORG}/ekido-core/git/tags/{sha}", "-q", '.object.type+" "+.object.sha').split()
    return sha


def current_tag() -> str:
    for entry in json.loads((ROOT / "deploy.json").read_text(encoding="utf-8"))["repos"]:
        if entry["repo"] == f"{ORG}/ekido-core":
            return entry["ref"].removeprefix("tags/")
    raise SystemExit("deploy.json has no ekido-core entry")


def gh(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["gh", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def body(old: str, new: str, others: list[str]) -> str:
    goes = "\n".join(f"Goes with {o}" for o in others) or "No other pull request."
    return f"""## What changed (ticket)
ekido-core moves from {old} to {new} here, as in every other service at the same time.

{goes}

## Tests
CI of this repo runs against {new}.

## Debugging notes
None.

## Measurements
None.

## AI review
Only lines that name ekido-core changed (tools/bump_core.py in ekido-infra).

## Screenshots
None: no visible change.

## What I didn't run
Nothing beyond CI.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("new", help="the new ekido-core tag, e.g. v0.4.8")
    parser.add_argument("--old", help="default: the tag in deploy.json")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    old, new = args.old or current_tag(), args.new
    if not TAG.fullmatch(new) or new == old:
        raise SystemExit(f"{new!r} is not a new tag like v0.4.8 (live has {old})")
    old_commit, new_commit = tag_commit(old), tag_commit(new)  # fails loudly if a tag doesn't exist
    print(f"ekido-core {old} = {old_commit[:7]}, {new} = {new_commit[:7]}")
    branch = f"chore/core-{new}"
    plans: list[tuple[str, Path]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for repo in SERVICES:
            folder = Path(tmp) / repo
            git(Path(tmp), "clone", "-q", "--depth", "1", f"https://github.com/{ORG}/{repo}.git", repo)
            changed = 0
            for name in FILES:
                path = folder / name
                if path.exists():
                    text, n = bump_text(path.read_text(encoding="utf-8"), old, new, old_commit, new_commit)
                    if n:
                        path.write_text(text, encoding="utf-8", newline="")
                        changed += n
                        print(f"{repo}/{name}: {n} line(s)")
            if changed:
                plans.append((repo, folder))
        deploy = ROOT / "deploy.json"
        text, n = bump_deploy(deploy.read_text(encoding="utf-8"), old, new)
        print(f"ekido-infra/deploy.json: {n} ref(s)")
        if not args.apply:
            print("\nNothing written. Run again with --apply to open the pull requests.")
            return 0
        repos = [r for r, _ in plans] + ["ekido-infra"]
        numbers: dict[str, str] = {}
        for repo, folder in plans:
            git(folder, "checkout", "-q", "-b", branch)
            git(folder, "commit", "-qam", f"chore: move to ekido-core {new}")
            git(folder, "push", "-q", "-u", "origin", branch)
            url = gh("pr", "create", "-R", f"{ORG}/{repo}", "--head", branch, "--title", f"chore: move to ekido-core {new}",
                     "--body", body(old, new, []), cwd=folder).strip()
            numbers[repo] = url.rsplit("/", 1)[-1]
            print(url)
        if n:
            deploy.write_text(text, encoding="utf-8", newline="\n")
            print(f"deploy.json changed here: commit it on a branch and open its pull request (it goes with {', '.join(numbers)}).")
        # Now that every number is known, each description names all the others.
        for repo in numbers:
            others = [f"{ORG}/{r}#{numbers[r]}" for r in numbers if r != repo]
            gh("pr", "edit", numbers[repo], "-R", f"{ORG}/{repo}", "--body", body(old, new, others))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        print(f"bump_core: {' '.join(map(str, error.cmd[:3]))} failed: {(error.stderr or '').strip()[:300]}", file=sys.stderr)
        sys.exit(2)
