"""Mirror: a second copy of the parts of the archive you choose, on another NAS (or any other folder).

Off until you set it up. You tick what goes across (whole top-level folders such as offline, installers or
GitHub, single models, single repos, and this app's own data); nothing else is ever read or written. The copy
keeps the archive's own folder layout, so the second NAS's folder looks like Local_AI_models and can be used
the same way if the first NAS is lost.

The second NAS is reached over SMB (\\\\server\\share\\folder, with its own user and password, saved on the
Mirror page), or as a folder mounted into the container under MIRROR_ROOT (/mirror).

- Only what is new or changed is copied (size and date). A file is written as <name>.mirror-part and only
  renamed to its real name once it is complete (and read back and checked, when Check each copy is on), so a
  half-copied file never looks finished. After a stop, a restart, Pause everything, the NAS being busy or the
  second NAS going away, the next run carries on from where the part file ended.
- Leaves the space you ask for free on the second NAS: a file that doesn't fit is left out (and listed).
- Steps aside while the NAS is busy (nasload), stops for Pause everything, optional speed limit.
- Files that are no longer in a ticked item are left on the second NAS unless "Keep it exact" is on; then they
  are moved to .mirror-removed/<date>/ there and deleted after REMOVED_DAYS. Unticked items are never touched.
- A marker file (.model-mirror.json) at the top of the copy makes sure it writes only to the folder it was set
  up with (not, say, the empty folder an unmounted share leaves behind).
"""
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat as statmod
import threading
import time
from datetime import datetime, timedelta

import applog
import library
import nasload
import runstate
import storage

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
MIRROR_ROOT = os.environ.get("MIRROR_ROOT", "/mirror")         # a folder target must be inside this
ALLOW_LOCAL = os.environ.get("ALLOW_LOCAL_SOURCES", "") == "1"  # PC mode: any folder (a USB drive, a mapped drive)
APP_REPO = os.environ.get("APP_REPO", "/app/repo")              # the checkout, for nas/.env (only with saved keys)
REMOVED_DAYS = int(os.environ.get("MIRROR_REMOVED_DAYS", "30"))
MARKER = ".model-mirror.json"
PART = ".mirror-part"
REMOVED = ".mirror-removed"
APPDATA = "_app-data"
CHUNK = 8 * 1024 * 1024
BUSY_EVERY = 256 * 1024 * 1024
EVERY_CHOICES = (1, 2, 3, 7, 14, 30)
RETRY_MIN = 30              # an interrupted run (second NAS away, Pause everything) tries again after this
MAX_TRIES = 6               # ... this many times, then waits for the next scheduled run (or Mirror now)
SKIP_DIRS = {"#recycle", "@eaDir", "#snapshot", "@Recycle", "lost+found", ".Trash-1000", REMOVED,
             ".gguf-work"}     # Make GGUF's half-made files (LM_Studio/models/nas-converted/.gguf-work)
SKIP_SUFFIX = (".part", ".partial", ".tmp", ".download", ".crdownload", "-partial", PART, ".db-wal", ".db-shm",
               ".db-journal", ".sqlite-wal", ".sqlite-shm")
SKIP_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}
SECRET_DIRS = {"secrets"}
SECRET_FILES = {"secret.key"}
FOLDER_STORES = {"lms": ("LM_Studio", "models"), "mag": ("Magnitude", "models"), "hf": ("HuggingFace",),
                 "colibri": ("Colibri_test",)}
KINDS = {"dir": "Folder", "data": "This app's data", "lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI",
         "mag": "Magnitude", "hf": "Hugging Face copy", "colibri": "Colibri test", "repo": "GitHub repo"}

LOG = applog.Log(os.path.join(DATA_DIR, "logs", "mirror.log"), keep=300, stamp="%d/%m %H:%M:%S ")
_lock = threading.Lock()
_settings_lock = threading.Lock()
_stop = threading.Event()
_state = {"running": False, "mode": None, "item": None, "file": None, "done": 0, "total": 0, "files_done": 0,
          "files_total": 0, "speed": 0.0, "waiting": None, "started": 0, "error": None}
_auto_started = False
_by_user = {"stop": False}
_busy = {"bytes": 0}        # bytes read since the last look at how busy the NAS is, across files


class Stopped(Exception):
    pass


class MirrorError(Exception):
    pass


def _log(msg):
    LOG.add(msg)


def _fmt(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:,.1f} TB"


# ---------- settings ----------
def _settings_path():
    return os.path.join(DATA_DIR, "mirror.json")


def settings(strict=False):
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            s = json.load(f)
        if not isinstance(s, dict):
            raise ValueError("mirror.json is not an object")
    except FileNotFoundError:
        s = {}
    except (OSError, ValueError):
        if strict:
            raise
        s = {}
    s["target"] = s.get("target") if isinstance(s.get("target"), str) else ""
    s["user"] = s.get("user") if isinstance(s.get("user"), str) else ""
    s["items"] = [i for i in s.get("items", []) if isinstance(i, str) and parse_item(i)] \
        if isinstance(s.get("items"), list) else []
    for k, d, lo, hi in (("keep_free_gb", 50, 0, 100000), ("max_mbps", 0, 0, 10000)):
        v = s.get(k)
        s[k] = v if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else d
    for k, d in (("verify", True), ("remove_gone", False), ("secrets", False), ("auto", False)):
        s[k] = s[k] if isinstance(s.get(k), bool) else d
    if s.get("every_days") not in EVERY_CHOICES:
        s["every_days"] = 1
    try:
        s["at"] = datetime.strptime(str(s.get("at") or "12:00"), "%H:%M").strftime("%H:%M")
    except ValueError:
        s["at"] = "12:00"
    for k in ("last_auto", "since"):
        s[k] = s.get(k) if isinstance(s.get(k), (int, float)) else 0
    s["marker_id"] = s.get("marker_id") if isinstance(s.get("marker_id"), str) else ""
    return s


def save_settings(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = _settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, _settings_path())


def update_settings(change):
    with _settings_lock:
        s = settings(strict=True)
        change(s)
        save_settings(s)
        return s


def _pw_path():
    return os.path.join(DATA_DIR, "secrets", "mirror_password")


def password():
    try:
        with open(_pw_path(), encoding="utf-8") as f:
            return f.read().strip("\n")
    except OSError:
        return ""


def set_password(pw):
    p = _pw_path()
    if not pw:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(pw)
    os.replace(tmp, p)


# ---------- what to mirror ----------
NAME_RE = re.compile(r"^[^/\\\x00]+(/[^/\\\x00]+)*$")


def parse_item(item):
    """'kind:name' -> (kind, name), or None if it isn't a valid item. Names never climb out of their store."""
    kind, _, name = (item or "").partition(":")
    if kind == "data":
        return ("data", "") if not name else None
    if kind not in KINDS or not name or not NAME_RE.match(name) or any(p in (".", "..") for p in name.split("/")):
        return None
    if kind in ("dir",) and ("/" in name or name.startswith(".") or name in SKIP_DIRS):
        return None
    if kind in ("lms", "mag", "hf", "colibri", "repo") and name.count("/") != 1:
        return None
    return kind, name


def label(item):
    p = parse_item(item)
    if not p:
        return item
    kind, name = p
    if kind == "data":
        return KINDS["data"]
    if kind == "dir":
        return f"{name} (whole folder)"
    return f"{KINDS[kind]}: {name}"


def top_folders(root=None):
    """The archive's top-level folders that can be ticked as a whole."""
    root = root or MODELS_ROOT
    try:
        names = sorted(os.listdir(root), key=str.lower)
    except OSError:
        return []
    return [n for n in names if not n.startswith(".") and n not in SKIP_DIRS and os.path.isdir(os.path.join(root, n))
            and not os.path.islink(os.path.join(root, n))]


def _skip(name):
    low = name.lower()
    return low in SKIP_NAMES or low.endswith(SKIP_SUFFIX) or low.startswith("~$") or low.endswith(".pull.part") \
        or low.startswith(".incoming-")        # a GGUF Make GGUF is still copying in


def _walk(src, rel, files, errors, secrets_ok=True):
    """Every file under src (not following links), as (rel path on the copy, src path, size, mtime)."""
    if not os.path.isdir(src) or os.path.islink(src):
        return False

    def err(e):
        errors.append(f"{e.filename}: {e.strerror}")
    for dirpath, dirs, names in os.walk(src, onerror=err):
        sub = os.path.relpath(dirpath, src)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d))
                         and (secrets_ok or sub != "." or d not in SECRET_DIRS)
                         and not (src == DATA_DIR and sub == "gguf" and d == "out"))   # the converter's outbox
        for n in sorted(names):
            if _skip(n) or (not secrets_ok and sub == "." and n in SECRET_FILES):
                continue
            fp = os.path.join(dirpath, n)
            try:
                st = os.lstat(fp)
            except OSError as e:
                errors.append(f"{fp}: {e.strerror}")
                continue
            if not statmod.S_ISREG(st.st_mode):
                continue
            r = rel + "/" + os.path.relpath(fp, src).replace(os.sep, "/")
            files.append({"rel": r, "src": fp, "size": st.st_size, "mtime": st.st_mtime})
    return True


def _file(src, rel, files, errors):
    try:
        st = os.lstat(src)
    except FileNotFoundError:
        return False
    except OSError as e:
        errors.append(f"{src}: {e.strerror}")
        return False
    if not statmod.S_ISREG(st.st_mode):
        return False
    files.append({"rel": rel, "src": src, "size": st.st_size, "mtime": st.st_mtime})
    return True


def expand(item, cfg=None):
    """What one ticked item is on disk: {files, roots (folders on the copy that belong wholly to it),
    found (False: no longer in the archive), errors}."""
    cfg = cfg or settings()
    kind, name = parse_item(item)
    out = {"files": [], "roots": [], "found": True, "errors": []}
    f, e = out["files"], out["errors"]
    if kind == "dir":
        out["found"] = _walk(os.path.join(MODELS_ROOT, name), name, f, e)
        out["roots"].append(name)
    elif kind in FOLDER_STORES:
        rel = "/".join(FOLDER_STORES[kind]) + "/" + name
        out["found"] = _walk(os.path.join(MODELS_ROOT, *rel.split("/")), rel, f, e)
        out["roots"].append(rel)
    elif kind == "repo":
        owner, repo = name.split("/")
        found = False
        for suffix in (".git", ".releases"):
            rel = f"GitHub/{owner}/{repo}{suffix}"
            found = _walk(os.path.join(MODELS_ROOT, "GitHub", owner, repo + suffix), rel, f, e) or found
            out["roots"].append(rel)
        out["found"] = found
    elif kind == "comfy":
        rel = "ComfyUI/models/" + name
        out["found"] = _file(os.path.join(MODELS_ROOT, *rel.split("/")), rel, f, e)
    elif kind == "ollama":
        mans = [m for m in library._ollama_manifests(MODELS_ROOT) if m["name"] == name]
        if not mans:
            out["found"] = False
        else:
            m = mans[0]
            rel = os.path.relpath(m["path"], MODELS_ROOT).replace(os.sep, "/")
            _file(m["path"], rel, f, e)
            for b in dict.fromkeys(m["blobs"]):
                if not _file(os.path.join(MODELS_ROOT, *b.split("/")), b, f, e):
                    e.append(f"{b}: missing on this NAS (the model is incomplete here)")
    elif kind == "data":
        _walk(DATA_DIR, APPDATA, f, e, secrets_ok=cfg["secrets"])
        f[:] = [x for x in f if not x["rel"].startswith(APPDATA + "/.mirror-tmp/")]
        f[:] = [x for x in f if x["rel"] != APPDATA + "/state/mirror-part.json"]
        # the Make GGUF converter writes gguf/out and can run code that came with a model: never copied
        f[:] = [x for x in f if not x["rel"].startswith(APPDATA + "/gguf/out/")]
        for x in f:
            # the app keeps writing its own data (logs, lists): each file is copied from a snapshot taken first,
            # SQLite databases through SQLite's own backup, so the copy is consistent
            x["snap"] = "db" if x["rel"].endswith((".db", ".sqlite", ".sqlite3")) else "file"
            if x["snap"] == "db":
                # recent changes may sit in its -wal file: the newer of the two dates says if it changed
                try:
                    x["mtime"] = max(x["mtime"], os.stat(x["src"] + "-wal").st_mtime)
                except OSError:
                    pass
        if cfg["secrets"]:
            _file(os.path.join(APP_REPO, "nas", ".env"), APPDATA + "/env-file.txt", f, e)
        out["roots"].append(APPDATA)
    return out


# ---------- where it goes ----------
def parse_target(text):
    """('smb', '\\\\server\\share\\folder', server) or ('folder', path, None). Raises MirrorError."""
    t = (text or "").strip()
    if not t:
        raise MirrorError("Say where the copy goes: \\\\server\\share\\folder.")
    low = t.lower()
    if low.startswith("smb://"):
        t = "//" + t[6:]
    if t.startswith("//") or t.startswith("\\\\"):
        parts = [p for p in re.split(r"[\\/]+", t) if p]
        if len(parts) < 2 or any(p in (".", "..") for p in parts):
            raise MirrorError("An SMB address needs the server and the shared folder: \\\\server\\share\\folder.")
        import puller
        try:
            puller.check_smb_host(parts[0])
        except PermissionError as e:
            raise MirrorError(str(e))
        return "smb", "\\\\" + "\\".join(parts), parts[0]
    if not os.path.isabs(t):
        raise MirrorError("Give an SMB address (\\\\server\\share\\folder) or a folder path.")
    real = os.path.realpath(t)
    for other in (MODELS_ROOT, DATA_DIR):
        o = os.path.realpath(other)
        if real == o or real.startswith(o + os.sep) or o.startswith(real + os.sep):
            raise MirrorError(f"{t} overlaps the archive or the app's own data: the copy must go somewhere else.")
    if not ALLOW_LOCAL:
        root = os.path.realpath(MIRROR_ROOT)
        if real != root and not real.startswith(root + os.sep):
            raise MirrorError(f"A folder must be inside {MIRROR_ROOT} (mounted into the app), or use an SMB address.")
    return "folder", real, None


class FolderTarget:
    kind = "folder"

    def __init__(self, root):
        self.root = root
        self.label = root

    def _p(self, rel=""):
        return os.path.join(self.root, *[p for p in rel.split("/") if p])

    def _existing(self):
        d = self.root
        while not os.path.isdir(d) and os.path.dirname(d) != d:
            d = os.path.dirname(d)
        return d

    def connect(self):
        base = self._existing()
        if base != self.root and base != os.path.dirname(self.root):
            raise MirrorError(f"{os.path.dirname(self.root)} isn't there (is the second NAS mounted?).")
        m = os.stat(MODELS_ROOT) if os.path.isdir(MODELS_ROOT) else None
        if m and os.stat(base).st_dev == m.st_dev and not ALLOW_LOCAL \
                and os.environ.get("MIRROR_ALLOW_SAME_DISK") != "1":
            raise MirrorError(f"{self.root} is on the same disk as the archive, so the second NAS isn't mounted there. "
                              "Mount it first (nothing was written).")

    def stat(self, rel):
        try:
            st = os.stat(self._p(rel))
        except OSError:
            return None
        return (st.st_size, st.st_mtime) if statmod.S_ISREG(st.st_mode) else None

    def isdir(self, rel=""):
        return os.path.isdir(self._p(rel))

    def listdir(self, rel=""):
        try:
            return os.listdir(self._p(rel))
        except OSError:
            return []

    def walk(self, rel):
        """{rel path: (size, mtime)} of every file under rel."""
        out = {}
        base = self._p(rel)
        for dirpath, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for n in names:
                fp = os.path.join(dirpath, n)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                out[rel + "/" + os.path.relpath(fp, base).replace(os.sep, "/")] = (st.st_size, st.st_mtime)
        return out

    def makedirs(self, rel):
        os.makedirs(self._p(rel), exist_ok=True)

    def open(self, rel, mode):
        return open(self._p(rel), mode)

    def replace(self, a, b):
        os.replace(self._p(a), self._p(b))

    def utime(self, rel, mtime):
        os.utime(self._p(rel), (mtime, mtime))

    def remove(self, rel):
        os.remove(self._p(rel))

    def rmtree(self, rel):
        shutil.rmtree(self._p(rel), ignore_errors=True)

    def space(self):
        u = shutil.disk_usage(self._existing())
        return u.total, u.free

    def close(self):
        pass


class SMBTarget:
    kind = "smb"

    def __init__(self, unc, server, user, pw):
        import smbclient        # here, so the app starts even without SMB
        self.c = smbclient
        self.root, self.server, self.user, self.pw = unc, server, user, pw
        self.label = unc

    def _p(self, rel=""):
        parts = [p for p in rel.split("/") if p]
        return "\\".join([self.root] + parts)

    def connect(self):
        if not self.user:
            raise MirrorError("Enter the user name for the second NAS (a user there who may write to that folder).")
        try:
            self.c.register_session(self.server, username=self.user, password=self.pw, connection_timeout=15)
        except Exception as e:
            raise MirrorError(f"Couldn't sign in to {self.server}: {_smb_msg(e)}")
        share = "\\\\" + "\\".join(self.root.lstrip("\\").split("\\")[:2])
        try:
            if not self.c.path.isdir(share):
                raise MirrorError(f"{share} isn't there: check the shared folder's name.")
        except MirrorError:
            raise
        except Exception as e:
            raise MirrorError(f"Couldn't open {share}: {_smb_msg(e)}")

    def reconnect(self):
        try:
            self.c.delete_session(self.server)
        except Exception:
            pass
        self.connect()

    def stat(self, rel):
        try:
            st = self.c.stat(self._p(rel))
        except Exception:
            return None
        return (st.st_size, st.st_mtime) if statmod.S_ISREG(st.st_mode) else None

    def isdir(self, rel=""):
        try:
            return self.c.path.isdir(self._p(rel))
        except Exception:
            return False

    def listdir(self, rel=""):
        try:
            return self.c.listdir(self._p(rel))
        except Exception:
            return []

    def walk(self, rel):
        out = {}

        def go(path, r):
            try:
                entries = list(self.c.scandir(path))
            except Exception:
                return
            for e in entries:
                if e.name in SKIP_DIRS:
                    continue
                try:
                    if e.is_dir():
                        go(path + "\\" + e.name, r + "/" + e.name)
                    elif e.is_file():
                        st = e.stat()
                        out[r + "/" + e.name] = (st.st_size, st.st_mtime)
                except Exception:
                    continue
        go(self._p(rel), rel)
        return out

    def makedirs(self, rel):
        self.c.makedirs(self._p(rel), exist_ok=True)

    def open(self, rel, mode):
        return self.c.open_file(self._p(rel), mode=mode)

    def replace(self, a, b):
        self.c.replace(self._p(a), self._p(b))

    def utime(self, rel, mtime):
        self.c.utime(self._p(rel), times=(mtime, mtime))

    def remove(self, rel):
        self.c.remove(self._p(rel))

    def rmtree(self, rel):
        path = self._p(rel)

        def go(p):
            try:
                entries = list(self.c.scandir(p))
            except Exception:
                return
            for e in entries:
                try:
                    if e.is_dir():
                        go(p + "\\" + e.name)
                        self.c.rmdir(p + "\\" + e.name)
                    else:
                        self.c.remove(p + "\\" + e.name)
                except Exception:
                    pass
        go(path)
        try:
            self.c.rmdir(path)
        except Exception:
            pass

    def space(self):
        share = "\\\\" + "\\".join(self.root.lstrip("\\").split("\\")[:2])
        v = self.c.stat_volume(self.root if self.isdir() else share)
        return v.total_size, v.caller_available_size

    def close(self):
        pass


def _smb_msg(e):
    m = str(e) or e.__class__.__name__
    low = m.lower()
    if "logon" in low or "status_logon_failure" in low or "access is denied" in low or "access_denied" in low:
        return "the user name or password was refused (or that user may not use this folder)"
    if "timed out" in low or "timeout" in low or "connect" in low and "refused" in low:
        return "no answer (is the second NAS switched on, with SMB turned on?)"
    return m[:300]


def make_target(cfg=None):
    cfg = cfg or settings()
    kind, where, server = parse_target(cfg["target"])
    if kind == "smb":
        return SMBTarget(where, server, cfg["user"], password())
    return FolderTarget(where)


def _marker(target):
    try:
        with target.open(MARKER, "rb") as f:
            m = json.loads(f.read(65536).decode("utf-8"))
        return m if isinstance(m, dict) else {}
    except Exception:
        return None


def _write_marker(target, mid):
    data = json.dumps({"what": "Mirror of a model archive, written by AI Models NAS Sync", "id": mid,
                       "since": time.strftime("%Y-%m-%d %H:%M")}, indent=1).encode()
    with target.open(MARKER + ".tmp", "wb") as f:
        f.write(data)
    target.replace(MARKER + ".tmp", MARKER)


def check(cfg=None, adopt=False, write=True):
    """Connect to the second NAS and say how it is: {ok, msg, total, free, marker}. With write, a fresh empty
    folder gets its marker (first use); with adopt, the folder becomes the mirror whatever is in it."""
    cfg = cfg or settings()
    info = {"ok": False, "msg": "", "total": None, "free": None, "marker": None, "at": time.time(),
            "target": cfg["target"]}
    try:
        t = make_target(cfg)
        t.connect()
        fresh = not t.isdir()
        if fresh and (write or adopt):
            t.makedirs("")
            fresh = False
        m = None if fresh else _marker(t)
        if m is not None and cfg["marker_id"] and m.get("id") == cfg["marker_id"]:
            info["marker"] = "ok"
        elif fresh and not cfg["marker_id"]:
            info["marker"] = "new"              # made on the first run
        elif adopt or (m is None and not cfg["marker_id"] and not [n for n in t.listdir() if n not in (MARKER,)]):
            if write or adopt:
                mid = secrets.token_hex(8)
                _write_marker(t, mid)
                update_settings(lambda s: s.update(marker_id=mid))
                cfg["marker_id"] = mid
                info["marker"] = "ok"
                if adopt:
                    _log(f"Using {t.label} as the mirror (chosen on the page)")
        elif m is None:
            info["marker"] = "missing"
            raise MirrorError(
                f"{t.label} isn't the folder the mirror was set up in (its {MARKER} file is missing)"
                + (" and it already has files in it" if not cfg["marker_id"] else "")
                + ". If this is the right place, press Use this folder; nothing was written.")
        else:
            info["marker"] = "other"
            raise MirrorError(f"{t.label} holds a different mirror (its {MARKER} doesn't match). If you mean to use "
                              "it, press Use this folder; nothing was written.")
        info["total"], info["free"] = t.space()
        info["ok"] = True
        info["msg"] = "Connected"
        info["_target"] = t
    except MirrorError as e:
        info["msg"] = str(e)
    except Exception as e:
        info["msg"] = f"Couldn't reach it: {_smb_msg(e)}"
    return info


def save_check(info):
    runstate.save("mirror-target", {k: v for k, v in info.items() if not k.startswith("_")})


def last_check():
    return runstate.load("mirror-target")


# ---------- copying ----------
def _check_stop():
    if _stop.is_set():
        raise Stopped("stopped")
    if storage.is_paused():
        raise Stopped("everything is paused")


def _note_busy(why):
    _state["waiting"] = why


def _read_some(n):
    """Count n bytes read; every BUSY_EVERY bytes of the run (many small files too), step aside while busy."""
    _busy["bytes"] += n
    if _busy["bytes"] >= BUSY_EVERY:
        _busy["bytes"] = 0
        nasload.wait_quiet(_stop, note=_note_busy)
        return True
    return False


def _snapshot(src, kind):
    """A consistent copy of a file the app may be writing right now (its own data), in DATA_DIR/.mirror-tmp."""
    tmpd = os.path.join(DATA_DIR, ".mirror-tmp")
    os.makedirs(tmpd, exist_ok=True)
    dst = os.path.join(tmpd, "snap-" + hashlib.sha1(src.encode()).hexdigest()[:12])
    st = os.lstat(src)
    if not statmod.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a plain file any more", src)
    if kind == "db":
        try:
            a = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
            try:
                b = sqlite3.connect(dst)
                try:
                    a.backup(b)
                finally:
                    b.close()
            finally:
                a.close()
            return dst
        except sqlite3.Error:
            pass                    # not a database after all: copy it as it is
    # opened without following a link, and checked again on the open file: a file swapped for a link (or a
    # device) since the walk is refused, so only what the walk saw gets copied
    fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))         # Windows (PC mode): binary, never text mode
    with os.fdopen(fd, "rb") as f:
        if not statmod.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(errno.EINVAL, "not a plain file any more", src)
        with open(dst, "wb") as out:
            shutil.copyfileobj(f, out, 1024 * 1024)
    return dst


def _parent(rel):
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _copy_one(t, f, cfg, prog):
    """Copy one file. Returns bytes written. Raises Stopped, or anything the copy hit."""
    src, rel = f["src"], f["rel"]
    snap = None
    if f.get("snap"):
        snap = src = _snapshot(src, f["snap"])
    try:
        st = os.stat(src)
        size, mtime = st.st_size, (f["mtime"] if snap else st.st_mtime)
        part = rel + PART
        t.makedirs(_parent(rel))
        have = 0
        ident = {"rel": rel, "size": size, "mtime": mtime}
        saved = runstate.load("mirror-part")
        if not snap and saved == ident:
            p = t.stat(part)
            if p and p[0] <= size:
                have = p[0]
        runstate.save("mirror-part", ident)
        h = hashlib.sha256() if cfg["verify"] else None
        wrote = 0
        rate_t0, rate_n = time.time(), 0
        limit = cfg["max_mbps"] * 1024 * 1024
        with open(src, "rb") as fin:
            if have and h:
                left = have
                while left:
                    b = fin.read(min(CHUNK, left))
                    if not b:
                        break
                    h.update(b)
                    left -= len(b)
                    _check_stop()
                    _read_some(len(b))
            else:
                fin.seek(have)
            if have:
                _log(f"Carrying on {rel} from {_fmt(have)}")
            with t.open(part, "ab" if have else "wb") as fout:
                while True:
                    _check_stop()
                    b = fin.read(CHUNK)
                    if not b:
                        break
                    fout.write(b)
                    if h:
                        h.update(b)
                    n = len(b)
                    wrote += n
                    rate_n += n
                    prog(n)
                    if limit:
                        ahead = rate_n / limit - (time.time() - rate_t0)
                        if ahead > 0:
                            _stop.wait(ahead)
                    if _read_some(n):
                        rate_t0, rate_n = time.time(), 0
        if have + wrote != size:
            raise MirrorError(f"{rel} changed while it was being copied; it goes across next time")
        if h:
            g = hashlib.sha256()
            with t.open(part, "rb") as fin:
                n = 0
                for b in iter(lambda: fin.read(CHUNK), b""):
                    g.update(b)
                    n += len(b)
                    _check_stop()
            if g.hexdigest() != h.hexdigest() or n != size:
                try:
                    t.remove(part)
                except Exception:
                    pass
                runstate.save("mirror-part", {})
                raise MirrorError(f"{rel}: the copy read back differently from the original; it was deleted "
                                  "and goes across again next time")
        t.replace(part, rel)
        try:
            t.utime(rel, mtime)
        except Exception:
            pass
        runstate.save("mirror-part", {})
        return wrote
    finally:
        if snap:
            try:
                os.remove(snap)
            except OSError:
                pass


def _same(have, f):
    """The copy is already there: same size, and not older than the original. A database is copied from a
    SQLite backup, whose size can differ from the file's, so for those only the date counts."""
    if have is None or have[1] < f["mtime"] - 2:
        return False
    return f.get("snap") == "db" or have[0] == f["size"]


def _plan(t, cfg):
    """Walk the ticked items and the copy. Returns {items: [...], todo: [files], gone: [rels]}."""
    items, todo, gone, seen = [], [], [], set()
    for it in cfg["items"]:
        _check_stop()
        _state["item"] = label(it)
        x = expand(it, cfg)
        have = {}
        for r in x["roots"]:
            have.update(t.walk(r))
        mine = {f["rel"] for f in x["files"]}
        n_todo = b_todo = n_same = 0
        for f in x["files"]:
            if f["rel"] in seen:
                continue
            seen.add(f["rel"])
            h = have[f["rel"]] if f["rel"] in have else (None if x["roots"] else t.stat(f["rel"]))
            if _same(h, f):
                n_same += 1
            else:
                part = have.get(f["rel"] + PART) if x["roots"] else t.stat(f["rel"] + PART)
                f["have"] = part[0] if part and part[0] <= f["size"] else 0
                todo.append(f)
                n_todo += 1
                b_todo += f["size"]
        if x["found"] and not x["errors"]:
            gone += [r for r in have if r not in mine and r not in seen]
        items.append({"item": it, "label": label(it), "found": x["found"], "files": len(x["files"]),
                      "bytes": sum(f["size"] for f in x["files"]), "todo": n_todo, "todo_bytes": b_todo,
                      "same": n_same, "errors": x["errors"][:5]})
    return {"items": items, "todo": todo, "gone": gone}


def _move_gone(t, gone):
    day = time.strftime("%Y-%m-%d")
    n = 0
    for rel in gone:
        _check_stop()
        try:
            if rel.endswith(PART):
                t.remove(rel)
                continue
            dest = f"{REMOVED}/{day}/{rel}"
            t.makedirs(_parent(dest))
            t.replace(rel, dest)
            n += 1
        except Stopped:
            raise
        except Exception as e:
            _log(f"Couldn't move {rel} aside on the copy: {_smb_msg(e)}")
    cutoff = (datetime.now() - timedelta(days=REMOVED_DAYS)).strftime("%Y-%m-%d")
    for d in t.listdir(REMOVED):
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d) and d < cutoff:
            t.rmtree(f"{REMOVED}/{d}")
            _log(f"Deleted {REMOVED}/{d} on the copy ({REMOVED_DAYS} days old)")
    return n


def _run(mode):
    t0 = time.time()
    rec = {"mode": mode, "started": t0, "copied": 0, "copied_bytes": 0, "failed": [], "left_out": 0,
           "left_out_bytes": 0, "removed": 0, "finished": False, "error": None, "items": [], "gone": 0}
    t = None
    try:
        cfg = settings()
        info = check(cfg, write=(mode == "copy"))
        save_check(info)
        if not info["ok"]:
            raise MirrorError(info["msg"])
        t = info["_target"]
        rec["free"], rec["total"] = info["free"], info["total"]
        _log(f"{'Checking what needs copying' if mode == 'preview' else 'Mirroring'} to {t.label} "
             f"({_fmt(info['free'])} free there)")
        p = _plan(t, cfg)
        rec["items"] = p["items"]
        rec["gone"] = len(p["gone"])
        todo = p["todo"]
        need = sum(f["size"] - f.get("have", 0) for f in todo)
        rec["need"] = need
        keep = cfg["keep_free_gb"] * 1024 ** 3
        rec["fits"] = info["free"] - need >= keep
        _state.update(total=need, files_total=len(todo), done=0, files_done=0, item=None)
        _log(f"{len(todo)} file(s), {_fmt(need)} to copy"
             + (f"; {len(p['gone'])} file(s) on the copy are no longer here" if p["gone"] else ""))
        if mode == "preview":
            rec["finished"] = True
            return
        speed_t, speed_n = time.time(), 0

        def prog(n):
            nonlocal speed_t, speed_n
            _state["done"] += n
            speed_n += n
            dt = time.time() - speed_t
            if dt >= 5:
                _state["speed"] = speed_n / dt
                speed_t, speed_n = time.time(), 0
            _state["waiting"] = None
        for f in todo:
            _check_stop()
            if not storage.ok():
                raise Stopped(storage.reason())
            _state["file"] = f["rel"]
            left = f["size"] - f.get("have", 0)
            try:
                free = t.space()[1]
            except Exception:
                free = None
            if free is not None and free - left < keep:
                rec["left_out"] += 1
                rec["left_out_bytes"] += f["size"]
                _state["done"] += left
                _state["files_done"] += 1
                continue
            for attempt in range(3):
                try:
                    n = _copy_one(t, f, cfg, prog)
                    rec["copied"] += 1
                    rec["copied_bytes"] += n
                    break
                except (Stopped, MirrorError) as e:
                    if isinstance(e, MirrorError):
                        rec["failed"].append(str(e)[:300])
                        _log(str(e))
                        break
                    raise
                except FileNotFoundError as e:
                    if not os.path.exists(f["src"]):
                        _log(f"{f['rel']} was deleted here meanwhile; skipped")
                        break
                    err = e
                except Exception as e:
                    err = e
                if attempt == 2:
                    try:
                        t.space()           # the second NAS still answers: it's this file, carry on with the rest
                    except Exception:
                        raise MirrorError(f"{f['rel']}: {_smb_msg(err)} (tried 3 times; the second NAS doesn't "
                                          "answer, the next run carries on)")
                    rec["failed"].append(f"{f['rel']}: {_smb_msg(err)}"[:300])
                    _log(f"{f['rel']}: {_smb_msg(err)} (tried 3 times, skipped)")
                    break
                _log(f"{f['rel']}: {_smb_msg(err)}; trying again in 30 s")
                _state["waiting"] = "the second NAS didn't answer"
                if _stop.wait(30):
                    raise Stopped("stopped")
                try:
                    if hasattr(t, "reconnect"):
                        t.reconnect()
                except Exception:
                    pass
            _state["files_done"] += 1
        if cfg["remove_gone"] and p["gone"]:
            rec["removed"] = _move_gone(t, p["gone"])
            _log(f"Moved {rec['removed']} file(s) that are no longer here into {REMOVED} on the copy")
        rec["finished"] = True
    except Stopped as e:
        rec["error"] = f"Stopped ({e})"
        _log(f"Stopped ({e}); the next run carries on where it stopped")
    except MirrorError as e:
        rec["error"] = str(e)
        _log(str(e))
    except Exception as e:      # never take the app down
        rec["error"] = f"Failed: {e}"
        _log(f"Failed: {e}")
    finally:
        rec["at"] = time.time()
        rec["secs"] = rec["at"] - t0
        if mode == "copy":
            if rec["finished"]:
                _log(f"Done: {rec['copied']} file(s), {_fmt(rec['copied_bytes'])} copied"
                     + (f"; {rec['left_out']} left out ({_fmt(rec['left_out_bytes'])}): not enough "
                        "space on the second NAS" if rec["left_out"] else "")
                     + (f"; {len(rec['failed'])} failed" if rec["failed"] else ""))
            prev = runstate.load("mirror")
            stopped_by_you = _by_user["stop"]
            rec["unfinished"] = not rec["finished"] and not stopped_by_you
            rec["tries"] = (prev.get("tries", 0) + 1) if rec["unfinished"] else 0
            runstate.save("mirror", rec)
        else:
            runstate.save("mirror-preview", rec)
        _state.update(running=False, mode=None, item=None, file=None, waiting=None, speed=0.0,
                      error=rec["error"])


def start(mode="copy", auto=False, resume=False):
    """Start a run in the background. auto: the scheduled one (only if on and due). resume: carry on an
    interrupted run."""
    with _lock:
        if _state["running"]:
            return False
        cfg = settings(strict=True)
        if not cfg["target"] or not cfg["items"]:
            return False
        if auto:
            with _settings_lock:
                cur = settings(strict=True)
                nxt = next_auto(cur)
                if nxt is None or time.time() < nxt or not storage.ok():
                    return False
                cur["last_auto"] = time.time()
                save_settings(cur)
        elif not storage.ok():
            return False
        _stop.clear()
        _by_user["stop"] = False
        _busy["bytes"] = 0
        _state.update(running=True, mode=mode, error=None, done=0, total=0, files_done=0, files_total=0,
                      speed=0.0, started=time.time(), item=None, file=None)
        if resume:
            _log("Carrying on the run that was interrupted")
    threading.Thread(target=_run, args=(mode,), daemon=True).start()
    return True


def stop(by_user=False):
    if by_user:
        _by_user["stop"] = True
    _stop.set()


def status():
    d = {k: v for k, v in _state.items()}
    d["log"] = LOG.lines()
    if d["running"] and d["total"] and d["speed"]:
        d["eta"] = max(0, (d["total"] - d["done"]) / d["speed"])
    return d


def next_auto(cfg=None):
    """When the scheduled run is next due (epoch), or None when it is off."""
    cfg = cfg or settings()
    if not cfg["auto"] or not cfg["target"] or not cfg["items"]:
        return None
    hh, mm = (int(x) for x in cfg["at"].split(":"))
    if cfg["last_auto"]:
        ref = datetime.fromtimestamp(cfg["last_auto"]) + timedelta(days=cfg["every_days"] - 1, minutes=1)
    else:
        ref = datetime.fromtimestamp(cfg["since"] or time.time())
    at = ref.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if at < ref:
        at += timedelta(days=1)
    return at.timestamp()


def _resume_due(first=False):
    """An interrupted run (the second NAS away, Pause everything, a restart) is carried on: straight after the
    app starts, otherwise RETRY_MIN after it stopped, at most MAX_TRIES times in a row."""
    st = runstate.load("mirror")
    if not st.get("unfinished") or st.get("tries", 0) >= MAX_TRIES:
        return False
    return first or time.time() - st.get("at", 0) >= RETRY_MIN * 60


def _auto_loop():
    time.sleep(120)         # let the app settle after a start or an update
    first = True
    while True:
        try:
            if not start(auto=True) and not _state["running"] and not storage.is_paused() and _resume_due(first):
                start(resume=True)
        except Exception:
            pass
        first = False
        time.sleep(300)


def start_auto():
    global _auto_started
    if os.environ.get("MIRROR_AUTO", "1") == "0":
        return
    if not _auto_started:
        _auto_started = True
        threading.Thread(target=_auto_loop, daemon=True).start()
