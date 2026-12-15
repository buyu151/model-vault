"""Is the archive folder (MODELS_ROOT) really there?

The archive can be a NAS share, a folder on this computer's own disk, or a USB drive that may be unplugged.
On first start the app writes a small marker file into the archive folder and remembers its id in DATA_DIR.
From then on the archive only counts as connected while that same marker is there, so:
- an unplugged USB drive (Windows: the drive letter is gone) pauses downloads, pulls, installers, repos,
  checksums and the duplicate check instead of failing them, and they carry on when it comes back;
- on Linux and macOS, an empty mount point left behind by an unmounted drive is never written to
  (that would quietly fill the system disk);
- a different drive that shows up under the same letter or mount point is not mistaken for the archive;
- the checksum check never reports every file as missing just because the drive is away;
- two copies of the app never work on one archive at once (say a PC copy pointed at the NAS share while the
  NAS app runs): while it is working, an app writes a heartbeat file next to the marker once a minute, and an
  app that finds another app's heartbeat still changing pauses until it has stood still for HEARTBEAT_STALE
  seconds. Freshness is judged by this app's own clock (has the file changed?), so clocks that differ between
  computers don't matter.

Hard drives are left alone when nothing is happening, so they can spin down: the heartbeat is written only while
work is running (the disks are spinning then anyway). On a NAS (the default, Docker) there is no background
check at all: the archive is looked at only right before work starts and when a page is opened. On a PC
(STANDALONE=1, desktop/launcher.py) a light check every 15 seconds also notices an unplugged USB drive and
resumes by itself when it is back; it only reads the same small files, which the system keeps cached.
"""
import json
import os
import secrets
import socket
import threading
import time

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
MARKER = ".model-archive.json"
RECORD = os.path.join(DATA_DIR, "archive.json")
CHECK_EVERY = 15        # seconds between checks while the app runs
HEARTBEAT = ".model-archive-in-use.json"
BEAT_EVERY = 60         # seconds between heartbeats
HEARTBEAT_STALE = 300   # seconds a heartbeat must stand still before another app may take the archive over
_others = {}            # other app's instance -> what this app saw of its heartbeat (by this app's clock)
_busy = [lambda: False]  # set by the app: is any work running right now? (in memory, no disk access)

_lock = threading.Lock()
_state = {"ok": None, "reason": "", "at": 0.0, "id": None}
_on_back = []           # called (in a thread) when the archive comes back after being away
_on_pause = []          # called (in this thread) when "Pause everything" is switched on
PAUSE_FILE = os.path.join(DATA_DIR, "pause.json")      # survives restarts and updates; never in the archive
_pause = {"loaded": False, "on": False, "since": 0.0, "until": None}


class Offline(RuntimeError):
    """The archive folder is not connected right now."""


def marker_path():
    return os.path.join(MODELS_ROOT, MARKER)


def _read_json(p):
    try:
        with open(p, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(p, data):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, p)


def _hide(p):
    """Windows: mark the marker file hidden so it doesn't clutter the archive's top folder."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(p), 0x2)
        except Exception:
            pass


def _write_marker(aid):
    data = {"id": aid, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "note": "Marks this folder as the AI model archive. Keep this file: without it the app pauses, "
                    "because it can't tell the archive drive from an empty folder."}
    p = marker_path()
    if os.name == "nt" and os.path.exists(p):
        # Windows won't replace a hidden file in place; make it normal first
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(p), 0x80)
        except Exception:
            pass
    _write_json(p, data)
    _hide(p)


def _record():
    return _read_json(RECORD) or {}


def _check():
    """(ok, reason). Never creates anything, except the very first marker (see ensure)."""
    rec = _record()
    if not os.path.isdir(MODELS_ROOT):
        return False, f"The archive folder {MODELS_ROOT} isn't there (drive unplugged or not mounted)."
    m = _read_json(marker_path())
    if not m:
        if not rec.get("id"):
            if not os.access(MODELS_ROOT, os.W_OK):
                return False, (f"The models folder {MODELS_ROOT} can't be written by the app, so it can't be set up "
                               "as the archive. Give the app's user write access to it (on a NAS: APP_UID/APP_GID "
                               "in .env must own the folder), then restart the app.")
            return False, "The archive folder hasn't been set up yet."
        return False, (f"{MODELS_ROOT} is there but its archive marker ({MARKER}) is missing. "
                       "If the drive isn't mounted, this is just its empty mount folder.")
    if rec.get("id") and m.get("id") != rec["id"]:
        return False, f"{MODELS_ROOT} holds a different archive than the one this app uses (another drive?)."
    if not os.access(MODELS_ROOT, os.W_OK):
        return False, f"The archive folder {MODELS_ROOT} is read-only."
    hb = _read_json(os.path.join(MODELS_ROOT, HEARTBEAT))
    if hb and hb.get("instance") != _instance() and other_alive(hb):
        return False, (f"Another copy of the app (on {hb.get('host') or 'another computer'}) is using this archive "
                       "right now. Two copies must not work on one archive at once; stop the other one, "
                       f"and this one carries on about {HEARTBEAT_STALE // 60} minutes later.")
    return True, ""


def other_alive(hb, now=None):
    """Is another app still beating? Judged by this app's clock only: its heartbeat moved forward within
    HEARTBEAT_STALE seconds. A heartbeat seen for the first time counts until it has stood still that long,
    unless its own time already says it is old (a leftover from a computer that used this drive before)."""
    now = time.time() if now is None else now
    try:
        seen = float(hb.get("seen") or 0)
    except (TypeError, ValueError):
        seen = 0.0
    o = _others.setdefault(hb.get("instance"), {"seen": None, "since": now, "moved": None})
    if o["seen"] is None or seen != o["seen"]:
        if o["seen"] is not None and seen > o["seen"]:
            o["moved"] = now            # it beat again: alive, whatever its clock says
        o.update(seen=seen, since=now)
    if o["moved"] is not None and now - o["moved"] < HEARTBEAT_STALE:
        return True
    return now - o["since"] < HEARTBEAT_STALE and now - seen < HEARTBEAT_STALE


def _instance():
    """This app's own id (kept in DATA_DIR), to tell its heartbeat from another app's."""
    rec = _record()
    if not rec.get("instance"):
        rec["instance"] = secrets.token_hex(8)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            _write_json(RECORD, rec)
        except OSError:
            pass
    return rec["instance"]


def beat():
    """Write this app's heartbeat into the archive (only while it is ours to use)."""
    try:
        _write_json(os.path.join(MODELS_ROOT, HEARTBEAT),
                    {"instance": _instance(), "host": socket.gethostname(), "pid": os.getpid(), "seen": time.time()})
    except OSError:
        pass


def ensure():
    """At start: the first time, mark the archive folder and remember it. Afterwards only check it."""
    os.makedirs(DATA_DIR, exist_ok=True)
    rec = _record()
    if not rec.get("id") and os.path.isdir(MODELS_ROOT) and os.access(MODELS_ROOT, os.W_OK):
        m = _read_json(marker_path())
        aid = (m or {}).get("id") or secrets.token_hex(8)    # an archive marked before (another computer) is adopted
        try:
            if not m:
                _write_marker(aid)
            _write_json(RECORD, {**_record(), "id": aid, "path": MODELS_ROOT,
                                 "since": time.strftime("%Y-%m-%d %H:%M:%S")})
        except OSError:
            pass
    return refresh()


def adopt():
    """'This is my archive': write the marker again (after it was deleted, or to switch to the archive found there)."""
    if not os.path.isdir(MODELS_ROOT) or not os.access(MODELS_ROOT, os.W_OK):
        raise Offline(f"{MODELS_ROOT} isn't there or can't be written.")
    m = _read_json(marker_path())
    aid = (m or {}).get("id") or _record().get("id") or secrets.token_hex(8)
    if not m:
        _write_marker(aid)
    _write_json(RECORD, {**_record(), "id": aid, "path": MODELS_ROOT, "since": time.strftime("%Y-%m-%d %H:%M:%S")})
    return refresh()


def refresh():
    ok, reason = _check()
    back = False
    with _lock:
        was = _state["ok"]
        _state.update(ok=ok, reason=reason, at=time.time())
        back = ok and was is False
    if back:
        for fn in list(_on_back):
            threading.Thread(target=_safe, args=(fn,), daemon=True).start()
    return ok


def _safe(fn):
    try:
        fn()
    except Exception as e:
        print("storage: on reconnect:", e, flush=True)


# ---------- Pause everything ----------
def _load_pause():
    if not _pause["loaded"]:
        p = _read_json(PAUSE_FILE) or {}
        _pause.update(loaded=True, on=bool(p.get("on")), since=p.get("since") or 0.0, until=p.get("until"))


def paused():
    """None, or {"since", "until"} while the person has paused everything. A timed pause ends by itself
    the first time anything asks after its end. Read from memory: costs no disk access."""
    with _lock:
        _load_pause()
        on, since, until = _pause["on"], _pause["since"], _pause["until"]
    if on and until and time.time() >= until:
        resume()
        return None
    return {"since": since, "until": until} if on else None


def pause(until=None):
    """Hold all background work until resume() (or until the time given). Running work stops at its next
    safe point and carries on from there after the pause."""
    with _lock:
        _load_pause()
        _pause.update(on=True, since=time.time(), until=until)
        rec = {"on": True, "since": _pause["since"], "until": until}
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        _write_json(PAUSE_FILE, rec)
    except OSError:
        pass
    for fn in list(_on_pause):
        _safe(fn)


def resume():
    with _lock:
        _load_pause()
        was = _pause["on"]
        _pause.update(on=False, since=0.0, until=None)
    try:
        os.remove(PAUSE_FILE)
    except OSError:
        pass
    if was:
        for fn in list(_on_back):
            threading.Thread(target=_safe, args=(fn,), daemon=True).start()


def on_pause(fn):
    _on_pause.append(fn)


def is_paused():
    return paused() is not None


def _pause_reason(p):
    until = f" until {time.strftime('%d/%m %H:%M', time.localtime(p['until']))}" if p.get("until") else ""
    return f"Paused by you{until} (Resume everything to carry on)."


def connected(max_age=5):
    """True while the archive is connected, whether or not work is paused."""
    with _lock:
        fresh = _state["ok"] is not None and time.time() - _state["at"] < max_age
        v = _state["ok"]
    return v if fresh else refresh()


def ok(max_age=5):
    """True while work may run: the archive is connected and nothing is paused.
    Cheap: the archive is re-checked at most every few seconds; a pause is checked without any disk access."""
    if paused():
        return False
    return connected(max_age)


def cached():
    """The last known state, without looking at the archive (NAS health check: idle disks stay asleep).
    Checks only if nothing has been checked yet."""
    with _lock:
        v = _state["ok"]
    return refresh() if v is None else v


def require(max_age=5):
    if not ok(max_age):
        raise Offline(reason())


def archive_reason():
    """Why the archive itself is not connected (ignores a pause)."""
    with _lock:
        return _state["reason"]


def reason():
    p = paused()
    if p:
        return _pause_reason(p)
    with _lock:
        return _state["reason"]


def status():
    """For the pages: the archive's own state (a pause is reported separately, under "paused")."""
    connected()
    p = paused()
    with _lock:
        return {"ok": bool(_state["ok"]), "reason": _state["reason"], "root": MODELS_ROOT,
                "marker": MARKER, "known": bool(_record().get("id")), "paused": p}


def on_back(fn):
    _on_back.append(fn)


def set_busy(fn):
    _busy[0] = fn


def _is_busy():
    try:
        return bool(_busy[0]())
    except Exception:
        return False


def beat_if_busy():
    """The heartbeat is written only while work is running; idle, nothing is written."""
    if _is_busy() and ok():
        beat()
        return True
    return False


def _beater():
    """Asks the in-memory busy check every few seconds: beats as soon as work starts, then once a minute."""
    last, was = 0.0, False
    while True:
        time.sleep(5)
        busy = _is_busy()
        if busy and (not was or time.time() - last >= BEAT_EVERY) and beat_if_busy():
            last = time.time()
        was = busy


def _monitor():
    """PC only: notice an unplugged / returning drive within CHECK_EVERY seconds."""
    while True:
        time.sleep(CHECK_EVERY)
        was = _state["ok"]
        now = refresh()
        if was is not None and now != was:
            print("storage:", "archive connected again" if now else "archive NOT connected: " + reason(), flush=True)


def start(watch=False):
    """watch: also check the archive in the background (PC, for USB drives). On a NAS nothing runs while idle."""
    threading.Thread(target=_beater, name="archive-heartbeat", daemon=True).start()
    if watch:
        threading.Thread(target=_monitor, name="archive-watch", daemon=True).start()
