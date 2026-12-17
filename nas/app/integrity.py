"""Checksum check for the files in Local_AI_models: are they still the bytes that arrived?

Every model file gets a reference checksum:
- Hugging Face downloads: the SHA-256 (or git blob id for small files) Hugging Face lists for
  the file. The downloader already checks this before a file is kept; it is recorded here.
- Folders with an HF_FILES.json (written by the NAS app and the PC app): the checksums in it.
- Ollama blobs: the SHA-256 in their own name.
- Everything else (PC pulls, PC pushes): the checksum the first check reads becomes the reference.

A check reads every file again from disk (never from a cache) and compares:
- ok        same bytes as the reference.
- bad       the bytes changed but the file's size and date didn't: nothing wrote to it, so the
            disk or a copy damaged it.
- mismatch  doesn't match Hugging Face's checksum.
- unreadable the disk returned an error while reading it (Btrfs does this when its own block
            checksums fail).
- changed   the file was written again since the last check (a new PC copy, for example): its
            new checksum is kept as the reference. Not a problem.

Reading every file takes hours for terabytes, so runs are resumable: the files checked longest
ago go first, and a stopped run carries on next time. Nothing is ever deleted or rewritten."""
import glob
import hashlib
import json
import os
import sqlite3
import threading
import time
import traceback

import dedup
import applog
import nasload
import runstate
import storage
from locks import dest_lock

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "integrity.db")
LOG = applog.Log(os.path.join(DATA_DIR, "logs", "checksums.log"), keep=300)   # survives updates
QUEUE_DB = os.path.join(DATA_DIR, "queue.db")
SETTINGS = os.path.join(DATA_DIR, "integrity.json")
CHUNK = 8 * 1024 * 1024
PROBLEMS = ("bad", "mismatch", "unreadable")
DEFAULTS = {"auto": True, "days": 30, "at": "10:00", "last_auto": ""}
SKIP_TOP = {"logs", "installers", "Installers", "#recycle", "GitHub"}

_lock = threading.Lock()
_stop = threading.Event()
_state = {"running": False, "done": 0, "todo": 0, "bytes_done": 0, "bytes_todo": 0, "current": "",
          "started": None, "at": None, "error": None, "due_only": False, "result": None,
          "busy": None}
_saved = runstate.Restorer("checksums", ("at", "result", "error"))   # last run, kept across restarts


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,      -- relative to Local_AI_models
        size INTEGER, mtime REAL,   -- the file as last checked (NULL: never checked on this NAS)
        expect TEXT,                -- reference checksum
        kind TEXT,                  -- sha256 | git (Hugging Face) | blob (Ollama) | baseline (first read)
        source TEXT,                -- where the reference came from, for people
        repo TEXT, revision TEXT, hf_path TEXT, target TEXT,   -- to download it again
        status TEXT,                -- ok | changed | bad | mismatch | unreadable | NULL (not checked)
        actual TEXT, checked REAL, note TEXT)""")
    return con


def _rel(path):
    return os.path.relpath(path, MODELS_ROOT).replace(os.sep, "/")


def _abs(rel):
    return os.path.join(MODELS_ROOT, *rel.split("/"))


# ---------- settings ----------
def settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(**kw):
    s = settings()
    s.update({k: v for k, v in kw.items() if k in DEFAULTS})
    s["days"] = max(1, min(365, int(s["days"])))
    hh, mm = (str(s["at"]) + ":0").split(":")[:2]
    hh, mm = int(hh), int(mm)
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("Time must be HH:MM.")
    s["at"] = f"{hh:02d}:{mm:02d}"
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, SETTINGS)
    return s


# ---------- references ----------
def record_download(dest, repo, revision, hf_path, target, sha256, git_oid, checked=True):
    """The downloader has just checked dest against Hugging Face: keep that as its reference.
    checked=False (a copy reused from the NAS, not read): keep the reference, but let the next run read it."""
    if not (sha256 or git_oid):
        return
    try:
        st = os.stat(dest)
    except OSError:
        return
    with _db() as con:
        con.execute("""INSERT OR REPLACE INTO files (path, size, mtime, expect, kind, source, repo, revision, hf_path,
                       target, status, actual, checked, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (_rel(dest), st.st_size, st.st_mtime, sha256 or git_oid, "sha256" if sha256 else "git",
                     f"Hugging Face {repo}", repo, revision, hf_path, target, "ok" if checked else None,
                     (sha256 or git_oid) if checked else None, time.time() if checked else None,
                     "Checked when downloaded" if checked else "Reused a copy already on the NAS; read at the next check"))


def _add_reference(con, rel, expect, kind, source, repo=None, revision=None, hf_path=None, target=None):
    """Add a Hugging Face reference for a file that has none yet (or only a first-read one)."""
    r = con.execute("SELECT kind FROM files WHERE path=?", (rel,)).fetchone()
    if r and r["kind"] != "baseline":
        return False
    if r:   # a first-read reference: Hugging Face's checksum is better, check against it next time
        con.execute("""UPDATE files SET expect=?, kind=?, source=?, repo=?, revision=?, hf_path=?, target=?,
                       status=NULL, checked=NULL, note=NULL WHERE path=?""",
                    (expect, kind, source, repo, revision, hf_path, target, rel))
    else:
        con.execute("""INSERT INTO files (path, expect, kind, source, repo, revision, hf_path, target)
                       VALUES (?,?,?,?,?,?,?,?)""", (rel, expect, kind, source, repo, revision, hf_path, target))
    return True


def backfill():
    """References for files downloaded before this check existed: the download queue and HF_FILES.json."""
    added = 0
    root = os.path.realpath(MODELS_ROOT)
    with _db() as con:
        if os.path.exists(QUEUE_DB):
            q = sqlite3.connect(QUEUE_DB, timeout=30)
            q.row_factory = sqlite3.Row
            try:
                cols = {r["name"] for r in q.execute("PRAGMA table_info(jobs)")}
                if cols:
                    git = "git_oid" if "git_oid" in cols else "NULL AS git_oid"
                    for j in q.execute(f"""SELECT repo, revision, path, dest, target, sha256, {git} FROM jobs
                                           WHERE status IN ('done','skipped','linked') ORDER BY id"""):
                        exp = j["sha256"] or j["git_oid"]
                        full = os.path.realpath(j["dest"])
                        if exp and full.startswith(root + os.sep) and os.path.exists(full):
                            added += _add_reference(con, _rel(full), exp, "sha256" if j["sha256"] else "git",
                                                    f"Hugging Face {j['repo']}", j["repo"], j["revision"],
                                                    j["path"], j["target"])
            finally:
                q.close()
        for meta in glob.glob(os.path.join(MODELS_ROOT, "LM_Studio", "models", "*", "*", "HF_FILES.json")) + \
                glob.glob(os.path.join(MODELS_ROOT, "HuggingFace", "*", "*", "HF_FILES.json")) + \
                glob.glob(os.path.join(MODELS_ROOT, "Colibri_test", "*", "*", "HF_FILES.json")):
            base = os.path.dirname(meta)
            try:
                with open(meta, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict):
                raw = raw.get("files") or raw.get("siblings") or []
            org, name = base.replace(os.sep, "/").split("/")[-2:]
            for e in raw if isinstance(raw, list) else []:
                if not isinstance(e, dict) or e.get("type", "file") != "file":
                    continue
                p = str(e.get("path") or e.get("rfilename") or "").replace("\\", "/")
                if not p or p.startswith("/") or ".." in p.split("/"):
                    continue
                lfs = e.get("lfs") if isinstance(e.get("lfs"), dict) else {}
                oid = str(lfs.get("oid") or lfs.get("sha256") or "")
                full = os.path.join(base, *p.split("/"))
                if len(oid) == 64 and os.path.exists(full):
                    added += _add_reference(con, _rel(full), oid.lower(), "sha256", f"HF_FILES.json ({org}/{name})")
    return added


# ---------- reading files ----------
def _wanted(rel):
    """Model files (and Ollama blobs). Small files with a Hugging Face reference are added from the table."""
    return dedup.is_model_file(rel)


def _list(con, due_only, days):
    """[(rel, size)] in the order to check them: never checked first, then longest ago."""
    rows = {r["path"]: r for r in con.execute("SELECT path, checked, kind FROM files")}
    found = {}
    for dirpath, dirs, names in os.walk(MODELS_ROOT):
        if dirpath == MODELS_ROOT:
            dirs[:] = [d for d in dirs if d not in SKIP_TOP and not d.startswith(".")]
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "#recycle"]
        for n in names:
            if n.startswith(".") or dedup.TEMP_RE.search(n):
                continue
            p = os.path.join(dirpath, n)
            rel = _rel(p)
            if rel in rows or _wanted(rel):
                try:
                    found[rel] = os.path.getsize(p)
                except OSError:
                    continue
    if not found and rows:
        # nothing at all on the share: not mounted yet, or unavailable. Don't forget what was recorded.
        raise RuntimeError(f"No model files found under {MODELS_ROOT}: is the share mounted? Nothing was changed.")
    storage.require(max_age=0)      # never forget records because the archive drive was unplugged mid-listing
    gone = [p for p in rows if p not in found]
    if len(gone) > max(100, len(rows) // 2):
        gone = []           # most files missing at once looks like a mount problem, not deletions: keep every record
    for p in gone:          # deleted or moved by hand: forget it, unless it's a problem still to be dealt with
        con.execute(f"DELETE FROM files WHERE path=? AND (status IS NULL OR status NOT IN ({','.join('?' * len(PROBLEMS))}))",
                    (p, *PROBLEMS))
        con.execute(f"UPDATE files SET note=? WHERE path=? AND status IN ({','.join('?' * len(PROBLEMS))})",
                    ("File no longer on the NAS: Download again, or Dismiss", p, *PROBLEMS))
    cutoff = time.time() - days * 86400
    out = []
    for rel, size in found.items():
        r = rows.get(rel)
        checked = r["checked"] if r else None
        if due_only and checked and checked >= cutoff:
            continue
        out.append((checked or 0, rel, size))
    out.sort()
    return [(rel, size) for _c, rel, size in out]


def _sha(path, kind, progress):
    h = hashlib.sha1() if kind == "git" else hashlib.sha256()
    if kind == "git":
        h.update(f"blob {os.path.getsize(path)}\0".encode())
    with open(path, "rb") as f:
        while True:
            if _stop.is_set():
                raise InterruptedError
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            progress(len(b))
    return h.hexdigest()


def _check(con, rel, progress):
    full = _abs(rel)
    r = con.execute("SELECT * FROM files WHERE path=?", (rel,)).fetchone()
    r = dict(r) if r else None
    with dest_lock(full):
        st = os.stat(full)
        kind = r["kind"] if r else None
        if not r:
            m = dedup.BLOB_RE.match(os.path.basename(full))
            if m and "/blobs/" in "/" + rel:
                r = {"expect": m.group(1), "kind": "blob", "source": "Ollama blob name"}
                kind = "blob"
        hash_kind = "git" if kind == "git" else "sha256"
        try:
            actual = _sha(full, hash_kind, progress)
        except InterruptedError:
            raise
        except OSError as e:
            storage.require(max_age=0)      # the drive went away mid-read: not a damaged file
            _save(con, rel, r, st, "unreadable", None, f"Read error: {e.strerror or e}")
            return "unreadable"
        st2 = os.stat(full)
        if (st2.st_size, st2.st_mtime) != (st.st_size, st.st_mtime):
            return None        # written while we read it: check it next time
    same_file = r and r.get("size") == st.st_size and r.get("mtime") == st.st_mtime
    if not r or not r.get("expect"):
        status, note = "ok", "First check: this checksum is now the reference"
        r = {"expect": actual, "kind": "baseline", "source": "First check on the NAS"}
    elif actual == r["expect"]:
        status, note = "ok", None
    elif kind == "baseline":
        if same_file:
            status, note = "bad", "Changed without being written to (same size and date): damaged on disk"
        else:
            status, note = "changed", "Written again since the last check; the new checksum is now the reference"
            r = dict(r, expect=actual)
    elif same_file:
        status, note = "bad", f"No longer matches {r.get('source') or 'its checksum'}, and nothing wrote to it: damaged on disk"
    elif r.get("mtime") is not None:
        status, note = "mismatch", f"Written again since it was checked, and no longer matches {r.get('source')}"
    else:
        status, note = "mismatch", f"Doesn't match {r.get('source') or 'its checksum'}"
    _save(con, rel, r, st, status, actual, note)
    return status


def _save(con, rel, r, st, status, actual, note):
    r = r or {}
    # A problem keeps the size and date it was found with, so the next check still sees it as damaged.
    con.execute("""INSERT INTO files (path, size, mtime, expect, kind, source, repo, revision, hf_path, target,
                   status, actual, checked, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, expect=excluded.expect,
                   kind=excluded.kind, source=excluded.source, status=excluded.status, actual=excluded.actual,
                   checked=excluded.checked, note=excluded.note""",
                (rel, st.st_size, st.st_mtime, r.get("expect"), r.get("kind") or "baseline", r.get("source"),
                 r.get("repo"), r.get("revision"), r.get("hf_path"), r.get("target"), status, actual, time.time(), note))
    con.commit()


def _run(due_only, restore=None):
    counts = {}
    try:
        backfill()
        days = settings()["days"]
        with _db() as con:
            todo = _list(con, due_only, days)
        with _lock:
            _state.update(todo=len(todo), bytes_todo=sum(s for _r, s in todo))
        LOG.add(("Scheduled check" if due_only else "Check") + f" started: {len(todo)} file(s)")

        def progress(n):
            with _lock:
                _state["bytes_done"] += n

        con = _db()
        try:
            for rel, _size in todo:
                if _stop.is_set():
                    break
                # step aside while other work keeps the NAS's disks (or memory) busy: carry on once it calms down
                if nasload.wait_quiet(_stop, _note_busy) and _stop.is_set():
                    break
                with _lock:
                    _state["current"] = rel
                try:
                    st = _check(con, rel, progress)
                except InterruptedError:
                    break
                except FileNotFoundError:
                    storage.require(max_age=0)
                    st = None
                if st:
                    counts[st] = counts.get(st, 0) + 1
                    if st in PROBLEMS:
                        LOG.add(f"{rel}: {st}")
                with _lock:
                    _state["done"] += 1
        finally:
            con.close()
    except Exception as e:  # keep the app up whatever happens
        traceback.print_exc()
        with _lock:
            _state["error"] = (f"Stopped: {e}" if isinstance(e, storage.Offline) else f"{type(e).__name__}: {e}")
            LOG.add("Check " + _state["error"])
    finally:
        with _lock:
            _state.update(running=False, current="", at=time.time(),
                          result={"counts": counts, "stopped": _stop.is_set()})
            _saved.save(_state)
        if restore is not None and storage.is_paused():   # a scheduled run cut short by a pause runs again after it
            try:
                save_settings(last_auto=restore)
            except Exception:
                traceback.print_exc()
        LOG.add(("Check stopped: " if _stop.is_set() else "Check finished: ")
                + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to check"))


def start(due_only=False, restore=None):
    with _lock:
        _saved(_state)
        if _state["running"] or not storage.ok():
            return False
        _stop.clear()
        _state.update(running=True, done=0, todo=0, bytes_done=0, bytes_todo=0, current="", error=None, busy=None,
                      started=time.time(), due_only=due_only, result=None)
    threading.Thread(target=_run, args=(due_only, restore), name="integrity", daemon=True).start()
    return True


def stop():
    _stop.set()


def _scheduler():
    while True:
        time.sleep(60)
        try:
            s = settings()
            today = time.strftime("%Y-%m-%d")
            if s["auto"] and s["last_auto"] != today and time.strftime("%H:%M") >= s["at"] and storage.ok():
                save_settings(last_auto=today)
                if not start(due_only=True, restore=s["last_auto"]):
                    save_settings(last_auto=s["last_auto"])     # didn't start (already running): try again later
        except Exception:
            traceback.print_exc()


def start_scheduler():
    threading.Thread(target=_scheduler, name="integrity-schedule", daemon=True).start()


# ---------- results ----------
def _note_busy(why):
    with _lock:
        if why and not _state.get("busy"):
            LOG.add(f"Paused while the NAS is busy ({why}); carries on by itself once it calms down")
        _state["busy"] = why


def status():
    with _lock:
        _saved(_state)
        s = dict(_state)
    with _db() as con:
        s["counts"] = {r[0] or "unchecked": r[1] for r in con.execute("SELECT status, COUNT(*) FROM files GROUP BY status")}
        s["problems"] = [dict(r) for r in con.execute(
            f"SELECT * FROM files WHERE status IN ({','.join('?' * len(PROBLEMS))}) ORDER BY path", PROBLEMS)]
        s["oldest"] = con.execute("SELECT MIN(checked) FROM files WHERE checked IS NOT NULL").fetchone()[0]
        s["last"] = con.execute("SELECT MAX(checked) FROM files").fetchone()[0]
        s["hf"] = con.execute("SELECT COUNT(*) FROM files WHERE kind IN ('sha256','git')").fetchone()[0]
    s["settings"] = settings()
    s["log"] = LOG.lines(50)
    s["checked"] = sum(v for k, v in s["counts"].items() if k != "unchecked")
    return s


def by_path():
    """{relative path: status} for every file with a check result."""
    with _db() as con:
        return {r[0]: r[1] for r in con.execute("SELECT path, status FROM files WHERE status IS NOT NULL")}


def by_folder(results):
    """{folder: [statuses of the files under it]} for every folder, built once per page."""
    out = {}
    for path, st in results.items():
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.setdefault("/".join(parts[:i]), []).append(st)
    return out


def summarize(results, folders=None, prefix=None, paths=None):
    """Checksum column for one Library entry: a folder (prefix) or a list of files."""
    if paths is not None:
        sts = [results[p] for p in paths if p in results]
    else:
        sts = (folders if folders is not None else by_folder(results)).get(prefix.rstrip("/"), [])
    if not sts:
        return {"state": "none", "label": "Not checked"}
    bad = sum(1 for v in sts if v in PROBLEMS)
    if bad:
        return {"state": "bad", "label": f"{bad} failed"}
    return {"state": "ok", "label": f"Verified ({len(sts)})"}


def problem(rel):
    with _db() as con:
        r = con.execute("SELECT * FROM files WHERE path=?", (rel,)).fetchone()
    return dict(r) if r and r["status"] in PROBLEMS else None


def set_aside(rel):
    """Rename a damaged file to <name>.damaged-<date> so a fresh copy can take its place.
    The damaged copy is kept: delete it by hand once the new copy checks out."""
    full = _abs(rel)
    with _db() as con:
        r = con.execute("SELECT status, size, mtime, note FROM files WHERE path=?", (rel,)).fetchone()
    prev = dict(r) if r else {}
    base = f"{full}.damaged-{time.strftime('%Y%m%d-%H%M%S')}"
    with dest_lock(full):
        aside, n = base, 1
        while os.path.exists(aside):      # never replace an earlier damaged copy
            n += 1
            aside = f"{base}-{n}"
        os.rename(full, aside)
    with _db() as con:
        con.execute("UPDATE files SET status=NULL, size=NULL, mtime=NULL, checked=NULL, note=? WHERE path=?",
                    (f"Damaged copy kept as {os.path.basename(aside)}; downloading again", rel))
    dedup.invalidate()
    return aside, prev


def put_back(rel, aside, prev):
    """Undo set_aside when nothing could be queued: the damaged copy goes back under its own name,
    with the finding it had (so the next check still sees it as damaged, not as written again)."""
    full = _abs(rel)
    with dest_lock(full):
        if not os.path.exists(full):
            os.rename(aside, full)
    with _db() as con:
        con.execute("UPDATE files SET status=?, size=?, mtime=?, note=? WHERE path=?",
                    (prev.get("status") or "bad", prev.get("size"), prev.get("mtime"),
                     prev.get("note") or "Download again couldn't queue it; the file was put back", rel))


def running():
    return bool(_state["running"])


def forget(paths):
    """Drop the records of files deleted from the NAS (absolute paths)."""
    rels = [(_rel(p),) for p in paths]
    if not rels:
        return
    with _db() as con:
        con.executemany("DELETE FROM files WHERE path=?", rels)


def dismiss(rel):
    """Forget a problem whose file is no longer on the NAS (the record only; no file is touched)."""
    if os.path.exists(_abs(rel)):
        return False
    with _db() as con:
        con.execute("DELETE FROM files WHERE path=?", (rel,))
    return True
