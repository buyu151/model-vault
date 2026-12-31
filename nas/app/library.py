"""Overview of the model stores in Local_AI_models (same layout the PC script writes). Read-only, except
Delete, which removes one model only when the person asks for it and types the code shown to them."""
import csv
import json
import os
import re
import shutil
import threading
import time

import magnitude
BLOB_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MODEL_EXT = {".gguf", ".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin", ".onnx"}
_cache = {"at": 0.0, "data": None, "gen": 0}
_walk_lock = threading.Lock()     # one walk of the archive at a time: repeat clicks never stack up walks


def _dir_size(path, weights=None, newest=None):
    """(bytes, file count). If weights is a list, (relative path, bytes) of each model file is added to it.
    If newest is a list, the newest file's modified time is appended to it (same stat, no extra reads)."""
    total, files, latest = 0, 0, 0.0
    for root, _dirs, names in os.walk(path):
        for n in names:
            if n.endswith(".part") or n.startswith(".incoming-") or n == magnitude.NOTE:    # a download, or Make GGUF copying in
                continue
            try:
                st = os.stat(os.path.join(root, n))
            except OSError:
                continue
            sz = st.st_size
            latest = max(latest, st.st_mtime)
            total += sz
            files += 1
            if weights is not None and os.path.splitext(n)[1].lower() in MODEL_EXT:
                weights.append((os.path.relpath(os.path.join(root, n), path).replace(os.sep, "/"), sz))
    if newest is not None:
        newest.append(latest)
    return total, files


def _status_map(root):
    """Status column of inventory.csv (written by the backup engine), keyed like the PC Restore window."""
    m = {}
    p = os.path.join(root, "inventory.csv")
    if not os.path.exists(p):
        return m
    try:
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                st = r.get("Status") or ""
                if not st:
                    continue
                app = r.get("App")
                if app == "LM Studio":
                    k = "lms|" + (f"{r.get('Group', '')}/{r.get('Model', '')}").lower()
                elif app == "Ollama":
                    k = "oll|" + (r.get("Model") or "").lower()
                elif app == "ComfyUI":
                    k = "cmf|" + (r.get("Path") or "").replace("\\", "/").lower()
                else:
                    continue
                if k not in m or not st.lower().startswith("complete"):
                    m[k] = st
    except (OSError, csv.Error):
        pass
    return m


def scan(root, max_age=60):
    """The Library's model lists, walked from disk at most once a minute. Only one walk runs at a time: while
    one runs, other requests get the last lists straight away (or wait for that walk if there are none yet),
    so a slow disk (a deep scan or big copy reading flat out) can't tie up every web thread with walks."""
    if _cache["data"] is not None and time.time() - _cache["at"] < max_age:
        return _cache["data"]
    if not _walk_lock.acquire(blocking=_cache["data"] is None):
        return _cache["data"]                     # a walk is running: show the last lists meanwhile
    try:
        if _cache["data"] is not None and time.time() - _cache["at"] < max_age:
            return _cache["data"]                 # another request just walked it
        gen = _cache["gen"]
        data = _scan(root)
        _cache["data"] = data
        _cache["listed"] = time.time()
        _cache["at"] = time.time() if gen == _cache["gen"] else 0.0     # changed meanwhile: walk again next time
        return data
    finally:
        _walk_lock.release()


def listed_at():
    """When the lists scan() returns were walked from disk (0 = not yet)."""
    return _cache.get("listed", 0.0)


def _scan(root):
    status = _status_map(root)
    out = {"lms": [], "ollama": [], "comfy": [], "mag": [], "hf": [], "colibri": []}

    base = os.path.join(root, "LM_Studio", "models")
    for pub in sorted(_subdirs(base)):
        for mod in sorted(_subdirs(os.path.join(base, pub))):
            w, t = [], []
            size, files = _dir_size(os.path.join(base, pub, mod), w, t)
            name = f"{pub}/{mod}"
            out["lms"].append({"name": name, "size": size, "files": files, "weights": w,
                               "modified": t[0], "status": status.get("lms|" + name.lower(), ""),
                               "card": os.path.exists(os.path.join(base, pub, mod, "MODEL_CARD.md"))})

    for m in _ollama_manifests(root):
        out["ollama"].append({"name": m["name"], "size": m["size"], "status": status.get("oll|" + m["name"].lower(), ""),
                              "modified": m["mtime"],
                              "blobs": m["blobs"], "manifest": os.path.relpath(m["path"], root).replace(os.sep, "/")})
    out["ollama"].sort(key=lambda x: x["name"])

    cbase = os.path.join(root, "ComfyUI", "models")
    for dirpath, _d, names in os.walk(cbase):
        for n in names:
            if os.path.splitext(n)[1].lower() not in MODEL_EXT:
                continue
            fp = os.path.join(dirpath, n)
            rel = os.path.relpath(fp, cbase).replace(os.sep, "/")
            try:
                st = os.stat(fp)
            except OSError:
                continue
            size = st.st_size
            out["comfy"].append({"name": rel, "size": size, "modified": st.st_mtime,
                                 "status": status.get("cmf|" + ("comfyui/models/" + rel).lower(), "")})
    out["comfy"].sort(key=lambda x: x["name"].lower())

    mbase = os.path.join(root, "Magnitude", "models")
    for owner in sorted(_subdirs(mbase)):
        for mod in sorted(_subdirs(os.path.join(mbase, owner))):
            w, t = [], []
            size, files = _dir_size(os.path.join(mbase, owner, mod), w, t)
            out["mag"].append({"name": f"{owner}/{mod}", "size": size, "files": files, "status": "", "weights": w,
                               "modified": t[0], "revision": magnitude.revision(os.path.join(mbase, owner, mod))})

    hbase = os.path.join(root, "HuggingFace")
    for org in sorted(_subdirs(hbase)):
        for mod in sorted(_subdirs(os.path.join(hbase, org))):
            w, t = [], []
            size, files = _dir_size(os.path.join(hbase, org, mod), w, t)
            out["hf"].append({"name": f"{org}/{mod}", "size": size, "files": files, "status": "", "weights": w,
                              "modified": t[0]})

    cobase = os.path.join(root, "Colibri_test")       # GGUF quants queued for testing with Colibri
    for org in sorted(_subdirs(cobase)):
        for mod in sorted(_subdirs(os.path.join(cobase, org))):
            w, t = [], []
            size, files = _dir_size(os.path.join(cobase, org, mod), w, t)
            out["colibri"].append({"name": f"{org}/{mod}", "size": size, "files": files, "status": "", "weights": w,
                                   "modified": t[0]})

    return out


def _ollama_manifests(root, unreadable=None):
    """Every valid Ollama manifest: {name, path, size, blobs (paths relative to root)}. If unreadable is a
    list, the paths of manifest files that couldn't be read are added to it."""
    mbase = os.path.join(root, "Ollama", "models", "manifests")
    out = []
    for dirpath, _d, names in os.walk(mbase):
        for n in names:
            fp = os.path.join(dirpath, n)
            rel = os.path.relpath(fp, mbase).replace(os.sep, "/").split("/")
            try:
                with open(fp, encoding="utf-8-sig") as f:
                    m = json.load(f)
                    mtime = os.fstat(f.fileno()).st_mtime
                if not isinstance(m, dict) or not isinstance(m.get("config") or {}, dict) \
                        or not all(isinstance(l, dict) for l in m.get("layers") or []):
                    raise ValueError("not a manifest")    # skip it, keep listing the rest
                size = sum(int(l.get("size") or 0) for l in m.get("layers") or []) + int((m.get("config") or {}).get("size") or 0)
            except (OSError, ValueError, TypeError):
                if unreadable is not None:
                    unreadable.append(fp)
                continue
            if len(rel) >= 4 and rel[0] == "registry.ollama.ai" and rel[1] == "library":
                name = f"{rel[2]}:{rel[3]}"
            else:
                name = "/".join(rel[:-1]) + ":" + rel[-1]
            blobs = [str(l.get("digest") or "") for l in (m.get("layers") or []) + [m.get("config") or {}]]
            blobs = ["Ollama/models/blobs/" + d.replace(":", "-") for d in blobs if BLOB_RE.match(d)]
            out.append({"name": name, "path": fp, "size": size, "blobs": blobs, "mtime": mtime})
    return out


# ---------- Delete: only on request, after the person typed the code shown to them ----------
FOLDER_STORES = {"lms": ("LM_Studio", "models"), "mag": ("Magnitude", "models"), "hf": ("HuggingFace",), "colibri": ("Colibri_test",)}
STORE_NAMES = {"lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI", "mag": "Magnitude", "hf": "Hugging Face copies",
               "colibri": "Colibri test"}
FROM_PCS = ("lms", "ollama", "comfy", "mag")      # copied from PCs: a pull copies them again while a PC still has them


class DeleteError(ValueError):
    pass


def _inside(base, p):
    return os.path.realpath(p).startswith(os.path.realpath(base) + os.sep)


def delete_plan(root, store, name):
    """What deleting one Library entry removes: {store, name, files: [absolute paths], dirs, bytes, kept}.
    Ollama blobs that another model also uses are kept (kept = how many)."""
    name = (name or "").strip()
    if store not in STORE_NAMES or not name or "\\" in name or "\x00" in name:
        raise DeleteError("Unknown model.")
    plan = {"store": store, "name": name, "files": [], "dirs": [], "bytes": 0, "kept": 0}
    if store in FOLDER_STORES:
        base = os.path.join(root, *FOLDER_STORES[store])
        parts = name.split("/")
        if len(parts) != 2 or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            raise DeleteError("Unknown model.")
        d = os.path.join(base, *parts)
        if os.path.islink(d) or not os.path.isdir(d) or not _inside(base, d):
            raise DeleteError(f"{name} isn't on the NAS.")
        for dp, _ds, fs in os.walk(d):
            for f in fs:
                fp = os.path.join(dp, f)
                plan["files"].append(fp)
                try:
                    plan["bytes"] += os.lstat(fp).st_size
                except OSError:
                    pass
        plan["dirs"].append(d)
    elif store == "comfy":
        base = os.path.join(root, "ComfyUI", "models")
        parts = name.split("/")
        fp = os.path.join(base, *parts)
        if any(p in ("", ".", "..") for p in parts) or os.path.splitext(fp)[1].lower() not in MODEL_EXT \
                or os.path.islink(fp) or not os.path.isfile(fp) or not _inside(base, fp):
            raise DeleteError(f"{name} isn't on the NAS.")
        plan["files"].append(fp)
        plan["bytes"] = os.path.getsize(fp)
    else:
        bad = []
        mans = _ollama_manifests(root, bad)
        if bad:      # their blobs would look unused, and deleting them would break those models
            raise DeleteError(f"{len(bad)} Ollama manifest(s) couldn't be read (for example "
                              f"{os.path.relpath(bad[0], root)}), so it isn't certain which blobs other models use. "
                              "Nothing was deleted.")
        bdir = os.path.join(root, "Ollama", "models", "blobs")
        mine = [m for m in mans if m["name"] == name]
        if len(mine) != 1:
            raise DeleteError(f"{name} isn't on the NAS.")
        used = {b for m in mans if m is not mine[0] for b in m["blobs"]}
        plan["files"].append(mine[0]["path"])
        for b in dict.fromkeys(mine[0]["blobs"]):
            if b in used:
                plan["kept"] += 1
                continue
            fp = os.path.join(root, *b.split("/"))
            if os.path.isfile(fp) and not os.path.islink(fp) and _inside(bdir, fp):
                plan["files"].append(fp)
                plan["bytes"] += os.path.getsize(fp)
    return plan


def delete(root, plan):
    """Delete what delete_plan listed. Returns (files deleted, bytes)."""
    n = freed = 0
    for fp in plan["files"]:
        try:
            sz = os.lstat(fp).st_size
            os.remove(fp)
        except FileNotFoundError:
            continue
        n += 1
        freed += sz
    for d in plan["dirs"]:
        shutil.rmtree(d, ignore_errors=True)         # empty folders and anything a PC copy left half-way
        parent = os.path.dirname(d)
        try:
            os.rmdir(parent)                          # the publisher/owner folder, only if it is now empty
        except OSError:
            pass
    if plan["store"] == "comfy":                      # empty sub-folders the file was in, up to ComfyUI/models
        base = os.path.realpath(os.path.join(root, "ComfyUI", "models"))
        d = os.path.dirname(plan["files"][0])
        while os.path.realpath(d).startswith(base + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)
    if plan["store"] == "ollama":
        mbase = os.path.realpath(os.path.join(root, "Ollama", "models", "manifests"))
        d = os.path.dirname(plan["files"][0])
        while os.path.realpath(d).startswith(mbase + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)
    invalidate()
    return n, freed


def invalidate():
    """Walk again on the next request. The old lists stay only as a stand-in while that walk runs."""
    _cache["gen"] += 1
    _cache["at"] = 0.0


def _subdirs(path):
    try:
        return [e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return []


def cached():
    """The last lists without walking the archive (None before the first walk)."""
    return _cache["data"]
