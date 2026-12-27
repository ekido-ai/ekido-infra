# ekido-infra

## What it is

Server setup, deploy automation, backups, monitoring, end-to-end tests, Kubernetes manifests, and the operator runbook for Ekido's hosted Base Sepolia test network (`https://ekido.xyz`).

- `server/`: bootstrap, restore, Postgres, Valkey, Caddyfile, systemd units, AWS setup (`server/aws/`), ops scripts (`server/ops/`), assistant engines (`server/assistant/`), model publisher (`server/inference/`), and Python pins (`server/requirements.txt`).
- `deploy.json` and `deploy.live.json`: the branches/tags allowed to promote and the exact commits live runs.
- `tools/`: `promote.py`, preflight checks, test runners, and wallet helpers.
- `k8s/`: plain Kustomize manifests for Kubernetes (not used on live yet).
- `e2e/` and `experiments/`: cross-service tests and experiment scripts.

## How it fits with the other repos

`deploy.live.json` maps every service repo into the server layout under `/opt/ekido`:

- [ekido-core](https://github.com/ekido-ai/ekido-core) (`v0.4.7`): shared library, API contract, design docs, and evidence.
- [ekido-coordinator](https://github.com/ekido-ai/ekido-coordinator) (Python, port 8003): scheduling, recovery, checkpoints, settlement.
- [ekido-platform](https://github.com/ekido-ai/ekido-platform) (Python, port 8010): accounts, teams, API keys, quotes, Razorpay test-mode payments.
- [ekido-inference](https://github.com/ekido-ai/ekido-inference) (Rust, port 8020): model serving gateway.
- [ekido-workers](https://github.com/ekido-ai/ekido-workers) (Python): agent, training runtime, verifier, provider kit.
- [ekido-web](https://github.com/ekido-ai/ekido-web) (Next.js, port 3101): web app.
- [ekido-contracts](https://github.com/ekido-ai/ekido-contracts) (Solidity): Base Sepolia escrow and registry contracts.

## How to run it on your own computer

Check whether `deploy.live.json` matches the latest green commits (read-only, queries GitHub):

```bash
python tools/promote.py --check
```

Render the Kubernetes overlay locally:

```bash
kubectl kustomize k8s/overlays/live
```

`docker-compose.yml` starts a local Postgres 17 container on `127.0.0.1:5433` (it still uses the earlier `gpuchain` project name on purpose).

## How to test it

Matches `.github/workflows/ci.yml`:

```bash
for f in $(git ls-files '*.sh'); do bash -n "$f"; done
python -m compileall -q server e2e experiments tools
python -m unittest discover -s server/tests -p 'test_release_manifest.py' -v
python -m unittest discover -s server/tests -p 'test_*deploy.py' -v
```

CI also runs `test_caddy_inference_routes.py` with a pinned Caddy binary (`CADDY_BIN`) and validates `k8s/overlays/live` with pinned `kustomize` and `kubeconform`.

The end-to-end tests start a real coordinator, provider agents and verifiers on CPU and kill them on purpose (and `customer` runs the real platform and coordinator together with scripted device/verifier protocols). `.github/workflows/e2e.yml` runs them every night against the main branch of each repo. Locally, with the repos side by side (`customer` also needs `ekido-platform`):

```bash
python e2e/run.py --repos .. recovery encrypted customer
```

## How it is built and deployed

- There is **one environment: `live`**, at `https://ekido.xyz` (rebuilt 27 December 2026). There is no staging server; it was retired on 27 December 2026.
- **Live does not run on Kubernetes yet; it runs systemd services.** `k8s/` holds the Kubernetes manifests.
- A merge to `main` does not reach live. Run `python tools/promote.py` to update `deploy.live.json` and open a pull request. After review and squash merge, `ekido-autodeploy.timer` installs those exact commits within about 5 minutes.
- To roll back, revert the promotion pull request.
- `.github/workflows/deploy.yml` waits for `https://api.ekido.xyz/deploy/version.json` to match `deploy.live.json` and checks the site. `.github/workflows/uptime.yml` checks `/sepolia/readyz` and key pages every 15 minutes.

## Where to read more

- [RUNBOOK.md](RUNBOOK.md): running, checking, backing up, restoring, and promoting the live server.
- [k8s/README.md](k8s/README.md): Kubernetes manifests, replica limits, secrets, and open items.
- Shared docs live in [ekido-core](https://github.com/ekido-ai/ekido-core): [ARCHITECTURE.md](ARCHITECTURE.md), [docs/system-design.md](docs/system-design.md), [docs/security-and-privacy.md](docs/security-and-privacy.md), [docs/production-readiness.md](docs/production-readiness.md).

Every change is a squash-merged pull request using the PR template; the **Gate** check enforces it. Test networks only (Base Sepolia, Razorpay test mode). Licence: all rights reserved (see [LICENSE](LICENSE)).
