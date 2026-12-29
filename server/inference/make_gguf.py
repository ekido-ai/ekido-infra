#!/usr/bin/env python3
"""Turn a passed job's accepted checkpoint into a GGUF file, and publish it if asked (ekido-internal #192).

    PYTHONPATH=<ekido-workers>/runtime:<ekido_core> python3 make_gguf.py --spec spec.json --checkpoint <folder> \
        --llama-cpp /opt/llama.cpp --out model.gguf --model-id <id> --job-id <job> [--mode test|live] [--publish]

The merge is `ekido_runtime.export` from ekido-workers, the same code the runtime uses: it rebuilds the LoRA layers
from the job spec and refuses a checkpoint that belongs to another job. Without --publish this only writes the file
and prints the command that publishes it, for when the checkpoint is not on the serving server.

With --bundle it starts from the zip a customer downloads instead (weights, manifest and workload), and only writes the
file. host_passed_model.py uses that.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import zipfile
from pathlib import Path

PUBLISHER = Path(__file__).resolve().parent / "publish_model.py"
# The model was trained on plain prompts. The engine is called as a chat, so its template must add nothing.
PLAIN_TEMPLATE = "{% for message in messages %}{{ message['content'] }}{% endfor %}"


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


def use_plain_template(model_dir: Path) -> None:
    (model_dir / "chat_template.jinja").unlink(missing_ok=True)  # transformers 5 keeps it here, and it would win
    config = model_dir / "tokenizer_config.json"
    settings = json.loads(config.read_text(encoding="utf-8"))
    settings["chat_template"] = PLAIN_TEMPLATE
    config.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def open_bundle(bundle: Path) -> tuple[dict, bytes]:
    """The job spec and the weights, only if the weights are the ones the manifest names."""
    with zipfile.ZipFile(bundle) as archive:
        spec, manifest = json.loads(archive.read("workload.json")), json.loads(archive.read("manifest.json"))
        weights = archive.read("trainable.safetensors")
    entry = manifest["files"]["trainable.safetensors"]
    if hashlib.sha256(weights).hexdigest() != entry.get("plaintext_sha256", entry["sha256"]):
        raise ValueError("the weights in the zip are not the ones in its manifest")
    return spec, weights


def merge_bundle(bundle: Path, out: Path) -> None:
    """Like `merge_checkpoint`, without the optimizer file, which the zip leaves out."""
    import torch
    from ekido_runtime.llm import load_model, load_tokenizer
    from ekido_runtime.train import _trainable, apply_lora
    from safetensors.torch import load

    spec, data = open_bundle(bundle)
    weights = load(data)
    model = apply_lora(load_model(spec["model"]["id"], spec["model"]["revision"]), spec)
    named = _trainable(model)
    if {k: tuple(v.shape) for k, v in named.items()} != {k: tuple(v.shape) for k, v in weights.items()}:
        raise ValueError("the weights don't fit the job's model")
    if not all(torch.isfinite(w).all() for w in weights.values()):
        raise ValueError("the weights hold NaN or infinite numbers")
    with torch.no_grad():
        for name, param in named.items():
            param.copy_(weights[name].to(param.dtype))
    model.merge_and_unload().save_pretrained(out, safe_serialization=True)
    load_tokenizer(spec["model"]["id"], spec["model"]["revision"]).save_pretrained(out)


def publish_command(model_id: str, job_id: str, gguf: Path, digest: str, mode: str) -> list[str]:
    return ["sudo", "python3", str(PUBLISHER), "publish", "--model-id", model_id, "--job-id", job_id,
            "--gguf", str(gguf), "--sha256", digest, "--mode", mode]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bundle", type=Path, help="the zip a customer downloads, instead of --spec and --checkpoint")
    parser.add_argument("--spec", type=Path, help="the job's spec, as JSON")
    parser.add_argument("--checkpoint", type=Path, help="the accepted checkpoint folder")
    parser.add_argument("--llama-cpp", type=Path, help="a llama.cpp checkout (or set EKIDO_LLAMA_CPP)")
    parser.add_argument("--out", required=True, type=Path, help="the GGUF file to write")
    parser.add_argument("--model-id")
    parser.add_argument("--job-id")
    parser.add_argument("--mode", choices=("test", "live"), default="test")
    parser.add_argument("--publish", action="store_true", help="also publish it on this server")
    args = parser.parse_args(argv)
    if not args.bundle and not all((args.spec, args.checkpoint, args.model_id, args.job_id)):
        parser.error("give --bundle, or --spec, --checkpoint, --model-id and --job-id")
    if args.bundle and args.publish:
        parser.error("--bundle only writes the file")

    from ekido_runtime.export import find_llama_cpp, merge_checkpoint, to_gguf

    llama_cpp = find_llama_cpp(args.llama_cpp)  # first: the merge takes minutes
    with tempfile.TemporaryDirectory(prefix="ekido-merge-") as folder:
        merged = Path(folder) / "merged"
        if args.bundle:
            merge_bundle(args.bundle, merged)
        else:
            merge_checkpoint(json.loads(args.spec.read_text(encoding="utf-8")), args.checkpoint, merged)
        drop_extra_special_tokens(merged)
        use_plain_template(merged)
        to_gguf(merged, args.out, llama_cpp=llama_cpp)
    digest = sha256_of(args.out)
    print(f"sha256: {digest}")
    if args.bundle:
        return 0
    command = publish_command(args.model_id, args.job_id, args.out, digest, args.mode)
    if not args.publish:
        print("Not published. To publish it:\n  " + " ".join(command))
        return 0
    subprocess.run(command, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
