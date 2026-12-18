"""Second opinions on quarantined files, and getting rid of the ones that really are bad.

VirusTotal: every quarantined file's SHA-256 is looked up on VirusTotal (hash only: the file itself is never
uploaded), so the Safety tab can show how many of VirusTotal's ~70 engines flag the same file, and whether it
is signed, right next to Approve. Needs a free VirusTotal API key (saved on the Safety tab, or
VIRUSTOTAL_API_KEY in .env). The free key allows 4 lookups a minute and 500 a day, so lookups are spaced out.
Without a key the page still shows the SHA-256 and a link to VirusTotal's page for it.

Safely dispose: deletes one flagged file from the NAS for good (straight away, not via the recycle bin, and
without opening it), after a typed code. Its SHA-256 is remembered, so the installers and Repos checks never
download that exact file again.
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
import traceback

import requests

import applog
import nasload
import scanner
import storage

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "quarantine.db")
KEY_FILE = os.path.join(DATA_DIR, "secrets", "virustotal_key")
VT_API = os.environ.get("VIRUSTOTAL_API", "https://www.virustotal.com/api/v3")
VT_GUI = "https://www.virustotal.com/gui/file/"
SPACING = float(os.environ.get("VIRUSTOTAL_SPACING_SECS", "16"))   # free key: 4 lookups a minute
RECHECK_DAYS = 7                 # engines change their minds: look a quarantined file up again after a week
RETRY_SECS = 3600                # after a network error
EVERY = 120                      # how often the worker looks for quarantined files without an answer
CHUNK = 8 * 1024 * 1024
HASH_ON_DISPOSE = 4 * 1024 ** 3   # Safely dispose reads a file up to this size to remember its SHA-256
LOG = scanner.LOG

_lock = threading.Lock()
_wake = threading.Event()
_stop = threading.Event()        # never set by the app; tests use it
_saved = {"loaded": False, "key": ""}
_state = {"key_error": None, "limited_until": 0.0, "current": None, "asking": None, "round": None}


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS vt (
        path TEXT PRIMARY KEY,          -- relative to Local_AI_models
        size INTEGER, mtime REAL,       -- the file the SHA-256 is for
        sha256 TEXT,
        checked REAL,                   -- last VirusTotal answer (NULL: not looked up yet)
        state TEXT,                     -- found | unknown (VirusTotal has never seen it) | error
        malicious INTEGER, suspicious INTEGER, engines INTEGER,
        signed TEXT,                    -- signature_info.verified, e.g. "Signed"
        signer TEXT, names TEXT,        -- who signed it; the most meaningful name VirusTotal knows
        error TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS disposed (
        sha256 TEXT PRIMARY KEY, path TEXT, size INTEGER, at REAL, why TEXT)""")
    return con


def _abs(rel):
    return os.path.join(MODELS_ROOT, *rel.split("/"))


# ---------- the API key ----------
def _saved_key():
    if not _saved["loaded"]:
        try:
            with open(KEY_FILE, encoding="utf-8") as f:
                _saved["key"] = f.read().strip()
        except OSError:
            _saved["key"] = ""
        _saved["loaded"] = True
    return _saved["key"]


def key():
    """The key saved on the Safety tab wins (so it can be replaced from the page), else VIRUSTOTAL_API_KEY."""
    return _saved_key() or (os.environ.get("VIRUSTOTAL_API_KEY") or "").strip()


def key_info():
    """For the page: where the key comes from and its last 4 characters (never the key itself)."""
    env = bool((os.environ.get("VIRUSTOTAL_API_KEY") or "").strip())
    k = key()
    source = "saved" if _saved_key() else ("env" if env else None)
    return {"source": source, "tail": k[-4:] if k else "", "env_too": env and source == "saved",
            "error": _state["key_error"]}


def save_key(k):
    k = (k or "").strip()
    if not (len(k) == 64 and all(c in "0123456789abcdef" for c in k.lower())):
        raise ValueError("That doesn't look like a VirusTotal API key (64 letters and digits, from your "
                         "VirusTotal profile > API key).")
    os.makedirs(os.path.dirname(KEY_FILE), mode=0o700, exist_ok=True)
    tmp = KEY_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(k)
    os.replace(tmp, KEY_FILE)
    _saved.update(loaded=True, key=k)
    _state["key_error"] = None
    _wake.set()


def clear_key():
    try:
        os.remove(KEY_FILE)
    except FileNotFoundError:
        pass
    _saved.update(loaded=True, key="")
    _state["key_error"] = None


# ---------- SHA-256 of a quarantined file ----------
def _known_sha(rel, st):
    """A SHA-256 the app already has for this exact file: the installers index, or a checksum record that
    matched Hugging Face's. Saves reading a big file again."""
    if rel.startswith("installers/"):
        try:
            import installers
            for vers in installers.index().values():
                for v in vers:
                    for f in v.get("files", []):
                        if "installers/" + f.get("rel", "") == rel and f.get("size") == st.st_size and f.get("sha256"):
                            return f["sha256"].lower()
        except Exception:
            pass
    try:
        import integrity
        with integrity._db() as con:
            r = con.execute("SELECT size, mtime, expect, kind, status FROM files WHERE path=?", (rel,)).fetchone()
        if (r and r["kind"] == "sha256" and r["status"] in ("ok", "changed") and r["size"] == st.st_size
                and r["mtime"] == st.st_mtime and r["expect"]):
            return r["expect"].lower()
    except Exception:
        pass
    return None


def _hash(rel, st, wait=True):
    sha = _known_sha(rel, st)
    if sha:
        return sha
    if wait:                         # background lookups: not while the NAS is swamped (never in a web request)
        nasload.wait_quiet(_stop)
    h = hashlib.sha256()
    with open(_abs(rel), "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
            if _stop.is_set() or storage.is_paused():
                raise InterruptedError
    return h.hexdigest()


# ---------- VirusTotal ----------
class KeyRefused(Exception):
    pass


class QuotaUsed(Exception):
    pass


def lookup(sha):
    """Ask VirusTotal about one SHA-256. Returns a dict for the vt table. Raises KeyRefused for a key
    VirusTotal refuses, QuotaUsed when the key's quota is used up, OSError for network trouble."""
    try:
        r = requests.get(f"{VT_API}/files/{sha}", headers={"x-apikey": key(), "Accept": "application/json",
                                                           "User-Agent": "ai-models-nas-sync/1.0"}, timeout=(10, 30))
    except requests.RequestException as e:
        raise OSError(f"VirusTotal couldn't be reached: {e.__class__.__name__}") from None
    if r.status_code == 404:
        return {"state": "unknown", "malicious": None, "suspicious": None, "engines": None, "signed": None,
                "signer": None, "names": None, "error": None}
    if r.status_code in (401, 403):
        raise KeyRefused("VirusTotal refused the API key (wrong or disabled). Paste it again on the Safety tab.")
    if r.status_code == 429:
        raise QuotaUsed()
    if not r.ok:
        raise OSError(f"VirusTotal answered {r.status_code}")
    try:
        a = (r.json().get("data") or {}).get("attributes") or {}
    except (ValueError, AttributeError):
        raise OSError("VirusTotal's answer couldn't be read") from None
    st = a.get("last_analysis_stats") or {}
    sig = a.get("signature_info") or {}
    signer = sig.get("signers") or sig.get("signers details") or None
    if isinstance(signer, list):
        signer = "; ".join(str(x.get("name") if isinstance(x, dict) else x) for x in signer)
    if signer:
        signer = str(signer).split(";")[0].strip()[:120]
    return {"state": "found", "malicious": int(st.get("malicious") or 0), "suspicious": int(st.get("suspicious") or 0),
            "engines": sum(int(v or 0) for k, v in st.items() if k in ("malicious", "suspicious", "undetected", "harmless")),
            "signed": (str(sig.get("verified"))[:60] if sig.get("verified") else None), "signer": signer,
            "names": (str(a.get("meaningful_name"))[:200] if a.get("meaningful_name") else None), "error": None}


def _due(row, st, now):
    if not row or row["size"] != st.st_size or row["mtime"] != st.st_mtime or not row["sha256"]:
        return True
    if row["checked"] is None:
        return True
    if row["state"] == "error":
        return now - row["checked"] >= RETRY_SECS
    return now - row["checked"] >= RECHECK_DAYS * 86400


class _Seen:
    def __init__(self, size, mtime):
        self.st_size, self.st_mtime = size, mtime


def _scanned(rel):
    """Size and date of the file when the safety scan last read it, or None."""
    try:
        with scanner._db() as con:
            r = con.execute("SELECT size, mtime FROM files WHERE path=?", (rel,)).fetchone()
    except sqlite3.Error:
        return None
    return _Seen(r["size"], r["mtime"]) if r and r["size"] is not None and r["mtime"] is not None else None


def quarantined(res=None):
    """Paths of the files that are quarantined now (danger, not approved)."""
    res = scanner.results() if res is None else res
    return sorted(p for p, v in res.items() if v["level"] == "danger" and not v["approved"] and v.get("scanned"))


def check_once(paths=None, force=False, sleep=time.sleep):
    """Hash and look up the quarantined files that need it (or just `paths`). Returns how many were looked up."""
    now = time.time()
    if paths is None:
        paths = quarantined()
    done = 0
    for rel in paths:
        if _stop.is_set():
            break
        # the file as the safety scan last saw it (scan.db): no disk access, so a lookup never waits on busy
        # or sleeping archive disks; the scan itself notices when a file changes
        st = _scanned(rel)
        if st is None:
            try:
                st = os.stat(_abs(rel))
            except OSError:
                continue
        with _db() as con:
            row = con.execute("SELECT * FROM vt WHERE path=?", (rel,)).fetchone()
        if not force and not _due(row, st, now):
            continue
        sha = row["sha256"] if row and row["sha256"] and row["size"] == st.st_size and row["mtime"] == st.st_mtime else None
        _state["current"] = rel
        try:
            if not sha:
                sha = _hash(rel, st)
                with _db() as con:
                    con.execute("""INSERT INTO vt (path, size, mtime, sha256) VALUES (?,?,?,?)
                                   ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                                   sha256=excluded.sha256, checked=NULL, state=NULL, error=NULL""",
                                (rel, st.st_size, st.st_mtime, sha))
            if not key() or _state["key_error"] or time.time() < _state["limited_until"]:
                continue
            if done:
                sleep(SPACING)
            _state["asking"] = rel
            try:
                r = lookup(sha)
            except (KeyRefused, QuotaUsed):
                raise
            except Exception as e:      # whatever goes wrong shows on the row and in the log, never a silent stop
                if not isinstance(e, OSError):
                    traceback.print_exc()
                r = {"state": "error", "error": (str(e) if isinstance(e, OSError) else
                                                 f"unexpected answer ({e.__class__.__name__}: {str(e)[:120]})")}
            finally:
                _state["asking"] = None
            done += 1
            r = {k: r.get(k) for k in ("state", "malicious", "suspicious", "engines", "signed", "signer", "names", "error")}
            with _db() as con:
                con.execute("""UPDATE vt SET checked=?, state=?, malicious=?, suspicious=?, engines=?, signed=?,
                               signer=?, names=?, error=? WHERE path=?""",
                            (time.time(), r["state"], r["malicious"], r["suspicious"], r["engines"], r["signed"],
                             r["signer"], r["names"], r["error"], rel))
            if r["state"] == "found":
                LOG.add(f"{rel}: VirusTotal: {r['malicious']} of {r['engines']} engines flag it"
                        + (f" ({r['suspicious']} suspicious)" if r["suspicious"] else "")
                        + (f"; {r['signed'].lower()}" + (f" by {r['signer']}" if r["signer"] else "") if r["signed"] else ""))
            elif r["state"] == "unknown":
                LOG.add(f"{rel}: VirusTotal has never seen this file (SHA-256 {sha})")
            else:
                LOG.add(f"{rel}: VirusTotal lookup failed: {r['error']}; tries again within the hour")
        except KeyRefused as e:
            _state["key_error"] = str(e)
            LOG.add(f"VirusTotal lookups stopped: {e}")
            break
        except QuotaUsed:
            _state["limited_until"] = time.time() + 3600
            LOG.add("VirusTotal: the API key's lookup quota is used up for now; trying again in an hour")
            break
        except (InterruptedError, OSError):
            continue
        finally:
            _state["current"] = None
    return done


def wake():
    _wake.set()


def _worker():
    time.sleep(60)
    while not _stop.is_set():
        _wake.wait(EVERY)
        _wake.clear()
        try:
            if storage.ok():
                _state["round"] = time.time()
                check_once()
            else:
                _state["round"] = None          # paused, or the archive is offline: lookups wait
        except Exception as e:
            traceback.print_exc()
            LOG.add(f"VirusTotal lookups hit a problem: {e.__class__.__name__}: {str(e)[:120]}; trying again in 2 minutes")


def start():
    threading.Thread(target=_worker, name="virustotal", daemon=True).start()


def check_now(rel):
    """The Check again button: look this one file up now (in the background)."""
    def run():
        try:
            check_once([rel], force=True)
        except Exception as e:
            traceback.print_exc()
            LOG.add(f"{rel}: VirusTotal lookup failed: {e.__class__.__name__}: {str(e)[:120]}")
    threading.Thread(target=run, name="virustotal-one", daemon=True).start()


def results():
    """{path: vt row as a dict, plus 'link'} for the Safety tab."""
    with _db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM vt")]
    for r in rows:
        r["link"] = VT_GUI + r["sha256"] if r["sha256"] else None
    return {r["path"]: r for r in rows}


def forget(paths):
    rels = [(scanner._rel(p),) for p in paths]
    if rels:
        with _db() as con:
            con.executemany("DELETE FROM vt WHERE path=?", rels)


# ---------- Safely dispose ----------
class DisposeError(Exception):
    pass


def dispose_plan(rel):
    """What Safely dispose would delete for one flagged file: {rel, size, extra: [sidecar rels]}."""
    res = scanner.results().get(rel)
    if not res or res["level"] == "clean":
        raise DisposeError("only files the safety scan flagged can be disposed of here.")
    base = os.path.realpath(MODELS_ROOT)
    fp = _abs(rel)
    parent = os.path.realpath(os.path.dirname(fp))
    if parent != base and not parent.startswith(base + os.sep):
        raise DisposeError("that file isn't in the archive.")
    try:
        st = os.lstat(fp)
    except OSError:
        raise DisposeError("that file is no longer on the NAS.") from None
    extra = [rel + ".sha256"] if os.path.isfile(fp + ".sha256") and not os.path.islink(fp + ".sha256") else []
    return {"rel": rel, "size": st.st_size, "link": os.path.islink(fp), "extra": extra,
            "findings": [f["text"] for f in res["findings"]]}


def dispose(plan):
    """Delete the file (never opened: a link is removed, not followed) and remember its SHA-256."""
    rel = plan["rel"]
    fp = _abs(rel)
    sha = None
    if not plan["link"]:
        with _db() as con:
            r = con.execute("SELECT sha256, size FROM vt WHERE path=?", (rel,)).fetchone()
        if r and r["sha256"] and r["size"] == plan["size"]:
            sha = r["sha256"]
        else:
            try:      # a huge file isn't read again just for this (in the web request): only one already known
                st = os.stat(fp)
                sha = _known_sha(rel, st) or (_hash(rel, st, wait=False) if st.st_size <= HASH_ON_DISPOSE else None)
            except (OSError, InterruptedError):
                sha = None
    os.remove(fp)
    for x in plan["extra"]:
        try:
            os.remove(_abs(x))
        except OSError:
            pass
    why = "; ".join(plan["findings"])[:500]
    with _db() as con:
        if sha:
            con.execute("INSERT OR REPLACE INTO disposed (sha256, path, size, at, why) VALUES (?,?,?,?,?)",
                        (sha, rel, plan["size"], time.time(), why))
        con.execute("DELETE FROM vt WHERE path=?", (rel,))
    if rel.startswith("installers/"):
        try:
            import installers
            installers.mark_disposed(rel[len("installers/"):])
        except Exception:
            traceback.print_exc()
    LOG.add(f"{rel}: disposed of for good ({plan['size']:,} bytes)"
            + (f"; SHA-256 {sha} is never downloaded again" if sha else "") + f". Flagged for: {why}")
    return sha


def is_disposed(sha):
    """When and where a file with this SHA-256 was disposed of, or None."""
    if not sha:
        return None
    sha = sha.lower().removeprefix("sha256:")
    try:
        with _db() as con:
            r = con.execute("SELECT path, at FROM disposed WHERE sha256=?", (sha,)).fetchone()
    except sqlite3.Error:
        return None
    return dict(r) if r else None


def disposed():
    with _db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM disposed ORDER BY at DESC")]


def status():
    return {"key": key_info(), "limited": _state["limited_until"] > time.time(), "current": _state["current"],
            "asking": _state["asking"], "spacing": SPACING, "paused": storage.is_paused()}

