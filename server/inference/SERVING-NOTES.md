# Serving a finished model

`llama-server` was built and set up on the live server on 29 December. No customer's model is published there yet. The RUNBOOK section "Publishing a finished model" has the full steps.

1. `server/install-serving.sh`, once per server: builds llama-server, adds the `ekido-llm` user and the engine unit, and writes the settings of the Inference service and the Platform. Safe to run again: it only adds what is missing.
`host_passed_model.py` does steps 2 and 3 by itself for the newest passed model.

2. `make_gguf.py`, per model: merges the accepted checkpoint with ekido-workers' own export code and converts it to GGUF. It runs where the checkpoint is.
3. `publish_model.py publish`, per model: checks the hash, starts the engine and lists the model only once it answers.
4. `check_served_answers.py`, per model: compares served answers with the verifier's answers for the same rows.

## Learned on 29 November, on the first server

- transformers 5 writes `extra_special_tokens` as a list and the converter stops on it. `make_gguf.py` removes it.
- The model is trained on plain prompts, so the chat template must pass the text through unchanged. `make_gguf.py` sets that template.
- With 8 GB of memory, the assistant and two served models did not fit: a verifier was stopped for lack of memory. Serve one model at a time there.
