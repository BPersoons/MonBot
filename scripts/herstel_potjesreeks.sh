#!/usr/bin/env bash
# Herstelt data/sleeve_nav.json en data/kpi.json op de VM na de RPC-uitval van 23 t/m 29-12-2026.
# Zonder argument een proefdraai; met --schrijf echt (maakt eerst een kopie naast het bestand).
# Pas zinvol vanaf 30-12, na de eerste goede dagsnapshot. Start: `! bash scripts/herstel_potjesreeks.sh --schrijf`
set -euo pipefail
ARG="${1:-}"
[ -z "$ARG" ] || [ "$ARG" = "--schrijf" ] || { echo "Alleen --schrijf is toegestaan"; exit 2; }
B=$(base64 -w0 "$(dirname "$0")/herstel_potjesreeks.py")
gcloud compute ssh agent-trader-swarm-vm --zone=europe-west1-b \
  --command="echo $B | base64 -d | sudo docker exec -i -w /app agent_trader_swarm python3 - $ARG"
