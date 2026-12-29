#!/usr/bin/env python3
"""Publishes queued GGUF model specs automatically using `publish_model.publish`.

Reads `*.json` files from `/var/lib/ekido-models/pending/` (each containing
`{"model_id", "job_id", "gguf", "sha256", "mode"}`), checks GGUF magic and
SHA-256 via `publish_model.publish`, waits for `/health`, writes the registry
manifest only on success, and moves the spec to `done/` (or `failed/`).
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from pathlib import Path

try:
    from . import publish_model
except ImportError:
    import publish_model  # type: ignore[no-redef]

log = logging.getLogger("ekido-autopublish")

QUEUE_ROOT = Path("/var/lib/ekido-models")
PENDING = QUEUE_ROOT / "pending"
DONE = QUEUE_ROOT / "done"
FAILED = QUEUE_ROOT / "failed"
ALLOWED_KEYS = frozenset({"model_id", "job_id", "gguf", "sha256", "mode"})


def _move_spec(spec_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / spec_path.name
    if target.exists():
        stem, suffix = spec_path.stem, spec_path.suffix
        n = 1
        while (dest_dir / f"{stem}.{n}{suffix}").exists():
            n += 1
        target = dest_dir / f"{stem}.{n}{suffix}"
    shutil.move(str(spec_path), str(target))


def process_one(spec_path: Path, *, done_dir: Path = DONE, failed_dir: Path = FAILED, publish_fn=publish_model.publish) -> bool:
    try:
        raw = spec_path.read_text(encoding="utf-8")
        if len(raw) > 16_384:
            raise ValueError("spec file too large")
        item = json.loads(raw)
        if not isinstance(item, dict) or not set(item).issubset(ALLOWED_KEYS):
            raise ValueError("spec must be a JSON object with allowed keys only")
        mode = item.get("mode", "test")
        if mode not in ("test", "live"):
            raise ValueError("mode must be 'test' or 'live'")
        gguf = Path(str(item["gguf"]))
        port = publish_fn(
            str(item["model_id"]),
            str(item["job_id"]),
            gguf,
            str(item["sha256"]),
            mode,
        )
        log.info("published %s on 127.0.0.1:%s (%s)", item["model_id"], port, mode)
        _move_spec(spec_path, done_dir)
        return True
    except Exception as exc:
        log.error("failed to publish %s: %s", spec_path.name, exc)
        _move_spec(spec_path, failed_dir)
        return False


def run_once(pending_dir: Path = PENDING, *, done_dir: Path = DONE, failed_dir: Path = FAILED, publish_fn=publish_model.publish) -> dict[str, int]:
    counts = {"published": 0, "failed": 0}
    if not pending_dir.is_dir():
        return counts
    for spec_path in sorted(pending_dir.glob("*.json")):
        if not spec_path.is_file() or spec_path.is_symlink():
            continue
        if process_one(spec_path, done_dir=done_dir, failed_dir=failed_dir, publish_fn=publish_fn):
            counts["published"] += 1
        else:
            counts["failed"] += 1
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pending-dir", type=Path, default=PENDING)
    parser.add_argument("--done-dir", type=Path, default=DONE)
    parser.add_argument("--failed-dir", type=Path, default=FAILED)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    counts = run_once(args.pending_dir, done_dir=args.done_dir, failed_dir=args.failed_dir)
    if counts["published"] or counts["failed"]:
        print(json.dumps(counts))
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
