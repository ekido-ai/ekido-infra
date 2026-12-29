#!/usr/bin/env bash
# One-time serving install for a finished-model host (ekido-internal #192, item 1).
#
# Automates the manual "Once per server, before the first publish" steps in
# ekido-infra's RUNBOOK ("Publishing a finished model (serving)"):
#   1. llama-server built, and the one package its converter needs (server/assistant/assistant-engine.sh build -> /opt/llama.cpp/bin/llama-server)
#   2. the ekido-llm user exists
#   3. the ekido-engine@.service unit installed + daemon-reload
#   4. /etc/ekido/inference.env with the authority URL and a shared internal token,
#      and the models root created
# Idempotent: every step skips work already done. Run as root on the target server
# from an ekido-infra checkout. The token is generated once, stored root-only, and
# never printed. Step 5 gives the Platform the same token and the models folder. Restart
# ekido-platform and ekido-inference afterwards: the script restarts nothing by itself.
set -euo pipefail

[ "$(id -u)" = "0" ] || { echo "run as root" >&2; exit 1; }
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# Works from the infra repo root or from server/: the root is the nearest
# ancestor that holds server/assistant/assistant-engine.sh.
INFRA_ROOT="$SCRIPT_DIR"
while [ "$INFRA_ROOT" != "/" ] && [ ! -f "$INFRA_ROOT/server/assistant/assistant-engine.sh" ]; do
  INFRA_ROOT="$(dirname "$INFRA_ROOT")"
done
[ -f "$INFRA_ROOT/server/assistant/assistant-engine.sh" ] || { echo "run from an ekido-infra checkout" >&2; exit 1; }
MODELS_ROOT="/var/lib/ekido-inference-models"
ENV_FILE="/etc/ekido/inference.env"
ENGINES_DIR="/etc/ekido/engines"
PLATFORM_ENV="/etc/ekido/inference-platform.env"

echo "== 1. llama-server =="
if [ -x /opt/llama.cpp/bin/llama-server ]; then
  echo "already built: /opt/llama.cpp/bin/llama-server"
else
  bash "$INFRA_ROOT/server/assistant/assistant-engine.sh" build
fi

# llama.cpp's converter imports sentencepiece for every model, also for those that don't use it. It gets a folder of its
# own: the packages in /opt/ekido/venv decide the checkers' scores, so nothing is added there.
if [ -d /opt/llama.cpp/convert-packages/sentencepiece ]; then
  echo "converter package already installed"
else
  /opt/ekido/venv/bin/python -m pip install -q --no-deps --only-binary :all: --require-hashes --target /opt/llama.cpp/convert-packages \
    -r <(echo "sentencepiece==0.2.1 --hash=sha256:0cdfecef430d985f1c2bcbfff3defd1d95dae876fbd0173376012d2d7d24044b")
  chmod -R a+rX /opt/llama.cpp/convert-packages
  echo "converter package installed"
fi

echo "== 2. ekido-llm user =="
if id ekido-llm >/dev/null 2>&1; then
  echo "user ekido-llm already exists"
else
  useradd --system --no-create-home --shell /usr/sbin/nologin ekido-llm
  echo "created system user ekido-llm"
fi

echo "== 3. ekido-engine@ unit =="
install -m 0644 "$INFRA_ROOT/server/systemd/ekido-engine@.service" /etc/systemd/system/ekido-engine@.service
systemctl daemon-reload
echo "unit installed"

echo "== 4. inference env + models root =="
install -d -m 0755 /etc/ekido "$ENGINES_DIR"
install -d -m 0755 "$MODELS_ROOT"  # root writes it; publish_model.py lets only the Platform read each file
# Add only what is missing: this file may already hold other settings.
umask 077
touch "$ENV_FILE"; chmod 0600 "$ENV_FILE"
[ -z "$(tail -c 1 "$ENV_FILE")" ] || echo >> "$ENV_FILE"  # its last line may have no line end
grep -q '^EKIDO_INFERENCE_AUTHORITY_URL=' "$ENV_FILE" || echo "EKIDO_INFERENCE_AUTHORITY_URL=http://127.0.0.1:8010" >> "$ENV_FILE"
if grep -q '^EKIDO_INFERENCE_INTERNAL_TOKEN=' "$ENV_FILE"; then
  echo "$ENV_FILE already has a token; keeping it"
else
  echo "EKIDO_INFERENCE_INTERNAL_TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> "$ENV_FILE"
  echo "token generated in $ENV_FILE (not printed)"
fi

echo "== 5. the Platform's side =="
touch "$PLATFORM_ENV"; chmod 0600 "$PLATFORM_ENV"
[ -z "$(tail -c 1 "$PLATFORM_ENV")" ] || echo >> "$PLATFORM_ENV"
grep -q '^INFERENCE_MODELS_ROOT=' "$PLATFORM_ENV" || echo "INFERENCE_MODELS_ROOT=$MODELS_ROOT" >> "$PLATFORM_ENV"
token=$(sed -n 's/^EKIDO_INFERENCE_INTERNAL_TOKEN=//p' "$ENV_FILE" | tail -1)
if ! grep -q '^INFERENCE_INTERNAL_TOKEN=' "$PLATFORM_ENV"; then
  printf 'INFERENCE_INTERNAL_TOKEN=%s\n' "$token" >> "$PLATFORM_ENV"
  echo "$PLATFORM_ENV has the token (not printed)"
elif [ "$(sed -n 's/^INFERENCE_INTERNAL_TOKEN=//p' "$PLATFORM_ENV" | tail -1)" != "$token" ]; then
  echo "the tokens in $ENV_FILE and $PLATFORM_ENV differ; the services would refuse each other" >&2; exit 1
fi

cat <<'EOF'
Done. Restart the services so they read the new settings:
  systemctl restart ekido-platform ekido-inference
Then publish a model with server/inference/publish_model.py.
EOF
