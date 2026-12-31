"""Which PC each model came from, and which PCs still have it.

Every pull walks each PC's model folders in full (copied or not), so each pull records, per model, the PCs
where it was seen and when, and which PC a copy actually came from. That is what the Library's "From PC"
column, the CSV export and the Delete question use: delete a model on the NAS but not on a PC that still
has it, and the next pull from that PC copies it back.

Models copied before this was recorded are filled in once from the pull log (data/pull.log), and from the
logs the PowerShell PC app writes into the archive when a PC pushes (logs/<PC>_<yyyy-mm>.log). Those logs
name pushed files without their folder, so a pushed file is matched to a model by file name and size.
Which PCs still have a model is only known after their next pull.

Kept in DATA_DIR/origins.db (not the models folder): an idle NAS never touches the archive disks for it."""
import os
import re
import sqlite3
import threading
import time
import traceback
from datetime import datetime

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "origins.db")
STORES = ("lms", "ollama", "comfy", "mag")
MODEL_EXT = {".gguf", ".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin", ".onnx"}
PUSH_BLOB_MIN = 50 * 1024 * 1024      # a pushed Ollama blob this big is a model's weights, not a shared template

_lock = threading.RLock()


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS origins (
        store TEXT, key TEXT, pc TEXT, name TEXT,
        copied_first REAL, copied_last REAL, copied_bytes INTEGER DEFAULT 0, how TEXT DEFAULT '',
        seen_first REAL, seen_last REAL,
        PRIMARY KEY (store, key, pc))""")
    con.execute("CREATE TABLE IF NOT EXISTS walks (pc TEXT, store TEXT, at REAL, PRIMARY KEY (pc, store))")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    return con


# ---------- model names, the same ones the Library shows ----------
def model_of(store, rel):
    """The Library name of the model a file belongs to (rel = path inside the store, '/'-separated),
    or None for files that aren't one model's (Ollama blobs, loose files, non-model ComfyUI files)."""
    parts = [p for p in (rel or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if store in ("lms", "mag"):
        return f"{parts[0]}/{parts[1]}" if len(parts) >= 3 else None
    if store == "ollama":
        if len(parts) < 3 or parts[0] != "manifests":
            return None
        m = parts[1:]
        if len(m) >= 4 and m[0] == "registry.ollama.ai" and m[1] == "library":
            return f"{m[2]}:{m[3]}"
        return "/".join(m[:-1]) + ":" + m[-1]
    if store == "comfy":
        return "/".join(parts) if parts and os.path.splitext(parts[-1])[1].lower() in MODEL_EXT else None
    return None


def _key(name):
    return (name or "").lower()


# ---------- recording (called by the puller) ----------
def walked(pc, store, names, complete, at=None):
    """A pull walked one of a PC's model folders and saw these models (Library names). complete = the whole
    folder could be read, so a model it no longer lists has gone from that PC."""
    at = at or time.time()
    with _lock:
        con = _db()
        try:
            with con:
                for name in set(names):
                    con.execute("""INSERT INTO origins (store, key, pc, name, seen_first, seen_last) VALUES (?,?,?,?,?,?)
                        ON CONFLICT(store, key, pc) DO UPDATE SET seen_last=excluded.seen_last, name=excluded.name,
                        seen_first=COALESCE(seen_first, excluded.seen_first)""", (store, _key(name), pc, name, at, at))
                if complete:
                    con.execute("INSERT OR REPLACE INTO walks (pc, store, at) VALUES (?,?,?)", (pc, store, at))
        finally:
            con.close()


def copied(pc, store, name, nbytes=0, how="pull", at=None):
    """A file of this model was copied into the archive from this PC (how: 'pull' or 'push')."""
    at = at or time.time()
    with _lock:
        con = _db()
        try:
            with con:
                row = con.execute("SELECT how FROM origins WHERE store=? AND key=? AND pc=?",
                                  (store, _key(name), pc)).fetchone()
                hows = set(filter(None, ((row[0] if row else "") or "").split(","))) | {how}
                con.execute("""INSERT INTO origins (store, key, pc, name, copied_first, copied_last, copied_bytes, how)
                    VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(store, key, pc) DO UPDATE SET
                      copied_first=MIN(COALESCE(copied_first, excluded.copied_first), excluded.copied_first),
                      copied_last=MAX(COALESCE(copied_last, excluded.copied_last), excluded.copied_last),
                      copied_bytes=copied_bytes + excluded.copied_bytes, how=excluded.how""",
                            (store, _key(name), pc, name, at, at, int(nbytes or 0), ",".join(sorted(hows))))
        finally:
            con.close()


def rename_pc(old, new):
    """A PC was renamed on the PCs page: its records move with it."""
    if not old or old == new:
        return
    with _lock:
        con = _db()
        try:
            with con:
                for (store, key) in con.execute("SELECT store, key FROM origins WHERE pc=?", (old,)).fetchall():
                    if con.execute("SELECT 1 FROM origins WHERE store=? AND key=? AND pc=?", (store, key, new)).fetchone():
                        con.execute("DELETE FROM origins WHERE store=? AND key=? AND pc=?", (store, key, old))
                con.execute("UPDATE origins SET pc=? WHERE pc=?", (new, old))
                con.execute("DELETE FROM walks WHERE pc=?", (new,))
                con.execute("UPDATE walks SET pc=? WHERE pc=?", (new, old))
        finally:
            con.close()


# ---------- reading ----------
def _rows():
    if not os.path.exists(DB_PATH):
        return [], {}
    with _lock:
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
            try:
                rows = con.execute("SELECT store, key, pc, name, copied_first, copied_last, how, seen_first, seen_last "
                                   "FROM origins").fetchall()
                walks = {(p, s): a for p, s, a in con.execute("SELECT pc, store, at FROM walks").fetchall()}
            finally:
                con.close()
        except sqlite3.Error:
            return [], {}
    return rows, walks


def lookup():
    """{(store, lowercase name): [entry, ...]}, one entry per PC: {pc, copied (first copy time or None),
    how ('pull'/'push'), on_pc (True = there at its last pull, False = gone from it since, None = not known
    yet), seen (last time a pull saw it there), walked (that PC's last full pull of this store)}."""
    rows, walks = _rows()
    names = _pc_names()
    listed = set(names) if names is not None else None
    out = {}
    for store, key, pc, name, cf, cl, how, sf, sl, in rows:
        w = walks.get((pc, store))
        if sl and w:
            on = sl >= w            # walked() stamps both with the same time
        elif w and cf and sl:
            on = False      # seen by an earlier pull, not by the last full one: gone from that PC
        else:
            # never seen by a pull (e.g. only pushed by the old PC app, which may push from folders that aren't
            # shared): not known, rather than "gone"
            on = None
        out.setdefault((store, key), []).append({"pc": pc, "copied": cf, "how": how or "", "on_pc": on,
                                                  "seen": sl, "walked": w,
                                                  "listed": _norm(pc) in listed if listed is not None else True})
    for v in out.values():
        v.sort(key=lambda e: (e["copied"] is None, e["copied"] or 0, e["pc"].lower()))
    return out


def _date(ts):
    return datetime.fromtimestamp(ts).strftime("%d %b %Y") if ts else ""


def summary(entries):
    """What the Library, Delete and CSV say about one model. None if nothing is known about it."""
    if not entries:
        return None
    came = [e["pc"] for e in entries if e["copied"]]
    still = [e["pc"] for e in entries if e["on_pc"]]
    gone = [e["pc"] for e in entries if e["on_pc"] is False]
    unknown = [e["pc"] for e in entries if e["on_pc"] is None and e["listed"]]
    unlisted = [e["pc"] for e in entries if e["on_pc"] is None and not e["listed"]]
    tips = []
    for e in entries:
        bits = []
        if e["copied"]:
            bits.append(("pushed by" if e["how"] == "push" else "copied from") + f" {e['pc']} on {_date(e['copied'])}")
        else:
            bits.append(f"{e['pc']} also has it (the archive's copy came from elsewhere)")
        if e["on_pc"]:
            bits.append(f"still there at its last pull ({_date(e['seen'])})")
        elif e["on_pc"] is False:
            bits.append(f"no longer on {e['pc']} at its last pull ({_date(e['walked'])})")
        elif not e["listed"]:
            bits.append(f"{e['pc']} isn't on the PCs page, so whether it still has it isn't checked")
        else:
            bits.append(f"whether {e['pc']} still has it shows after its next pull")
        tips.append(bits[0][:1].upper() + bits[0][1:] + "; " + bits[1] + ".")
    return {"came": came, "still": still, "gone": gone, "unknown": unknown, "unlisted": unlisted, "entries": entries,
            "title": "\n".join(tips),
            "sort": ", ".join(came or [e["pc"] for e in entries]).lower()}


def annotate(data):
    """Adds m['origin'] (summary() or None) to each model the Library lists from a PC store."""
    look = lookup()
    for store in STORES:
        for m in data.get(store) or []:
            m["origin"] = summary(look.get((store, _key(m["name"]))))
    return data


def delete_note(store, name):
    """The lines the Delete question adds about PCs, or '' when nothing is known."""
    s = summary(lookup().get((store, _key(name))))
    if not s:
        return ""
    out = []
    if s["still"]:
        out.append(f"Still on {', '.join(s['still'])} at the last pull. Delete it there too, or the next pull "
                   "copies it back.")
    if s["unknown"]:
        out.append(f"Came from {', '.join(s['unknown'])}: whether it is still there isn't known until "
                   f"{'its' if len(s['unknown']) == 1 else 'their'} next pull. If it is, delete it there too.")
    if s["unlisted"]:
        out.append(f"Came from {', '.join(s['unlisted'])}, which {'isn' if len(s['unlisted']) == 1 else 'aren'}'t on the "
                   "PCs page, so the app can't check whether it is still there. If it is, delete it there too.")
    if s["gone"]:
        out.append(f"Already gone from {', '.join(s['gone'])}.")
    return "\n".join(out)


# ---------- filling in from older logs ----------
PULL_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)  \[(.+?)\] (LM Studio models|Ollama models|ComfyUI models): "
                     r"(copying|FAILED) (.+?)(?: \(\d+\.\d+ GB\)|: .*)$")
PULL_STORES = {"LM Studio models": "lms", "Ollama models": "ollama", "ComfyUI models": "comfy"}


def _meta(con, k, v=None):
    if v is None:
        r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else None
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (k, str(v)))


def backfill_pull_log(path=None):
    """Once: models copied by pulls before this was recorded, from the pull log (its newest 4 MB). Returns how many
    (model, PC) pairs it found."""
    path = path or os.path.join(DATA_DIR, "pull.log")
    with _lock:
        con = _db()
        try:
            if _meta(con, "pull_log_backfilled"):
                return 0
        finally:
            con.close()
        found = {}
        failed = set()
        for p in (path + ".1", path):
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except OSError:
                continue
            for ln in lines:
                m = PULL_RE.match(ln)
                if not m:
                    continue
                stamp, pc, label, what, rel = m.groups()
                store = PULL_STORES[label]
                if what == "FAILED":
                    failed.add((pc, store, rel))
                    continue
                failed.discard((pc, store, rel))
                name = model_of(store, rel)
                if not name:
                    continue
                at = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
                k = (pc, store, name)
                found.setdefault(k, []).append((at, rel))
        n = 0
        for (pc, store, name), hits in found.items():
            ok = [at for at, rel in hits if (pc, store, rel) not in failed]
            if ok:
                copied(pc, store, name, 0, "pull", min(ok))
                if max(ok) != min(ok):
                    copied(pc, store, name, 0, "pull", max(ok))
                n += 1
        con = _db()
        try:
            with con:
                _meta(con, "pull_log_backfilled", time.time())
        finally:
            con.close()
        return n


PUSH_LOG_RE = re.compile(r"^(.+)_(\d{4}-\d\d)\.log$")
WRITE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)  \[(.+?)\] (.+?)  ->  (.+)$")
ROBO_RE = re.compile(r"^\s*(New File|Newer|Changed)\s+(\d+)\s+(.+?)\s*$")
NAS_STORE_RE = re.compile(r"(?:^|/)(lm_studio/models|ollama/models|comfyui/models)(?:/(.*))?$", re.I)
NAS_STORES = {"lm_studio/models": "lms", "ollama/models": "ollama", "comfyui/models": "comfy"}


def _store_of(path):
    """('lms'|'ollama'|'comfy', sub-folder inside the store) for a path in the archive's model stores."""
    m = NAS_STORE_RE.search((path or "").replace("\\", "/").rstrip("/"))
    if not m:
        return None, ""
    return NAS_STORES[m.group(1).lower()], (m.group(2) or "").strip("/")


def _push_index(lists):
    """(store, lowercase file name, size) -> Library names, from the Library's lists (no extra disk walk)."""
    idx = {}
    for m in lists.get("lms") or []:
        for rel, size in m.get("weights") or []:
            idx.setdefault(("lms", rel.rsplit("/", 1)[-1].lower(), size), set()).add(m["name"])
    for m in lists.get("comfy") or []:
        idx.setdefault(("comfy", m["name"].rsplit("/", 1)[-1].lower(), m["size"]), set()).add(m["name"])
        idx.setdefault(("comfy-path", m["name"].lower()), set()).add(m["name"])
    for m in lists.get("ollama") or []:
        for b in m.get("blobs") or []:
            idx.setdefault(("ollama", b.rsplit("/", 1)[-1].lower()), set()).add(m["name"])
    return idx


def _norm(name):
    """PC names compared ignoring case, spaces, dashes and underscores (like Fits on matches servers)."""
    return re.sub(r"[\s_-]", "", (name or "").lower())


def _pc_names():
    """{normalised name: name on the PCs page}, or None if the PC list can't be read."""
    try:
        import puller
        return {_norm(p["name"]): p["name"] for p in puller.load_cfg()["pcs"]}
    except Exception:
        return None


def import_push_logs(lists_fn, logs_dir=None):
    """Models PCs pushed with the PowerShell PC app, from its logs in the archive (logs/<PC>_<yyyy-mm>.log).
    Each log is read again only when it has grown; lists_fn() (the Library's lists) is only called then.
    Returns how many (model, PC) pairs it recorded."""
    logs_dir = logs_dir or os.path.join(MODELS_ROOT, "logs")
    try:
        names = sorted(os.listdir(logs_dir))
    except OSError:
        return 0
    idx = None
    pcs = _pc_names() or {}
    n = 0
    for fn in names:
        m = PUSH_LOG_RE.match(fn)
        if not m:
            continue
        fp = os.path.join(logs_dir, fn)
        try:
            size = os.path.getsize(fp)
        except OSError:
            continue
        con = _db()
        try:
            done = _meta(con, "push:" + fn)
        finally:
            con.close()
        if done == str(size):
            continue
        if idx is None:
            idx = _push_index(lists_fn() or {})
        pc = pcs.get(_norm(m.group(1)), m.group(1))
        try:
            with open(fp, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        # The PC app writes its own lines as UTF-8 and robocopy's as UTF-16 into the same file: dropping the
        # zero bytes gives readable text for both (model file names are plain ASCII in practice).
        text = raw.replace(b"\x00", b"").replace(b"\xff\xfe", b"").decode("utf-8", "replace")
        hits = {}
        store, sub, at, dry = None, "", None, False
        for ln in text.splitlines():
            w = WRITE_RE.match(ln)
            if w:
                stamp, label, src, dst = w.groups()
                s_src, _ = _store_of(src)
                s_dst, sub = _store_of(dst)
                # into the archive's stores only: never a Restore (archive -> PC) or a per-PC runtime folder
                store = s_dst if (s_dst and not s_src and not label.lower().startswith("restore")) else None
                at = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
                dry = False
                continue
            if store is None:
                continue
            if ln.strip().startswith("Options :") and re.search(r"(^|\s)/L(\s|$)", ln.split(":", 1)[1]):
                dry = True          # a dry run (-WhatIf): robocopy listed files without copying them
                continue
            r = ROBO_RE.match(ln)
            if not r or dry:
                continue
            fsize, fname = int(r.group(2)), r.group(3).strip()
            low = fname.lower()
            if store == "ollama":
                got = idx.get(("ollama", low), set()) if fsize >= PUSH_BLOB_MIN else set()
            elif store == "comfy":
                got = idx.get(("comfy-path", (sub + "/" + fname).lower() if sub else low), set()) \
                    or idx.get(("comfy", low, fsize), set())
            else:
                got = idx.get(("lms", low, fsize), set())
            if len(got) > 3:            # a common file name in many models: can't tell which
                continue
            for name in got:
                k = (store, name)
                prev = hits.get(k)
                hits[k] = (min(prev[0], at), max(prev[1], at)) if prev else (at, at)
        for (st, name), (first, last) in hits.items():
            con = _db()
            try:
                row = con.execute("SELECT copied_first, copied_last, how FROM origins WHERE store=? AND key=? AND pc=?",
                                  (st, _key(name), pc)).fetchone()
            finally:
                con.close()
            if row and "push" in (row[2] or "") and row[0] is not None and row[0] <= first and row[1] >= last:
                continue        # already recorded from an earlier read of this log
            copied(pc, st, name, 0, "push", first)
            if last != first:
                copied(pc, st, name, 0, "push", last)
            n += 1
        con = _db()
        try:
            with con:
                _meta(con, "push:" + fn, size)
        finally:
            con.close()
    return n


def refresh(lists_fn, log=None):
    """Fill in from the logs: the pull log once, the PC app's push logs whenever they have grown.
    lists_fn() returns the Library's lists (only called when a push log needs reading)."""
    try:
        a = backfill_pull_log()
        b = import_push_logs(lists_fn)
        if log and (a or b):
            log(f"From PC: filled in {a} model(s) from the pull log and {b} from PCs' push logs")
        return a, b
    except Exception:
        traceback.print_exc()
        return 0, 0
