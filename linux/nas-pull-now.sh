#!/usr/bin/env bash
# nas-pull-now.sh - "Back up now" for Ubuntu: asks the NAS app to pull this machine's models now,
# then shows the progress. The NAS reads the read-only shares made by share-models-for-nas.sh.
#
#   bash nas-pull-now.sh                 # uses the PC name saved in ~/.config/ai-models-nas-sync.conf
#   bash nas-pull-now.sh GPU-PC          # pull the PC called GPU-PC on the NAS PCs page
#
# First run asks for the PC name (as on the NAS PCs page) and PULL_TOKEN (from the NAS app's .env)
# and saves them in ~/.config/ai-models-nas-sync.conf (readable by you only).
set -euo pipefail

CONF="${XDG_CONFIG_HOME:-$HOME/.config}/ai-models-nas-sync.conf"
NAS_URL=""
PC=""
TOKEN=""
# shellcheck disable=SC1090
[ -f "$CONF" ] && . "$CONF"
[ $# -gt 0 ] && PC="$1"

if [ -z "$PC" ] || [ -z "$TOKEN" ] || [ -z "$NAS_URL" ]; then
  [ -z "$NAS_URL" ] && read -r -p "NAS app address (e.g. http://192.168.1.50:3104): " NAS_URL
  [ -z "$PC" ] && read -r -p "PC name as on the NAS PCs page (e.g. $(hostname | tr '[:lower:]' '[:upper:]')): " PC
  [ -z "$TOKEN" ] && { read -r -s -p "PULL_TOKEN from the NAS app's .env: " TOKEN; echo; }
  mkdir -p "$(dirname "$CONF")"
  umask 077
  printf 'NAS_URL=%q\nPC=%q\nTOKEN=%q\n' "$NAS_URL" "$PC" "$TOKEN" > "$CONF"
  echo "Saved to $CONF"
fi
case "$NAS_URL" in http://?*|https://?*) ;; *) echo "The NAS app address must start with http:// or https:// (got '$NAS_URL'). Fix NAS_URL in $CONF."; exit 1 ;; esac
PC="$(echo "$PC" | tr '[:lower:]' '[:upper:]')"
AUTH=(-H "Authorization: Bearer $TOKEN")

resp="$(curl -sS -w '\n%{http_code}' -X POST "${AUTH[@]}" --data-urlencode "pc=$PC" "$NAS_URL/api/pull-now")" || {
  echo "Can't reach the NAS app at $NAS_URL (is the NAS on?)"; exit 1; }
code="${resp##*$'\n'}"; body="${resp%$'\n'*}"
case "$code" in
  202) echo "The NAS is pulling $PC now." ;;
  409) echo "A pull is already running on the NAS; showing it." ;;
  *) echo "NAS answered $code: $body"; exit 1 ;;
esac

last=""
while true; do
  sleep 3
  st="$(curl -sS "${AUTH[@]}" "$NAS_URL/api/pull-now?pc=$PC")" || continue
  out="$(python3 - "$st" "$last" <<'PY'
import json, sys
d = json.loads(sys.argv[1]); last = sys.argv[2]
log = d.get("log") or []
start = len(log) - 1 - log[::-1].index(last) + 1 if last in log else 0
for line in log[start:]:
    print(line)
print("__LAST__ " + (log[-1] if log else last))
print("__RUNNING__ " + ("1" if d.get("running") else "0"))
print("__RESULT__ " + ((d.get("last") or {}).get("result") or ""))
PY
)" || continue
  printf '%s\n' "$out" | grep -v '^__' || true
  last="$(printf '%s\n' "$out" | sed -n 's/^__LAST__ //p')"
  running="$(printf '%s\n' "$out" | sed -n 's/^__RUNNING__ //p')"
  result="$(printf '%s\n' "$out" | sed -n 's/^__RESULT__ //p')"
  if [ "$running" = 0 ]; then
    echo "Finished: ${result:-see the PCs page in the NAS app}"
    [ "$result" = ok ] && exit 0 || exit 1
  fi
done
