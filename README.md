<img src="https://raw.githubusercontent.com/ekido-ai/.github/main/profile/banner.svg" alt="Ekido: train on spare GPUs, pay only for what works" width="100%">

# ekido-infra

**How Ekido is set up, released, backed up and tested: server scripts, end-to-end tests and the runbook.**

[![CI](https://github.com/ekido-ai/ekido-infra/actions/workflows/ci.yml/badge.svg)](https://github.com/ekido-ai/ekido-infra/actions/workflows/ci.yml)
![Licence](https://img.shields.io/badge/licence-all%20rights%20reserved-131E29)
![Language](https://img.shields.io/badge/language-Shell%20%2F%20Python%20%2F%20YAML-FE5000)

Status: prototype running on Base Sepolia (testnet) with Razorpay test-mode payments. Live runs systemd services, not Kubernetes yet.

## What it does

- Stores `deploy.json` and `deploy.live.json`, pinning the exact commits deployed to `https://ekido.xyz`.
- Provides `server/` scripts for bootstrap, PostgreSQL, Valkey, Caddy routing, systemd units, backups, and restore drills.
- Provides `tools/promote.py` to open reviewed promotion pull requests and roll back by reverting them.
- Holds plain Kustomize manifests in `k8s/` (validated in CI, not deployed to live yet).
- Runs cross-service end-to-end fault and customer tests (`e2e/`) nightly against each repo's `main` branch.

## How it fits in Ekido

```mermaid
flowchart LR
  web[ekido-web] --> platform[ekido-platform]
  platform --> coord[ekido-coordinator]
  workers[ekido-workers] <--> coord
  coord --> contracts[ekido-contracts]
  coord --> core[ekido-core]
  inference[ekido-inference] --> platform
  platform -.-> devices[ekido-devices]
  infra[ekido-infra] -.-> coord
  style infra fill:#FE5000,stroke:#131E29,color:#FFFFFF
```

| Repository | Role |
| --- | --- |
| [ekido-core](https://github.com/ekido-ai/ekido-core) | Shared Python library, API specs, schemas, and experiment records |
| [ekido-coordinator](https://github.com/ekido-ai/ekido-coordinator) | Job scheduling, recovery, checkpoints, and settlement (Python) |
| [ekido-platform](https://github.com/ekido-ai/ekido-platform) | Accounts, teams, API keys, quotes, and test-mode payments (Python) |
| [ekido-workers](https://github.com/ekido-ai/ekido-workers) | Provider agent, training runtime, verifier, and provider kit (Python) |
| [ekido-contracts](https://github.com/ekido-ai/ekido-contracts) | Escrow, provider registry, and proof anchor contracts (Solidity) |
| [ekido-inference](https://github.com/ekido-ai/ekido-inference) | Model serving gateway (Rust) |
| [ekido-devices](https://github.com/ekido-ai/ekido-devices) | Small pieces of AI work on phones, and the Windows app; early stage (Rust, Kotlin) |
| [ekido-web](https://github.com/ekido-ai/ekido-web) | Web app and in-browser PII remover (TypeScript, Rust/Wasm) |
| [.github](https://github.com/ekido-ai/.github) | Organisation profile |

## Quick start

Check whether `deploy.live.json` matches the latest passing commits (read-only, queries GitHub):

```bash
python tools/promote.py --check
```

Render the Kubernetes overlay locally:

```bash
kustomize build k8s/overlays/live
```

## Tests

Matches `.github/workflows/ci.yml`:

```bash
for f in $(git ls-files '*.sh'); do bash -n "$f"; done
python -m compileall -q server e2e experiments tools
python -m unittest discover -s server/tests -p 'test_release_manifest.py' -v
python -m unittest discover -s server/tests -p 'test_*deploy.py' -v
```

CI also runs `test_caddy_inference_routes.py` with `CADDY_BIN`, a PostgreSQL restore drill (`server/tests/restore_drill.sh`), and `kubeconform` validation of `k8s/overlays/live`.

Run end-to-end tests with sibling repository checkouts:

```bash
python e2e/run.py --repos .. recovery encrypted customer
```

## Layout

| Path | Contents |
| --- | --- |
| `server/` | Bootstrap, database, proxy, systemd units, backups, and tests |
| `tools/` | Promotion, preflight, and wallet helper scripts |
| `k8s/` | Kustomize base and overlays (see [`k8s/README.md`](k8s/README.md)) |
| `e2e/` | End-to-end fault, recovery, encryption, and customer tests |
| `experiments/` | Cross-service demo and experiment scripts |
| `docs/` | System design, readiness, and security docs |
| `RUNBOOK.md` | Operator runbook for the live environment |

## Configuration

Live runs pinned commits from `deploy.live.json`. Merging to `main` in a service repo does not deploy it. Run `python tools/promote.py` to open a promotion pull request; reverting that pull request rolls back.

## Contributing

Open a pull request using `.github/pull_request_template.md`. The Gate workflow checks pull request reports before merge.

## Licence

All rights reserved. See [`LICENSE`](LICENSE).
