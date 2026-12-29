#!/usr/bin/env bash
# Every 5 minutes: is everything a job and a payout depend on healthy? Problems go to the journal at error
# priority (journalctl -t ekido-monitor -p err) and to a status file. No external alerting is configured.
set -u
OUT=/var/lib/ekido-monitor
mkdir -p "$OUT"
problems=()
services=(coordinator:8003 platform:8010)
systemctl is-enabled --quiet ekido-devices 2>/dev/null && services+=(devices:8030)   # only where phones are served
for service in "${services[@]}"; do
  ready=$(curl -s -m 15 -w '\n%{http_code}' "http://127.0.0.1:${service#*:}/readyz")
  code=${ready##*$'\n'}; body=${ready%$'\n'*}
  [ "$code" = "200" ] || problems+=("${service%:*} readyz $code: $(printf '%s' "$body" | python3 -c 'import json,sys; print(", ".join(k + ": " + str(v["detail"]) for k, v in json.load(sys.stdin)["checks"].items() if not v["ok"]))' 2>/dev/null || echo "no answer it can read")")
done
for svc in ekido-coordinator ekido-platform ekido-verifier@1 ekido-verifier@2 ekido-web ekido-inference ekido-devices ekido-smoke-provider caddy; do
  # A verifier unit that is not enabled here runs on another host (live's verifiers moved, ekido-internal#193): the poll check below covers them.
  case "$svc" in ekido-verifier@*|ekido-inference|ekido-devices) systemctl is-enabled --quiet "$svc" 2>/dev/null || continue ;; esac
  systemctl is-active --quiet "$svc" || problems+=("service $svc is $(systemctl is-active "$svc")")
done
# Work that runs on a timer: a failed run stays failed until the next good one. A timer this server does not have is not a problem.
for task in ekido-backup ekido-retention ekido-erasure ekido-reconcile; do
  systemctl is-enabled --quiet "$task.timer" 2>/dev/null || continue
  systemctl is-active --quiet "$task.timer" || problems+=("$task.timer is enabled but not running")
  ! systemctl is-failed --quiet "$task.service" || problems+=("the last run of $task failed: journalctl -u $task")
done
# Are a quorum of verifiers polling, wherever they run? Two bad reads in a row (this run and the last), so a coordinator restart, after which
# nobody has polled yet, does not alert. A coordinator that does not know the route (older code) is not counted as a problem.
vs=$(curl -s -m 10 "http://127.0.0.1:8003/verifiers/status?within_seconds=300" 2>/dev/null)
read -r quorum polled <<<"$(printf '%s' "$vs" | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin); print(d["quorum"] or 0, d["polled_recently"])
except Exception:
    print(0, 0)' 2>/dev/null)"
if [ "${quorum:-0}" -ge 1 ] && [ "${polled:-0}" -lt "$quorum" ]; then
  if [ -f "$OUT/verifiers-low" ]; then problems+=("only ${polled} of the ${quorum} verifiers needed polled in the last 5 minutes: no final check can finish"); fi
  : > "$OUT/verifiers-low"
else
  rm -f "$OUT/verifiers-low"
fi
SITE_HOST=ekido.xyz
API_HOST=api.ekido.xyz
[ -f /etc/ekido/site.env ] && . /etc/ekido/site.env   # Host names, if they differ from the defaults.
for url in "https://$SITE_HOST/" "https://$API_HOST/sepolia/healthz"; do
  c=$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$url"); [ "$c" = "200" ] || problems+=("$url answered $c")
done
free_pct=$(df --output=pcent / | tail -1 | tr -dc '0-9'); [ "$free_pct" -lt 85 ] || problems+=("root disk ${free_pct}% used")
now=$(date -u +%FT%TZ)
ALERT_WEBHOOK_URL=""
[ -f /etc/ekido/monitor.env ] && . /etc/ekido/monitor.env
send_alert() {
  local payload="$1"
  case "$ALERT_WEBHOOK_URL" in
    https://*) curl -fsS -m 10 -H 'Content-Type: application/json' -d "$payload" "$ALERT_WEBHOOK_URL" >/dev/null 2>&1 || logger -t ekido-monitor -p user.warning "alert webhook delivery failed" ;;
    "") ;;
    *) logger -t ekido-monitor -p user.warning "ALERT_WEBHOOK_URL ignored (must use https://)" ;;
  esac
}
if [ ${#problems[@]} -eq 0 ]; then
  printf '{"checked":"%s","ok":true,"problems":[]}\n' "$now" > "$OUT/last.json"
  logger -t ekido-monitor -p user.info "all healthy"
  if [ -f "$OUT/alerted" ]; then
    rm -f "$OUT/alerted"
    send_alert "$(python3 -c 'import json,sys; print(json.dumps({"ok":True,"text":"Ekido monitor recovered: all healthy","checked":sys.argv[1],"problems":[]}))' "$now")"
  fi
else
  payload=$(printf '%s\n' "${problems[@]}" | python3 -c 'import json,sys; ps=[l.strip() for l in sys.stdin if l.strip()]; print(json.dumps({"ok":False,"checked":sys.argv[1],"text":"Ekido monitor alert: " + "; ".join(ps),"problems":ps}))' "$now")
  printf '%s\n' "$payload" > "$OUT/last.json"
  for p in "${problems[@]}"; do logger -t ekido-monitor -p user.err "$p"; done
  if [ ! -f "$OUT/alerted" ]; then
    : > "$OUT/alerted"
    send_alert "$payload"
  fi
fi
