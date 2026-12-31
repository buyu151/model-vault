#!/usr/bin/env bash
# share-models-for-nas.sh - Ubuntu version of Share-Models-For-NAS.ps1.
# Lets the NAS app pull this machine's AI models.
#
# Run once (and again after moving a model folder), as your normal user with sudo:
#   sudo bash share-models-for-nas.sh                  # set up / update
#   sudo bash share-models-for-nas.sh --comfy /path/to/ComfyUI/models
#   sudo bash share-models-for-nas.sh --remove         # undo (keeps the nasbackup user)
#
# It:
#   - installs Samba if needed,
#   - creates the system user "nasbackup" (no login, no home) and its Samba password,
#   - gives nasbackup READ-ONLY access to the LM Studio, Ollama, ComfyUI and Magnitude model folders,
#   - shares them READ-ONLY, to nasbackup only, from the NAS address only,
#     under the same names as on Windows (ai-lmstudio-models, ai-ollama-models, ai-comfyui-models, ai-magnitude-models),
#   - opens TCP 445 for the NAS only if ufw is active,
#   - prints the share paths for the NAS app (PCs page).
#
# Same share names and (with a router reservation) the same IP as Windows, so a dual-boot
# machine is ONE entry on the NAS PCs page, whichever OS is running.
set -euo pipefail

ACCOUNT=nasbackup
NAS=""   # your NAS's IP address: --nas <address>, or asked for
COMFY=""
LMS=""
OLLAMA=""
MAG=""
REMOVE=0
CONF=/etc/samba/smb.conf
BEGIN="# BEGIN ai-models-nas-sync (managed by share-models-for-nas.sh)"
END="# END ai-models-nas-sync"

while [ $# -gt 0 ]; do
  case "$1" in
    --comfy) COMFY="$2"; shift 2 ;;
    --lmstudio) LMS="$2"; shift 2 ;;
    --ollama) OLLAMA="$2"; shift 2 ;;
    --magnitude) MAG="$2"; shift 2 ;;
    --nas) NAS="$2"; shift 2 ;;
    --account) ACCOUNT="$2"; shift 2 ;;
    --remove) REMOVE=1; shift ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)"; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo:  sudo bash $0 $*"; exit 1
fi
USER_NAME="${SUDO_USER:-}"
if [ -z "$USER_NAME" ] || [ "$USER_NAME" = root ]; then
  echo "Run it from your normal account with sudo (not as root), so your model folders are found."; exit 1
fi
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
# The NAS address: --nas, else the one saved in our smb.conf block (from the last run), else ask.
if [ -z "$NAS" ] && [ -f "$CONF" ]; then
  NAS="$(sed -n "/^$BEGIN\$/,/^$END\$/s/^[[:space:]]*hosts allow = \([0-9.]*\) .*/\1/p" "$CONF" | head -n 1)"
  [ -n "$NAS" ] && echo "NAS address (from the last run): $NAS. Use --nas <address> to change it."
fi
while ! [[ "$NAS" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; do
  read -r -p "Your NAS's IP address, for example 192.168.1.50: " NAS
done

# ---------- find the model folders (as on Windows: follows LM Studio's pointer and settings) ----------
lms_models() {
  local home="$USER_HOME/.lmstudio" pointer="$USER_HOME/.lmstudio-home-pointer" p
  if [ -f "$pointer" ]; then
    p="$(tr -d '\r\n' < "$pointer")"; [ -n "$p" ] && [ -d "$p" ] && home="$p"
  elif [ ! -d "$home" ] && [ -d "$USER_HOME/.cache/lm-studio" ]; then
    home="$USER_HOME/.cache/lm-studio"
  fi
  if [ -f "$home/settings.json" ] && command -v python3 >/dev/null; then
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
  local v=""
  # the system service (installed by the official script) sets its own environment
  if command -v systemctl >/dev/null && systemctl cat ollama >/dev/null 2>&1; then
    v="$(systemctl show ollama -p Environment --value 2>/dev/null | tr ' ' '\n' | sed -n 's/^OLLAMA_MODELS=//p' | head -n1)"
    if [ -z "$v" ] && [ -d /usr/share/ollama/.ollama/models ]; then v=/usr/share/ollama/.ollama/models; fi
  fi
  if [ -z "$v" ]; then
    v="$(sudo -u "$USER_NAME" -i printenv OLLAMA_MODELS 2>/dev/null || true)"
  fi
  [ -z "$v" ] && v="$USER_HOME/.ollama/models"
  echo "$v"
}

comfy_models() {
  local c
  for c in "$USER_HOME/ComfyUI/models" "$USER_HOME/comfy/ComfyUI/models" "$USER_HOME/AI/ComfyUI/models" \
           "$USER_HOME/.config/Comfy-Desktop/ComfyUI-Shared/models" /opt/ComfyUI/models; do
    [ -d "$c" ] && { echo "$c"; return; }
  done
  echo ""
}

magnitude_models() {      # the folder chosen in Magnitude's Settings > Storage, else its default
  local base="$USER_HOME/.magnitude" p=""
  if [ -f "$base/config.json" ] && command -v python3 >/dev/null; then
    p="$(python3 - "$base/config.json" <<'PY' 2>/dev/null || true
import json, os, sys
v = json.load(open(sys.argv[1], encoding="utf-8-sig")).get("modelsDirectory")
if isinstance(v, str) and os.path.isabs(v.strip()) and os.path.isdir(v.strip()):
    print(v.strip())
PY
)"
  fi
  echo "${p:-$base/models}"
}

[ -z "$LMS" ] && LMS="$(lms_models)"
[ -z "$OLLAMA" ] && OLLAMA="$(ollama_models)"
[ -z "$COMFY" ] && COMFY="$(comfy_models)"
[ -z "$MAG" ] && MAG="$(magnitude_models)"
# only its "hub" folder (the downloads) is shared: the store can be any folder, even your home folder
MAG="${MAG%/}"
if [ -d "$MAG/hub" ] || [ "${MAG##*/}" != hub ]; then MAG="$MAG/hub"; fi
if [ "$REMOVE" -eq 0 ] && [ -z "$COMFY" ]; then
  read -r -p 'ComfyUI "models" folder (Enter to skip): ' COMFY || true
  COMFY="${COMFY%/}"
fi

declare -A PATHS=( [ai-lmstudio-models]="$LMS" [ai-ollama-models]="$OLLAMA" [ai-comfyui-models]="$COMFY" [ai-magnitude-models]="$MAG" )
declare -A LABELS=( [ai-lmstudio-models]="LM Studio models" [ai-ollama-models]="Ollama models" [ai-comfyui-models]="ComfyUI models" [ai-magnitude-models]="Magnitude models" )
ORDER=(ai-lmstudio-models ai-ollama-models ai-comfyui-models ai-magnitude-models)

# ---------- helpers ----------
old_share_paths() {   # paths in our managed block of smb.conf
  [ -f "$CONF" ] && sed -n "/^$BEGIN\$/,/^$END\$/s/^[[:space:]]*path = //p" "$CONF" || true
}

revoke() {            # take nasbackup's ACL entries off a folder tree
  local d="$1"
  [ -d "$d" ] || return 0
  setfacl -R -x "u:$ACCOUNT" "$d" 2>/dev/null || true
  setfacl -R -d -x "u:$ACCOUNT" "$d" 2>/dev/null || true
}

grant() {             # read-only for nasbackup, inherited by new files; plus "x" on the parents
  local d="$1" p
  if setfacl -R -m "u:$ACCOUNT:rX" "$d" 2>/dev/null && setfacl -R -d -m "u:$ACCOUNT:rX" "$d" 2>/dev/null; then
    p="$(dirname "$d")"
    while [ "$p" != "/" ]; do setfacl -m "u:$ACCOUNT:x" "$p" 2>/dev/null || true; p="$(dirname "$p")"; done
    return 0
  fi
  # e.g. an NTFS partition shared with Windows: no Linux ACLs, rely on the mount's own permissions
  if sudo -u "$ACCOUNT" test -r "$d" -a -x "$d"; then
    echo "  (no ACL support on this filesystem; it is readable through its mount options, which is enough)"
    return 0
  fi
  echo "  WARNING: $ACCOUNT can't read $d and this filesystem has no ACLs."
  echo "           For an NTFS partition, mount it with e.g. uid=1000,gid=1000,umask=022 in /etc/fstab."
  return 1
}

write_block() {       # replace our managed block in smb.conf
  local tmp; tmp="$(mktemp)"
  if [ -f "$CONF" ]; then
    sed "/^$BEGIN\$/,/^$END\$/d" "$CONF" > "$tmp"
  fi
  if [ $# -gt 0 ]; then
    { echo "$BEGIN"; printf '%s\n' "$@"; echo "$END"; } >> "$tmp"
  fi
  install -m 644 "$tmp" "$CONF"
  rm -f "$tmp"
}

restart_smbd() {
  if command -v systemctl >/dev/null && systemctl is-system-running >/dev/null 2>&1; then
    systemctl restart smbd
  elif command -v service >/dev/null; then
    service smbd restart >/dev/null
  else
    pkill smbd 2>/dev/null || true; smbd -D
  fi
}

ufw_rule() {          # $1 = allow|delete
  command -v ufw >/dev/null || return 0
  ufw status 2>/dev/null | grep -q "Status: active" || return 0
  if [ "$1" = allow ]; then
    ufw allow from "$NAS" to any port 445 proto tcp comment 'AI models for the NAS' >/dev/null
    echo "Firewall (ufw): SMB allowed from $NAS only."
  else
    ufw delete allow from "$NAS" to any port 445 proto tcp >/dev/null 2>&1 || true
  fi
}

# ---------- remove ----------
if [ "$REMOVE" -eq 1 ]; then
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    revoke "$p" && echo "Removed $ACCOUNT's access to $p"
    q="$(dirname "$p")"   # and the "pass through" entries on the parent folders
    while [ "$q" != "/" ]; do setfacl -x "u:$ACCOUNT" "$q" 2>/dev/null || true; q="$(dirname "$q")"; done
  done < <(old_share_paths)
  if [ -f "$CONF" ]; then cp -a "$CONF" "$CONF.bak-$(date +%Y%m%d-%H%M%S)"; write_block; fi
  restart_smbd || true
  ufw_rule delete
  echo
  echo "Done. Shares removed. The '$ACCOUNT' user was kept; remove it with: sudo smbpasswd -x $ACCOUNT && sudo userdel $ACCOUNT"
  exit 0
fi

# ---------- set up ----------
echo "Running for $USER_NAME. LM Studio models: $LMS   Ollama models: $OLLAMA   ComfyUI models: ${COMFY:-none}   Magnitude models: $MAG"

if ! command -v smbd >/dev/null || ! command -v setfacl >/dev/null; then
  echo "Installing Samba and ACL tools..."
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq samba acl >/dev/null
fi

if ! id "$ACCOUNT" >/dev/null 2>&1; then
  echo "Creating system user '$ACCOUNT' (no login)."
  useradd --system --no-create-home --shell /usr/sbin/nologin "$ACCOUNT"
fi
if ! pdbedit -L 2>/dev/null | cut -d: -f1 | grep -qx "$ACCOUNT"; then
  echo "Samba password for '$ACCOUNT': use the SAME password as on your Windows PCs and as SMB_PASSWORD in the NAS .env."
  smbpasswd -a "$ACCOUNT"
else
  echo "Using existing Samba user '$ACCOUNT' (password not changed; to change it: sudo smbpasswd $ACCOUNT)."
fi

# folders that are no longer shared (moved, or app removed): take our access off them
mapfile -t OLD < <(old_share_paths)
for p in "${OLD[@]}"; do
  keep=0
  for n in "${ORDER[@]}"; do [ "${PATHS[$n]}" = "$p" ] && keep=1; done
  if [ "$keep" -eq 0 ]; then revoke "$p"; echo "Removed $ACCOUNT's access to the old folder $p"; fi
done

BLOCK=()
SHARED=()
for n in "${ORDER[@]}"; do
  d="${PATHS[$n]%/}"
  if [ -z "$d" ] || [ ! -d "$d" ]; then
    echo "Skipped ${LABELS[$n]} (${d:-no folder}${d:+ does not exist})."
    continue
  fi
  echo "Sharing ${LABELS[$n]}: $d"
  # Magnitude makes its files readable by their owner only (mode 600), which would switch off a permission given to
  # nasbackup on every new download. So its files are left as they are, and this one read-only share reads them as
  # their owner; nasbackup still has to sign in.
  if [ "$n" != ai-magnitude-models ]; then grant "$d" || continue; fi
  BLOCK+=("[$n]"
          "   path = $d"
          "   comment = ${LABELS[$n]} for the NAS (read-only)"
          "   read only = yes"
          "   browseable = no"
          "   valid users = $ACCOUNT"
          "   hosts allow = $NAS 127.0.0.1"
          "   hosts deny = ALL"
          "   follow symlinks = yes"
          "   wide links = no")
  [ "$n" = ai-magnitude-models ] && BLOCK+=("   force user = $USER_NAME")
  BLOCK+=("")
  SHARED+=("$n")
done

[ -f "$CONF" ] && cp -a "$CONF" "$CONF.bak-$(date +%Y%m%d-%H%M%S)"
write_block "${BLOCK[@]}"
if ! testparm -s "$CONF" >/dev/null 2>&1; then
  echo "ERROR: Samba rejected the configuration; restoring the backup."
  cp -a "$(ls -t "$CONF".bak-* | head -n1)" "$CONF"
  exit 1
fi
systemctl enable smbd >/dev/null 2>&1 || true
restart_smbd
ufw_rule allow

IP="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^192\.168\.' | head -n1 || true)"
HOSTPART="${IP:-$(hostname)}"
[ -n "$IP" ] && echo "This machine's LAN address: $IP (reserve it in the router; a dual-boot PC should get the same address in both OSes)."
echo
echo "In the NAS app (http://$NAS:3104, PCs page) use these paths:"
for n in "${SHARED[@]}"; do printf '  %-17s \\\\%s\\%s\n' "${LABELS[$n]}" "$HOSTPART" "$n"; done
echo
echo "The NAS can only read these folders. To back up this machine right now, run nas-pull-now.sh."
echo "To get models from the NAS onto this machine ('Send models to this PC' in the NAS app), install the helper once,"
echo "as your normal user (no sudo):  bash nas-fetch.sh --install"
