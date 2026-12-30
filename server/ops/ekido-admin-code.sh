#!/bin/bash
# Prints a one-time setup code for an admin's new passkey (RUNBOOK, "The admin area"). Run as root on the server:
#   /opt/ekido-ops/ekido-admin-code.sh <email from ADMIN_EMAILS>
# It works for 15 minutes, once, and only for someone signed in to the site with that email.
set -euo pipefail
[ $# -eq 1 ] || { echo "usage: $0 <email>" >&2; exit 2; }
# The same user, settings and database as the Platform itself, for this one command.
exec systemd-run --quiet --pipe --wait --collect \
  -p DynamicUser=true -p User=ekido-platform -p StateDirectory=ekido-platform -p StateDirectoryMode=0700 \
  -p WorkingDirectory=/opt/ekido/apps/platform -p NoNewPrivileges=true -p PrivateTmp=true -p ProtectSystem=strict -p ProtectHome=true \
  -p EnvironmentFile=-/etc/ekido/platform.env -p EnvironmentFile=-/etc/ekido/database-platform.env \
  -E PYTHONPATH=/opt/ekido/apps/platform:/opt/ekido/packages/ekido_core \
  /opt/ekido/venv/bin/python -m ekido_platform.admin_setup_code "$1"
