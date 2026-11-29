# Issue #192 — serving made repeatable: draft package


Drafted 2026-11-29 by reading ekido-infra's RUNBOOK ("Publishing a finished model
(serving)") and the existing pieces. Nothing here has run on staging yet.


## What already exists in ekido-infra (found, not invented)


- `server/inference/publish_model.py` — publish/unpublish/list; starts one
  `ekido-engine@<id>` per model on a loopback port, writes the manifest the
  Platform reads, refuses a GGUF whose SHA-256 differs from the given one.
- `server/systemd/ekido-engine@.service` — the engine unit (user `ekido-llm`,
  `/opt/llama.cpp/bin/llama-server`, MemoryMax 3G, loopback only).
- `server/assistant/assistant-engine.sh` — builds llama-server from the pinned
  llama.cpp tag; downloads/converts assistant models.
- RUNBOOK's manual one-time steps (unit install, engine build, `ekido-llm`
  user, Platform `INFERENCE_MODELS_ROOT` + `INFERENCE_INTERNAL_TOKEN`,
  `/etc/ekido/inference.env`) — "not done yet on staging or live".


## Drafts in this folder


1. `install-serving.sh` — item 1: the RUNBOOK's one-time steps as one
   idempotent root script (build, user, unit, env file with a generated
   32-byte token that is never printed, models root). Placement: ekido-infra
   repo root or `server/`. The Platform-side env values are printed as a
   reminder, not edited (different service's env).
2. `make_gguf.py` — item 2: accepted checkpoint → merged HF weights (peft
   merge_and_unload, the same result the runtime's export produces) →
   llama.cpp `convert_hf_to_gguf.py --outtype f16` → sha256 →
   `publish_model.py publish`. `--no-publish` stops after the GGUF for the
   copy-to-the-serving-host case.
3. `check_served_answers.py` — item 3: sends test rows to
   `/v1/models/{id}/predict` with the customer's API key and compares each
   served answer with the verifier-side plain-prompt answer (ROUGE-L
   agreement via ekido_core.recipes), printing every raw answer.


## Blocked / to confirm


- **Staging run of everything**: no staging server access from here (that's
  the operator's side). The done-criterion — a passed staging job answering
  through `/v1/models/{id}/predict` with the raw output in the PR — needs a
  passed job on staging plus shell access there.
- **Predict endpoint contract**: the inference service is not in the public
  clones, so the request/response field names in `check_served_answers.py`
  are the issue's stated route plus flags (`--prompt-field`,
  `--answer-field`); confirm against the service on staging and fix the
  defaults.
- **A passed job to publish**: depends on the verifier capacity work
  (internal #189) — the live check is the current bottleneck.


## Notes from the live setup (29 Nov)

- Converting a checkpoint: remove `extra_special_tokens` from `tokenizer_config.json` first (transformers 5 writes it as a list; the converter expects a mapping).
- The served model was trained on plain prompts, so the chat template must pass the text through unchanged; otherwise the engine wraps the prompt and the answers drift.
- Capacity on the 8 GB live box: the assistant plus two served models did not fit — a verifier was OOM-killed and 3 GB of swap was added. Serve one model at a time there.
