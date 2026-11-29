"""Turn a passed job's accepted weights into a published GGUF (ekido-internal #192, item 2).

Pipeline:
  1. Load the job's pinned base model and apply the accepted LoRA checkpoint
     (the run's trainable.safetensors), merge the adapter into the base weights.
  2. Save the merged model as a Hugging Face folder.
  3. Convert to GGUF with llama.cpp's convert_hf_to_gguf.py (--outtype f16).
  4. SHA-256 the GGUF and hand it to ekido-infra's publish_model.py, which starts
     the ekido-engine@<model-id> unit and refuses a hash mismatch.

The merge follows the runtime's own export approach (ekido_runtime.export applies
the checkpoint's trainable weights onto the base). This script runs where the
checkpoint is (a GPU box or the provider that trained the job); publishing runs
where publish_model.py lives (the serving host) — use --no-publish to only build
the GGUF, then copy it over.

Usage:
  python3 make_gguf.py --checkpoint <run>/attempt_1/checkpoints/final \
      --base Qwen/Qwen2.5-0.5B-Instruct --revision <pinned sha> \
      --llama-cpp /opt/llama.cpp --out model.gguf \
      --model-id <id> --job-id <job> [--mode test|live] [--no-publish] \
      [--publish-script /path/to/server/inference/publish_model.py]
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def merge(checkpoint: Path, base_id: str, revision: str, out_dir: Path) -> None:
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    base = AutoModelForCausalLM.from_pretrained(base_id, revision=revision, torch_dtype=torch.float32)
    model = PeftModel.from_pretrained(base, checkpoint)
    merged = model.merge_and_unload()
    merged.save_pretrained(out_dir)
    AutoTokenizer.from_pretrained(base_id, revision=revision).save_pretrained(out_dir)
    print(f"merged weights written to {out_dir}")


def convert(merged_dir: Path, llama_cpp: Path, out: Path) -> None:
    converter = llama_cpp / "convert_hf_to_gguf.py"
    if not converter.exists():
        raise SystemExit(f"llama.cpp converter not found: {converter}")
    subprocess.run(
        [sys.executable, str(converter), str(merged_dir), "--outtype", "f16", "--outfile", str(out)],
        check=True,
    )
    print(f"GGUF written to {out} ({out.stat().st_size} bytes)")


def publish(publish_script: Path, model_id: str, job_id: str, gguf: Path, sha256: str, mode: str) -> None:
    subprocess.run(
        ["sudo", "python3", str(publish_script), "publish", "--model-id", model_id,
         "--job-id", job_id, "--gguf", str(gguf), "--sha256", sha256, "--mode", mode],
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--checkpoint", required=True, type=Path, help="the accepted checkpoint folder (holds the adapter weights)")
    parser.add_argument("--base", required=True, help="the job spec's pinned base model id")
    parser.add_argument("--revision", required=True, help="the job spec's pinned base revision (commit sha)")
    parser.add_argument("--llama-cpp", required=True, type=Path, help="llama.cpp checkout/build folder")
    parser.add_argument("--out", required=True, type=Path, help="GGUF output path")
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--mode", choices=("test", "live"), default="test")
    parser.add_argument("--publish-script", type=Path, default=Path("server/inference/publish_model.py"))
    parser.add_argument("--no-publish", action="store_true", help="build + hash the GGUF, do not publish")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="ekido-merge-") as tmp:
        merged_dir = Path(tmp) / "merged"
        merge(args.checkpoint, args.base, args.revision, merged_dir)
        convert(merged_dir, args.llama_cpp, args.out)
    digest = sha256_of(args.out)
    print(f"sha256: {digest}")
    if args.no_publish:
        print("not publishing (--no-publish). Publish with:")
        print(f"  sudo python3 {args.publish_script} publish --model-id {args.model_id} "
              f"--job-id {args.job_id} --gguf {args.out} --sha256 {digest} --mode {args.mode}")
        return 0
    publish(args.publish_script, args.model_id, args.job_id, args.out, digest, args.mode)
    print(f"published model {args.model_id} (job {args.job_id}, mode {args.mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
