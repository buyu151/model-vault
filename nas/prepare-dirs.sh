#!/bin/sh
# Makes the folders the containers write to, owned by the app's user (APP_UID:APP_GID in .env), before
# `docker compose up`. Docker would make a missing one as root, and then the app and the gguf-worker couldn't
# write there. Safe to run every time: it only creates what is missing and fixes a folder Docker made as root.
#   cd <the app's folder>/nas && sudo sh prepare-dirs.sh
set -eu
cd "$(dirname "$0")"
val() {      # a value from .env: surrounding quotes and a trailing comment removed, spaces inside kept
  [ -f .env ] || return 0
  v=$(sed -n "s/^$1=//p" .env | tail -n 1 | tr -d '\r')
  case "$v" in
    \"*) v=${v#\"}; v=${v%%\"*} ;;
    \'*) v=${v#\'}; v=${v%%\'*} ;;
    *) v=$(printf '%s' "$v" | sed 's/[[:space:]]#.*$//; s/[[:space:]]*$//') ;;
  esac
  printf '%s' "$v"
}
U=$(val APP_UID); G=$(val APP_GID); M=$(val MODELS_DIR)
U=${U:-1000}; G=${G:-100}
if [ -z "$M" ] || [ ! -d "$M" ]; then
  echo "Set MODELS_DIR in .env to your models folder on the NAS (now: '${M}')" >&2
  exit 1
fi
make() {      # make <folder> <mode> [fix]: create it as $U:$G; with fix, also hand it over if Docker made it as root
  # A disk where root can't change owners (NFS, SMB) only gets a warning: the app's update must still go on.
  if [ ! -d "$1" ]; then
    if mkdir -p "$1" && chown "$U:$G" "$1" && chmod "$2" "$1"; then echo "made $1 ($U:$G)"
    else echo "warning: couldn't make $1 owned by $U:$G; Make GGUF may not be able to write there" >&2; fi
  elif [ "${3:-}" = fix ] && [ "$(stat -c %u "$1" 2>/dev/null)" = 0 ]; then
    if chown "$U:$G" "$1" && chmod "$2" "$1"; then echo "gave $1 to $U:$G"
    else echo "warning: couldn't give $1 to $U:$G" >&2; fi
  fi
  return 0
}
make data 750 fix
make data/gguf 750 fix                                 # Make GGUF: in/ (app -> converter), out/ (converter -> app)
make data/gguf/in 750 fix
make data/gguf/out 750 fix
make "$M/LM_Studio" 775                                # only made if missing: an existing folder is left as it is
make "$M/LM_Studio/models" 775
make "$M/LM_Studio/models/nas-converted" 775 fix       # finished GGUFs (the app copies them in here)
make "$M/LM_Studio/models/nas-converted/.gguf-work" 750 fix   # the only archive folder the gguf-worker may write
