"""Check a served model against the verifier's answers (ekido-internal #192, item 3).

The engine is called as chat, but the model was trained on the recipe's plain
prompts. This script sends a few test rows to the hosted model and compares each
served answer with the verifier-side answer for the same row (a plain-prompt
generation saved earlier, e.g. an experiments/results predictions file), so a
chat-template mismatch shows up as a score gap instead of a silent quality loss.

Usage:
  python3 check_served_answers.py --api-base https://staging.ekido.xyz \
      --api-key <key from Settings, Run models> --model-id <id> \
      --recipe product-descriptions --rows test.csv \
      --verifier-answers predictions.jsonl [--limit 5]

Endpoint contract (to confirm on staging; the inference service is not in the
public clones): POST {api-base}/v1/models/{model-id}/predict with header
"Authorization: Bearer <api-key>" and a JSON body {"prompt": "..."}; the answer
is read from the JSON field named by --answer-field (default "answer", falling
back to the raw body). Every raw response is printed, so a different contract is
visible at once and the flags adapt without code changes.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # ekido_core is expected on PYTHONPATH


def ask(api_base: str, api_key: str, model_id: str, prompt: str, prompt_field: str, answer_field: str) -> str:
    body = json.dumps({prompt_field: prompt}).encode("utf-8")
    request = urllib.request.Request(
        f"{api_base.rstrip('/')}/v1/models/{model_id}/predict",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read().decode("utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, dict) and answer_field in data:
        return str(data[answer_field])
    return raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--recipe", required=True)
    parser.add_argument("--rows", required=True, type=Path, help="the recipe's test CSV")
    parser.add_argument("--verifier-answers", required=True, type=Path,
                        help="JSONL with one {\"index\", \"answer\"} per row, from the plain-prompt generation")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--prompt-field", default="inputs")
    parser.add_argument("--answer-field", default="outputs")
    args = parser.parse_args()

    from ekido_core.recipes import recipe, score

    r = recipe(args.recipe)
    with args.rows.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))[: args.limit]
    verifier = {}
    for line in args.verifier_answers.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            verifier[item["index"]] = item["answer"]

    served, expected = [], []
    for i, row in enumerate(rows):
        prompt = r.prompt(row[r.columns[0]])
        answer = ask(args.api_base, args.api_key, args.model_id, prompt, args.prompt_field, args.answer_field)
        served.append(answer)
        expected.append(verifier[i])
        print(f"--- row {i}\nserved:   {answer!r}\nverifier: {verifier[i]!r}")
    agreement = score(args.recipe, served, expected)
    print(f"\nmean {r.metric} agreement (served vs verifier) on {len(rows)} rows: {agreement:.3f}")
    print("a low agreement with good verifier scores means the chat path is changing the answers; "
          "investigate the engine's prompt handling before trusting the hosted model.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
