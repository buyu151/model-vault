#!/usr/bin/env bash
# AI Models NAS Sync: send this machine's specs (GPUs, VRAM, RAM, CPU, OS) to the NAS app's Servers page, once.
# Installs nothing and changes nothing on this machine. The code in it works once, for 30 minutes.
set -euo pipefail
NAS_URL={{ nas }}
CODE={{ code }}
SERVER={{ server }}
command -v python3 >/dev/null || { echo "python3 is needed"; exit 1; }

{{ block }}

SPECS="$(machine_specs)"
echo "This machine ($SERVER): $SPECS"
if out="$(printf '%s' "$SPECS" | curl -sS -m 30 -H 'Content-Type: application/json' --data-binary @- "$NAS_URL/api/specs/$CODE")"; then
  printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("message") or "Not sent: " + d.get("error", "?"))'
else
  echo "Not sent: the NAS app couldn't be reached at $NAS_URL"
fi
