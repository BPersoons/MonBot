#!/usr/bin/env bash
# HYPE-basis afbouwen (poortbesluit werkronde 08-12, A2 GO-mits; docs/audits/2026-12-08-werkronde.md).
# Zet basis_hype_afbouwen=true in de gemounte config/auto_params.json op de VM (in-place schrijven,
# bind mount). De volgende basiscyclus (~10 min) sluit de short reduceOnly en verkoopt de spot;
# daarna staat `afgebouwd` blijvend in data/basis_hype_state.json.
# Start door Bart: `! bash scripts/basis_hype_afbouwen.sh`. Het geld terug naar de hoofdwallet is
# een tweede, aparte stap; daarna de stroom boeken en pas dan basis_hype op 'gestopt'.
set -euo pipefail
SCRIPT='import json
p = "config/auto_params.json"
with open(p) as f:
    d = json.load(f)
d["basis_hype_afbouwen"] = True
with open(p, "w") as f:
    json.dump(d, f, indent=2)
print("basis_hype_afbouwen =", json.load(open(p)).get("basis_hype_afbouwen"))
'
B=$(printf '%s' "$SCRIPT" | base64 -w0)
gcloud compute ssh agent-trader-swarm-vm --zone=europe-west1-b \
  --command="echo $B | base64 -d | sudo docker exec -i -w /app agent_trader_swarm python3 -"
echo "Controle over ~15 min: sudo docker logs --since 30m agent_trader_swarm | grep BasisHype (verwacht: short_kleiner + spot_verkoop, 'afbouwen')."
