#!/usr/bin/env python3
"""Host the newest language model that passed its check (ekido-internal #192). Run by ekido-autopublish.timer.

    python3 host_passed_model.py            # as root, on the server that serves models
    python3 host_passed_model.py --dry-run  # say what it would do

It asks the Coordinator for the model as a zip, the same one the customer downloads, turns it into a GGUF as the user
`ekido-llm`, and publishes it. One model at a time: once the new one answers, the one before it stops and its copy goes.
Nothing starts while a final check is running, because the checkers need the memory.

A customer who deletes their data also gets their hosted model removed. That comes first and is never held back.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

try:
    from . import publish_model
except ImportError:
    import publish_model  # type: ignore[no-redef]

log = logging.getLogger("ekido-host")

HERE = Path(__file__).resolve().parent
ROOT = Path("/var/lib/ekido-models")
CODE = Path("/opt/ekido")
LLAMA = Path("/opt/llama.cpp")
CONVERT_PACKAGES = LLAMA / "convert-packages"  # install-serving.sh puts them there, apart from the checkers' environment
MAX_ZIP = 1 << 30
CONVERT_SECONDS = 45 * 60
MIN_FREE_DISK = 6 << 30
# Free memory needed to merge each base model at full precision. A model that isn't here doesn't fit on this server.
NEEDS_MB = {"Qwen/Qwen2.5-0.5B-Instruct": 4000}
CHECKING = {"VALIDATING"}


class Coordinator:
    def __init__(self, base: str, token: str):
        self.base, self.token = base.rstrip("/"), token

    def open(self, path: str, timeout: int = 30):
        request = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.token}"} if self.token else {})
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout)

    def json(self, path: str):
        with self.open(path) as response:
            return json.load(response)

    def save_model(self, job_id: str, target: Path) -> None:
        with self.open(f"/jobs/{job_id}/model", timeout=300) as response, target.open("wb") as out:
            size = 0
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > MAX_ZIP:
                    raise ValueError("the model is larger than expected")
                out.write(chunk)


def free_memory_mb() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return 0


def convert(bundle: Path, out: Path, *, user: str = publish_model.ENGINE_USER) -> None:
    """Runs without root, without our settings and with nothing but the zip to read."""
    tag = (LLAMA / "bin" / "TAG").read_text().strip()
    subprocess.run(
        [str(CODE / "venv/bin/python"), str(HERE / "make_gguf.py"), "--bundle", str(bundle), "--out", str(out),
         "--llama-cpp", str(LLAMA / f"src-{tag}")],
        check=True, timeout=CONVERT_SECONDS, user=user, group=user, extra_groups=[], cwd=bundle.parent,
        env={"PATH": "/usr/bin:/bin", "HOME": str(bundle.parent), "TMPDIR": str(bundle.parent), "HF_HOME": str(ROOT / "huggingface"),
             "PYTHONPATH": f"{CODE}/workers/runtime:{CODE}/packages/ekido_core:{CONVERT_PACKAGES}", "OMP_NUM_THREADS": "1"})


class Host:
    def __init__(self, api, *, root: Path = ROOT, models: Path = publish_model.MODELS, registry: Path = publish_model.REGISTRY,
                 convert=convert, publish=publish_model.publish, unpublish=publish_model.unpublish, give=publish_model.give_to,
                 memory=free_memory_mb, disk=lambda path: shutil.disk_usage(path).free, mode: str = "test"):
        self.api, self.root, self.models, self.registry, self.mode = api, root, models, registry, mode
        self.convert, self.publish, self.unpublish, self.give, self.memory, self.disk = convert, publish, unpublish, give, memory, disk

    def drop(self, model_id: str) -> None:
        """Stop serving a model and remove the server's copy. The checkpoint it was made from is not touched."""
        self.unpublish(model_id)
        (self.models / f"{model_id}.gguf").unlink(missing_ok=True)

    def remove_erased(self) -> list[str]:
        removed = []
        for file in sorted(self.models.glob("*.gguf")):
            try:
                erased = self.api.json(f"/jobs/{self.job_of(file.stem)}").get("data_erased") is True
            except urllib.error.HTTPError as error:
                if error.code != 404:  # a model put here by hand may have no job
                    raise
                error.close()
                continue
            if erased:
                self.drop(file.stem)
                removed.append(file.stem)
        return removed

    def job_of(self, model_id: str) -> str:
        for end in ("", ".disabled"):
            listed = self.registry / f"{model_id}.json{end}"
            if listed.exists():
                return json.loads(listed.read_text(encoding="utf-8"))["job_id"]
        return model_id

    def next_job(self) -> tuple[str | None, str]:
        """The newest passed language model, or the reason there is nothing to do."""
        jobs = self.api.json("/jobs?limit=100")
        if any(job["state"] in CHECKING for job in jobs):
            return None, "a final check is running"
        for item in jobs:
            if item["state"] != "SETTLED":
                continue
            job_id = item["job_id"]
            if not publish_model.JOB_ID.fullmatch(job_id):
                continue
            job = self.api.json(f"/jobs/{job_id}")
            if job["spec"].get("template") != "llm-lora/v1" or job.get("data_erased") is True:
                continue
            if any((self.registry / f"{job_id}.json{end}").exists() for end in ("", ".disabled")):
                return None, "the newest model is already published, or was switched off by hand"
            if (self.root / "not-hosted" / f"{job_id}.txt").exists():
                return None, f"hosting {job_id} failed before; see {self.root / 'not-hosted'}"
            needs = NEEDS_MB.get((job["spec"].get("model") or {}).get("id"))
            if needs is None:
                return None, "the newest model is too large for this server"
            if self.memory() < needs:
                return None, f"less than {needs} MB of memory is free"
            if self.disk(self.root) < MIN_FREE_DISK:
                return None, "not enough disk space"
            return job_id, "ready"
        return None, "no passed language model"

    def host(self, job_id: str) -> None:
        cache = self.root / "huggingface"
        cache.mkdir(exist_ok=True)
        self.give(cache, publish_model.ENGINE_USER)
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self.root))
        try:
            bundle, gguf = work / "model.zip", work / "model.gguf"
            self.api.save_model(job_id, bundle)
            for path in (bundle, work):
                self.give(path, publish_model.ENGINE_USER)
            self.convert(bundle, gguf)
            self.publish(job_id, job_id, gguf, publish_model.sha256_of(gguf), self.mode)
        except Exception as exc:
            # Remembered, so a model that can't be hosted isn't tried again every two minutes.
            notes = self.root / "not-hosted"
            notes.mkdir(exist_ok=True)
            (notes / f"{job_id}.txt").write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        for listed in sorted(self.registry.glob("*.json")):
            if listed.stem != job_id:
                self.drop(listed.stem)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not (LLAMA / "bin" / "llama-server").exists() or not CONVERT_PACKAGES.is_dir():
        log.info("nothing to host: the model engine or its converter isn't installed (server/install-serving.sh)")
        return 0
    host = Host(Coordinator(os.environ.get("COORDINATOR_URL", "http://127.0.0.1:8003"), os.environ.get("API_TOKEN", "")))
    if not args.dry_run:
        for job_id in host.remove_erased():
            log.info("removed the hosted model of %s: its owner deleted the data", job_id)
    job_id, why = host.next_job()
    if job_id is None:
        log.info("nothing to host: %s", why)
        return 0
    if args.dry_run:
        log.info("would host %s", job_id)
        return 0
    host.host(job_id)
    log.info("hosting %s", job_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
