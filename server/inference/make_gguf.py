#!/usr/bin/env python3
"""Turn a passed job's accepted checkpoint into a GGUF file, and publish it if asked (ekido-internal #192).

    PYTHONPATH=<ekido-workers>/runtime:<ekido_core> python3 make_gguf.py --spec spec.json --checkpoint <folder> \
        --llama-cpp /opt/llama.cpp --out model.gguf --model-id <id> --job-id <job> [--mode test|live] [--publish]

The merge is `ekido_runtime.export` from ekido-workers, the same code the runtime uses: it rebuilds the LoRA layers
from the job spec and refuses a checkpoint that belongs to another job. Without --publish this only writes the file
and prints the command that publishes it, for when the checkpoint is not on the serving server.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

PUBLISHER = Path(__file__).resolve().parent / "publish_model.py"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def drop_extra_special_tokens(model_dir: Path) -> bool:
    """transformers 5 writes this setting as a list and llama.cpp's converter stops on it. The tokens themselves stay in
    tokenizer.json. True if the file was changed."""
    config = model_dir / "tokenizer_config.json"
    settings = json.loads(config.read_text(encoding="utf-8"))
    if not isinstance(settings.get("extra_special_tokens"), list):
        return False
    del settings["extra_special_tokens"]
    config.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def publish_command(model_id: str, job_id: str, gguf: Path, digest: str, mode: str) -> list[str]:
    return ["sudo", "python3", str(PUBLISHER), "publish", "--model-id", model_id, "--job-id", job_id,
            "--gguf", str(gguf), "--sha256", digest, "--mode", mode]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--spec", required=True, type=Path, help="the job's spec, as JSON")
    parser.add_argument("--checkpoint", required=True, type=Path, help="the accepted checkpoint folder")
    parser.add_argument("--llama-cpp", type=Path, help="a llama.cpp checkout (or set EKIDO_LLAMA_CPP)")
    parser.add_argument("--out", required=True, type=Path, help="the GGUF file to write")
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--mode", choices=("test", "live"), default="test")
    parser.add_argument("--publish", action="store_true", help="also publish it on this server")
    args = parser.parse_args(argv)

    from ekido_runtime.export import find_llama_cpp, merge_checkpoint, to_gguf

    llama_cpp = find_llama_cpp(args.llama_cpp)  # first: the merge takes minutes
    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="ekido-merge-") as folder:
        merged = Path(folder) / "merged"
        merge_checkpoint(spec, args.checkpoint, merged)
        drop_extra_special_tokens(merged)
        to_gguf(merged, args.out, llama_cpp=llama_cpp)
    digest = sha256_of(args.out)
    print(f"sha256: {digest}")
    command = publish_command(args.model_id, args.job_id, args.out, digest, args.mode)
    if not args.publish:
        print("Not published. To publish it:\n  " + " ".join(command))
        return 0
    subprocess.run(command, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
