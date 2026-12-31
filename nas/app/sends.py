"""Send models from the NAS to a PC.

The NAS never writes to a PC: the PC shares stay read-only. Instead the NAS keeps a list of
"send" requests per PC, and a small helper on the PC (Get-Models-From-NAS.ps1 on Windows,
linux/nas-fetch.sh on Ubuntu) asks for them every minute, downloads the files over HTTP from
this app (token-protected, resumable) and puts them in the PC's own LM Studio, Ollama or
ComfyUI folder.

Each file of a request has a destination relative to that store's folder on the PC:
  lms     <owner>/<model>/<file>                    (LM Studio models folder)
  ollama  blobs/sha256-...  then  manifests/...      (Ollama models folder; manifest last)
  comfy   <folder>/<file>                           (ComfyUI models folder)
  mag     <owner>/<model>-rev-<commit>/<file>       (goes to the PC's LM Studio models folder, which Magnitude
          reads too: Magnitude's own folder is its private store, so nothing is written into it. The revision in
          the name keeps it apart from LM Studio's own download of the same model)"""
import json
import os
import sqlite3
import threading
import time

import magnitude
import servers

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "sends.db")
KINDS = {"lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI", "mag": "Magnitude"}
HELPER_KIND = {"mag": "lms"}      # the folder the PC's helper is told to use, where it isn't the kind itself
FOLDERS = {"lms": "LM_Studio", "mag": "Magnitude"}
COMFY_EXT = {".gguf", ".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin", ".onnx"}
_lock = threading.Lock()
_seen = {}     # pc -> time the PC helper last asked for work


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS sends (
        id INTEGER PRIMARY KEY AUTOINCREMENT, pc TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
        files TEXT NOT NULL, total INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'waiting', message TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")
    return con


def _rel(p):
    return os.path.relpath(p, MODELS_ROOT).replace(os.sep, "/")


def _walk(d):
    for dirpath, dirs, names in os.walk(d):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for n in sorted(names):
            if n.startswith(".") or n.endswith((".part", ".tmp")) or "-partial" in n:
                continue
            yield os.path.join(dirpath, n)


# ---------- what can be sent ----------
def catalog():
    """{kind: [{key, name, size, files}]} of everything on the NAS that can go to a PC."""
    out = {"lms": [], "ollama": [], "comfy": [], "mag": []}
    for kind, folder in FOLDERS.items():
        base = os.path.join(MODELS_ROOT, folder, "models")
        for pub in _dirs(base):
            for mod in _dirs(os.path.join(base, pub)):
                files = _model_files(folder, pub, mod)
                if files:
                    ok = any(f["dest"].lower().endswith((".safetensors", ".bin", ".pth")) or
                             (f["dest"].lower().endswith(".gguf") and "mmproj" not in f["dest"].rsplit("/", 1)[-1].lower()
                              and not servers._aux(f["dest"], f["size"])) for f in files)
                    out[kind].append({"key": f"{pub}/{mod}", "name": f"{pub}/{mod}", "size": sum(f["size"] for f in files),
                                      "files": len(files), "incomplete": not ok, "srcs": [f["src"] for f in files],
                                      "weights": [(f["dest"].split("/", 2)[2], f["size"]) for f in files]})
    for key, name, files in _ollama_models():
        out["ollama"].append({"key": key, "name": name, "size": sum(f["size"] for f in files), "files": len(files),
                              "srcs": [f["src"] for f in files]})
    cbase = os.path.join(MODELS_ROOT, "ComfyUI", "models")
    for fp in _walk(cbase):
        if os.path.splitext(fp)[1].lower() in COMFY_EXT:
            rel = os.path.relpath(fp, cbase).replace(os.sep, "/")
            if "/" in rel:
                out["comfy"].append({"key": rel, "name": rel, "size": os.path.getsize(fp), "files": 1,
                                     "srcs": [_rel(fp)]})
    return out


def _dirs(p):
    try:
        return sorted(e.name for e in os.scandir(p) if e.is_dir() and not e.name.startswith("."))
    except OSError:
        return []


def _model_files(folder, pub, mod):
    d = os.path.join(MODELS_ROOT, folder, "models", pub, mod)
    to = magnitude.send_name(f"{pub}/{mod}", d) if folder == "Magnitude" else f"{pub}/{mod}"
    out = []
    for fp in _walk(d):
        n = os.path.basename(fp)
        if n in (magnitude.NOTE, "HF_FILES.json", "MODEL_CARD.md", "gguf-source.json") or ".gguf.old-" in n:
            continue     # NAS-side notes and older GGUFs Make GGUF kept aside, not part of the model
        out.append({"src": _rel(fp), "dest": f"{to}/" + os.path.relpath(fp, d).replace(os.sep, "/"),
                    "size": os.path.getsize(fp)})
    return out


def _ollama_models():
    """[(key, name, files)]: blobs first, manifest last, so a PC never sees a model without its data."""
    obase = os.path.join(MODELS_ROOT, "Ollama", "models")
    mbase = os.path.join(obase, "manifests")
    res = []
    for fp in _walk(mbase):
        rel = os.path.relpath(fp, mbase).replace(os.sep, "/")
        try:
            with open(fp, encoding="utf-8") as f:
                m = json.load(f)
            layers = list(m.get("layers") or []) + ([m["config"]] if isinstance(m.get("config"), dict) else [])
            digests = [str(l.get("digest") or "") for l in layers if isinstance(l, dict)]
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        files, ok = [], True
        for dg in dict.fromkeys(digests):
            b = os.path.join(obase, "blobs", dg.replace(":", "-"))
            if not dg.startswith("sha256:") or not os.path.isfile(b):
                ok = False
                break
            files.append({"src": _rel(b), "dest": "blobs/" + os.path.basename(b), "size": os.path.getsize(b)})
        if not ok:
            continue     # incomplete on the NAS: don't offer it
        files.append({"src": _rel(fp), "dest": "manifests/" + rel, "size": os.path.getsize(fp)})
        parts = rel.split("/")
        name = f"{parts[2]}:{parts[3]}" if len(parts) >= 4 and parts[0] == "registry.ollama.ai" and parts[1] == "library" \
            else "/".join(parts[:-1]) + ":" + parts[-1]
        res.append((rel, name, files))
    return sorted(res, key=lambda x: x[1].lower())


def files_for(kind, key):
    """Files of one model, or [] if it isn't on the NAS."""
    if kind in FOLDERS:
        parts = key.split("/")
        if len(parts) != 2 or any(p in ("", ".", "..") for p in parts):
            return []
        return _model_files(FOLDERS[kind], *parts)
    if kind == "ollama":
        return next((f for k, _n, f in _ollama_models() if k == key), [])
    if kind == "comfy":
        cbase = os.path.join(MODELS_ROOT, "ComfyUI", "models")
        fp = os.path.realpath(os.path.join(cbase, *key.split("/")))
        if not fp.startswith(os.path.realpath(cbase) + os.sep) or not os.path.isfile(fp) or ".." in key.split("/"):
            return []
        return [{"src": _rel(fp), "dest": key, "size": os.path.getsize(fp)}]
    return []


# ---------- requests ----------
def add(pc, kind, key):
    files = files_for(kind, key)
    if not files:
        raise ValueError(f"{key} isn't on the NAS (or is incomplete there).")
    name = key
    if kind == "ollama":
        name = next((n for k, n, _f in _ollama_models() if k == key), key)
    now = time.time()
    with _lock, _db() as con:
        busy = con.execute("SELECT 1 FROM sends WHERE pc=? AND kind=? AND name=? AND status IN ('waiting','fetching')",
                           (pc, kind, name)).fetchone()
        if busy:
            return None
        cur = con.execute("INSERT INTO sends (pc, kind, name, files, total, created, updated) VALUES (?,?,?,?,?,?,?)",
                          (pc, kind, name, json.dumps(files), sum(f["size"] for f in files), now, now))
        return cur.lastrowid


def listing(pc=None, limit=100):
    with _db() as con:
        q = "SELECT * FROM sends" + (" WHERE pc=?" if pc else "") + " ORDER BY id DESC LIMIT ?"
        rows = con.execute(q, ((pc, limit) if pc else (limit,))).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["files"] = json.loads(d["files"])
        out.append(d)
    return out


def get(pc, sid):
    with _db() as con:
        r = con.execute("SELECT * FROM sends WHERE id=? AND pc=?", (sid, pc)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["files"] = json.loads(d["files"])
    return d


def pending(pc):
    """What the PC helper should fetch now (it also marks the PC as seen)."""
    _seen[pc] = time.time()
    return [s for s in listing(pc) if s["status"] in ("waiting", "fetching")][::-1]


def report(pc, sid, status=None, done=None, message=None):
    s = get(pc, sid)
    if not s or s["status"] in ("done", "cancelled"):
        return False
    kw = {"updated": time.time()}
    if status in ("fetching", "done", "failed"):
        kw["status"] = status
    if done is not None:
        kw["done"] = max(0, min(int(done), s["total"]))
    if message is not None:
        kw["message"] = str(message)[:500]
    if status == "done":
        kw["done"] = s["total"]
    cols = ", ".join(f"{k}=?" for k in kw)
    with _db() as con:
        con.execute(f"UPDATE sends SET {cols} WHERE id=? AND pc=?", (*kw.values(), sid, pc))
    return True


def cancel(pc, sid):
    with _db() as con:
        con.execute("UPDATE sends SET status='cancelled', updated=? WHERE id=? AND pc=? AND status IN ('waiting','fetching','failed')",
                    (time.time(), sid, pc))


def retry(pc, sid):
    with _db() as con:
        con.execute("UPDATE sends SET status='waiting', message=NULL, updated=? WHERE id=? AND pc=? AND status IN ('failed','cancelled')",
                    (time.time(), sid, pc))


def clear(pc):
    with _db() as con:
        con.execute("DELETE FROM sends WHERE pc=? AND status IN ('done','cancelled')", (pc,))


def last_seen(pc):
    return _seen.get(pc)


def source_path(pc, sid, index):
    """Absolute NAS path of file `index` of a request that is still open, or None."""
    s = get(pc, sid)
    if not s or s["status"] not in ("waiting", "fetching") or not (0 <= index < len(s["files"])):
        return None
    root = os.path.realpath(MODELS_ROOT)
    fp = os.path.realpath(os.path.join(MODELS_ROOT, *s["files"][index]["src"].split("/")))
    if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
        return None
    return fp
