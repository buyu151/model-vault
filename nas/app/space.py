"""Where the archive's space goes (v5.26): per section (Library, Repos, Installers, Offline kit, Downloads)
with a breakdown, plus the Mirror's copy on the second NAS, for the space views on Home and on each page.

The numbers are worked out on a side thread, never while a page waits, and only when a page is opened and
the last numbers are more than MAX_AGE old (or Refresh is pressed): an idle NAS, or a browser tab left open,
never wakes the archive disks for them. The last numbers are kept in DATA_DIR/state/space.json (not on the
archive), so Home shows them straight away after a restart.

Sources, all read-only: the Library's last listing (never a walk of its own), repos.json sizes plus each
repo's releases folder for the newest/older split, the installers index, the Offline kit folders, the
download queue database, and the Mirror's last run record.

The chosen view (A: disk bar + boxes, B: ring + table, C: disk map + sizes in the sidebar, off: today's
layout only) is in DATA_DIR/ui.json; SPACE_VIEW sets the default."""
import json
import os
import tempfile
import threading
import time
import traceback

import runstate

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
STUCK_AFTER = 3 * 3600      # a run still "running" after this long is taken as stuck, so a new one may start
VIEWS = ("a", "b", "c", "off")
VIEW_NAMES = {"a": "A: disk bar and boxes", "b": "B: ring chart and table", "c": "C: disk map and sizes in the menu",
              "off": "Off: the layout without space views"}
DEFAULT_VIEW = os.environ.get("SPACE_VIEW", "a").strip().lower()
if DEFAULT_VIEW not in VIEWS:
    DEFAULT_VIEW = "a"
try:
    MAX_AGE = max(60, int(os.environ.get("SPACE_MAX_AGE_MINUTES", "30")) * 60)
except ValueError:
    MAX_AGE = 30 * 60

# the sections in the order they're shown, with their colours (a colour-blind-checked set; orange stays the
# app's accent) and the page each one opens
SECTIONS = [
    ("library", "Library", "#338ced", "library_page"),
    ("repos", "Repos", "#00a888", "repos_page"),
    ("installers", "Installers", "#d28e05", "installers_page"),
    ("downloads", "Downloads", "#e24d8b", "downloads"),
    ("offline", "Offline kit", "#9887ef", "offline_page"),
]
OTHER_COLOUR = "#5d6e6a"
MIRROR_COLOUR = "#7fa39b"
LIB_NAMES = {"lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI", "mag": "Magnitude",
             "hf": "Hugging Face copies", "colibri": "Colibri test"}
OFFLINE_NAMES = [("kiwix", "Kiwix (offline Wikipedia and more)"), ("docker", "Docker images"),
                 ("ubuntu", "Ubuntu install media"), ("manual", "Saved by hand (Windows and more)"),
                 ("nvidia", "NVIDIA CUDA and cuDNN"), ("wheels", "Python packages"), ("vscode", "VS Code extensions")]

EARLY_AFTER = 5 * 60    # how soon numbers missing shared Ollama blob sizes are worked out again
_state = {"data": None, "running": False, "loaded": False, "started": 0.0, "mirror_good": None}
_lock = threading.Lock()


# ---------- the chosen view ----------
def _ui_path():
    return os.path.join(DATA_DIR, "ui.json")


def view():
    """The chosen space view: 'a', 'b', 'c' or 'off'."""
    try:
        with open(_ui_path(), encoding="utf-8") as f:
            v = json.load(f).get("space_view")
        return v if v in VIEWS else DEFAULT_VIEW
    except (OSError, ValueError, AttributeError):
        return DEFAULT_VIEW


def set_view(v):
    if v not in VIEWS:
        raise ValueError("unknown view")
    try:
        with open(_ui_path(), encoding="utf-8") as f:
            ui = json.load(f)
        if not isinstance(ui, dict):
            ui = {}
    except (OSError, ValueError):
        ui = {}
    ui["space_view"] = v
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ui-", suffix=".tmp", dir=DATA_DIR)    # own name: two saves never share it
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ui, f)
        os.replace(tmp, _ui_path())
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# ---------- the numbers ----------
def _n(n, word, plural=None):
    return f"{n} {word if n == 1 else (plural or word + 's')}"


class _Stopped(Exception):
    """The archive went away or everything was paused while the numbers were being worked out."""


def _ollama_blobs(lib, still_ok=None):
    """The size of each Ollama blob the listed models use, each blob once (models that share a base share its
    blobs). Reads the blobs' sizes (no contents) on the side thread; a blob that can't be read is None."""
    out = {}
    for r in (lib or {}).get("ollama") or []:
        for b in r.get("blobs") or []:
            if b in out:
                continue
            if still_ok and not still_ok():
                raise _Stopped()
            try:
                out[b] = os.stat(os.path.join(MODELS_ROOT, b)).st_size
            except (OSError, ValueError):
                out[b] = None       # tried: missing or unreadable (a half-copied model), so its listed size counts
    return out


def _ollama_size(rows, blob_sizes):
    """Ollama's real size: each shared blob once. A model with a blob not in blob_sizes (new since the last
    numbers) or one that couldn't be read counts at its listed size."""
    if not blob_sizes:
        return sum(r.get("size") or 0 for r in rows), False
    seen, total, shared = set(), 0, False
    for r in rows:
        bl = r.get("blobs") or []
        if not bl or any(blob_sizes.get(b) is None for b in bl):
            total += r.get("size") or 0
            continue
        for b in bl:
            if b in seen:
                shared = True
            else:
                seen.add(b)
                total += blob_sizes[b]
    return total, shared


def _library(lib, blob_sizes=None):
    if lib is None:
        return None
    parts = []
    made = 0
    for k, name in LIB_NAMES.items():
        rows = lib.get(k) or []
        size = sum(r.get("size") or 0 for r in rows)
        note = _n(len(rows), "model")
        if k == "ollama":
            size, shared = _ollama_size(rows, blob_sizes)
            if shared:
                note += ", shared parts counted once"
        if k == "lms":      # what Make GGUF made here is shown on its own line
            own = [r for r in rows if str(r.get("name", "")).lower().startswith("nas-converted/")]
            made = sum(r.get("size") or 0 for r in own)
            size -= made
            rows = [r for r in rows if r not in own]
            note = _n(len(rows), "model")
        if rows:
            parts.append({"label": name, "size": size, "note": note})
        if k == "lms" and made:
            parts.append({"label": "Made here (Make GGUF)", "size": made, "note": _n(len(own), "model")})
    n = sum(len(lib.get(k) or []) for k in LIB_NAMES)
    return {"size": sum(p["size"] for p in parts), "count": _n(n, "model"), "parts": parts,
            "shared_copies": _dedup_shared()}


def _dedup_shared():
    """True when Find duplicates has ever made copies share their space: those copies are counted at full
    size (a file's size, like Explorer shows), so the sections can add up to more than the disk uses."""
    try:
        d = runstate.load("duplicates")
        return bool(d.get("freed"))
    except Exception:
        return False


def _repos(still_ok=None):
    """Code, the releases Trim keeps, the older releases Trim would delete (beyond each repo's newest N, in
    Trim's own order) and the files each repo's filter leaves out of the releases it keeps: the same plan as
    the page's Trim release files, read-only."""
    import repos
    c = repos.load()
    items = repos.listing()["repos"]
    code = sum((r.get("size") or 0) for r in items if r.get("present"))
    rel = sum((r.get("release_size") or 0) for r in items)
    old_b = n_old = flt_b = n_flt = n_with = 0
    skipped = []
    for r in items:
        if not r.get("release_size"):
            continue
        if still_ok and not still_ok():
            raise _Stopped()
        base = repos.releases_dir(r["slug"])
        try:
            with open(os.path.join(base, "releases.json"), encoding="utf-8") as f:
                idx = json.load(f)
            n_with += sum(1 for e in idx.values() if isinstance(e, dict) and e.get("files"))
        except (OSError, ValueError, AttributeError):
            pass
        if not r.get("releases"):      # Releases off: Trim never touches it, so all of it counts as kept
            continue
        flt = r.get("release_filter") or ""
        try:        # read-only: the releases beyond the newest N, then what the filter leaves out of the rest
            old = repos._trim_plan(r["slug"], repos.files_kept(r, c), "")
            gone = {folder for folder, _ in old}
            filt = [(f, fs) for f, fs in repos._trim_plan(r["slug"], 0, flt) if f not in gone] if flt else []
        except Exception as e:      # e.g. a Trim deleting files while this reads them: say so, count it as kept
            traceback.print_exc()
            skipped.append(f"Repos: {r['slug']}: {e}"[:200])
            continue
        n_old += len(old)
        old_b += sum(sz for _, fs in old for _, sz in fs)
        n_flt += sum(1 for _, fs in filt for p, _ in fs if not p.endswith(".sha256"))   # as Trim's preview counts
        flt_b += sum(sz for _, fs in filt for _, sz in fs)
    kept = max(rel - old_b - flt_b, 0)      # rel is the size saved at the last check; the plan is read now
    n_present = sum(1 for r in items if r.get("present"))
    parts = [{"label": "Code (Git copies)", "size": code, "note": _n(n_present, "repo")},
             {"label": "Releases Trim keeps", "size": kept, "note": _n(max(n_with - n_old, 0), "release")},
             {"label": "Releases Trim would delete", "size": old_b, "note": _n(n_old, "release"), "older": True}]
    if n_flt:
        parts.append({"label": "Files the release filters leave out", "size": flt_b, "note": _n(n_flt, "file"),
                      "older": True})
    return {"size": code + kept + old_b + flt_b, "count": _n(len(items), "repo"), "parts": parts,
            "older": old_b + flt_b, "older_what": "Older releases and filtered-out files", "errors": skipped,
            "older_hint": '"Trim release files" on the page can free them.'}


def _installers():
    import installers
    items = installers.listing()
    newest = older = n_new = n_old = 0
    for it in items:
        for i, v in enumerate(it["versions"]):
            sz = sum(f["size"] for f in v["files"])
            if i == 0:
                newest += sz
                n_new += len(v["files"])
            else:
                older += sz
                n_old += len(v["files"])
    apps = sum(1 for it in items if it["versions"])
    parts = [{"label": "Newest versions", "size": newest, "note": _n(n_new, "file")},
             {"label": "Older versions", "size": older, "note": _n(n_old, "file"), "older": True}]
    return {"size": newest + older, "count": _n(apps, "app"), "parts": parts, "older": older,
            "older_hint": 'A lower "Keep newest" on the page can free some of them.'}


def _offline():
    import offline
    sm = offline.summary()
    sizes = sm["sizes"]
    parts = [{"label": label, "size": sizes.get(k, 0), "note": "" if sizes.get(k) else "nothing yet"}
             for k, label in OFFLINE_NAMES if k in sizes]
    n = sum(1 for p in parts if p["size"])
    return {"size": sum(p["size"] for p in parts), "count": f"{n} of {len(parts)} parts kept", "parts": parts}


def _downloads():
    import jobs
    from contextlib import closing
    with closing(jobs._db()) as con:
        r = con.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN size > 0 THEN MIN(done, size) ELSE done END), 0), COALESCE(SUM(MAX(size - done, 0)), 0) "
                        "FROM jobs WHERE status IN ('queued','running')").fetchone()
    n, done, left = int(r[0] or 0), int(r[1] or 0), int(r[2] or 0)
    parts = [{"label": "Part-downloaded files", "size": done, "note": f"{n} in the queue"}]
    return {"size": done, "count": _n(n, "file") + " in the queue", "parts": parts, "queued": left}


def _mirror_good():
    """The last Mirror run that reached the second NAS (kept in state/space-mirror.json)."""
    with _lock:
        good = _state.get("mirror_good")
    if good is None:
        good = runstate.load("space-mirror")
        with _lock:
            _state["mirror_good"] = good
    return good


def _mirror():
    """What the copy on the second NAS holds, from the last run's record. A finished run copied everything it
    planned (except what didn't fit), so its numbers are moved on from the plan made at its start; an
    unfinished one is shown as it was at its start (asof_start). A run that couldn't reach the second NAS
    plans nothing, so the last run that did is shown, with why the newest one didn't (failed)."""
    import mirror
    cfg = mirror.settings()
    if not cfg.get("target"):
        return None
    rec = runstate.load("mirror")
    failed = None
    if rec and not rec.get("items"):
        good = _mirror_good()
        if good.get("items") and good.get("target") in (None, cfg["target"]):
            failed = rec.get("error") or "it didn't finish"
            rec = good
    elif rec.get("items") and _mirror_good().get("at") != rec.get("at"):
        good = dict(rec, target=cfg["target"])
        with _lock:
            _state["mirror_good"] = good
        try:
            runstate.save("space-mirror", good)
        except Exception:
            traceback.print_exc()
    done = bool(rec.get("finished"))
    copied = rec.get("copied_bytes") or 0
    left_out = rec.get("left_out_bytes") or 0
    items = []
    for i in rec.get("items") or []:
        size, todo = i.get("bytes") or 0, i.get("todo_bytes") or 0
        items.append({"label": i.get("label") or str(i.get("item")), "size": size if done else max(size - todo, 0),
                      "todo": 0 if done else todo})
    free = rec.get("free")
    if done and free is not None:
        free = max(free - copied, 0)
    on_copy = sum(i["size"] for i in items)     # what was chosen; what didn't fit is in todo
    return {"target": cfg["target"], "at": rec.get("at"), "total": rec.get("total"), "free": free,
            "items": items, "size": on_copy, "todo": sum(i["todo"] for i in items) + (left_out if done else 0),
            "asof_start": not done and bool(rec.get("items")), "failed": failed,
            "failed_files": len(rec.get("failed") or []) if done else 0}


def compute(lib, still_ok=None):
    """The slow sections' numbers (reads the archive's folders): Repos, Installers, Offline kit and the
    Ollama blob sizes the Library needs. lib = the Library's last listing or None. still_ok() is asked
    before each section (and each repo); when it says no (archive gone, Pause everything) nothing is
    returned, so a half-read archive never replaces the last good numbers. The Library, Downloads and
    Mirror are read live (see live())."""
    out = {"sections": {}, "errors": []}
    try:
        out["ollama_blobs"] = _ollama_blobs(lib, still_ok)
    except _Stopped:
        return None
    except Exception as e:
        traceback.print_exc()
        out["errors"].append(f"Library: {e}"[:200])
    work = {"library": lambda: _library(lib, out.get("ollama_blobs")), "repos": lambda: _repos(still_ok),
            "installers": _installers, "downloads": _downloads, "offline": _offline}
    for key, name, colour, ep in SECTIONS:
        if still_ok and not still_ok():
            return None
        try:
            s = work[key]()
        except _Stopped:
            return None
        except Exception as e:      # one section failing never hides the others
            traceback.print_exc()
            out["errors"].append(f"{name}: {e}"[:200])
            s = None
        out["sections"][key] = s
        out["errors"] += (s or {}).pop("errors", None) or []
    if still_ok and not still_ok():
        return None
    out["at"] = time.time()     # when the numbers were finished, not started
    return out


def _sane(d):
    """True when saved numbers have the shape the views need."""
    try:
        if not isinstance(d.get("at"), (int, float)) or not isinstance(d.get("sections"), dict) or not d["sections"]:
            return False
        for s in d["sections"].values():
            if s is None:
                continue
            if not isinstance(s.get("size"), (int, float)) or not isinstance(s.get("parts", []), list):
                return False
            if any(not isinstance(p.get("size"), (int, float)) for p in s.get("parts", [])):
                return False
        return isinstance(d.get("ollama_blobs") or {}, dict)
    except (AttributeError, TypeError):
        return False


def _load():
    if not _state["loaded"]:
        _state["loaded"] = True
        d = runstate.load("space")
        if _sane(d):       # a damaged or hand-edited file is ignored (worked out again on the next page)
            _state["data"] = d


def refresh(lib_fn, force=False, still_ok=None):
    """Start working the numbers out again on a side thread when they're older than MAX_AGE (or force).
    lib_fn returns the Library's last listing (or None); still_ok (see compute) stops a run whose archive went
    away or was paused. Returns True when a refresh was started."""
    with _lock:
        _load()
        d = _state["data"]
        stuck = _state["running"] and time.time() - _state["started"] > STUCK_AFTER
        age = time.time() - (d or {}).get("at", 0)
        if age < 0:     # stamped in the future (clock changed): take it as old
            age = MAX_AGE
        if not force and d and age < MAX_AGE and not (age >= EARLY_AFTER and _blobs_missing(d, lib_fn)):
            return False
        if _state["running"] and not stuck:
            return False
        _state["running"] = True
        _state["started"] = t0 = time.time()

    def work():
        try:
            d = compute(lib_fn(), still_ok)
            if d is not None:
                with _lock:
                    _state["data"] = d
                runstate.save("space", d)
        except Exception:
            traceback.print_exc()
        finally:
            with _lock:
                if _state["started"] == t0:     # a run taken as stuck that ends late leaves the newer one alone
                    _state["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return True


def _blobs_missing(d, lib_fn):
    """True when the Library lists Ollama blobs the saved numbers have no size for (numbers from before the
    first listing, or new models since), so shared parts would be counted twice until the next refresh."""
    try:
        known = d.get("ollama_blobs") or {}
        return any(b not in known for r in ((lib_fn() or {}).get("ollama") or []) for b in r.get("blobs") or [])
    except Exception:
        return False


def get():
    """The last numbers (None before the first ones) and whether new ones are being worked out."""
    with _lock:
        _load()
        return _state["data"], _state["running"]


def live(lib, data=None):
    """The parts that are cheap to read (no archive access): the Library from its last listing (lib, or
    None; shared Ollama blobs sized from the saved numbers in data), Downloads from the queue database and
    the Mirror from its last run record. Used over the saved numbers, so these are always current."""
    out = {}
    if lib is not None:
        out["library"] = _library(lib, (data or {}).get("ollama_blobs"))
    try:
        out["downloads"] = _downloads()
    except Exception:
        traceback.print_exc()
    try:
        out["mirror"] = _mirror()
    except Exception:
        traceback.print_exc()
    return out


def summary(disk, data, fresh=None):
    """What the templates draw: the sections with numbers, colours and shares of the disk, plus 'other files'
    (used space this app doesn't account for) and free space. disk = {free, total} (may be 0 before the
    first read); fresh = live() numbers, used over the saved ones."""
    total, free = (disk or {}).get("total") or 0, (disk or {}).get("free") or 0
    secs = []
    for key, name, colour, ep in SECTIONS:
        s = (fresh or {}).get(key) or ((data or {}).get("sections") or {}).get(key)
        secs.append(dict(s or {}, key=key, name=name, colour=colour, ep=ep, known=s is not None,
                         size=(s or {}).get("size") or 0, parts=(s or {}).get("parts") or []))
    used = max(total - free, 0)
    known = sum(s["size"] for s in secs)
    other = max(used - known, 0)
    lib = next(s for s in secs if s["key"] == "library")
    queued = next((s.get("queued") or 0 for s in secs if s["key"] == "downloads"), 0)
    return {"total": total, "free": free, "used": used, "other": other, "queued": min(queued, free),
            "queued_all": queued, "sections": secs, "by": {s["key"]: s for s in secs},
            "mirror": (fresh or {}).get("mirror", (data or {}).get("mirror")), "at": (data or {}).get("at"),
            "over": bool(total) and known > used, "shared_copies": bool(lib.get("shared_copies")),
            "errors": (data or {}).get("errors") or [], "other_colour": OTHER_COLOUR, "mirror_colour": MIRROR_COLOUR}


def treemap(items, x=0.0, y=0.0, w=100.0, h=100.0):
    """Squarified treemap. items = [(key, size, ...)]; returns [(item, x, y, w, h)] in percent of the box."""
    items = sorted((i for i in items if i[1] > 0), key=lambda i: -i[1])
    total = float(sum(i[1] for i in items))
    out = []
    if not total:
        return out
    area_all = w * h
    x0, y0, x1, y1 = x, y, x + w, y + h

    def worst(row, side):
        s = sum(r[1] for r in row) / total * area_all
        return max(max(side * side * (r[1] / total * area_all) / (s * s), (s * s) / (side * side * (r[1] / total * area_all))) for r in row)
    rest = list(items)
    while rest:
        side = min(w, h) or 1e-9
        row = [rest.pop(0)]
        while rest and worst(row + [rest[0]], side) <= worst(row, side):
            row.append(rest.pop(0))
        rs = sum(r[1] for r in row) / total * area_all
        if w >= h:
            cw = rs / h if h else 0
            cy = y
            for r in row:
                ch = (r[1] / total * area_all) / cw if cw else 0
                out.append((r, x, cy, cw, ch))
                cy += ch
            x += cw
            w -= cw
        else:
            ch = rs / w if w else 0
            cx = x
            for r in row:
                cw = (r[1] / total * area_all) / ch if ch else 0
                out.append((r, cx, y, cw, ch))
                cx += cw
            y += ch
            h -= ch
    # float drift with very uneven sizes can push the last slivers past the box: keep every block inside it
    clamp = lambda v, lo, hi: min(max(v, lo), hi)     # noqa: E731
    return [(r, clamp(rx, x0, x1), clamp(ry, y0, y1), clamp(rx + rw, x0, x1) - clamp(rx, x0, x1),
             clamp(ry + rh, y0, y1) - clamp(ry, y0, y1)) for r, rx, ry, rw, rh in out]


def disk_map(sm):
    """Home's disk map (view C): sections split into their parts, other files and free space."""
    top = [(s["key"], s["size"], s) for s in sm["sections"] if s["size"]]
    top += [("other", sm["other"], None), ("free", sm["free"], None)]
    out = []
    for it, x, y, w, h in treemap(top):
        s = it[2]
        parts = [p for p in (s or {}).get("parts", []) if p["size"]]
        if s and len(parts) > 1 and w * h > 60:
            for (k, sz, p), px, py, pw, ph in treemap([(s["key"], p["size"], p) for p in parts], x, y, w, h):
                out.append({"kind": "part", "sec": s, "part": p, "size": sz, "x": px, "y": py, "w": pw, "h": ph})
        else:
            out.append({"kind": it[0] if s is None else "sec", "sec": s, "part": None, "size": it[1], "x": x, "y": y, "w": w, "h": h})
    return out


def part_map(sec):
    """One page's map of its own parts (view C)."""
    return [{"part": p, "i": i, "x": x, "y": y, "w": w, "h": h}
            for (i, sz, p), x, y, w, h in treemap([(i, p["size"], p) for i, p in enumerate(sec["parts"]) if p["size"]])]
