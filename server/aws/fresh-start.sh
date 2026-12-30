#!/usr/bin/env bash
# Starts Ekido on a server in a new AWS account with an EMPTY database. Run as root on the server, from a copy of this repo, after
# create.sh (all three parts) and bootstrap.sh:
#   bash server/aws/fresh-start.sh
#   ALLOW_MISSING=1 bash server/aws/fresh-start.sh    # start without email or payments while their secrets are not typed in yet
# If there is an old backup, use restore.sh instead.
#
# Safe to run again: settings are written again from Parameter Store (so this is also how a changed secret reaches the server), and
# the database, the generated tokens and the passwords are kept. No secret is printed or passed as an argument.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
APP=/opt/ekido
PY=$APP/venv/bin/python
export PYTHONPATH=$APP/packages/ekido_core
SITE=ekido.xyz
API=api.ekido.xyz
ESCROW=0x1BF65f755457a92850009c88AFb337Ec57745a22
ANCHOR=0x106Fca32CCf05Dd965B1274E9F2D3B650dDE7115
REGISTRY=0xcdf927CE0D885552529C5463993e64429a51c2Ff
FEE_RECIPIENT=0x915f91f109980C5E810507feD50d5D364d15E074
RPC=https://sepolia.base.org

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
[ -x "$PY" ] || { echo "run bootstrap.sh first"; exit 1; }
[ "$(cat /etc/ekido/environment 2>/dev/null)" = live ] || { echo "write 'live' to /etc/ekido/environment before bootstrap.sh, so the server follows deploy.live.json"; exit 1; }

TOKEN=$(curl -fsS --max-time 10 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' http://169.254.169.254/latest/api/token) || { echo "this is not an AWS server"; exit 1; }
meta() { curl -fsS --max-time 10 -H "X-aws-ec2-metadata-token: $TOKEN" "http://169.254.169.254/latest/$1"; }
REGION=$(meta meta-data/placement/region)
MY_IP=$(meta meta-data/public-ipv4)
ACCOUNT=$(meta dynamic/instance-identity/document | jq -r .accountId)
BUCKET=ekido-backups-$ACCOUNT
KMS_KEY=alias/ekido-data
export AWS_DEFAULT_REGION=$REGION AWS_PAGER=""
PATH=$PATH:/snap/bin

# The snap-packaged AWS CLI writes nothing when its output goes straight to a file, so it is always read through a pipe.
# create.sh stores "unset" until someone types the real value.
raw_secret() { aws ssm get-parameter --name "/ekido/server/$1" --with-decryption --query Parameter.Value --output text 2>/dev/null; }
secret() { raw_secret "$1" | tr -d '\r\n ' | sed 's/^unset$//'; }

# A bad address stops the platform at startup, so this is the platform's own rule (EMAIL in accounts.py). Never log the rejected values.
admin_emails() {
  jq -Rsc '
    split(",") | map(gsub("^\\s+|\\s+$"; "") | select(. != "")) as $entries
    | ($entries | map(select(test("^[^@\\s]{1,64}@[^@\\s]{1,253}\\.[^@\\s]{2,}$")))) as $valid
    | (($entries | length) - ($valid | length)) as $skipped
    | (select($skipped > 0) | "Warning: skipped \($skipped) invalid entries. Correct /ekido/server/admin-emails.\n" | stderr | empty),
      $valid'
}

echo "== swap"
if [ ! -f /swapfile ]; then
  fallocate -l 4G /swapfile; chmod 600 /swapfile; mkswap /swapfile >/dev/null
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon --show=NAME --noheadings | grep -qx /swapfile || swapon /swapfile

echo "== escrow ABI"
install -d "$APP/contracts/out/GPUChainEscrow.sol"
aws s3 cp "s3://$BUCKET/setup/GPUChainEscrow.json" - | cat > "$APP/contracts/out/GPUChainEscrow.sol/GPUChainEscrow.json"
jq -e '.abi | length > 0' "$APP/contracts/out/GPUChainEscrow.sol/GPUChainEscrow.json" >/dev/null

echo "== secrets"
umask 077
declare -A S
missing=()
for name in coordinator-private-key verifier-1-key verifier-2-key; do
  S[$name]=$(secret "$name") || true
  [ -n "${S[$name]}" ] || { echo "the secret $name has no value: run create.sh secrets"; exit 1; }
done
for name in smtp-password razorpay-key-id razorpay-key-secret razorpay-webhook-secret; do
  S[$name]=$(secret "$name") || true
  [ -n "${S[$name]}" ] || missing+=("$name")
done
if ! S[admin-emails]=$(raw_secret admin-emails) || [[ ${S[admin-emails]} =~ ^[[:space:]]*(unset[[:space:]]*)?$ ]]; then
  S[admin-emails]=''
  missing+=(admin-emails)
fi
if [ ${#missing[@]} -gt 0 ]; then
  echo "no value yet for: ${missing[*]}"
  [ "${ALLOW_MISSING:-0}" = 1 ] || { echo "type them in Parameter Store, or run with ALLOW_MISSING=1"; exit 1; }
fi
case "${S[razorpay-key-id]}" in ''|rzp_test_*) ;; *) echo "razorpay-key-id is not a test key: only test mode is allowed"; exit 1 ;; esac

# Tokens the two services share. Made once, on this server, and kept.
[ -s /etc/ekido/generated.env ] || "$PY" -c 'import secrets
for name in ("API_TOKEN", "INTERNAL_TOKEN"): print(f"{name}={secrets.token_urlsafe(32)}")' > /etc/ekido/generated.env
. /etc/ekido/generated.env
address() { WALLET_KEY="${S[$1]}" "$PY" -c 'import os; from eth_account import Account; print(Account.from_key(os.environ["WALLET_KEY"]).address)'; }
VERIFIERS="$(address verifier-1-key),$(address verifier-2-key)"

{
  printf '%s\n' CHAIN_ID=84532 "RPC_URL=$RPC" "ESCROW_ADDRESS=$ESCROW" "ANCHOR_ADDRESS=$ANCHOR" EXPLORER_URL=https://sepolia.basescan.org \
    "VERIFIER_ADDRESSES=$VERIFIERS" VERIFIER_QUORUM=2 PROTOCOL_FEE_BPS=800 "PROTOCOL_FEE_RECIPIENT=$FEE_RECIPIENT" \
    INDEX_ENABLED=true "INDEX_ADDRESSES=$ESCROW,$REGISTRY" INDEX_FROM_BLOCK=55622043 \
    INDEX_RPC_URL=https://base-sepolia.gateway.tenderly.co \
    PUBLIC_READ=true "CORS_ORIGINS=[\"https://$SITE\"]" PLATFORM_URL=http://127.0.0.1:8010 \
    JOB_KEY_WRAP=kms "KMS_KEY_ID=$KMS_KEY" "KMS_REGION=$REGION"
  printf 'COORDINATOR_PRIVATE_KEY=%s\nAPI_TOKEN=%s\nPLATFORM_INTERNAL_TOKEN=%s\n' "${S[coordinator-private-key]}" "$API_TOKEN" "$INTERNAL_TOKEN"
} > /etc/ekido/coordinator.env

{
  printf '%s\n' "SITE_URL=https://$SITE" "CORS_ORIGINS=[\"https://$SITE\"]" 'EMAIL_FROM="Ekido <teamekido@gmail.com>"' "INTERNAL_TOKEN=$INTERNAL_TOKEN"
  if [ -n "${S[smtp-password]}" ]; then
    printf 'EMAIL_SENDER=smtp\nSMTP_HOST=smtp.gmail.com\nSMTP_PORT=587\nSMTP_USER=teamekido@gmail.com\nSMTP_PASSWORD=%s\n' "${S[smtp-password]}"
  else
    echo EMAIL_SENDER=none   # never "log" here: that would write working sign-in links to the journal
  fi
  printf 'RAZORPAY_KEY_ID=%s\nRAZORPAY_KEY_SECRET=%s\nRAZORPAY_WEBHOOK_SECRET=%s\n' "${S[razorpay-key-id]}" "${S[razorpay-key-secret]}" "${S[razorpay-webhook-secret]}"
  echo DATA_KEY_WRAP=kms   # customer datasets are stored locked; without this line the locked ones can't be read
  admins=$(printf '%s' "${S[admin-emails]}" | admin_emails)
  printf 'ADMIN_EMAILS=%s\n' "$admins"
} > /etc/ekido/platform.env

for n in 1 2; do
  printf 'VERIFIER_KEY=%s\nVERIFIER_RPC_URL=%s\nVERIFIER_CHAIN_ID=84532\nVERIFIER_ESCROW_ADDRESS=%s\n' "${S[verifier-$n-key]}" "$RPC" "$ESCROW" > "/etc/ekido/verifier-$n.env"
done
printf 'BACKUP_S3_BUCKET=%s\n' "$BUCKET" > /etc/ekido/backup.env
printf 'ARTIFACT_S3_BUCKET=%s\nARTIFACT_S3_REGION=%s\n' "ekido-checkpoints-$ACCOUNT" "$REGION" > /etc/ekido/storage.env   # checkpoints go straight to S3
unset S API_TOKEN INTERNAL_TOKEN
umask 022

echo "== a real lock and unlock with KMS"
KMS_KEY="$KMS_KEY" KMS_REGION="$REGION" "$PY" - <<'PY'
import os
from ekido_core import jobkeys
wrapper, key = jobkeys.KmsWrapper.from_boto3(region_name=os.environ["KMS_REGION"], key_id=os.environ["KMS_KEY"]), jobkeys.create_job_key()
wrapped = jobkeys.wrap_job_key(key, "fresh-start-check", wrapper)
assert jobkeys.unwrap_job_key(wrapped, "fresh-start-check", wrapper).identity == key.identity
try:
    jobkeys.unwrap_job_key(wrapped, "another-job", wrapper)
except jobkeys.JobKeyError:
    print("KMS: works, and refuses another job's key")
else:
    raise SystemExit("KMS opened a key for the wrong job; stopping")
PY

echo "== database and cache"
NO_RESTART=1 bash "$HERE/postgres.sh"
bash "$HERE/valkey.sh"

echo "== start"
ready() {  # ready <unit> <port>
  systemctl restart "$1"
  for _ in $(seq 1 90); do [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:$2/readyz")" = 200 ] && { echo "$1: ready"; return; }; sleep 2; done
  echo "$1 is not ready: journalctl -u $1 -n 40"; exit 1
}
systemctl daemon-reload
ready ekido-platform 8010
ready ekido-coordinator 8003
systemctl restart ekido-inference ekido-web ekido-verifier@1 ekido-verifier@2
systemctl enable --now ekido-backup.timer ekido-monitor.timer ekido-retention.timer ekido-erasure.timer ekido-reconcile.timer
sleep 8
for u in ekido-coordinator ekido-platform ekido-inference ekido-web ekido-verifier@1 ekido-verifier@2; do echo "$u: $(systemctl is-active "$u" || true)"; done

echo "== HTTPS"
# Without the DNS records every certificate request fails, and Let's Encrypt limits failed requests. So Caddy waits for them.
# It asks the domain's own nameserver, as the certificate authority does: AWS's cache can keep an old address for an hour.
here=1; dns=$(dig +short +time=5 SOA "$SITE" | awk 'NR==1{print $1}')
for host in $SITE $API; do [ -n "$dns" ] && [ "$(dig +short +time=5 "@$dns" "$host" A | tail -1)" = "$MY_IP" ] || { here=0; echo "$host does not point to $MY_IP yet"; }; done
if [ $here = 1 ]; then
  systemctl enable --now caddy; systemctl restart caddy
  echo "Next: check https://$API/sepolia/readyz, then: systemctl start ekido-smoke-provider ekido-autodeploy.timer"
else
  systemctl disable --now caddy   # disabled too, so a restart of the server does not start it early
  echo "Next: point the DNS records here, wait for them, and run this again."
fi
