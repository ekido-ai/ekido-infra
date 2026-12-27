#!/usr/bin/env bash
# Creates what Ekido needs on Google Cloud. Run from an operator machine that is signed in with `gcloud auth login`:
#   PROJECT=<id> BILLING_ACCOUNT=<id> bash create.sh base      # project, network, KMS key, backup bucket, empty secrets
#   PROJECT=<id> bash create.sh secrets <.env> <escrow.json>   # wallet keys and the escrow ABI, from this machine
#   PROJECT=<id> bash create.sh server                         # the fixed IP and the server. This is what costs money
#   DRY_RUN=1 ...                                              # prints what would run and changes nothing
# Safe to run again: it skips what exists, and it never deletes anything.
#
# Access: only ports 80 and 443 are public. Port 22 answers only Google's login tunnel (IAP), which checks the Google account:
#   gcloud compute ssh ekido-server --project <id> --zone asia-south1-a --tunnel-through-iap
# The server's own account can read Ekido's secrets, use one KMS key, and add and read backups. It cannot delete a backup.
set -euo pipefail
: "${PROJECT:?set PROJECT to the Google Cloud project id}"
REGION="${REGION:-asia-south1}"
ZONE="${ZONE:-asia-south1-a}"
MACHINE="${MACHINE:-e2-standard-4}"
DISK_GB="${DISK_GB:-60}"
BUDGET="${BUDGET:-12500INR}"   # a monthly alert, not a cap; it must be in the billing account's own currency
NAME=ekido-server
BUCKET="$PROJECT-backups"
SA="$NAME@$PROJECT.iam.gserviceaccount.com"
WALLET_SECRETS=(coordinator-private-key verifier-1-key verifier-2-key)
TYPED_SECRETS=(smtp-password razorpay-key-id razorpay-key-secret razorpay-webhook-secret admin-emails)   # an operator types these in the console

g() { gcloud --project "$PROJECT" --quiet "$@"; }
run() { if [ "${DRY_RUN:-0}" = 1 ]; then echo "would run: gcloud $*"; else g "$@"; fi; }
have() { g "$@" >/dev/null 2>&1; }

base() {
  : "${BILLING_ACCOUNT:?set BILLING_ACCOUNT (gcloud billing accounts list)}"
  echo "== project and billing"
  gcloud projects describe "$PROJECT" >/dev/null 2>&1 || run projects create "$PROJECT" --name=Ekido
  run billing projects link "$PROJECT" --billing-account "$BILLING_ACCOUNT" --format='value(billingEnabled)'
  run services enable compute.googleapis.com iap.googleapis.com secretmanager.googleapis.com cloudkms.googleapis.com \
    storage.googleapis.com billingbudgets.googleapis.com
  if [ -z "$(g billing budgets list --billing-account "$BILLING_ACCOUNT" --filter='displayName=ekido-monthly' --format='value(name)' 2>/dev/null)" ]; then
    run billing budgets create --billing-account "$BILLING_ACCOUNT" --display-name=ekido-monthly --budget-amount="$BUDGET" \
      --filter-projects="projects/$PROJECT" --threshold-rule=percent=0.5 --threshold-rule=percent=0.8 --threshold-rule=percent=1.0
  fi

  echo "== network: 80 and 443 for everyone, 22 for Google's login tunnel only"
  have compute networks describe ekido || run compute networks create ekido --subnet-mode=custom
  have compute networks subnets describe ekido --region "$REGION" || run compute networks subnets create ekido --network=ekido --region="$REGION" --range=10.10.0.0/24
  have compute firewall-rules describe ekido-web || run compute firewall-rules create ekido-web --network=ekido --direction=INGRESS \
    --allow=tcp:80,tcp:443 --source-ranges=0.0.0.0/0 --target-tags=ekido
  have compute firewall-rules describe ekido-iap-ssh || run compute firewall-rules create ekido-iap-ssh --network=ekido --direction=INGRESS \
    --allow=tcp:22 --source-ranges=35.235.240.0/20 --target-tags=ekido

  echo "== the server's own account"
  have iam service-accounts describe "$SA" || run iam service-accounts create "$NAME" --display-name="Ekido server"

  echo "== KMS key for job keys, rotated every year"
  have kms keyrings describe ekido --location "$REGION" || run kms keyrings create ekido --location="$REGION"
  have kms keys describe ekido-data --keyring=ekido --location "$REGION" || run kms keys create ekido-data --keyring=ekido --location="$REGION" \
    --purpose=encryption --rotation-period=365d --next-rotation-time="$(date -u -d '+365 days' +%Y-%m-%dT%H:%M:%SZ)"
  run kms keys add-iam-policy-binding ekido-data --keyring=ekido --location="$REGION" --member="serviceAccount:$SA" \
    --role=roles/cloudkms.cryptoKeyEncrypterDecrypter --format=none

  echo "== private backup bucket"
  if ! have storage buckets describe "gs://$BUCKET"; then
    run storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access --public-access-prevention
  fi
  local rules; rules=$(mktemp)
  echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":90,"matchesPrefix":["db/"]}},{"action":{"type":"Delete"},"condition":{"age":180,"matchesPrefix":["artifacts/"]}}]}' > "$rules"
  run storage buckets update "gs://$BUCKET" --lifecycle-file="$rules"
  rm -f "$rules"
  for role in roles/storage.objectCreator roles/storage.objectViewer; do
    run storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$SA" --role="$role" --format=none
  done

  echo "== secrets (names only; the values come later)"
  for s in "${WALLET_SECRETS[@]}" "${TYPED_SECRETS[@]}"; do
    have secrets describe "$s" || run secrets create "$s" --replication-policy=user-managed --locations="$REGION"
    run secrets add-iam-policy-binding "$s" --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor --format=none
  done
  echo "Next: type these in the console (Security, Secret Manager, the secret, New version): ${TYPED_SECRETS[*]}"
}

secrets() {
  local env_file="${1:?usage: create.sh secrets <.env> <GPUChainEscrow.json>}" abi="${2:?usage: create.sh secrets <.env> <GPUChainEscrow.json>}"
  local pair name key
  wallet_key() { sed -n "s/^$1=//p" "$env_file" | tail -1 | tr -d "\r\n\"' "; }
  for pair in coordinator-private-key:COORDINATOR_PRIVATE_KEY verifier-1-key:VERIFIER_1_PRIVATE_KEY verifier-2-key:VERIFIER_2_PRIVATE_KEY; do
    name=${pair%%:*} key=${pair#*:}
    if [ -n "$(g secrets versions list "$name" --filter=state=ENABLED --format='value(name)' --limit=1)" ]; then echo "$name: already has a value, kept"; continue; fi
    # The key goes from the file to Google through pipes only: never an argument, never printed.
    wallet_key "$key" | grep -Eq '^(0x)?[0-9a-fA-F]{64}$' || { echo "$key in $env_file is not a wallet key; stopping"; exit 1; }
    if [ "${DRY_RUN:-0}" = 1 ]; then echo "would store $key as $name"; else wallet_key "$key" | g secrets versions add "$name" --data-file=- --format=none; echo "$name: stored"; fi
  done
  grep -q '"abi"' "$abi" || { echo "$abi is not a contract build file; stopping"; exit 1; }
  run storage cp --no-clobber "$abi" "gs://$BUCKET/setup/GPUChainEscrow.json"
}

server() {
  echo "== fixed IP"
  have compute addresses describe "$NAME" --region "$REGION" || run compute addresses create "$NAME" --region="$REGION"
  echo "== server"
  have compute instances describe "$NAME" --zone "$ZONE" || run compute instances create "$NAME" --zone="$ZONE" --machine-type="$MACHINE" \
    --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud --boot-disk-size="${DISK_GB}GB" --boot-disk-type=pd-balanced \
    --subnet=ekido --address="$NAME" --tags=ekido --service-account="$SA" --scopes=cloud-platform \
    --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring --deletion-protection \
    --metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE,serial-port-enable=FALSE
  [ "${DRY_RUN:-0}" = 1 ] || echo "IP for the DNS records: $(g compute addresses describe "$NAME" --region "$REGION" --format='value(address)')"
}

case "${1:-}" in
  base) base ;;
  secrets) shift; secrets "$@" ;;
  server) server ;;
  *) sed -n '2,7p' "$0"; exit 2 ;;
esac
echo "done"
