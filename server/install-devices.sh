#!/usr/bin/env bash
# One-time setup of the phone service (ekido-devices, port 8030) on a server that already runs Ekido. Run as root, from a copy of this repo:
#   bash server/install-devices.sh <model.gguf> <its sha256>
#
# It makes a database login that sees only its own tables, a token shared with the Platform, the public model file and the route.
# It builds nothing: it asks the auto-deploy to run again, and that builds the commit of ekido-devices in deploy.live.json.
# The Platform offers bulk runs only after its next restart, so nobody sees them before the service answers.
# Safe to run again: logins and tokens are kept, and never printed. To change the model, run it again with the new file.
set -euo pipefail
MODEL="${1:?usage: install-devices.sh <model.gguf> <sha256>}"
SHA256="${2:?usage: install-devices.sh <model.gguf> <sha256>}"
HERE=$(cd "$(dirname "$0")" && pwd)
MODELS=/var/lib/ekido-phone-models   # everything in it is public
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
[ -x /opt/ekido/venv/bin/python ] || { echo "run bootstrap.sh first"; exit 1; }

echo "== model"
[[ "$SHA256" =~ ^[0-9a-f]{64}$ ]] || { echo "the sha256 must be 64 small hex characters"; exit 1; }
[ "$(sha256sum < "$MODEL" | cut -d' ' -f1)" = "$SHA256" ] || { echo "the model file does not match that sha256"; exit 1; }
[ "$(head -c 4 "$MODEL")" = GGUF ] || { echo "this is not a GGUF file"; exit 1; }
BYTES=$(stat -c %s "$MODEL")
install -d -m 0755 "$MODELS"
if [ ! -s "$MODELS/$SHA256.gguf" ]; then
  install -m 0644 "$MODEL" "$MODELS/.new"; mv "$MODELS/.new" "$MODELS/$SHA256.gguf"
fi

echo "== database login"
ONLY=devices bash "$HERE/postgres.sh"

echo "== settings"
API_HOST=api.ekido.xyz
[ -f /etc/ekido/site.env ] && . /etc/ekido/site.env
umask 077
[ -s /etc/ekido/devices.env ] || /opt/ekido/venv/bin/python -c 'import secrets; print("EKIDO_DEVICES_INTERNAL_TOKEN=" + secrets.token_urlsafe(32))' > /etc/ekido/devices.env
{
  echo DEVICES_URL=http://127.0.0.1:8030
  sed -n 's/^EKIDO_DEVICES_INTERNAL_TOKEN=/DEVICES_TOKEN=/p' /etc/ekido/devices.env
  printf 'BULK_MODEL_SHA256=%s\nBULK_MODEL_BYTES=%s\nBULK_MODEL_URL=https://%s/devices/models/%s.gguf\n' "$SHA256" "$BYTES" "$API_HOST" "$SHA256"
} > /etc/ekido/devices-platform.env
umask 022

echo "== units"
for unit in ekido-devices.service ekido-platform.service; do
  sed 's/\r$//' "$HERE/systemd/$unit" > "/etc/systemd/system/$unit"; chmod 0644 "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable ekido-devices

echo "== route"
sed 's/\r$//' "$HERE/Caddyfile" > /etc/caddy/Caddyfile.new
( set -a; [ ! -f /etc/ekido/site.env ] || . /etc/ekido/site.env; caddy validate --config /etc/caddy/Caddyfile.new --adapter caddyfile >/dev/null )
cp -a /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.before-devices-$(date -u +%Y%m%d-%H%M%S)"
mv /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile
systemctl reload caddy

echo "== build, by the auto-deploy"
if [ -x /opt/ekido/bin/ekido-devices ]; then
  systemctl restart ekido-devices
else
  : > /var/lib/ekido-autodeploy/deployed   # the same release again: what is already there is skipped, the phone service is built
fi
cat <<'NEXT'
Next, once `curl -s http://127.0.0.1:8030/readyz` answers:
  systemctl restart ekido-platform     # from then on the site offers bulk runs
Then make an invite for a phone: see "The phone service" in RUNBOOK.md.
NEXT
