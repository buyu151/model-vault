"""NAS pulls models from each PC's read-only shared folders into the shared stores
(the same layout the PC script pushes to). Additive: nothing on the NAS is ever deleted.

A source is either a UNC path (\\\\PC\\share\\sub, read over SMB with SMB_USERNAME/SMB_PASSWORD from .env)
or a folder inside the container (for a PC folder mounted with UGOS Remote Mount)."""
import ipaddress
import json
import os
import re
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime

import dedup
import magnitude
import applog
import library
import origins
import storage
import scanner
from locks import dest_lock

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
CFG_PATH = os.path.join(DATA_DIR, "pcs.json")
# Folder sources (PC folders mounted on the NAS) must be inside this container folder.
IMPORT_ROOT = os.environ.get("IMPORT_ROOT", "/import")
# On a PC or laptop (no Docker, see standalone.py) this computer's own model folders can be sources too.
ALLOW_LOCAL = os.environ.get("ALLOW_LOCAL_SOURCES", "") == "1"
CHUNK = 8 * 1024 * 1024

# What each kind of source is copied into on the NAS (shared stores, like the PC script).
STORES = {
    "lms": ("LM Studio models", ("LM_Studio", "models")),
    "ollama": ("Ollama models", ("Ollama", "models")),
    "comfy": ("ComfyUI models", ("ComfyUI", "models")),
    "mag": ("Magnitude models", ("Magnitude", "models")),
}
SKIP_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}
SKIP_SUFFIX = (".part", ".partial", ".tmp", ".download", ".crdownload", "-partial")
# Ollama's unfinished downloads: blobs/sha256-<hash>-partial and -partial-0, -partial-1, ...
PARTIAL_RE = re.compile(r"-partial(-\d+)?$")
LOG = applog.Log(os.path.join(DATA_DIR, "pull.log"), keep=2000, echo="")   # kept in nas/data: survives updates

_lock = threading.Lock()
_cfg_lock = threading.RLock()   # held across every load-modify-save of pcs.json
_state = {"running": None, "stop": False, "last": {}}
_wake = threading.Event()


# ---------- config ----------
def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    c.setdefault("pcs", [])
    c.setdefault("daily_time", "21:00")
    c.setdefault("enabled", True)
    c.setdefault("last_auto", "")
    return c


def save_cfg(c):
    with _cfg_lock:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".pcs.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(c, f, indent=2)
        os.replace(tmp, CFG_PATH)


@contextmanager
def edit_cfg():
    """with edit_cfg() as cfg: ...  - load, change and save as one step, so the web pages,
    the scheduler and a running pull never overwrite each other's changes."""
    with _cfg_lock:
        c = load_cfg()
        yield c
        save_cfg(c)


def normalize_time(t):
    """'9:00' -> '09:00'; raises ValueError for anything that isn't a time."""
    return datetime.strptime((t or "").strip(), "%H:%M").strftime("%H:%M")


def status():
    last = dict(load_cfg().get("last") or {})
    with _lock:
        last.update(_state["last"])
        return {"running": _state["running"], "log": LOG.lines(300), "last": last}


def _log(msg):
    LOG.add(msg)


def log_text(max_bytes=2 * 1024 * 1024):
    """The pull log from disk (newest part, including the rotated file)."""
    return LOG.text(max_bytes)


# ---------- file systems ----------
def _inside(a, b):
    a, b = os.path.normcase(a), os.path.normcase(b)
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def check_local_source(path):
    """A folder source must resolve to somewhere inside IMPORT_ROOT, never the app's own data.
    With ALLOW_LOCAL_SOURCES (app running on a PC): any folder on it, but never the archive or the app's data."""
    if ALLOW_LOCAL:
        real = os.path.realpath(path)
        for other in (MODELS_ROOT, DATA_DIR):
            o = os.path.realpath(other)
            if _inside(real, o) or _inside(o, real):
                raise PermissionError(f"{path} overlaps the archive or the app's own data folder; "
                                      "give the model folder itself (e.g. the LM Studio models folder)")
        return real
    root = os.path.realpath(IMPORT_ROOT)
    real = os.path.realpath(path)
    if real != root and not real.startswith(root + os.sep):
        raise PermissionError(f"{path} is not inside {IMPORT_ROOT}; mount PC folders under {IMPORT_ROOT}")
    return real


def check_smb_host(host):
    """Only sign in to SMB hosts that are allowed: SMB_ALLOWED_HOSTS from .env if set,
    otherwise private LAN addresses only. The shared SMB password is never offered elsewhere."""
    allowed = [h.strip().lower() for h in os.environ.get("SMB_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if allowed:
        if host.lower() not in allowed:
            raise PermissionError(f"{host} is not in SMB_ALLOWED_HOSTS")
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise PermissionError(f"{host}: use the PC's LAN IP address (or list it in SMB_ALLOWED_HOSTS)")
    if not ip.is_private or ip.is_loopback or ip.is_link_local:
        raise PermissionError(f"{host} is not a private LAN address")


class LocalFS:
    def __init__(self, root):
        self.root = check_local_source(root)
        self.errors = []

    def join(self, *p):
        return os.path.join(*p)

    def walk(self, top):
        top = check_local_source(top)
        for dirpath, dirs, names in os.walk(top, onerror=lambda e: self.errors.append(f"{e.filename}: {e.strerror}")):
            dirs.sort()
            for n in sorted(names):
                fp = os.path.join(dirpath, n)
                try:
                    st = os.stat(fp)
                except OSError as e:
                    self.errors.append(f"{fp}: {e.strerror}")
                    continue
                yield os.path.relpath(fp, top).replace(os.sep, "/"), st.st_size, st.st_mtime

    def exists(self, p):
        return os.path.isdir(p)

    def open(self, p):
        return open(p, "rb")


class SMBFS:
    def __init__(self, unc):
        import smbclient  # imported here so the app starts even without SMB sources
        self.c = smbclient
        self.errors = []
        server = unc.lstrip("\\").split("\\")[0]
        check_smb_host(server)
        user, pw = os.environ.get("SMB_USERNAME", ""), os.environ.get("SMB_PASSWORD", "")
        if not user:
            raise RuntimeError("SMB_USERNAME / SMB_PASSWORD are not set in the app's .env")
        smbclient.register_session(server, username=user, password=pw, connection_timeout=15)

    def join(self, *p):
        return "\\".join(x.strip("\\") if i else x.rstrip("\\") for i, x in enumerate(p))

    def walk(self, top, _rel=""):
        try:
            entries = sorted(self.c.scandir(top), key=lambda e: e.name.lower())
        except OSError as e:
            self.errors.append(f"{top}: {e}")
            return
        for e in entries:
            rel = f"{_rel}/{e.name}" if _rel else e.name
            try:
                if e.is_dir():
                    yield from self.walk(self.join(top, e.name), rel)
                elif e.is_file():
                    st = e.stat()
                    yield rel, st.st_size, st.st_mtime
            except OSError as err:
                self.errors.append(f"{rel}: {err}")

    def exists(self, p):
        return self.c.path.isdir(p)

    def open(self, p):
        return self.c.open_file(p, mode="rb")


def _fs_for(path):
    return SMBFS(path) if path.startswith("\\\\") else LocalFS(path)


# ---------- copying ----------
def _skip(rel):
    name = rel.rsplit("/", 1)[-1].lower()
    return (name in SKIP_NAMES or name.endswith(SKIP_SUFFIX) or name.startswith("~$")
            or bool(PARTIAL_RE.search(name)))


def _need_copy(dest, size, mtime, once=False):
    """once: a file that is already kept is never replaced (a file of one Magnitude revision never changes)."""
    try:
        st = os.stat(dest)
    except OSError:
        return True
    if once:
        return False
    return st.st_size != size or mtime > st.st_mtime + 2   # changed size, or newer on the PC


def _copy(fs, src, dest, size, mtime, once=False):
    """Copy into a staging file, then publish. A partial copy is only resumed if it came from
    the same source file at the same size and date; otherwise it starts again."""
    with dest_lock(dest):
        if not _need_copy(dest, size, mtime, once):
            return False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        part = dest + ".pull.part"
        ident_path = part + ".json"
        ident = {"src": src, "size": size, "mtime": mtime}
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have:
            try:
                with open(ident_path, encoding="utf-8") as f:
                    same = json.load(f) == ident
            except (OSError, ValueError):
                same = False
            if not same or have > size:
                os.remove(part)
                have = 0
        with open(ident_path, "w", encoding="utf-8") as f:
            json.dump(ident, f)
        with fs.open(src) as fin, open(part, "ab" if have else "wb") as fout:
            if have:
                fin.seek(have)
            while True:
                if _state["stop"]:
                    raise InterruptedError
                b = fin.read(CHUNK)
                if not b:
                    break
                fout.write(b)
        if os.path.getsize(part) != size:
            os.remove(part)
            os.remove(ident_path)
            raise IOError(f"size changed while copying {src}; will retry next run")
        os.replace(part, dest)
        os.remove(ident_path)
        os.utime(dest, (mtime, mtime))
    scanner.scan_soon([dest])       # new or changed copy from the PC: safety scan once the pull settles
    return True


def _blob_path(digest):
    algo, _, hexd = (digest or "").partition(":")
    if algo != "sha256" or len(hexd) != 64 or not all(c in "0123456789abcdef" for c in hexd):
        return None
    return f"blobs/sha256-{hexd}"


def _manifest_ready(fs, src, dest_root):
    """An Ollama manifest is only copied when every blob it names is already on the NAS at the
    right size. Returns None if ready, else the reason."""
    try:
        with fs.open(src) as f:
            m = json.loads(f.read(4 * 1024 * 1024))
    except (OSError, ValueError) as e:
        return f"unreadable manifest ({e})"
    if not isinstance(m, dict):
        return "manifest is not a JSON object"
    refs = [m.get("config")] + list(m.get("layers") or [])
    for r in refs:
        if not isinstance(r, dict):
            return "manifest has an invalid entry"
        bp = _blob_path(r.get("digest"))
        if not bp:
            return f"manifest names an invalid blob {r.get('digest')!r}"
        try:
            if os.path.getsize(os.path.join(dest_root, *bp.split("/"))) != int(r.get("size") or -1):
                return f"blob {bp} is incomplete on the NAS"
        except (OSError, ValueError, TypeError):
            return f"blob {bp} is not on the NAS"
    return None


def pull_source(pc, kind, src):
    label, parts = STORES[kind]
    dest_root = os.path.join(MODELS_ROOT, *parts)
    fs = _fs_for(src)
    if not fs.exists(src):
        raise FileNotFoundError(f"can't open {src} (PC off, share missing or no permission)")
    files = [f for f in fs.walk(src) if not _skip(f[0])]
    if kind == "lms":
        # Make GGUF's folder: the NAS made those files and is their source. A copy a PC got with Send to PC is
        # never pulled back (it would put an older GGUF over one made again on the NAS).
        files = [f for f in files if f[0].replace("\\", "/").split("/", 1)[0] != "nas-converted"]
        # the same for Magnitude models sent to this PC (they go to its LM Studio folder)
        files = magnitude.without_sent(files, os.path.join(MODELS_ROOT, *STORES["mag"][1]))
    on_pc, commits = {}, {}
    if kind == "mag":
        if isinstance(fs, LocalFS):
            # its entries are links into its own blobs folder; one that leads out of the store is never followed
            top = os.path.realpath(src)
            out = [f for f in files if not _inside(os.path.realpath(os.path.join(src, *f[0].split("/"))), top)]
            for f in out[:20]:
                _log(f"[{pc}] {label}: NOT copying {f[0]}: it links to a file outside the store")
            files = [f for f in files if f not in out]
        files, on_pc, commits = magnitude.plan(files, dest_root)
    if fs.errors:
        for e in fs.errors[:20]:
            _log(f"[{pc}] {label}: could not read {e}")
    # which models this PC has right now (copied or not): the Library's "From PC" and the Delete question use it
    origins.walked(pc, kind, filter(None, (origins.model_of(kind, f[0]) for f in files)), complete=not fs.errors)
    new_models = set()
    if kind == "ollama":
        # blobs before manifests, so a manifest never points at a blob the NAS doesn't have yet
        files.sort(key=lambda f: (0 if f[0].startswith("blobs/") else 1, f[0]))
    copied = skipped = failed = 0
    nbytes = 0
    for rel, size, mtime in files:
        if _state["stop"]:
            raise InterruptedError
        storage.require()       # archive drive unplugged: stop this pull, it is tried again when the drive is back
        parts_rel = [p for p in rel.split("/") if p not in ("", ".", "..")]
        dest = os.path.join(dest_root, *parts_rel)
        if not _need_copy(dest, size, mtime, kind == "mag"):
            skipped += 1
            continue
        src_file = fs.join(src, *(on_pc[rel].split("/") if on_pc else parts_rel))
        if kind == "ollama" and parts_rel and parts_rel[0] == "manifests":
            why = _manifest_ready(fs, src_file, dest_root)
            if why:
                failed += 1
                _log(f"[{pc}] {label}: NOT copying {rel}: {why}")
                continue
        _log(f"[{pc}] {label}: copying {rel} ({size / 1e9:.2f} GB)")
        try:
            if commits:
                folder = "/".join(parts_rel[:2])
                magnitude.note(os.path.join(dest_root, *parts_rel[:2]), commits[folder])
            if _copy(fs, src_file, dest, size, mtime, kind == "mag"):
                copied += 1
                nbytes += size
                model = origins.model_of(kind, rel)
                if model:
                    origins.copied(pc, kind, model, size)
                    new_models.add(model)
                dedup.after_copy(dest, log=lambda m: _log(f"[{pc}] {label}: {m}"))
            else:
                skipped += 1
        except InterruptedError:
            if commits:
                magnitude.tidy(os.path.join(dest_root, *parts_rel[:2]))
            raise
        except Exception as e:
            storage.require(max_age=0)     # a copy that failed because the drive went: stop, don't count it
            if commits:
                magnitude.tidy(os.path.join(dest_root, *parts_rel[:2]))
            failed += 1
            _log(f"[{pc}] {label}: FAILED {rel}: {e}")
    failed += len(fs.errors)
    if new_models:
        names = sorted(new_models, key=str.lower)
        _log(f"[{pc}] {label}: model(s) copied from {pc}: " + ", ".join(names[:50])
             + (f" and {len(names) - 50} more" if len(names) > 50 else ""))
    _log(f"[{pc}] {label}: {copied} copied ({nbytes / 1e9:.1f} GB), {skipped} already {_where()}, "
         f"{failed} failed" + (f" ({len(fs.errors)} folder(s)/file(s) unreadable)" if fs.errors else ""))
    return failed


def _where():
    """Where copies end up, in words: a PC or laptop (no NAS) keeps them in its archive folder."""
    return "in the archive" if os.environ.get("STANDALONE", "") == "1" else "on the NAS"


def _acquire(label):
    with _lock:
        if _state["running"]:
            return False
        _state["running"] = label
        _state["stop"] = False
        return True


def run(names=None):
    """Pull from all enabled PCs (or the named ones). Returns False if a pull is already running."""
    if not _acquire(", ".join(names) if names else "all PCs"):
        return False
    _run_acquired(names)
    return True


def _current_pc(name):
    """The PC as it is configured right now (None if it was removed meanwhile)."""
    return next((p for p in load_cfg()["pcs"] if p["name"] == name), None)


def _run_acquired(names=None):
    try:
        if not storage.ok():
            _log("pull not started: " + storage.reason())
            return
        for pc_name in [p["name"] for p in load_cfg()["pcs"]]:
            if names and pc_name not in names:
                continue
            pc = _current_pc(pc_name)
            if not pc or (not names and not pc.get("enabled", True)):
                continue
            result, problems = "ok", 0
            _log(f"[{pc_name}] pull started")
            for kind in STORES:
                pc = _current_pc(pc_name)   # a removed PC or cleared folder stops being pulled
                if not pc:
                    _log(f"[{pc_name}] removed from the list; pull stopped")
                    break
                src = (pc.get("sources") or {}).get(kind, "").strip()
                if not src:
                    continue
                try:
                    problems += pull_source(pc_name, kind, src)
                except InterruptedError:
                    result = "stopped"
                    break
                except storage.Offline as e:
                    result = "archive drive not connected"
                    _log(f"[{pc_name}] {STORES[kind][0]}: stopped - {e}")
                    break
                except Exception as e:
                    problems += 1
                    _log(f"[{pc_name}] {STORES[kind][0]}: skipped - {e}")
            if result == "ok" and problems:
                result = f"{problems} problem(s), see log"
            rec = {"at": time.time(), "result": result}
            with _lock:
                _state["last"][pc_name] = rec
            with edit_cfg() as c2:
                if any(p["name"] == pc_name for p in c2["pcs"]):
                    c2.setdefault("last", {})[pc_name] = rec
            _log(f"[{pc_name}] pull finished: {result}")
            if result in ("stopped", "archive drive not connected"):
                break
    except Exception:
        _log("pull crashed: " + traceback.format_exc().splitlines()[-1])
    finally:
        with _lock:
            _state["running"] = None
        dedup.start()      # refresh the Library's duplicate check (only same-size files are read)
        _refresh_origins()


def _refresh_origins():
    """Fill in "From PC" from the logs: the pull log once, and pushes by the PowerShell PC app."""
    if storage.ok():
        origins.refresh(lambda: library.scan(MODELS_ROOT, max_age=600), log=_log)


def update_address(name, address):
    """A PC set up with the one-command setup reports its current LAN address (the Send-to-PC helper,
    every minute). If its DHCP address changed, point its share paths at the new one, so the PC needs
    no fixed address in the router. Only PCs added that way ("track_address") are changed, and only
    share paths that use an IP address. Returns True if something changed."""
    try:
        check_smb_host(address)
        ipaddress.IPv4Address(address)
    except (PermissionError, ValueError):
        return False

    def _new_sources(pc):
        out, old = {}, None
        for k, src in (pc.get("sources") or {}).items():
            m = re.match(r"^\\\\([^\\]+)(\\.*)$", src or "")
            if not m or m.group(1) == address:
                continue
            try:
                ipaddress.ip_address(m.group(1))
            except ValueError:
                continue        # a name or an SMB_ALLOWED_HOSTS entry: leave it
            out[k] = "\\\\" + address + m.group(2)
            old = m.group(1)
        return out, old

    with _cfg_lock:
        # read first: the helper asks every minute, and pcs.json is only written when the address really changed
        pc = next((p for p in load_cfg()["pcs"] if p["name"] == name), None)
        if not pc or not pc.get("track_address") or not _new_sources(pc)[0]:
            return False
        with edit_cfg() as cfg:
            pc = next((p for p in cfg["pcs"] if p["name"] == name), None)
            new, old = _new_sources(pc or {})
            if not new:
                return False
            pc["sources"].update(new)
            pc["address"] = address
    _log(f"[{name}] PC address changed from {old} to {address}; share paths updated")
    return True


def run_async(names=None):
    threading.Thread(target=run, args=(names,), daemon=True).start()


def stop():
    _state["stop"] = True


def _scheduler():
    while True:
        try:
            cfg = load_cfg()
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            try:
                due_at = normalize_time(cfg["daily_time"])
            except ValueError:
                due_at = "21:00"
            # while the archive drive is away the day's pull waits; it runs when the drive is back
            if (cfg["enabled"] and cfg["pcs"] and cfg["last_auto"] != today and now.strftime("%H:%M") >= due_at
                    and storage.ok()):
                # only mark today as done once the pull has actually got the slot;
                # if a manual pull is running, try again on the next check
                if _acquire("all PCs (scheduled)"):
                    prev = cfg["last_auto"]
                    with edit_cfg() as c:
                        c["last_auto"] = today
                    _log(f"scheduled pull ({due_at})")
                    _run_acquired()
                    if storage.is_paused():     # cut short by Pause everything: run again after Resume
                        with edit_cfg() as c:
                            c["last_auto"] = prev
                        _log("scheduled pull paused: it runs again after Resume everything")
        except Exception:
            traceback.print_exc()
        _wake.wait(30)


def start():
    storage.on_back(_wake.set)
    threading.Thread(target=_scheduler, name="pull-scheduler", daemon=True).start()
    threading.Thread(target=_refresh_origins, name="origins-backfill", daemon=True).start()
