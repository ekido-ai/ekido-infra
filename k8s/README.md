# Ekido on Kubernetes

Plain Kustomize manifests for running Ekido in namespace `ekido`. No Helm charts, no secrets, and no cluster-specific settings in `base`.

The live server does **not** run on Kubernetes yet; it runs systemd services (see [`../RUNBOOK.md`](../RUNBOOK.md)).

## What is here

- `k8s/base/` — cluster-neutral resources:
  - `namespace.yaml` — namespace `ekido` with Pod Security Admission set to `restricted` (`enforce`, `audit`, `warn`).
  - `priorityclasses.yaml` — `ekido-critical` (1000000) for request-serving pods and `ekido-low` (100, never preempts) for verifiers.
  - `serviceaccounts.yaml` — one ServiceAccount per service with `automountServiceAccountToken: false`.
  - `pvcs.yaml` — 10Gi `ReadWriteOnce` claims for coordinator artifacts and each verifier's signed state (no `storageClassName`).
  - `networkpolicies.yaml` — default-deny ingress and egress, DNS to `kube-system`, and only the required paths open.
  - `coordinator.yaml` — `ekido-coordinator` Deployment (`replicas: 1`, `Recreate`), `migrate` init container, Service on 8003.
  - `platform.yaml` — `ekido-platform` Deployment (`replicas: 1`), `migrate` init container, Service on 8010.
  - `inference.yaml` — `ekido-inference` Deployment (`replicas: 1`), Service on 8020.
  - `web.yaml` — `ekido-web` Deployment (`replicas: 1`), Service on 3101.
  - `verifiers.yaml` — `ekido-verifier-1` and `ekido-verifier-2` Deployments (`replicas: 1`, `Recreate`, separate identities and PVCs).
  - `erasure.yaml` — `ekido-erasure` CronJob (runs `ekido_coordinator.erasure_worker --once` every 15 minutes without `COORDINATOR_PRIVATE_KEY`).
  - `retention.yaml` — `ekido-retention` CronJob (runs `ekido_coordinator.retention` daily at 03:30 UTC, dry run by default).
  - `monitor.yaml` — `ekido-monitor` CronJob (checks coordinator, platform, web readiness and verifier polling every 5 minutes).
  - `ingress.yaml` — one `networking.k8s.io/v1` Ingress for `api.ekido.xyz` and `ekido.xyz`.
- `k8s/overlays/live/kustomization.yaml` — pins every image to a full 40-character commit tag (matching `deploy.live.json`) and documents where cluster-dependent patches go.

Postgres and Valkey stay outside the cluster for now. Services connect using `DATABASE_URL` and `VALKEY_URL` from Secrets.

## Render locally

```sh
kubectl kustomize k8s/overlays/live
```

CI validates the rendered output strictly with pinned `kustomize` and `kubeconform` in the `Kubernetes files` job of `.github/workflows/ci.yml`.

## Deploy and rollback

### Promote a service
1. Change that service's `newTag` in `k8s/overlays/live/kustomization.yaml` to the full 40-character commit SHA.
2. Open a PR, wait for the `Kubernetes files` check, review, and merge.
3. Before applying updates to `ekido-coordinator`, `ekido-verifier-1`, or `ekido-verifier-2`, run the `busy_jobs` check (below).
4. Apply:
   ```sh
   kubectl apply -k k8s/overlays/live
   kubectl -n ekido rollout status deployment/ekido-coordinator deployment/ekido-platform deployment/ekido-inference deployment/ekido-web deployment/ekido-verifier-1 deployment/ekido-verifier-2
   ```

### Keeping the `busy_jobs` rule
Today `server/ops/ekido-autodeploy.sh` refuses to restart Python services while any job is in `ASSIGNED`, `RUNNING`, `RECOVERING`, or `VALIDATING` and still before its `deadline`. Unreadable responses count as busy.

To keep this rule in Kubernetes (do not drop it silently):
- Run a pre-deploy gate before updating `ekido-coordinator` or either verifier: query `GET /jobs?limit=50` and `GET /jobs/{id}` (using the operator token) with the same state and deadline check, and exit non-zero (retry later) if count is non-zero or unknown.
- In a manual deploy workflow, run this check right before `kubectl apply -k` (or only apply `ekido-web`/`ekido-inference`/`ekido-platform` when jobs are computing).
- If an automated controller (e.g. ArgoCD/Flux) is adopted later, run the check as a pre-sync hook or admission/gate job that blocks rollout of coordinator and verifiers until idle.

### Rollback
Revert the `newTag` commit in `k8s/overlays/live/kustomization.yaml` and run `kubectl apply -k k8s/overlays/live`. For an urgent single-service revert, use `kubectl -n ekido rollout undo deployment/<name>` and then revert git so the overlay matches the cluster.

Note: rolling back an image does **not** undo database migrations. Keep Alembic migrations backward-compatible where possible, or restore from a Postgres backup before rolling back across a breaking schema change.

## Database migrations

`ekido-coordinator` and `ekido-platform` run migrations in a `migrate` init container before the app container starts (matching systemd's `ExecStartPre`). The init container runs `python -m alembic -c alembic/alembic.ini upgrade head` under a Postgres session advisory lock (`pg_advisory_lock`) so two pods starting at once serialize safely and the second becomes a no-op.

Init containers are used instead of Jobs because plain Kustomize `kubectl apply -k` cannot easily re-run an immutable Job on every deploy without extra hook tooling or deleting the previous Job first.

## Replica limits (from reading the code)

| Service | Replicas | Safe >1? | Reason |
|---|---|---|---|
| `ekido-coordinator` | 1 (`Recreate`) | No | Holds live provider WebSockets, upload/verifier tokens, pending probes, `UploadBudget`, event bus subscribers and sequence counter, rate-limit buckets, quality/verdict claim leases, orchestrator state, `/providers/join` tracking, chain indexer thread, and Ethereum nonce lock in memory. |
| `ekido-verifier-1` | 1 (`Recreate`) | No | Owns a unique signing key and local signed report/verdict state (`VERIFIER_STATE_DIR`) that prevents double-signing payout and refund. |
| `ekido-verifier-2` | 1 (`Recreate`) | No | Same as `ekido-verifier-1`. |
| `ekido-platform` | 1 (default) | Mostly, with caveats | Core state is in Postgres (and auth cache, assistant rate limiter/breaker, webhook dedup use Valkey). Without Valkey, assistant limiter/breaker are in-process; `EstimateLimiter`, `watching` count, and assistant semaphore (2) are always per-process; `INFERENCE_MODELS_ROOT` and `SAVINGS_EVIDENCE_ROOT` read local disk. |
| `ekido-inference` | 1 (default) | Yes, with caveats | No DB or local writes. In-memory `Semaphore(8)` and per-key `Semaphore(2)` multiply by replica count. Currently blocked on non-loopback `EKIDO_INFERENCE_AUTHORITY_URL` (see Open items). |
| `ekido-web` | 1 (default) | Yes | Stateless Next.js app; public API URLs are baked at build time. |

## Secrets (names only, no values)

Create these Secrets in namespace `ekido` before deploying. Never commit values.

| Secret | Used by | Optional | Settings (from `server/systemd`, `fresh-start.sh`, `postgres.sh`, `valkey.sh`) |
|---|---|---|---|
| `ekido-coordinator-env` | `ekido-coordinator` | No | `CHAIN_ID`, `RPC_URL`, `ESCROW_ADDRESS`, `EXPLORER_URL`, `VERIFIER_ADDRESSES`, `VERIFIER_QUORUM`, `PROTOCOL_FEE_BPS`, `PROTOCOL_FEE_RECIPIENT`, `INDEX_ENABLED`, `INDEX_ADDRESSES`, `INDEX_FROM_BLOCK`, `INDEX_RPC_URL`, `PUBLIC_READ`, `CORS_ORIGINS`, `JOB_KEY_WRAP`, `KMS_KEY_ID`, `KMS_REGION`, `LOCAL_WRAP_IDENTITY`, `COORDINATOR_PRIVATE_KEY`, `API_TOKEN`, `PLATFORM_INTERNAL_TOKEN`, `ENCRYPT_CHECKPOINTS`, `MAX_JOB_STORAGE_BYTES`, `MAX_PENDING_UPLOAD_BYTES`, `FINAL_EVALUATION_TIMEOUT_SECONDS`, `ABANDON_STUCK_CHECKS_AFTER_HOURS`, `DISTILLATION_ENABLED`, `ESCROW_ARTIFACT` |
| `ekido-coordinator-db` | `ekido-coordinator` (and `migrate`) | No | `DATABASE_URL` |
| `ekido-storage-env` | `ekido-coordinator`, `ekido-erasure` | Required for `ekido-erasure` | `ARTIFACT_S3_BUCKET` (explicitly set empty string for local storage only), `ARTIFACT_S3_REGION` |
| `ekido-platform-env` | `ekido-platform` | No | `SITE_URL`, `CORS_ORIGINS`, `EMAIL_FROM`, `EMAIL_SENDER`, `EMAIL_REGION`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_STARTER`, `RAZORPAY_PLAN_BUSINESS`, `ADMIN_EMAILS`, `INTERNAL_TOKEN`, `SELLER_NAME`, `SELLER_GSTIN`, `INVOICE_TEST_MODE`, `COORDINATOR_TOKEN`, `SESSION_COOKIE_SECURE` |
| `ekido-platform-db` | `ekido-platform` (and `migrate`) | No | `DATABASE_URL` |
| `ekido-valkey-env` | `ekido-platform` | Yes | `VALKEY_URL` |
| `ekido-inference-platform-env` | `ekido-platform` | Yes | `INFERENCE_MODELS_ROOT`, `INFERENCE_INTERNAL_TOKEN`, `INFERENCE_RATE_PER_MINUTE` |
| `ekido-inference-env` | `ekido-inference` | Yes | `EKIDO_INFERENCE_AUTHORITY_URL`, `EKIDO_INFERENCE_INTERNAL_TOKEN`, `EKIDO_INFERENCE_ADDR`, `RUST_LOG` |
| `ekido-verifier-1-env` | `ekido-verifier-1` | No | `VERIFIER_KEY`, `VERIFIER_RPC_URL`, `VERIFIER_CHAIN_ID`, `VERIFIER_ESCROW_ADDRESS` |
| `ekido-verifier-2-env` | `ekido-verifier-2` | No | `VERIFIER_KEY`, `VERIFIER_RPC_URL`, `VERIFIER_CHAIN_ID`, `VERIFIER_ESCROW_ADDRESS` |

Deployment `env:` overrides `ARTIFACT_DIR=/data/artifacts`, `PLATFORM_URL=http://ekido-platform:8010`, `COORDINATOR_URL=http://ekido-coordinator:8003`, `EKIDO_INFERENCE_ADDR=0.0.0.0:8020`, `VERIFIER_STATE_DIR=/data`, `HF_HOME=/data/huggingface`, `HOSTNAME=0.0.0.0`, `PORT=3101`, and `NODE_ENV=production`.

## Resource requests and limits

| Workload | CPU req | CPU limit | Memory req | Memory limit | Basis |
|---|---|---|---|---|---|
| `ekido-coordinator` | `250m` | `1000m` | `192Mi` | `512Mi` | Measured on the live server, 27 Dec 2026: peak 121 MB since its last start |
| `ekido-platform` | `100m` | `500m` | `128Mi` | `512Mi` | Measured on the live server, 27 Dec 2026: peak 98 MB since its last start; limit matches systemd |
| `ekido-inference` | `50m` | `500m` | `32Mi` | `1Gi` | Measured on the live server, 27 Dec 2026: peak 1 MB since its last start, with no model served; limit matches systemd |
| `ekido-web` | `100m` | `500m` | `160Mi` | `512Mi` | Measured on the live server, 27 Dec 2026: peak 118 MB since its last start |
| `ekido-verifier-1` | `50m` | none | `1536Mi` | `3584Mi` | Measured on the live server, 27 Dec 2026: peak 3.0 to 3.3 GB since its last start, during a real check (file cache included) |
| `ekido-verifier-2` | `50m` | none | `1536Mi` | `3584Mi` | Measured on the live server, 27 Dec 2026: peak 3.0 to 3.3 GB since its last start, during a real check (file cache included) |
| **Total (app containers)** | **`600m`** | — | **`3584Mi`** | **about 9.5Gi** | Requests fit 8 GB. The limits together do not: both checkers at their peak plus everything else is close to all of it. Test this before switching. |

Each `migrate` init container requests `50m` CPU / `128Mi` memory (limits `500m` / `256Mi`) and exits before the app container starts.

## Caddyfile rules not reproduced in neutral `networking.k8s.io/v1` Ingress

Add these in `k8s/overlays/live` once the ingress controller is chosen:
1. Strip `/sepolia` prefix before forwarding to `ekido-coordinator`, `ekido-platform`, and `ekido-inference`.
2. Regex route `^/sepolia/v1/(chat/completions|models/[A-Za-z0-9_-]+/predict)$` to `ekido-inference:8020` (neutral Ingress only matches the literal `/sepolia/v1/chat/completions` prefix).
3. Redirect non-API paths on `api.ekido.xyz` to `https://ekido.xyz{uri}` with HTTP 308.
4. Response headers: `Strict-Transport-Security: max-age=63072000; includeSubDomains`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, and remove `Server`.
5. `encode gzip`.
6. `/deploy/version.json` (with `Cache-Control: no-store`) and 404 for other `/deploy/*` paths — the host file written by `ekido-autodeploy.sh` does not exist in Kubernetes.
7. WebSocket upgrade/timeout tuning for `/sepolia/agent/ws` and `/sepolia/ws/jobs/*` (Caddyfile sets no explicit timeouts or body limits; app limits apply, e.g. 512 MiB artifact upload, 20 MiB dataset upload).
8. `EXTRA_HOSTS` multi-domain support from `/etc/ekido/site.env`.

## Open items

- Choose the cluster target and patch `storageClassName`, `ingressClassName`, `tls`, ingress-controller namespace in `NetworkPolicy`, and tight Postgres/Valkey `ipBlock` CIDRs in `k8s/overlays/live`.
- `ekido-inference` and `ekido-platform` already accept configured non-loopback service DNS names via `EKIDO_INFERENCE_ALLOWED_HOSTS` and `INFERENCE_ALLOWED_ENGINE_HOSTS` (default empty allows loopback only). Set matching internal DNS names when deploying inference and platform as separate pods.
- Coordinator `caller_ip` and `RateLimiter` only trust `X-Forwarded-For` from loopback; behind a Kubernetes Ingress controller, traffic arrives from the ingress pod IP, so all clients may share one rate-limit bucket until proxy handling is updated.
- The coordinator needs a ConfigMap `ekido-contracts` with the escrow's public ABI, made once per cluster from the file on the present server: `kubectl -n ekido create configmap ekido-contracts --from-file=GPUChainEscrow.json=<path>`.
- The image tags in `k8s/overlays/live/kustomization.yaml` match `deploy.live.json` and exist in `ghcr.io/ekido-ai` (built by each repo's `Image` workflow).
- AWS IAM credentials (for KMS job-key wrapping, S3 checkpoints, SES) currently come from the EC2 instance role; decide workload identity / IRSA vs Secret for Kubernetes.
- Not yet migrated into `k8s/`: `ekido-smoke-provider`, `ekido-reconcile` (hourly payment reconciliation, run from the platform image), `ekido-backup` CronJob (needs a dedicated `pg_dump` + AWS CLI image or managed Postgres PITR; the coordinator image does not include `pg_dump`), `ekido-engine@` (`llama.cpp`), and `ekido-assistant` / `ekido-assistant-guard`. (`ekido-erasure`, `ekido-retention`, and `ekido-monitor` CronJobs are in `k8s/base/`; on multi-node clusters ensure co-location or ReadWriteMany storage for `ekido-coordinator-data`.)
- Measure real CPU and memory usage of coordinator, web, and CPU verifiers during LLM verification and tune requests/limits.
