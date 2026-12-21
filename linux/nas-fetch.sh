#!/usr/bin/env bash
# nas-fetch.sh - "Send to this PC" helper for Ubuntu.
# The NAS app never writes to this machine (the shares stay read-only). When you click
# "Send models to this PC" in the NAS app, this helper picks the request up, downloads the files
# from the NAS over HTTP (token-protected, resumable) and puts them in this machine's
# LM Studio, Ollama or ComfyUI models folder.
#
#   bash nas-fetch.sh --install     # once: saves the settings and checks the NAS every minute
#   bash nas-fetch.sh               # check once now (what the timer runs)
#   bash nas-fetch.sh --uninstall   # stop checking
#
# Settings live in ~/.config/ai-models-nas-sync.conf (shared with nas-pull-now.sh, readable by you only):
#   NAS_URL, PC, TOKEN  and optionally LMS_DIR, OLLAMA_DIR, COMFY_DIR to override the folders found.
set -euo pipefail

CONF="${XDG_CONFIG_HOME:-$HOME/.config}/ai-models-nas-sync.conf"
UNIT=ai-models-nas-fetch
NAS_URL="${NAS_URL:-}"   # or NAS_URL=http://<nas>:<port> bash nas-fetch.sh --install
PC=""
TOKEN=""
LMS_DIR=""
OLLAMA_DIR=""
COMFY_DIR=""
# shellcheck disable=SC1090
[ -f "$CONF" ] && . "$CONF"
MODE="${1:-run}"

# >>> machine specs (the NAS app also serves this block as "Report this machine's specs": keep it self-contained)
machine_specs() {
  # GPUs with their real VRAM, RAM, CPU and OS as JSON, for the NAS app's Servers page. No root needed.
  python3 - <<'SPECS'
import glob, json, os, re, shutil, subprocess
gpus = []
smi = shutil.which("nvidia-smi")
if smi:
    try:
        out = subprocess.run([smi, "--query-gpu=name,memory.total,display_active", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30).stdout
        for line in out.splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 2 and p[1][:1].isdigit():
                gpus.append({"name": p[0], "vram_gb": round(float(p[1]) / 1024, 2), "display": len(p) > 2 and p[2] == "Enabled"})
    except Exception:
        pass
seen = set()
for f in sorted(glob.glob("/sys/class/drm/card*/device/mem_info_vram_total")):      # AMD (amdgpu driver)
    dev = os.path.realpath(os.path.dirname(f))
    if dev in seen:
        continue
    seen.add(dev)
    try:
        size = int(open(f).read().strip())
    except (OSError, ValueError):
        continue
    name = "AMD GPU"
    try:
        desc = subprocess.run(["lspci", "-s", os.path.basename(dev)], capture_output=True, text=True, timeout=10).stdout
        br = re.findall(r"\[([^\]]+)\]", desc)
        name = br[-1] if br else (desc.split(": ", 1)[1].strip() if ": " in desc else name)
    except Exception:
        pass
    card = os.path.basename(os.path.dirname(os.path.dirname(f)))
    shown = any(open(s).read().strip() == "connected" for s in glob.glob(f"/sys/class/drm/{card}-*/status"))
    gpus.append({"name": name[:60], "vram_gb": round(size / 1024 ** 3, 2), "display": shown})
ram = 0
try:
    ram = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()).group(1)) / 1024 ** 2
except Exception:
    pass
cpu = ""
try:
    cpu = re.search(r"model name\s*:\s*(.+)", open("/proc/cpuinfo").read()).group(1).strip()
except Exception:
    pass
osname = ""
try:
    osname = re.search(r'PRETTY_NAME="?([^"\n]+)', open("/etc/os-release").read()).group(1)
except Exception:
    pass
backend = "CUDA" if any("NVIDIA" in g["name"].upper() or "RTX" in g["name"].upper() for g in gpus) else \
    ("ROCm" if shutil.which("rocm-smi") else "Vulkan") if gpus else ""
print(json.dumps({"gpus": gpus, "ram_gb": round(ram, 2), "cpu": cpu, "os": osname, "backend": backend}))
SPECS
}
# <<< machine specs


save_conf() {
  mkdir -p "$(dirname "$CONF")"
  umask 077
  {
    printf 'NAS_URL=%q\nPC=%q\nTOKEN=%q\n' "$NAS_URL" "$PC" "$TOKEN"
    [ -n "$LMS_DIR" ] && printf 'LMS_DIR=%q\n' "$LMS_DIR"
    [ -n "$OLLAMA_DIR" ] && printf 'OLLAMA_DIR=%q\n' "$OLLAMA_DIR"
    [ -n "$COMFY_DIR" ] && printf 'COMFY_DIR=%q\n' "$COMFY_DIR"
  } > "$CONF"
  echo "Saved to $CONF"
}

# ---------- this machine's model folders (same search as share-models-for-nas.sh) ----------
lms_models() {
  local home="$HOME/.lmstudio" pointer="$HOME/.lmstudio-home-pointer" p
  if [ -f "$pointer" ]; then
    p="$(tr -d '\r\n' < "$pointer")"; [ -n "$p" ] && [ -d "$p" ] && home="$p"
  elif [ ! -d "$home" ] && [ -d "$HOME/.cache/lm-studio" ]; then
    home="$HOME/.cache/lm-studio"
  fi
  if [ -f "$home/settings.json" ]; then
    p="$(python3 - "$home/settings.json" <<'PY' 2>/dev/null || true
import json, os, sys
s = json.load(open(sys.argv[1]))
for k in ("downloadsFolder", "modelsDirectory", "modelsFolder"):
    v = s.get(k)
    if isinstance(v, str) and os.path.isdir(v):
        print(v); break
PY
)"
    [ -n "$p" ] && { echo "$p"; return; }
  fi
  echo "$home/models"
}

ollama_models() {
  local v="${OLLAMA_MODELS:-}"
  if [ -z "$v" ] && command -v systemctl >/dev/null && systemctl cat ollama >/dev/null 2>&1; then
    v="$(systemctl show ollama -p Environment --value 2>/dev/null | tr ' ' '\n' | sed -n 's/^OLLAMA_MODELS=//p' | head -n1)"
    if [ -z "$v" ] && [ -d /usr/share/ollama/.ollama/models ]; then v=/usr/share/ollama/.ollama/models; fi
  fi
  [ -z "$v" ] && v="$HOME/.ollama/models"
  echo "$v"
}

comfy_models() {
  local c
  for c in "$HOME/ComfyUI/models" "$HOME/comfy/ComfyUI/models" "$HOME/AI/ComfyUI/models" \
           "$HOME/.config/Comfy-Desktop/ComfyUI-Shared/models" /opt/ComfyUI/models; do
    [ -d "$c" ] && { echo "$c"; return; }
  done
  echo ""
}

case "$MODE" in
  --uninstall)
    systemctl --user disable --now "$UNIT.timer" 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/$UNIT.timer" "$HOME/.config/systemd/user/$UNIT.service"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "Stopped. $CONF is kept (nas-pull-now.sh uses it too)."
    exit 0 ;;
  --install)
    [ "$(id -u)" -eq 0 ] && { echo "Run it as your normal user, without sudo."; exit 1; }
    if [ -z "$NAS_URL" ]; then read -r -p "NAS app address (e.g. http://192.168.1.50:3104): " NAS_URL; fi
    if [ -z "$PC" ]; then read -r -p "PC name as on the NAS PCs page (e.g. $(hostname | tr '[:lower:]' '[:upper:]')): " PC; fi
    if [ -z "$TOKEN" ]; then read -r -s -p "PULL_TOKEN from the NAS app's .env: " TOKEN; echo; fi
    case "$NAS_URL" in http://?*|https://?*) ;; *) echo "The NAS app address must start with http:// or https:// (got '$NAS_URL'). Run --install again and enter an address starting with http:// or https://."; exit 1 ;; esac
    PC="$(echo "$PC" | tr '[:lower:]' '[:upper:]')"
    save_conf
    self="$(readlink -f "$0")"
    dest="$HOME/.local/share/ai-models-nas-sync/nas-fetch.sh"
    mkdir -p "$(dirname "$dest")" "$HOME/.config/systemd/user"
    [ "$self" != "$dest" ] && cp "$self" "$dest"
    chmod 700 "$dest"
    cat > "$HOME/.config/systemd/user/$UNIT.service" <<EOF
[Unit]
Description=AI Models NAS Sync: fetch models sent from the NAS

[Service]
Type=oneshot
ExecStart=/bin/bash $dest
EOF
    cat > "$HOME/.config/systemd/user/$UNIT.timer" <<EOF
[Unit]
Description=AI Models NAS Sync: check the NAS for models to fetch every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now "$UNIT.timer"
    echo "Folders this helper will fill:"
    echo "  LM Studio: ${LMS_DIR:-$(lms_models)}"
    echo "  Ollama:    ${OLLAMA_DIR:-$(ollama_models)}"
    echo "  ComfyUI:   ${COMFY_DIR:-$(comfy_models)}"
    echo "(set LMS_DIR / OLLAMA_DIR / COMFY_DIR in $CONF to change them)"
    echo
    echo "Installed: checks the NAS every minute while you are signed in."
    echo "To keep it running when nobody is signed in (headless server):  sudo loginctl enable-linger $USER"
    echo "Log:  journalctl --user -u $UNIT -n 50"
    bash "$dest" || true
    exit 0 ;;
  run) ;;
  -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
  *) echo "Unknown option: $MODE (see --help)"; exit 2 ;;
esac

if [ -z "$PC" ] || [ -z "$TOKEN" ] || [ -z "$NAS_URL" ]; then
  echo "Not set up yet: run  bash $0 --install"; exit 1
fi
command -v python3 >/dev/null || { echo "python3 is needed"; exit 1; }

# one run at a time
LOCK="${XDG_RUNTIME_DIR:-/tmp}/$UNIT.lock"
exec 9>"$LOCK"
flock -n 9 || exit 0

export NAS_URL PC TOKEN

# this machine's GPUs, RAM, CPU and OS for the NAS app's Servers page: once a day (an hour later if it failed)
SPECS_STAMP="${XDG_CACHE_HOME:-$HOME/.cache}/ai-models-nas-sync/specs.sent"
if [ ! -f "$SPECS_STAMP" ] || [ -n "$(find "$SPECS_STAMP" -mmin +1440 2>/dev/null)" ]; then
  mkdir -p "$(dirname "$SPECS_STAMP")"
  if machine_specs 2>/dev/null | python3 -c '
import os, sys, urllib.request
u = os.environ["NAS_URL"].rstrip("/") + "/api/pc/" + urllib.request.quote(os.environ["PC"].strip().upper()) + "/specs"
h = {"Authorization": "Bearer " + os.environ["TOKEN"].strip(), "Content-Type": "application/json"}
urllib.request.urlopen(urllib.request.Request(u, data=sys.stdin.buffer.read(), headers=h), timeout=30)
' 2>/dev/null; then
    touch "$SPECS_STAMP"
  else
    touch -d '-23 hours' "$SPECS_STAMP" 2>/dev/null || touch "$SPECS_STAMP"
  fi
fi
export LMS_DIR="${LMS_DIR:-$(lms_models)}" OLLAMA_DIR="${OLLAMA_DIR:-$(ollama_models)}" COMFY_DIR="${COMFY_DIR:-$(comfy_models)}"
exec python3 - <<'PY'
import json, os, sys, time, urllib.error, urllib.request

NAS = os.environ["NAS_URL"].rstrip("/")
PC = os.environ["PC"].strip().upper()
AUTH = {"Authorization": "Bearer " + os.environ["TOKEN"].strip()}
DIRS = {"lms": os.environ.get("LMS_DIR", ""), "ollama": os.environ.get("OLLAMA_DIR", ""), "comfy": os.environ.get("COMFY_DIR", "")}
LABEL = {"lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI"}
KEY = {"lms": "LMS_DIR", "ollama": "OLLAMA_DIR", "comfy": "COMFY_DIR"}
CHUNK = 1024 * 1024
base = f"{NAS}/api/pc/{urllib.request.quote(PC)}/sends"


def call(url, data=None, headers=None, timeout=30):
    h = dict(AUTH, **(headers or {}))
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    return urllib.request.urlopen(urllib.request.Request(url, data=body, headers=h), timeout=timeout)


def report(sid, **kw):
    try:
        with call(f"{base}/{sid}", data=kw) as r:
            return json.load(r)
    except Exception:
        return {}


class Cancelled(Exception):
    pass


class Paused(Exception):
    """The NAS is paused (Pause everything) or its archive is away: keep the .part, carry on later."""


def fetch(s):
    root = DIRS.get(s["kind"]) or ""
    if not root:
        raise RuntimeError(f"No {LABEL[s['kind']]} models folder on {PC}: set {KEY[s['kind']]} in ~/.config/ai-models-nas-sync.conf")
    os.makedirs(root, exist_ok=True)
    if not os.access(root, os.W_OK):
        raise RuntimeError(f"{PC} can't write to {root} (owned by another user?)")
    rroot = os.path.realpath(root)
    report(s["id"], status="fetching")
    done, last = 0, 0.0
    for f in s["files"]:
        parts = f["dest"].split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise RuntimeError(f"Bad path from the NAS: {f['dest']}")
        dest = os.path.join(root, *parts)
        if not os.path.realpath(dest).startswith(rroot + os.sep):
            raise RuntimeError(f"Bad path from the NAS: {f['dest']}")
        if os.path.isfile(dest) and os.path.getsize(dest) == f["size"]:
            done += f["size"]
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        part = dest + ".part"
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        if have > f["size"]:
            os.remove(part)
            have = 0
        if have < f["size"]:
            hdr = {"Range": f"bytes={have}-"} if have else {}
            try:
                r = call(f"{base}/{s['id']}/file/{f['i']}", headers=hdr, timeout=60)
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    raise Paused("NAS is paused or its archive is away")
                raise
            with r:
                if r.status != 206:
                    have = 0
                with open(part, "ab" if have else "wb") as out:
                    while True:
                        try:
                            b = r.read(CHUNK)
                        except Exception:
                            raise Paused("the NAS stopped sending (paused?)")
                        if not b:
                            break
                        out.write(b)
                        have += len(b)
                        if time.time() - last > 3:
                            last = time.time()
                            if report(s["id"], done=done + have).get("cancelled"):
                                out.close()
                                os.remove(part)
                                raise Cancelled()
        if os.path.getsize(part) < f["size"]:
            raise Paused("the NAS stopped sending (paused?)")      # resumed with Range next time
        if os.path.getsize(part) != f["size"]:
            raise RuntimeError(f"{f['dest']}: got {os.path.getsize(part)} bytes, expected {f['size']}")
        os.replace(part, dest)
        done += f["size"]
        print(f"  {f['dest']}", flush=True)
    report(s["id"], status="done")


try:
    with call(base) as r:
        items = json.load(r).get("items", [])
except urllib.error.HTTPError as e:
    print(f"NAS answered {e.code}: {e.read()[:200].decode(errors='replace')}")
    sys.exit(1)
except Exception:
    sys.exit(0)     # NAS off (00:30-08:30) or not reachable: try again next minute

for s in items:
    print(f"Fetching {LABEL.get(s['kind'], s['kind'])} {s['name']} into {DIRS.get(s['kind'])}", flush=True)
    try:
        fetch(s)
        print(f"Done: {s['name']}")
    except Cancelled:
        print(f"Cancelled on the NAS: {s['name']}")
    except Paused as e:
        print(f"Waiting: {s['name']}: {e}. It carries on from where it stopped later.")
        break
    except Exception as e:
        print(f"Failed: {s['name']}: {e}")
        report(s["id"], status="failed", message=str(e))
PY
