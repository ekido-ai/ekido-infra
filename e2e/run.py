"""Runs the end-to-end tests from the separate repos: a real coordinator, provider agents, verifiers and kills, on CPU.

    python e2e/run.py --repos <folder holding ekido-core, ekido-coordinator, ekido-workers> recovery encrypted

The tests expect one folder tree (they were written before the split into repos), so this copies the code into a temporary one. It
never touches your repos, a GPU or a public network. `customer` also needs `ekido-platform` in the same folder. `chain` and
`settlement` also need `anvil` on PATH and ekido-contracts in the same folder with `forge build` done; their chain lives in this
process and disappears with it.

One Python with everything installed is enough (see .github/workflows/e2e.yml). If your PyTorch is in another environment, start this
with that one and give the coordinator's as --server-python.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
TESTS = {"recovery": "test_e2e_recovery", "faults": "test_e2e_faults", "encrypted": "test_e2e_encrypted", "settlement": "test_e2e_settlement", "chain": "test_e2e_chain", "demo": "test_demo_signed_job", "customer": "test_e2e_customer"}
ANVIL_PORT = 18545
SKIP = shutil.ignore_patterns(".git", "__pycache__", "node_modules", ".venv")


def lay_out(repos: Path, root: Path, contracts: bool, platform: bool = False) -> None:
    parts = {"apps/coordinator": "ekido-coordinator", "packages/ekido_core": "ekido-core/packages/ekido_core", **{f"workers/{d}": f"ekido-workers/{d}" for d in ("agent", "runtime", "verifier")}}
    if contracts:
        parts["contracts/out"] = "ekido-contracts/out"
    if platform:
        parts["apps/platform"] = "ekido-platform"
    for target, source in parts.items():
        if not (repos / source).is_dir():
            sys.exit(f"{repos / source} is missing" + (": run `forge build` in ekido-contracts first" if target == "contracts/out" else ""))
        shutil.copytree(repos / source, root / target, ignore=SKIP)
    shutil.copytree(HERE / "e2e", root / "tests", ignore=SKIP)
    (root / "tests" / "__init__.py").touch()
    shutil.copytree(HERE / "experiments", root / "experiments", ignore=SKIP)


def start_anvil() -> subprocess.Popen:
    process = subprocess.Popen(["anvil", "--port", str(ANVIL_PORT), "--silent"])
    for _ in range(60):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{ANVIL_PORT}", data=b'{"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]}', headers={"Content-Type": "application/json"}), timeout=2)
            return process
        except OSError:
            time.sleep(0.5)
    process.kill()
    sys.exit("anvil didn't start")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repos", type=Path, required=True)
    parser.add_argument("--server-python", help="the Python that runs the coordinator, if not this one")
    parser.add_argument("--only", metavar="PART", help="run only the tests with this in their name")
    parser.add_argument("tests", nargs="+", choices=TESTS)
    args = parser.parse_args()
    on_chain = {"settlement", "chain"} & set(args.tests)
    needs_platform = "customer" in args.tests
    if on_chain and not shutil.which("anvil"):
        sys.exit("anvil is not on PATH; install Foundry, or leave out settlement and chain")
    if len(on_chain) == 2:
        sys.exit("settlement and chain use the same port; run them one after the other")
    if args.server_python:
        real = subprocess.Popen

        class Popen(real):
            def __init__(self, command, *rest, **options):
                if isinstance(command, list) and "uvicorn" in command:
                    command = [args.server_python, *command[1:]]
                super().__init__(command, *rest, **options)

        subprocess.Popen = Popen
    anvil = None
    root = Path(tempfile.mkdtemp(prefix="ekido-e2e-"))
    try:
        lay_out(args.repos.resolve(), root, bool(on_chain), needs_platform)
        os.chdir(root)
        extra = ("apps/platform",) if needs_platform else ()
        sys.path[:0] = [str(root), *(str(root / p) for p in ("apps/coordinator", "packages/ekido_core", "workers/agent", "workers/runtime", "workers/verifier", *extra))]
        if "chain" in on_chain:  # this test starts its own, from this path
            found = Path(shutil.which("anvil"))
            (root / ".cache/foundry").mkdir(parents=True)
            shutil.copy2(found, root / ".cache/foundry" / ("anvil.exe" if os.name == "nt" else "anvil"))
        if "settlement" in on_chain:
            anvil = start_anvil()
            os.environ["ANVIL_RPC"] = f"http://127.0.0.1:{ANVIL_PORT}"
        if args.only:
            unittest.defaultTestLoader.testNamePatterns = [f"*{args.only}*"]
        suite = unittest.defaultTestLoader.loadTestsFromNames([f"tests.{TESTS[name]}" for name in args.tests])
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    finally:
        if anvil:
            anvil.kill()
        os.chdir(HERE)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
