#!/usr/bin/env bash
# Creates what Ekido needs in a new AWS account. Run from an operator machine that is signed in with `aws login`:
#   ACCOUNT=<12 digits> BUDGET_EMAIL=<address> bash create.sh base   # role, buckets, KMS key, budget alert, empty secrets
#   ACCOUNT=<12 digits> bash create.sh secrets <.env> <escrow.json>  # wallet keys and the escrow ABI, from this machine
#   ACCOUNT=<12 digits> bash create.sh server                        # the server and its fixed IP. This is what costs money
#   DRY_RUN=1 ...                                                    # prints what would run and changes nothing
# ACCOUNT must be the account you are signed in to, so this can never run on another one by mistake.
# Safe to run again: it skips what exists, and it never deletes anything on AWS.
#
# Access: only ports 80 and 443 are public. There is no SSH; get in with `aws ssm start-session --target <instance id>`.
# The server's role can read /ekido parameters, use one KMS key, and add and read backups. It cannot delete a backup.
set -euo pipefail
: "${ACCOUNT:?set ACCOUNT to the 12-digit AWS account id}"
HERE=$(cd "$(dirname "$0")" && pwd)
export AWS_DEFAULT_REGION=ap-south-1 AWS_PAGER="" PYTHONUTF8=1
INSTANCE_TYPE="${INSTANCE_TYPE:-m7i-flex.xlarge}"
DISK_GB="${DISK_GB:-60}"
BUDGET_USD="${BUDGET_USD:-150}"   # a monthly alert, not a cap
NAME=ekido-server
BACKUPS="ekido-backups-$ACCOUNT"
CHECKPOINTS="ekido-checkpoints-$ACCOUNT"
TYPED_SECRETS=(smtp-password razorpay-key-id razorpay-key-secret razorpay-webhook-secret admin-emails)   # an operator types these in the console

umask 077
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
# Git Bash on Windows would rewrite arguments such as /ekido/server/... into Windows paths.
a() { MSYS_NO_PATHCONV=1 aws "$@"; }
run() { if [ "${DRY_RUN:-0}" = 1 ]; then echo "would run: aws $*"; else a "$@"; fi; }
have() { a "$@" >/dev/null 2>&1; }
file() { if command -v cygpath >/dev/null; then echo "file://$(cygpath -w "$1")"; else echo "file://$1"; fi; }
json() { cat > "$TMP/$1"; file "$TMP/$1"; }   # json <name> < text: a private file for one argument

signed_in=$(a sts get-caller-identity --query Account --output text | tr -d '\r')
[ "$signed_in" = "$ACCOUNT" ] || { echo "signed in to account ${signed_in:-none}, not $ACCOUNT; stopping"; exit 1; }

bucket() {  # bucket <name> <lifecycle rules>
  have s3api head-bucket --bucket "$1" || run s3api create-bucket --bucket "$1" --create-bucket-configuration "LocationConstraint=$AWS_DEFAULT_REGION" --output text
  run s3api put-public-access-block --bucket "$1" --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  run s3api put-bucket-ownership-controls --bucket "$1" --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
  run s3api put-bucket-lifecycle-configuration --bucket "$1" --lifecycle-configuration "$(json "$1.json" <<< "$2")"
}

base() {
  echo "== buckets"
  bucket "$BACKUPS" '{"Rules":[{"ID":"db-90d","Status":"Enabled","Filter":{"Prefix":"db/"},"Expiration":{"Days":90}},{"ID":"artifacts-180d","Status":"Enabled","Filter":{"Prefix":"artifacts/"},"Expiration":{"Days":180}}]}'
  bucket "$CHECKPOINTS" '{"Rules":[{"ID":"purge-quarantine-30d","Status":"Enabled","Filter":{"Prefix":"quarantine/"},"Expiration":{"Days":30}},{"ID":"abort-incomplete-uploads","Status":"Enabled","Filter":{"Prefix":""},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}'

  echo "== the server's role"
  have iam get-role --role-name "$NAME" || run iam create-role --role-name "$NAME" --output text --query Role.Arn \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
  run iam attach-role-policy --role-name "$NAME" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
  run iam put-role-policy --role-name "$NAME" --policy-name ekido-server --policy-document "$(json role.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Sid":"BackupsNoDelete","Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:ListBucket"],"Resource":["arn:aws:s3:::$BACKUPS","arn:aws:s3:::$BACKUPS/*"]},
 {"Sid":"CheckpointBlobs","Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:DeleteObject"],"Resource":"arn:aws:s3:::$CHECKPOINTS/blobs/*"},
 {"Sid":"QuarantineNoDelete","Effect":"Allow","Action":["s3:PutObject","s3:GetObject"],"Resource":"arn:aws:s3:::$CHECKPOINTS/quarantine/*"},
 {"Sid":"CheckpointList","Effect":"Allow","Action":"s3:ListBucket","Resource":"arn:aws:s3:::$CHECKPOINTS"},
 {"Sid":"ReadParameters","Effect":"Allow","Action":["ssm:GetParameter"],"Resource":"arn:aws:ssm:$AWS_DEFAULT_REGION:$ACCOUNT:parameter/ekido/*"}]}
EOF
)"
  if ! have iam get-instance-profile --instance-profile-name "$NAME"; then
    run iam create-instance-profile --instance-profile-name "$NAME" --output text --query InstanceProfile.Arn
    run iam add-role-to-instance-profile --instance-profile-name "$NAME" --role-name "$NAME"
  fi

  echo "== KMS key, encrypted and HTTPS-only buckets"
  bash "$HERE/kms-hardening.sh"

  echo "== secrets (names only; the values come later)"
  for s in "${TYPED_SECRETS[@]}"; do
    have ssm get-parameter --name "/ekido/server/$s" || run ssm put-parameter --name "/ekido/server/$s" --type SecureString --value unset --output text
  done

  # By name: an account with no budget at all answers "None", which is not the same as an empty answer.
  if ! have budgets describe-budget --account-id "$ACCOUNT" --budget-name ekido-monthly; then
    echo "== budget alert"
    : "${BUDGET_EMAIL:?set BUDGET_EMAIL: where the spending alerts go}"
    # Credits are left out of the sum: with them in, the cost stays near 0 and no alert comes until they have run out.
    run budgets create-budget --account-id "$ACCOUNT" \
      --budget "{\"BudgetName\":\"ekido-monthly\",\"BudgetLimit\":{\"Amount\":\"$BUDGET_USD\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\",\"CostTypes\":{\"IncludeCredit\":false,\"IncludeRefund\":false}}" \
      --notifications-with-subscribers "$(for t in ACTUAL:50 ACTUAL:80 ACTUAL:100 FORECASTED:100; do
        printf '{"Notification":{"NotificationType":"%s","ComparisonOperator":"GREATER_THAN","Threshold":%s,"ThresholdType":"PERCENTAGE"},"Subscribers":[{"SubscriptionType":"EMAIL","Address":"%s"}]}\n' "${t%%:*}" "${t#*:}" "$BUDGET_EMAIL"
      done | sed '$!s/$/,/; 1s/^/[/; $s/$/]/' | json notify.json)"
  fi
  echo "Next: type these in the console (Systems Manager, Parameter Store, /ekido/server/<name>, Edit): ${TYPED_SECRETS[*]}"
}

secrets() {
  local env_file="${1:?usage: create.sh secrets <.env> <GPUChainEscrow.json>}" abi="${2:?usage: create.sh secrets <.env> <GPUChainEscrow.json>}"
  local pair name key
  wallet_key() { sed -n "s/^$1=//p" "$env_file" | tail -1 | tr -d "\r\n\"' "; }
  for pair in coordinator-private-key:COORDINATOR_PRIVATE_KEY verifier-1-key:VERIFIER_1_PRIVATE_KEY verifier-2-key:VERIFIER_2_PRIVATE_KEY; do
    name=${pair%%:*} key=${pair#*:}
    if have ssm get-parameter --name "/ekido/server/$name"; then echo "$name: already has a value, kept"; continue; fi
    wallet_key "$key" | grep -Eq '^(0x)?[0-9a-fA-F]{64}$' || { echo "$key in $env_file is not a wallet key; stopping"; exit 1; }
    if [ "${DRY_RUN:-0}" = 1 ]; then echo "would store $key as $name"; continue; fi
    # The AWS CLI cannot read a value from a pipe on Windows, so the key goes through a private file that is removed at once:
    # never an argument, never printed.
    wallet_key "$key" > "$TMP/key"
    a ssm put-parameter --name "/ekido/server/$name" --type SecureString --value "$(file "$TMP/key")" --output text >/dev/null
    rm -f "$TMP/key"
    echo "$name: stored"
  done
  grep -q '"abi"' "$abi" || { echo "$abi is not a contract build file; stopping"; exit 1; }
  if command -v cygpath >/dev/null; then abi=$(cygpath -w "$abi"); fi
  run s3 cp "$abi" "s3://$BACKUPS/setup/GPUChainEscrow.json" --only-show-errors
}

server() {
  local vpc sg ami id ip
  echo "== firewall: 80 and 443 only"
  sg=$(a ec2 describe-security-groups --filters Name=group-name,Values=ekido-web --query 'SecurityGroups[0].GroupId' --output text | tr -d '\r')
  if [ "$sg" = None ]; then
    vpc=$(a ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text | tr -d '\r')
    [ "$vpc" != None ] || { echo "this account has no default network in $AWS_DEFAULT_REGION; stopping"; exit 1; }
    sg=$(run ec2 create-security-group --group-name ekido-web --description "Ekido server: HTTP and HTTPS only, no SSH" --vpc-id "$vpc" --query GroupId --output text | tr -d '\r')
    [ "${DRY_RUN:-0}" = 1 ] && { echo "$sg"; sg=sg-dry-run; }
    run ec2 authorize-security-group-ingress --group-id "$sg" --query Return --output text --ip-permissions \
      'IpProtocol=tcp,FromPort=80,ToPort=80,IpRanges=[{CidrIp=0.0.0.0/0}]' 'IpProtocol=tcp,FromPort=443,ToPort=443,IpRanges=[{CidrIp=0.0.0.0/0}]'
  fi

  echo "== server"
  id=$(a ec2 describe-instances --filters "Name=tag:Name,Values=$NAME" Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[0].Instances[0].InstanceId' --output text | tr -d '\r')
  if [ "$id" = None ]; then
    ami=$(a ssm get-parameter --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id --query Parameter.Value --output text | tr -d '\r')
    id=$(run ec2 run-instances --image-id "$ami" --instance-type "$INSTANCE_TYPE" --security-group-ids "$sg" --iam-instance-profile "Name=$NAME" \
      --block-device-mappings "[{\"DeviceName\":\"/dev/sda1\",\"Ebs\":{\"VolumeSize\":$DISK_GB,\"VolumeType\":\"gp3\",\"Encrypted\":true,\"DeleteOnTermination\":true}}]" \
      --metadata-options HttpTokens=required,HttpEndpoint=enabled --disable-api-termination \
      --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME},{Key=project,Value=ekido}]" --query 'Instances[0].InstanceId' --output text | tr -d '\r')
  fi
  echo "instance: $id"
  [ "${DRY_RUN:-0}" = 1 ] && { echo "would run: wait for it, then allocate a fixed IP and attach it"; return; }
  a ec2 wait instance-running --instance-ids "$id"

  echo "== fixed IP"
  ip=$(a ec2 describe-addresses --filters "Name=tag:Name,Values=$NAME" --query 'Addresses[0].AllocationId' --output text | tr -d '\r')
  [ "$ip" != None ] || ip=$(a ec2 allocate-address --domain vpc --tag-specifications "ResourceType=elastic-ip,Tags=[{Key=Name,Value=$NAME}]" --query AllocationId --output text | tr -d '\r')
  a ec2 associate-address --instance-id "$id" --allocation-id "$ip" --query AssociationId --output text >/dev/null
  echo "IP for the DNS records: $(a ec2 describe-addresses --allocation-ids "$ip" --query 'Addresses[0].PublicIp' --output text)"
}

case "${1:-}" in
  base) base ;;
  secrets) shift; secrets "$@" ;;
  server) server ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
echo "done"
