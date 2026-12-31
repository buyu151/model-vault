"""Duplicate model files on the NAS: the same bytes stored under two or more paths
(for example a Hugging Face copy and an LM Studio copy of one GGUF).

Two files are the same only if their size and SHA-256 match. Hashes are cached in
DATA_DIR/hashes.db by (path, size, mtime), so each file is read at most once, and only
files that share their size with another file are ever hashed.

Where the volume supports it (Btrfs on UGOS), duplicates are turned into reflinks:
both paths stay, every app still finds its file, and the data is stored once. A reflink is
copy-on-write, so overwriting one path later (a PC push, a new download) never changes
the other. Nothing is ever deleted."""
import errno
try:
    import fcntl                # Linux and macOS; reflinks themselves are Linux only (Btrfs, XFS)
except ImportError:             # Windows: the duplicate check still works, it just can't share data
    fcntl = None
import hashlib
import os
import re
import sqlite3
import struct
import sys
import threading
import time

import applog
import runstate
import storage
from locks import dest_lock

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "hashes.db")
MIN_SIZE = int(os.environ.get("DEDUP_MIN_MB", "64")) * 1024 * 1024
CHUNK = 8 * 1024 * 1024
FICLONE = 0x40049409            # Linux ioctl: make dst share src's data (Btrfs, XFS)
SKIP_TOP = {"logs", "GitHub"}            # GitHub: Git copies of repos (repos.py), no model files
TEMP_RE = re.compile(r"(\.part|\.partial|\.tmp|-partial(-\d+)?)$", re.I)
BLOB_RE = re.compile(r"^sha256-([0-9a-f]{64})$")
# Only model weights are checked. Runtimes the PC app backs up (LM Studio's extensions/backends:
# CUDA DLLs, llama.cpp builds), programs and archives are left alone.
MODEL_EXT = {".gguf", ".safetensors", ".sft", ".bin", ".pth", ".pt", ".ckpt", ".onnx", ".h5",
             ".msgpack", ".mlmodel", ".tflite", ".npz", ".pkl", ".nemo", ".llamafile"}
SKIP_PARTS = {"extensions", "backends", "vendor", "runtimes", "installers", "__pycache__"}


def is_model_file(path):
    """True for model weight files (and Ollama blobs), False for runtimes, programs and the like."""
    parts = path.replace(os.sep, "/").split("/")
    if any(p.lower() in SKIP_PARTS for p in parts[:-1]):
        return False
    name = parts[-1]
    if BLOB_RE.match(name) and "blobs" in parts:
        return True
    return os.path.splitext(name)[1].lower() in MODEL_EXT

_lock = threading.Lock()
_state = {"running": False, "phase": "", "done": 0, "todo": 0, "groups": None, "at": None,
          "error": None, "freed": 0}
_saved = runstate.Restorer("duplicates", ("groups", "at", "freed", "error"))   # last run, kept across restarts
LOG = applog.Log(os.path.join(DATA_DIR, "logs", "duplicates.log"), keep=300)
_supported = {"value": None}
_files_cache = {"at": 0.0, "files": None}


# ---------- hash cache ----------
def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS hashes (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha256 TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS shared (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha256 TEXT)")
    return con


def _rel(path):
    return os.path.relpath(path, MODELS_ROOT).replace(os.sep, "/")


def sha256_of(path, st=None, should_stop=None):
    """SHA-256 of a file on the NAS, from the cache when the file hasn't changed."""
    st = st or os.stat(path)
    m = BLOB_RE.match(os.path.basename(path))
    if m and "/blobs/" in path.replace(os.sep, "/"):
        return m.group(1)          # Ollama blobs are named after their own SHA-256
    rel = _rel(path)
    with _db() as con:
        r = con.execute("SELECT sha256 FROM hashes WHERE path=? AND size=? AND mtime=?",
                        (rel, st.st_size, st.st_mtime)).fetchone()
    if r:
        return r[0]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if should_stop and should_stop():
                raise InterruptedError
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    sha = h.hexdigest()
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO hashes VALUES (?,?,?,?)", (rel, st.st_size, st.st_mtime, sha))
    return sha


# ---------- listing ----------
def _big_files(max_age=60):
    """[(path, stat)] for every model-sized model file on the NAS (cached for a minute)."""
    now = time.monotonic()
    if _files_cache["files"] is not None and now - _files_cache["at"] < max_age:
        return _files_cache["files"]
    out = []
    for dirpath, dirs, names in os.walk(MODELS_ROOT):
        if dirpath == MODELS_ROOT:
            dirs[:] = [d for d in dirs if d not in SKIP_TOP and not d.startswith(".")]
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in names:
            if n.startswith(".") or TEMP_RE.search(n):
                continue
            p = os.path.join(dirpath, n)
            if not is_model_file(os.path.relpath(p, MODELS_ROOT)):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size >= MIN_SIZE:
                out.append((p, st))
    _files_cache.update(at=now, files=out)
    return out


def invalidate():
    _files_cache["files"] = None


def _is_shared(con, rel, st, sha):
    r = con.execute("SELECT 1 FROM shared WHERE path=? AND size=? AND mtime=? AND sha256=?",
                    (rel, st.st_size, st.st_mtime, sha)).fetchone()
    return bool(r)


# ---------- where the data really is ----------
FS_IOC_FIEMAP = 0xC020660B      # Linux ioctl: list a file's extents (reads metadata only, never the data)
_FM_HEAD, _FM_EXT, _FM_BATCH = struct.Struct("=QQLLLL"), struct.Struct("=QQQQQLLLL"), 512
_FM_SYNC = 1
_FE_LAST, _FE_SHARED = 0x1, 0x2000
_FE_UNPLACED = 0x2 | 0x4 | 0x100 | 0x200 | 0x400     # unknown, not written yet, or stored inside metadata


def _extents(path, should_stop=None):
    """(fingerprint of where the file's data sits on the disk, True when every extent is shared), or None
    when the system can't tell (not Linux, a file system without FIEMAP, data not placed yet)."""
    if fcntl is None or not sys.platform.startswith("linux"):
        return None
    h, run, all_shared, start = hashlib.sha256(), None, True, 0
    try:
        with open(path, "rb") as f:
            while True:
                if should_stop and should_stop():
                    raise InterruptedError
                buf = bytearray(_FM_HEAD.size + _FM_BATCH * _FM_EXT.size)
                _FM_HEAD.pack_into(buf, 0, start, 2 ** 64 - 1 - start, _FM_SYNC, 0, _FM_BATCH, 0)
                fcntl.ioctl(f.fileno(), FS_IOC_FIEMAP, buf)
                n, last = _FM_HEAD.unpack_from(buf)[3], False
                for i in range(n):
                    logical, physical, length, _, _, flags, *_ = _FM_EXT.unpack_from(buf, _FM_HEAD.size + i * _FM_EXT.size)
                    if flags & _FE_UNPLACED or not length:
                        return None
                    all_shared = all_shared and bool(flags & _FE_SHARED)
                    if run and run[0] + run[2] == logical and run[1] + run[2] == physical:
                        run[2] += length        # one stretch, however the file system cut it up
                    else:
                        if run:
                            h.update(struct.pack("=QQQ", *run))
                        run = [logical, physical, length]
                    start, last = logical + length, bool(flags & _FE_LAST)
                if last or n < _FM_BATCH:
                    break
    except InterruptedError:
        raise
    except OSError:
        return None
    if not run:
        return None
    h.update(struct.pack("=QQQ", *run))
    return h.hexdigest(), all_shared


def _copies(paths, should_stop=None):
    """For paths holding the same bytes: a number per path, equal for paths whose data is stored once
    (hard links, reflinks). None when that can't be read for every path. Asks the disk, not our records:
    a copy we shared once may since have been written again, or lost the file it was shared from."""
    seen, out = [], []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            return None
        inode = (st.st_dev, st.st_ino) if st.st_ino else None
        n = next((i for i, (ino, _) in enumerate(seen) if inode and ino == inode), None)
        if n is None:
            ext = _extents(p, should_stop)
            if ext is None:
                return None
            n = next((i for i, (_, e) in enumerate(seen) if e[0] == ext[0]), None)
            if n is None:
                n = len(seen)
                seen.append((inode, ext))
            elif not (ext[1] and seen[n][1][1]):
                # The same place, yet not marked as shared: the file system makes its addresses up (a network
                # share mounted over SMB reports every file at 0), so it can't tell us anything.
                return None
        out.append(n)
    return out


def _group(sha, size, rows):
    """One duplicate group. With "copy" on every row (read from the disk) the extra space is certain;
    otherwise it's worked out from the copies we shared ourselves, and "checked" is False."""
    checked = all(r.get("copy") is not None for r in rows)
    if checked:
        seen = set()
        for r in rows:
            r["shared"] = r["copy"] in seen
            seen.add(r["copy"])
    extra = sum(1 for r in rows if not r["shared"]) - 1
    return {"sha": sha, "size": size, "paths": rows, "wasted": max(0, extra) * size, "checked": checked}


# ---------- reflinks ----------
def reflink_supported():
    if _supported["value"] is None:
        d = os.path.join(MODELS_ROOT, ".dedup-test")
        ok = False
        try:
            os.makedirs(d, exist_ok=True)
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            with open(a, "wb") as f:
                f.write(b"x" * 4096)
            _ficlone(a, b)
            ok = True
        except OSError:
            ok = False
        finally:
            for n in ("a", "b"):
                try:
                    os.remove(os.path.join(d, n))
                except OSError:
                    pass
            try:
                os.rmdir(d)
            except OSError:
                pass
        _supported["value"] = ok
    return _supported["value"]


def _ficlone(src, dst):
    """Create dst as a reflink of src (shares data, copy-on-write)."""
    if fcntl is None or not hasattr(fcntl, "ioctl"):
        raise OSError("reflinks are not available on this system")
    with open(src, "rb") as fs, open(dst, "wb") as fd:
        fcntl.ioctl(fd.fileno(), FICLONE, fs.fileno())


def _clone(src, dst):
    """Make dst share src's data. dst keeps its own path, permissions and date."""
    st = os.stat(dst)
    tmp = f"{dst}.dedup-{os.getpid()}.tmp"
    try:
        _ficlone(src, tmp)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def share(keeper, dup, sha):
    """Replace dup's data with a reflink to keeper's, after checking both still hold `sha`."""
    with dest_lock(dup):
        st = os.stat(dup)
        if sha256_of(dup, st) != sha or sha256_of(keeper) != sha:
            return False
        _clone(keeper, dup)
        st = os.stat(dup)
        with _db() as con:
            con.execute("INSERT OR REPLACE INTO shared VALUES (?,?,?,?)", (_rel(dup), st.st_size, st.st_mtime, sha))
            con.execute("INSERT OR REPLACE INTO hashes VALUES (?,?,?,?)", (_rel(dup), st.st_size, st.st_mtime, sha))
    return True


def find_copy(sha, size, exclude=None):
    """Path of a file on the NAS with this size and SHA-256, or None. Only same-size files are read."""
    for p, st in _big_files(max_age=5):
        if st.st_size != size or (exclude and os.path.abspath(p) == os.path.abspath(exclude)) \
                or _rel(p).startswith(CONVERTED):
            continue
        try:
            if sha256_of(p, st) == sha:
                return p
        except OSError:
            continue
    return None


def clone_existing(sha, size, dest):
    """Before downloading: if the NAS already has these bytes, reflink them to dest instead.
    Returns the path that was reused, or None (then download as usual)."""
    if size < MIN_SIZE or not sha or not reflink_supported():
        return None
    src = find_copy(sha, size, exclude=dest)
    if not src:
        return None
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = f"{dest}.dedup-{os.getpid()}.tmp"
    try:
        _ficlone(src, tmp)
        if sha256_of(src) != sha:      # src changed under us: don't trust it
            raise OSError(errno.EAGAIN, "source changed")
        os.replace(tmp, dest)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None
    st = os.stat(dest)
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO shared VALUES (?,?,?,?)", (_rel(dest), st.st_size, st.st_mtime, sha))
        con.execute("INSERT OR REPLACE INTO hashes VALUES (?,?,?,?)", (_rel(dest), st.st_size, st.st_mtime, sha))
    invalidate()
    return src


def after_copy(dest, log=None):
    """After a PC pull wrote dest: if the same bytes are already elsewhere on the NAS,
    share their data so the model is stored once."""
    try:
        st = os.stat(dest)
        if st.st_size < MIN_SIZE or not is_model_file(_rel(dest)) or not reflink_supported():
            return False
        invalidate()
        same_size = [p for p, s in _big_files(max_age=0) if s.st_size == st.st_size
                     and os.path.abspath(p) != os.path.abspath(dest)]
        if not same_size:
            return False
        sha = sha256_of(dest, st)
        for p in same_size:
            if _rel(p).startswith(CONVERTED):
                continue                # a converter's file is never the source of another copy
            if sha256_of(p) == sha:
                if share(p, dest, sha) and log:
                    log(f"{_rel(dest)} is the same file as {_rel(p)}: stored once (shared)")
                return True
    except OSError:
        pass
    return False


# ---------- whole-NAS check (Library page) ----------
CONVERTED = "LM_Studio/models/nas-converted/"     # made by the Make GGUF converter: never a source for other copies


def _preference(rel):
    if rel.startswith(CONVERTED):
        return 99, rel                  # never the keeper: the others are shared from an original, not from these
    order = ("LM_Studio/", "ComfyUI/", "HuggingFace/", "Magnitude/", "Ollama/")
    return next((i for i, o in enumerate(order) if rel.startswith(o)), len(order)), rel


def _scan(should_stop):
    files = _big_files(max_age=0)
    by_size = {}
    for p, st in files:
        by_size.setdefault(st.st_size, []).append((p, st))
    cands = [(p, st) for v in by_size.values() if len(v) > 1 for p, st in v]
    with _lock:
        _state.update(phase="checking", done=0, todo=len(cands))
    by_sha = {}
    for p, st in cands:
        if should_stop():
            raise InterruptedError
        try:
            sha = sha256_of(p, st, should_stop)
        except OSError:
            continue
        by_sha.setdefault((sha, st.st_size), []).append((p, st))
        with _lock:
            _state["done"] += 1
    groups = []
    with _db() as con:
        for (sha, size), members in by_sha.items():
            if len(members) < 2:
                continue
            rows = sorted(({"path": _rel(p), "shared": _is_shared(con, _rel(p), st, sha)} for p, st in members),
                          key=lambda r: _preference(r["path"]))
            copies = _copies([os.path.join(MODELS_ROOT, *r["path"].split("/")) for r in rows], should_stop)
            for r, n in zip(rows, copies or []):
                r["copy"] = n
            groups.append(_group(sha, size, rows))
    groups.sort(key=lambda g: -g["wasted"])
    return groups


def _run(do_share):
    stop = storage.is_paused         # Pause everything: stop between (and inside) file reads
    LOG.add("Store once started" if do_share else "Check started")
    try:
        groups = _scan(stop)
        freed = 0
        if do_share and reflink_supported():
            with _lock:
                _state.update(phase="sharing")
            done = {}                # sha -> extra space before, for the groups we shared something in
            for g in groups:
                keeper = os.path.join(MODELS_ROOT, *g["paths"][0]["path"].split("/"))
                for r in g["paths"][1:]:
                    if stop():
                        raise InterruptedError
                    if r["shared"] and r.get("copy") == g["paths"][0].get("copy"):
                        continue        # already the keeper's data (or, unchecked, shared by us before)
                    try:
                        if share(keeper, os.path.join(MODELS_ROOT, *r["path"].split("/")), g["sha"]):
                            done[g["sha"]] = g["wasted"]
                    except OSError as e:
                        with _lock:
                            _state["error"] = f"{r['path']}: {e}"
            invalidate()
            groups = _scan(stop)
            left = {g["sha"]: g["wasted"] for g in groups}
            freed = sum(max(0, was - left.get(sha, was)) for sha, was in done.items())
        with _lock:
            _state.update(groups=groups, at=time.time(), freed=freed)
        wasted = sum(g["wasted"] for g in groups)
        extra, shared = split(groups)
        LOG.add(f"Finished: {len(extra)} file(s) stored more than once"
                + (f", {wasted / 1024 ** 3:.1f} GB extra space" if wasted else "")
                + (f", {len(shared)} already shared (no extra space)" if shared else "")
                + (f", {freed / 1024 ** 3:.1f} GB freed" if freed else ""))
    except InterruptedError:
        with _lock:
            _state["error"] = "Stopped: everything was paused. Run it again after the pause."
    except Exception as e:  # keep the app up whatever happens
        with _lock:
            _state["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _lock:
            _state.update(running=False, phase="")
            _saved.save(_state)
            err = _state["error"]
        if err:
            LOG.add(err)


def start(do_share=False):
    with _lock:
        _saved(_state)
        if _state["running"] or not storage.ok():
            return False
        _state.update(running=True, phase="listing", done=0, todo=0, error=None, freed=0)
    threading.Thread(target=_run, args=(do_share,), name="dedup", daemon=True).start()
    return True


def split(groups):
    """(groups to look at, groups stored once). Only the first kind counts as duplicates; the second is
    listed for information. A group counts as stored once only when the disk itself said so ("checked"):
    where that can't be read, or for results saved before v5.26.1, it stays with the duplicates."""
    once = [g for g in groups or [] if g.get("checked") and not g["wasted"]]
    return [g for g in groups or [] if g not in once], once


def running():
    return bool(_state["running"])


def forget(paths):
    """Drop the records of files deleted from the NAS (absolute paths)."""
    rels = [(_rel(p),) for p in paths]
    if not rels:
        return
    with _db() as con:
        con.executemany("DELETE FROM hashes WHERE path=?", rels)
        con.executemany("DELETE FROM shared WHERE path=?", rels)
    invalidate()
    gone = {r for (r,) in rels}
    with _lock:                       # take them off the last results too, so the list stays true
        _saved(_state)
        if not _state["groups"] or not any(p["path"] in gone for g in _state["groups"] for p in g["paths"]):
            return
        groups = []
        for g in _state["groups"]:
            rows = [p for p in g["paths"] if p["path"] not in gone]
            if len(rows) > 1:
                groups.append(_group(g["sha"], g["size"], [dict(r) for r in rows]))
        _state["groups"] = sorted(groups, key=lambda g: -g["wasted"])
        if not _state["running"]:
            _saved.save(_state)


def status():
    with _lock:
        _saved(_state)
        s = dict(_state)
    s["log"] = LOG.lines(30)
    s["supported"] = reflink_supported()
    s["extra"], s["shared"] = split(s["groups"])
    s["wasted"] = sum(g["wasted"] for g in s["extra"])
    return s
