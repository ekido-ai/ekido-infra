# Runbook: running the hosted test network

How the hosted Base Sepolia network is run, checked, backed up, restored, and promoted. Everything here uses test networks only: Base Sepolia with test USDC, and Razorpay test mode. No real money.

The live server does **not** run on Kubernetes yet; it runs systemd services. `k8s/` holds the Kubernetes manifests (see [`k8s/README.md`](k8s/README.md)).

## Setting up in a new AWS account (December 2026)

After an outage that began on 12 December 2026, the network was set up again on 27 December 2026 in a new AWS account, on one server, with the same domain, escrow and wallets and an **empty database**.

- There is one environment, `live`. The staging server was retired on 27 December 2026; remove or ignore any old staging instructions.
- Both verifiers run on this server (`ekido-verifier@1`, `@2`), not on their own host. Never run two copies at once: they use the same keys.
- `/ekido/server/` in Parameter Store holds one value per name (listed below), not whole env files.

From an operator machine signed in to the AWS account (add `DRY_RUN=1` to preview commands):

1. `ACCOUNT=<id> BUDGET_EMAIL=<address> bash server/aws/create.sh base`: role, buckets, KMS key, budget alert, empty secrets. The alert sends email only; it does not stop spending.
2. `ACCOUNT=<id> bash server/aws/create.sh secrets <.env> <GPUChainEscrow.json>`: wallet keys and the escrow ABI.
3. Fill the remaining secrets in the AWS console (Systems Manager, Parameter Store, Edit): `smtp-password`, `razorpay-key-id` (must start with `rzp_test_`), `razorpay-key-secret`, `razorpay-webhook-secret`, and `admin-emails` (comma-separated).
4. `ACCOUNT=<id> bash server/aws/create.sh server`: creates the server and its fixed IP. Billing starts here. `INSTANCE_TYPE` (default `m7i-flex.xlarge`) and `DISK_GB` (default `60`) control sizing. The server made on 27 December uses `m7i-flex.large`, the largest size that account's plan allowed.
5. On the server, as root: `install -d /etc/ekido && echo live > /etc/ekido/environment`, clone this repo, then run `bash server/bootstrap.sh` and `bash server/aws/fresh-start.sh`.
6. Point the DNS records of `ekido.xyz` and `api.ekido.xyz` at the server's Elastic IP and run `bash server/aws/fresh-start.sh` again. It starts Caddy only when the domain's own nameserver resolves both hostnames to that IP.

**Changing a secret:** edit it in Parameter Store, then run `bash server/aws/fresh-start.sh` again. It rewrites the files in `/etc/ekido/` and restarts the services, so manual edits to those files are lost. The database is kept.

## What runs where

One AWS EC2 instance (`ekido-server`, `m7i-flex.large` with 8 GB of memory, Mumbai `ap-south-1`, with a fixed Elastic IP) runs these systemd units, all enabled at boot. Both `ekido.xyz` (the site) and `api.ekido.xyz` (the API and provider endpoint) point at it. `server/bootstrap.sh` builds the code layout, and `server/aws/fresh-start.sh` (empty Postgres database) or `server/restore.sh` (old SQLite backup) configures it.

| Unit | What it is |
|---|---|
| `caddy` | HTTPS reverse proxy (Let's Encrypt), security headers, routes `/sepolia/*` and `/deploy/version.json` |
| `ekido-coordinator` | Coordinator for Base Sepolia, on port 8003 behind `/sepolia/*` |
| `ekido-platform` | Platform API (accounts, teams, API keys, billing), on port 8010 behind `/sepolia/v1/*` (except inference routes) |
| `ekido-inference` | Rust model router, on port 8020 behind `/sepolia/v1/chat/completions` and `/sepolia/v1/models/*/predict` |
| `ekido-devices` | Rust phone service, on port 8030 behind `/devices/v1/*`. Only where `install-devices.sh` was run |
| `ekido-verifier@1`, `@2` | Two verifiers, each with its own key and system user |
| `ekido-web` | Next.js web app, on port 3101 |
| `ekido-smoke-provider` | Small CPU provider so the network has one online |
| `postgresql` | Local Postgres database `ekido` (`coordinator` and `platform` schemas, localhost only) |
| `valkey-server` | Optional local cache for Platform (localhost only, password-protected, memory-capped) |
| `ekido-monitor.timer` | Every 5 minutes: do the services answer, and did the last backup, retention, erasure and reconciliation runs work? It writes only to the journal |
| `ekido-backup.timer` | Backup every day at 03:00 UTC |
| `ekido-retention.timer` | Checkpoint retention every day at 03:30 UTC (the unit file is a dry run; live runs it with `--apply`) |
| `ekido-erasure.timer` | Carries out customers' "delete my data" every 15 minutes |
| `ekido-reconcile.timer` | Every hour: compares the last 7 days of Razorpay payments with our orders and ledger, and finishes missed refunds of late payments. A failed run means something doesn't match: `journalctl -u ekido-reconcile -n 5` lists the order ids |
| `ekido-autodeploy.timer` | Installs the commits in `deploy.live.json` every 5 minutes, when their CI is green |

Code lives in `/opt/ekido` (the web app in `/opt/ekido/web`, the inference binary in `/opt/ekido/bin/ekido-inference`), ops scripts in `/opt/ekido-ops`, and state in `/var/lib/ekido-*`. Keys and settings live in root-only files under `/etc/ekido/`, sourced from AWS SSM Parameter Store (`/ekido/server/*`, SecureString). They are never printed, logged or committed.

There is no SSH: the security group opens only ports 80 and 443. Run commands through SSM, for example `aws ssm send-command --instance-ids <id> --document-name AWS-RunShellScript --parameters 'commands=["systemctl is-active ekido-coordinator"]'`, or open a shell with `aws ssm start-session --target <id>`.

## Is it healthy?

```bash
curl -s https://api.ekido.xyz/sepolia/readyz      # "status": "ready", with one entry per check
curl -s https://api.ekido.xyz/sepolia/providers   # the smoke provider should be ONLINE
```

`/readyz` checks the database, artifact storage and free space, the chain RPC's latest block age, the coordinator's gas balance and the settlement backlog. It returns 503 when any check fails.

On the server:

```bash
systemctl is-active caddy ekido-coordinator ekido-platform ekido-inference ekido-verifier@1 ekido-verifier@2 ekido-web ekido-smoke-provider postgresql
journalctl -t ekido-monitor -p err --since today       # problems the monitor found
```

### Follow one request

The Platform and the Coordinator answer every HTTP request with an `X-Request-Id` header and write one JSON line for it: method, route, status, time and that ID, never the body or customer data. The Platform sends the ID along when it calls the Coordinator, so one search shows both sides:

```bash
journalctl -u ekido-platform -u ekido-coordinator --since "1 hour ago" | grep <id>
```

Ask a customer who reports a problem for the `X-Request-Id` of the failing call. The Inference service also answers with an ID, logs it (`journalctl -u ekido-inference`) and passes it on to the Platform, so the same ID finds the call in `journalctl -u ekido-platform`.

## Alerts

The **Uptime** workflow (`.github/workflows/uptime.yml`) checks `/sepolia/readyz` (must say `"status": "ready"`) and `/`, `/chain`, `/provide` every 15 minutes. On failure, GitHub emails the repository admins. GitHub starts scheduled runs late and skips some, so don't count on a check every 15 minutes.

The **Alerts** workflow (`.github/workflows/alerts.yml`) opens one ticket in this repository when Uptime, End to end or Deploy fails on `main`, and closes it when that check passes again.

On the server, `ekido-monitor.timer` runs `/opt/ekido-ops/ekido-monitor.sh` every 5 minutes and logs problems to the journal (it checks `/readyz`, `ekido-coordinator`, enabled `ekido-verifier@*` units, `ekido-web`, `ekido-smoke-provider`, `caddy`, `/verifiers/status`, the public site/health URLs, and root disk usage).

## Backups

Every day at 03:00 UTC, `/opt/ekido-ops/ekido-backup.sh` (source: `server/ops/ekido-backup.sh`):

1. If `/etc/ekido/database.env` sets `DATABASE_URL` starting with `postgresql`, dumps the whole `ekido` database with `pg_dump --format=custom` to `/var/backups/ekido/db/ekido-<stamp>.pgdump`, reads all of it back with `pg_restore`, and writes its checksum to `<file>.sha256`. Otherwise, takes a consistent SQLite snapshot with the online backup API, runs `PRAGMA integrity_check`, and gzips it to `/var/backups/ekido/db/jobs-<stamp>.db.gz`.
2. Copies any new checkpoint artifacts to `/var/backups/ekido/artifacts/` (content-addressed, never changed).
3. If `/etc/ekido/backup.env` sets `BACKUP_S3_BUCKET`, copies the snapshot and new artifacts to that private S3 bucket (`ekido-backups-<account>`, encrypted, all public access blocked).

Only root can read `/var/backups/ekido`: a dump holds every customer's data.

The server's IAM role can add and read objects in the backup bucket but cannot delete them. The bucket expires everything 30 days after its upload; the daily backup uploads artifacts still in use again. The copies on the server follow the same 30 days, so a customer's deleted data is out of every backup after about 30 days.

Run a backup now:

```bash
sudo systemctl start ekido-backup.service
journalctl -u ekido-backup.service -n 10 --no-pager
```

## Checkpoint storage: retention and limits

Checkpoints are what let a job resume on another device, so they are never removed while a job could still need them. `ekido-retention.timer` runs `ekido_coordinator.retention` every day at 03:30 UTC:

- A job in progress keeps every checkpoint newer than its newest accepted one, its last two accepted ones, and every rejected one (as evidence).
- A job that has ended keeps everything for 7 days, then only its final model, until 90 days after it ended.
- A blob no checkpoint points at is kept for 24 hours, because uploads land before their manifest commits.
- Anything else moves to `/var/lib/ekido-coordinator/artifacts-quarantine/<date>/`. With `--apply`, quarantine folders older than 30 days are purged. Manifests and database rows are never removed.

The unit file is a **dry run** that only logs what it would move (`journalctl -u ekido-retention -n 5`). **Live runs it with `--apply`** through a drop-in (checked on 29 December 2026). On a new server, turn it on the same way: add `--apply` with `systemctl edit ekido-retention.service`. To put a quarantined blob back, use `ArtifactStore.restore(<sha256>)`, or move the file back under `artifacts/<first two hex>/`.

When a customer deletes their data, `ekido-erasure.timer` destroys each job's key and files, and only then tells the Platform it is done. A job that is still running is tried again on a later pass. On a server set up before this timer existed, copy both `ekido-erasure` unit files to `/etc/systemd/system/`, then `systemctl daemon-reload && systemctl enable --now ekido-erasure.timer`. Check it with `journalctl -u ekido-erasure -n 5`. Backups made earlier still hold a copy until they expire.

Limits, set in `/etc/ekido/coordinator.env`:
- `MAX_JOB_STORAGE_BYTES` (default 5 GiB) caps the checkpoint bytes one job keeps. A commit over it is refused with `STORAGE_QUOTA`.
- `MAX_PENDING_UPLOAD_BYTES` (default 2 GiB) caps what one provider may upload before a checkpoint commit references it. Over it, the upload gets HTTP 413.

### Direct uploads to S3

With `/etc/ekido/storage.env` (`ARTIFACT_S3_BUCKET`, `ARTIFACT_S3_REGION`), workers move checkpoint blobs straight to and from the private bucket `ekido-checkpoints-<account>`, under `blobs/<sha256>`:

- A worker asks `POST /artifacts/<sha256>/upload-url` (with its token and the size) and gets a 15-minute presigned PUT. The link is signed with the blob's SHA-256, and S3 refuses any other content (`BadDigest`). The pending-upload cap is counted when the link is issued.
- `GET /artifacts/<sha256>/download-url` gives a presigned GET. Downloads are verified against the hash on the worker either way.
- Older provider kits, and blobs already on the server's disk, keep using `PUT`/`GET /artifacts/<sha256>`. The coordinator streams a bucket blob to an older worker that asks for it.
- Retention applies the same rules to the bucket. Quarantine there is `quarantine/<date>/`, which a bucket lifecycle rule empties after 30 days. The server's role can delete only under `blobs/`, never under `quarantine/`.

Without `storage.env`, everything stays on the server's disk.

## Restoring

Money is never in the database: balances live in the escrow contract, so a restore can't lose or create funds.

### Postgres (current live database)

`server/postgres.sh` keeps both services in one Postgres database (`ekido`, localhost only), with separate logins and schemas:
- coordinator: user `ekido_coordinator`, schema `coordinator`, `/etc/ekido/database.env` (mode 600)
- platform: user `ekido_platform`, schema `platform`, `/etc/ekido/database-platform.env` (mode 600)

Alembic migrations in `apps/coordinator/alembic` and `apps/platform/alembic` own each schema, and each systemd unit runs `alembic -c alembic/alembic.ini upgrade head` before starting (`ExecStartPre`).

`/opt/ekido-ops/ekido-restore.sh` does it. Fetch a snapshot first, in a folder only root can read (it holds every customer's data):

```bash
sudo install -d -m 700 /root/restore
sudo sh -c 'aws s3 cp s3://<bucket>/db/ekido-<stamp>.pgdump - | cat > /root/restore/ekido.pgdump'
sudo sh -c 'aws s3 cp s3://<bucket>/db/ekido-<stamp>.pgdump.sha256 - | cat > /root/restore/ekido.pgdump.sha256'
```

- **Drill** (safe on a running server): `sudo /opt/ekido-ops/ekido-restore.sh /root/restore/ekido.pgdump` restores into a scratch database, lists the tables whose row counts differ from the live ones, and removes the scratch database again.
- **Real restore:** the same command with `--swap`. It stops the coordinator and the platform, restores into a new database, and only when all of it worked gives that one the name `ekido`. The old database is kept as `ekido_before_<stamp>`. If the restore fails, the live database is as it was, and the services stay stopped until you start them.
- **New server:** run `bootstrap.sh` and `postgres.sh` first (a dump does not hold the logins), then the same command with `--swap`. The job keys and locked datasets in it open only with the same KMS key as before.

CI runs this with test data on a real Postgres (job **Restore drill**, `server/tests/restore_drill.sh`): a broken file, lost tables, and a new empty server. It does not test the S3 copy, KMS, or model files.

### SQLite (legacy backup format)

1. Stop the coordinator: `sudo systemctl stop ekido-coordinator`.
2. Move the current database aside (don't delete it).
3. Fetch a snapshot: `aws s3 cp s3://<bucket>/db/jobs-<stamp>.db.gz - | cat > jobs-<stamp>.db.gz` and `gunzip` it. (The snap-packaged AWS CLI writes nothing when its stdout is redirected straight to a file; pipe it.)
4. Check it: `python3 -c "import sqlite3; print(sqlite3.connect('jobs-<stamp>.db').execute('PRAGMA integrity_check').fetchone())"`.
5. Put it at `/var/lib/ekido-coordinator/jobs.db` and match the folder's owner (`chown --reference=/var/lib/private/ekido-coordinator ...`), then copy artifacts back with `aws s3 sync s3://<bucket>/artifacts <state>/artifacts`. To rebuild a whole server from a legacy migration backup instead, run `server/bootstrap.sh` then `server/restore.sh <backup-bucket> [checkpoint-bucket]`.
6. Start the coordinator and check `/readyz`.

## Deploying

A merge into `main` does not reach the server by itself: a promotion does (see "How live moves"). Every 5 minutes `ekido-autodeploy.timer` runs `/opt/ekido-ops/ekido-autodeploy.sh` (source: `server/ops/ekido-autodeploy.sh`), which:

1. Reads the commits listed in `deploy.live.json` on `main`, and their CI check runs, anonymously (the repos are public; GitHub holds no credential for this server).
2. Waits while CI runs, and refuses a commit whose CI failed.
3. Compares the new source with what is running, file by file, and deploys only what changed:
   - **Python services (`ekido-coordinator`, `ekido-platform`, `ekido-verifier@1`, `ekido-verifier@2`, `ekido-smoke-provider`):** waits while any job is unfinished (in `ASSIGNED`, `RUNNING`, `RECOVERING`, or `VALIDATING` inside its deadline), backs up the running code, swaps it, compiles, restarts, and restores the old code if either port 8003 or 8010 fails `/readyz` within 60 seconds.
   - **Web app (`ekido-web`):** `ekido-web-deploy.sh` rebuilds it, keeping the previous build outside the app and restoring it if the build fails.
   - **Inference (`ekido-inference`):** rebuilds with Cargo when `apps/inference` changes, swaps `/opt/ekido/bin/ekido-inference` only if `/healthz` returns 200 within 30 seconds, and restores the previous binary otherwise.
4. Installs web dependency changes with `npm ci` (keeping the old `node_modules` to restore on failure). Coordinator dependency changes (`apps/coordinator/pyproject.toml`) are refused; deploy those by hand.
5. Publishes the running release at `https://api.ekido.xyz/deploy/version.json` (plus `failed_sha`, `failed_repos`, and `failed_reason` when a deploy is refused).

The **Deploy** workflow (`.github/workflows/deploy.yml`) runs when `deploy.live.json` changes on `main`, waits for `version.json` to match, then checks `/sepolia/readyz` and `/`, `/chain`, `/provide`, `/dashboard`.

```bash
sudo DRY_RUN=1 bash /opt/ekido-ops/ekido-autodeploy.sh   # what would happen, changing nothing
journalctl -u ekido-autodeploy.service -n 30 --no-pager     # the last runs
sudo rm /var/lib/ekido-autodeploy/failed                    # retry a refused commit after fixing the cause
```

Installed by `server/bootstrap.sh`, which also records the commit it built from as the one already running.

## Sign-in email

Platform emails sign-in links (and team invites) through the team Gmail, `teamekido@gmail.com`, over SMTP with a Google app password. The live server sets this in `/etc/ekido/platform.env` (mode 600):

```
EMAIL_SENDER=smtp
EMAIL_FROM="Ekido <teamekido@gmail.com>"
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=teamekido@gmail.com
SMTP_PASSWORD=<app password, written by the server from Parameter Store>
```

- **The app password** lives only in Parameter Store as the SecureString `/ekido/server/smtp-password`. The server reads it there with its `/ekido/*` permission and writes it into `/etc/ekido/platform.env`; it never goes through a laptop, a command line or chat.
  - To rotate it: make a new app password on the team Google account, update the parameter in the console, run `bash server/aws/fresh-start.sh` again, and restart `ekido-platform` (if not restarted by `fresh-start.sh`).
- **A failed send** answers `503 EMAIL_NOT_SENT` with a plain message, and logs only the error type, never the link or password.
- **SES is the fallback** (`EMAIL_SENDER=ses`, `EMAIL_REGION=ap-south-1`). `teamekido@gmail.com` is verified there; until AWS grants production access, SES delivers only to verified addresses. The roles carry the inline policy `ekido-send-email` (`ses:SendEmail` and `ses:SendRawEmail` only).
- **`EMAIL_SENDER=none`** disables sending (used by `fresh-start.sh` when `smtp-password` is unset). **`EMAIL_SENDER=log`** writes the link to the Platform journal; use it on a test box only, never on live.
- **Gmail limits:** about 500 messages a day. Move to SES (or a domain sender) before real customer volume.

## Python packages on the server

The autodeploy updates code, but it doesn't install Python packages. When a service adds a dependency, install it in `/opt/ekido/venv` on the server **before** promoting it. Otherwise the service restarts into an `ImportError`.

```
sudo /opt/ekido/venv/bin/pip install '<package spec from pyproject.toml>'
```

`server/requirements.txt` is what a **new** server gets, so add the package there too.

## Job keys (core v0.4.3+, ticket A12)

Each job gets its own age key. The coordinator keeps the secret half only **wrapped**, by KMS, and refuses to start unless it knows how to wrap: there is no default and no throwaway key, because a wrapper that disappears on a restart would make every job's encrypted data unreadable, with no error until someone tried to read it. (`server/requirements.txt` pins `pyrage==1.4.0` and `server/aws/fresh-start.sh` writes `JOB_KEY_WRAP=kms`.) When upgrading an older server manually:

1. `sudo /opt/ekido/venv/bin/pip install 'pyrage==1.4.0'` (the autodeploy does not install packages; without it the coordinator restarts into an `ImportError`).
2. Put `JOB_KEY_WRAP=kms` in `/etc/ekido/coordinator.env` (`KMS_KEY_ID` defaults to `alias/ekido-data` and `KMS_REGION` to `ap-south-1`). Never leave it empty: `local` is only for a laptop or a test and needs `LOCAL_WRAP_IDENTITY` (an age secret key) as well.
3. The server's role must be allowed `kms:Encrypt`, `kms:Decrypt`, `kms:GenerateDataKey` and `kms:DescribeKey` on the key. `server/aws/kms-hardening.sh` grants that to the role `ekido-server`.
4. Restart and check: `sudo systemctl restart ekido-coordinator`, then `/readyz` must answer 200. A missing or bad setting shows up at once in `journalctl -u ekido-coordinator -n 20` as `JOB_KEY_WRAP must be set to 'gcp-kms' or 'kms' ...` (the message never prints a key).

What this does not give you yet: deleting a job's key does not make **older database backups** unreadable, because every job key is wrapped by the same KMS key. That needs a key per customer (an open decision); until then say "removed from our live systems", not "unrecoverable".

## Customer datasets locked in the database

**On for live** (`DATA_KEY_WRAP=kms`, checked on 29 December 2026), and `server/aws/fresh-start.sh` writes that line on a new server. The Platform's migration 0013 changes nothing while `DATA_KEY_WRAP` is empty. To turn it on for an older server:

1. Take a backup and check that it reached the bucket (see Backups). Older dumps still hold readable rows.
2. `boto3` must be installed in `/opt/ekido/venv`, and the server's role needs `kms:Encrypt` and `kms:Decrypt` on the key (it has both for job keys).
3. Put `DATA_KEY_WRAP=kms` in `/etc/ekido/platform.env` and restart `ekido-platform`; `/readyz` must answer 200. New rows are locked from now on.
4. Count the old rows with `python -m ekido_platform.data_lock --dry-run`, then lock them with the same command without `--dry-run`. It checks each row before saving it and can be run again.

**There is no way back to a release without this code once rows are locked**, and losing the KMS key makes them unreadable. The running Platform can still read them: this protects copies of the database, not a server someone has broken into.

## Cache (Valkey)

The Platform can use Valkey on the same server as a cache: who an API key or session belongs to, the assistant's rate limits, and webhooks already handled. Postgres stays the source of truth. If Valkey is stopped, full or broken, the Platform keeps working from the database.

To turn it on (or verify it on an existing server):

1. `sudo /opt/ekido/venv/bin/pip install 'redis>=5,<7'` (first: with `VALKEY_URL` set and no client library, the Platform does not start; `server/requirements.txt` pins `redis==6.4.0`).
2. `sudo bash /opt/ekido/server/valkey.sh` (localhost only, password, 256 MB, least recently used dropped first, nothing on disk, `MemoryMax=384M`).
3. `sudo systemctl daemon-reload && sudo systemctl restart ekido-platform`, then `/readyz` must answer 200.

To turn it off: move `/etc/ekido/valkey.env` aside and restart the Platform.

A revoked key, a sign-out and "delete my data" take effect at once. The one exception: if Valkey cannot be reached at the moment of the revoke, a remembered entry can still work for up to 30 seconds after it comes back.

## Verifiers: keep the quorum a majority

A job's payout and its refund must never both be signed. That holds only while **`quorum * 2 > number of verifiers`** (today 2 of 3, read from the escrow on 28 Nov): a verifier that passed a job's final checkpoint refuses to sign a refund for it, so the verifiers that passed cannot be outvoted by the rest. The contract does not enforce it: `setVerifiers` only requires `1 <= quorum <= n`.

**Rule for whoever calls `setVerifiers` (the contract owner):** before the call, check that `quorum * 2 > n` for the new list, and that the quorum is not raised or the list grown in a way that breaks it. After the call, read the set back from the chain and write the numbers in the PR or the log. Do not change the verifier set while a job is being checked.

**Each verifier keeps its state folder** (`--state-dir` or `VERIFIER_STATE_DIR`, see `verifier/README.md` in `ekido-workers`): it holds the record of what the verifier passed and signed, and the rules above survive a restart only because of it. The `ekido-verifier@.service` unit sets it (`VERIFIER_STATE_DIR=/var/lib/ekido-verifier-%i`, kept by `StateDirectory`); back it up with the signing key.

Enforcing the majority in the contract needs a new deploy of `GPUChainEscrow` and is not done here.

**When a refund happens (decided on 28 December 2026, live since 29 December):** a model below the bar is retried on another device, up to 3 final checks, and refunded only after that. With no other device free, it is refunded at once.

## Stuck final check

A job stays `VALIDATING` with the money held when the verifiers cannot reach a quorum. The coordinator logs an error naming the job once it is past its deadline after 3 askings (`journalctl -u ekido-coordinator | grep "no quorum"`). **The reason is in the verifiers' log**: `journalctl -u ekido-verifier@1 -u ekido-verifier@2 | grep <job id>`.

**The short reason is also in the coordinator**: a verifier that refuses sends a fixed code, and the last 200 are listed under `refusals` in `/verifiers/status`, only for the operator. They are kept in memory, so a restart clears them. This reads the token without showing it:

```bash
sudo sh -c 'sed -n "s/^API_TOKEN=\(.*\)/header = \"Authorization: Bearer \1\"/p" /etc/ekido/coordinator.env | curl -s -K - http://127.0.0.1:8003/verifiers/status'
```

| Code | What it means |
| --- | --- |
| `NO_CHAIN_CONFIG` | The verifier has no chain settings, so it cannot sign a verdict |
| `NO_LOCAL_REPORT` | It has no report of its own for this job, for example because its state folder was lost |
| `SECOND_VERDICT` | It already signed a different final verdict for this job |
| `INPUTS_MISMATCH` | What it was asked to sign does not match its own report, the job's terms or the chain |
| `INVALID_TASK` | The task data was malformed |
| `KEY_REFUSED` | The coordinator did not give it the job's key |
| `OTHER` | Anything else, such as a chain RPC that did not answer: read the verifier's log |

**A slow check is not a stuck check.** After `FINAL_EVALUATION_TIMEOUT_SECONDS` (1,800) the coordinator keeps waiting while enough verifiers for a quorum have reported or are still finishing rows, up to `FINAL_EVALUATION_MAX_SECONDS` (7,200).

**To end it and refund:** set `ABANDON_STUCK_CHECKS_AFTER_HOURS` (hours past the deadline; empty or 0 means never) in `/etc/ekido/coordinator.env` and restart the coordinator. It applies to every such job, so on live this needs Piyush's "haan".

**To deploy a verifier fix while a job is waiting.** The auto-deploy waits while a job is computing inside its deadline, so a fix the job needs can be blocked by that job. Only the verifiers need to restart; the coordinator and the job's state stay as they are, and the coordinator asks again within a minute. With the fix merged and green:

1. Back up: `sudo tar -czf /opt/ekido-backups/verifier-$(date -u +%Y%m%d-%H%M%S).tgz -C /opt/ekido workers/verifier workers/runtime`
2. Copy the new `verifier/ekido_verifier` (and `runtime/ekido_runtime` if it changed) from that exact commit into `/opt/ekido/workers/`.
3. `sudo /opt/ekido/venv/bin/python -m compileall -q /opt/ekido/workers` must succeed.
4. `sudo systemctl restart ekido-verifier@1 ekido-verifier@2`, then check `systemctl is-active` for both and their log.
5. To undo, unpack the backup over `/opt/ekido` and restart both.

Do not copy a change that needs a new `ekido-core` or a new Python package this way.

## Where the verifiers run

Both verifiers run on the main server as `ekido-verifier@1` and `@2`. From 29 November to 12 December 2026 they ran on a second host; the steps for that setup are in this file's git history.

- **Never run two copies at once:** the same keys must not be used in two places.
- `ekido-monitor` reads `GET /verifiers/status` and logs an error when fewer than a quorum polled for two reads in a row (about 10 minutes). It goes only to the journal (`journalctl -t ekido-monitor -p err`): no one is paged.
- The verifiers are updated by the same release as the rest, so a change to core's scoring reaches them together with the platform that uses it.

## Restarting the server

A full restart takes about 2 minutes; every enabled service starts on its own. The Elastic IP stays attached, so DNS keeps working.

## Proofs on the chain
Every paid job and every finished bulk run leaves a proof: the hashes of the quote, of the signed check and of the split. Every 5 minutes the Coordinator puts the waiting ones in one batch and writes its root to the ProofAnchor contract on Base Sepolia, a test network. No data and no names go on the chain.

- **On:** `ANCHOR_ADDRESS` in `/etc/ekido/coordinator.env` (with `RPC_URL` and `COORDINATOR_PRIVATE_KEY`, which it shares with the escrow). Empty means off; proofs then wait in the table.
- **Is it working?** `SELECT status, count, tx_hash FROM coordinator.proof_batches ORDER BY created_at DESC LIMIT 5;` should say `ANCHORED`. `MISMATCH` needs a person: the contract holds something else than we sent.
- **To stop it:** empty `ANCHOR_ADDRESS` and restart `ekido-coordinator` when no job is running. What is already written stays: the contract can't delete.
- A batch costs a little test ETH. When the address runs dry, proofs wait and payments go on.

## The admin area

`https://ekido.xyz/admin` opens in three steps: signed in with an email from `ADMIN_EMAILS`, a passkey (fingerprint, face or the device's PIN), and the passkey again for each change. The rules are in `ekido_platform/admin_lock.py`.

**First passkey, or every passkey is lost.** Make a setup code on the server, then type it on the admin page within 15 minutes:

```bash
sudo /opt/ekido-ops/ekido-admin-code.sh <the admin's email>
```

- Only someone who can run commands on the server can make a code, so a stolen mailbox opens nothing. Making a new code cancels the older ones.
- Have two passkeys on different devices. The second one is added on the page itself (Passkeys), without a code.
- **Someone has got in, or might have:** empty `ADMIN_EMAILS` in `/etc/ekido/platform.env` and restart `ekido-platform`. The area is then shut for everybody. After that, look at the audit log (`platform.admin_actions`).
- **The emergency stop** (new orders, bulk runs, accounts, model answers) is in the table `platform.paused_parts`: a row means paused. If the page can't be reached, add or remove the row by hand.
- It needs the Python package `webauthn`. Without it the admin area stays shut and the rest of the site works.

## Topping up gas

When `/readyz` reports low coordinator gas, send a little Base Sepolia test ETH to the coordinator's address (shown on the owner console). Settlements wait, and nothing is lost, until it's topped up.

## What is still missing

- A restore of a live backup onto a **fresh** instance. On 29 December 2026 a live backup from S3 was restored into a scratch database on the same server (61 tables); CI rehearses an empty server with test data only.
- Managed Postgres with point-in-time recovery, job leases and a second coordinator, so one server is no longer a single point of failure.
- Automatic gas top-up.

## Inference gateway configuration

The model gateway is disabled until both the Platform authority and inference router have matching operator-managed secrets and model manifests. Provision root-owned `/etc/ekido/inference-platform.env` and `/etc/ekido/inference.env` with restrictive permissions; never put real secrets in the repository. Platform needs `INFERENCE_MODELS_ROOT` and `INFERENCE_INTERNAL_TOKEN`. The router needs `EKIDO_INFERENCE_AUTHORITY_URL=http://127.0.0.1:8010` and `EKIDO_INFERENCE_INTERNAL_TOKEN` set to the same secret (at least 32 ASCII non-control characters). Use Postgres for the per-key lock and usage records.

Deploy matching Platform and inference changes together before directing customer traffic to the Caddy routes. Run `systemctl daemon-reload`, validate `/etc/caddy/Caddyfile`, and reload Caddy as part of the rollout. Check `/readyz` on the private inference listener, key authorization, usage finalization and a real model request; an unconfigured service intentionally returns unavailable. Pending usage reservations need reconciliation after router failures.

## Assistant engines (llama.cpp)

**Not installed on the present live server** (checked on 29 December 2026). It stays off for customers until it passes its prompt and attack tests.

The assistant runs two local models, each in its own systemd unit, on loopback only:

| Unit | Model | Port | Memory cap |
|---|---|---|---|
| `ekido-assistant-guard` | Qwen3Guard-Gen-0.6B, the safety screen in front of every message | 8031 | 1.5 GB |
| `ekido-assistant` | the bake-off winner, which picks the recipe | 8032 | 3.2 GB |

`server/assistant/assistant-engine.sh` builds `llama-server` from source at the pinned tag in `server/assistant/models.lock.json`. It downloads each model from its pinned Hugging Face commit, checks every weights file's sha256, and converts with llama.cpp's own converter when there's no official GGUF. It never deletes anything; a file that fails its check is kept as `*.bad`.

```bash
sudo bash server/assistant/assistant-engine.sh build                       # once per llama.cpp tag
sudo bash server/assistant/assistant-engine.sh fetch guard qwen2.5-1.5b    # any names from models.lock.json
sudo bash server/assistant/assistant-engine.sh install                     # units; the guard starts once its model is there
sudo bash server/assistant/assistant-engine.sh use qwen2.5-1.5b            # switch the assistant model
sudo bash server/assistant/assistant-engine.sh status
```

Platform reaches them through `ASSISTANT_GUARD_URL=http://127.0.0.1:8031` and `ASSISTANT_ENGINE_URL=http://127.0.0.1:8032` in `/etc/ekido/platform.env`. Without them, or without `ASSISTANT_STATE_SECRET` (at least 32 characters, made on the server), the assistant answers 503 (fail closed).

**On live since 30 December 2026** with `gemma-4-e2b`, and `ASSISTANT_OPEN_TO_ALL=false`: only a team switched on in the site's admin area (Teams) can use it. It stays that way until the assistant passes 90% on the blind prompts. An answer takes about 11 seconds on this server, and the first one after a start about 35.

Both engines together hold about 4.5 GB of the 8 GB. If memory runs out, the system stops them first (`OOMScoreAdjust=900`), before a final check or a customer's model. To free the memory by hand: `sudo systemctl stop ekido-assistant ekido-assistant-guard`; the assistant then answers 503, and nothing else changes.

## Working across repos
Ekido has one repo per part. Three tools keep them in step:

- **A change in two repos:** each pull request names the other in its description, on a line of its own: `Goes with ekido-ai/<repo>#<number>`. `tools/promote.py` refuses a release while a named pull request is not merged, or is merged but not in the commit live would run. Merge both, then promote once. To release anyway, `--allow-unpaired`, with the reason in the release pull request.
- **A new ekido-core version:** tag it in ekido-core, then `python tools/bump_core.py v0.4.8` shows every pin (CI, Dockerfiles with the tag's commit, READMEs, deploy.json); with `--apply` it opens one pull request per repo, each naming the others. Commit deploy.json here in its own pull request.
- **A new repo, or a check that nothing drifted:** `python tools/setup_repo.py --all` reports settings, security, teams, branch rules and missing standard files in every repo; `python tools/setup_repo.py <repo> --apply` sets what differs. Standard files (shared workflows, PR template, CODEOWNERS, Dependabot) are only reported: add them by pull request. Then add the repo to the review order in ekido-core (`.github/scripts/review_order.py`), to the org page (`.github/profile/README.md`) and, if it goes live, to deploy.json.

All three use the `gh` login of whoever runs them. No token is stored.

## How live moves

The server runs exactly the commits in `deploy.live.json`. `deploy.json` lists what may go there: each repo's branch or tag (`core` is pinned to `tags/v0.4.7`), and the checks that must pass.

**To promote:**
1. In `ekido-infra`: `python tools/promote.py`. It takes the newest commit of every repo, refuses if any listed check has not passed, rewrites `deploy.live.json` and prints a compare link for every repo that moves. `--check` only compares.
2. Open a pull request with that file and paste the printed list into it. Piyush approves it (CODEOWNERS), and squash-merging it is the "haan".
3. Within about 5 minutes the server deploys those commits. The **Deploy** workflow confirms it.

There is no staging server to try a change on first. Before promoting, rely on each repo's CI and local runs; after it, open the changed pages on `https://ekido.xyz`.

**To roll back:** open a pull request that puts the previous commits back into `deploy.live.json` (`git revert` of the promotion). The database keeps its newer columns and the server keeps the newer migration files, so the older code starts on it. A migration must therefore only add things; one that removes or renames a column can't be rolled back this way.

If `version.json` says `failed_sha`, the server refused that release: read `journalctl -u ekido-autodeploy` as under "Deploying".

## Publishing a finished model (serving)

`server/inference/publish_model.py` starts one `llama.cpp` engine per model on a loopback port (`ekido-engine@<id>`) and writes the manifest the Platform reads. A model is listed only after its engine answers. It refuses a GGUF whose SHA-256 differs from the one you give.

```bash
sudo python3 server/inference/publish_model.py publish --model-id <id> --job-id <job> --gguf <file> --sha256 <hex> --mode test
sudo python3 server/inference/publish_model.py unpublish --model-id <id>    # hides it; deletes nothing
sudo python3 server/inference/publish_model.py list
```

**It happens by itself.** Every 2 minutes `ekido-autopublish.timer` runs `/opt/ekido-ops/inference/host_passed_model.py`:
- It takes the newest passed language model, converts it as the user `ekido-llm`, and publishes it for test keys. This takes a few minutes.
- One model is hosted at a time. When the new one answers, the one before it stops and its copy is removed. Its owner can still download it.
- It waits while a final check is running or when less than 4 GB of memory is free. Only the 0.5B model fits on this server.
- When a customer deletes their data, their hosted model goes too.

```bash
sudo python3 /opt/ekido-ops/inference/host_passed_model.py --dry-run   # what would it do now?
journalctl -u ekido-autopublish -n 50
ls /var/lib/ekido-models/not-hosted                                    # jobs that failed, with the reason; delete a file to try again
```
The auto-deploy updates the scripts, not the unit files. The commands above and below are for doing it by hand.

Once per server, before the first publish:
```bash
sudo bash server/install-serving.sh                          # builds llama-server, adds the converter's package, the user, the unit and both settings files
sudo systemctl restart ekido-platform ekido-inference
```
It only adds what is missing, so it is safe to run again. Until a model is published, `/readyz` of the Inference service answers 503: that is expected.

**What the customer sees.** `GET /v1/jobs/<job>` says `serving`: `pending` for up to 60 minutes after the job settles, `ready` when the manifest is there and the engine answers its health check, otherwise `unavailable`. A model that can't be hosted here shows `unavailable` after an hour; the download still works. For a hosted model the job page offers a test or a live key, whichever the model's `--mode` accepts.

Memory: each engine may use up to 3 GB, so a server with 8 GB holds one or two besides everything else.

If memory runs out all the same, the kernel stops the engines, the assistant, the verifiers and the smoke provider before the Coordinator and the Platform (`OOMScoreAdjust` in `server/systemd/`). They start again by themselves. `bootstrap.sh` installs the unit files; the auto-deploy does not, so on a running server copy the changed ones to `/etc/systemd/system/` and run `systemctl daemon-reload`. Each service follows it from its next restart.

## The phone service (bulk runs)

[ekido-devices](https://github.com/ekido-ai/ekido-devices) hands rows of our own sample to invited phones. It runs on port 8030, on this machine only. Phones reach `https://api.ekido.xyz/devices/v1/`; its `/internal` side has no route. It is off until it is set up:

1. Put `ekido-devices` in `deploy.live.json` (`tools/promote.py`) and wait until that release is live.
2. Copy the model to the server and run, from a copy of this repo: `sudo bash server/install-devices.sh <model.gguf> <sha256>`. The model file becomes public.
3. The auto-deploy builds the service within minutes: `curl -s http://127.0.0.1:8030/readyz`.
4. `sudo systemctl restart ekido-platform`. From then on the site offers bulk runs.

**Invite a phone** (works once; the answer is the code to type in the app). The token goes through a pipe, so it never shows in the process list:

```bash
sudo sh -c '. /etc/ekido/devices.env; printf "X-Internal-Token: %s" "$EKIDO_DEVICES_INTERNAL_TOKEN" | curl -s -X POST -H @- http://127.0.0.1:8030/internal/invites'
```

**See or block phones:** the same way, with `GET /internal/devices` and `POST /internal/devices/<id>/block`.

**Switch it off:** move `/etc/ekido/devices-platform.env` away, restart `ekido-platform`, then `systemctl disable --now ekido-devices`. Its tables stay.

**Backups** hold its tables. On a new server run `ONLY=devices bash server/postgres.sh` before a restore; the restore says so if the login is missing.
