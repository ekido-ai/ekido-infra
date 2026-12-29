#!/usr/bin/env python3
"""Compare a served model's answers with the verifier's answers for the same rows (ekido-internal #192).

    EKIDO_API_KEY=... PYTHONPATH=<ekido_core> python3 check_served_answers.py --api-base https://api.ekido.xyz/sepolia \
        --model-id <id> --recipe product-descriptions --rows test.csv --verifier-answers predictions.jsonl [--limit 5]

The engine is called as a chat, but the model was trained on the recipe's plain prompts. If the chat template changes
the text, the answers get worse without any error, and it shows here as a low agreement.

The key is read from the environment, because a command line shows up in the process list. Use the site's own test
rows only: every answer is printed.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import urllib.request
from pathlib import Path


def ask(api_base: str, api_key: str, model_id: str, prompt: str, *, urlopen=urllib.request.urlopen) -> str:
    """One prompt to `POST /v1/models/{id}/predict` (ekido-inference, src/gateway.rs): a list goes in, a list comes back."""
    request = urllib.request.Request(
        f"{api_base.rstrip('/')}/v1/models/{model_id}/predict", method="POST",
        data=json.dumps({"inputs": [prompt]}).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    with urlopen(request, timeout=120) as response:
        outputs = json.load(response)["outputs"]
    if len(outputs) != 1 or not isinstance(outputs[0], str):
        raise ValueError("expected exactly one text answer")
    return outputs[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--recipe", required=True)
    parser.add_argument("--rows", required=True, type=Path, help="the recipe's test rows, as CSV")
    parser.add_argument("--verifier-answers", required=True, type=Path, help='JSONL with one {"index", "answer"} per row')
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args(argv)
    api_key = os.environ.get("EKIDO_API_KEY", "")
    if not api_key:
        parser.error("set EKIDO_API_KEY")

    from ekido_core.recipes import recipe, score

    chosen = recipe(args.recipe)
    with args.rows.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))[: args.limit]
    lines = args.verifier_answers.read_text(encoding="utf-8").splitlines()
    verifier = {item["index"]: item["answer"] for item in map(json.loads, filter(str.strip, lines))}

    served, expected = [], []
    for i, row in enumerate(rows):
        served.append(ask(args.api_base, api_key, args.model_id, chosen.prompt(row[chosen.columns[0]])))
        expected.append(verifier[i])
        print(f"--- row {i}\nserved:   {served[-1]!r}\nverifier: {expected[-1]!r}")
    print(f"\nmean {chosen.metric} agreement on {len(rows)} rows: {score(args.recipe, served, expected):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
