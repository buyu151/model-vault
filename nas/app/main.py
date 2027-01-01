"""AI Models NAS Sync - web app that runs on the NAS.
Downloads Hugging Face models straight into Local_AI_models and shows what the NAS holds."""
import hashlib
import hmac
import io
import ipaddress
import json
import os
import posixpath
import re
import shlex
import secrets
import threading
import shutil
import time
import traceback
import unicodedata
import zipfile
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urlsplit

import requests
from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for

import completeness
import dedup
import delcode
import export
import gguf
import hub
import installers
import integrity
import jobs
import library
import mirror
import nasload
import offline
import dockerpull
import origins
import pairing
import puller
import runstate
import quarantine
import recommend
import repos
import scanner
import servers
import space
import sends
import standalone
import storage
from version import VERSION

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PASSWORD = os.environ.get("APP_PASSWORD", "")
# Running on a PC or laptop through desktop/launcher.py instead of Docker on a NAS (see standalone.py)
STANDALONE = os.environ.get("STANDALONE", "") == "1"
SETUP_NEEDED = STANDALONE and os.environ.get("SETUP_NEEDED", "") == "1"
RESTART_CODE = 75       # the launcher starts the app again when it exits with this

COMFY_FOLDERS = ["checkpoints", "diffusion_models", "unet", "loras", "vae", "text_encoders", "clip",
                 "clip_vision", "controlnet", "upscale_models", "embeddings", "style_models", "ipadapter"]
COMFY_AUTO = "auto"   # each file goes to the ComfyUI folder named in its repo path


def comfy_folder_in(path):
    """The ComfyUI models folder named by a file's repo path, e.g. split_files/vae/ae.safetensors -> vae.
    Only folder parts count (not the file name); the last known folder wins. None if there is none."""
    found = None
    for part in path.split("/")[:-1]:
        if part.lower() in COMFY_FOLDERS:
            found = part.lower()
    return found


TARGETS = {
    "lms": "LM Studio (LM_Studio/models/owner/name)",
    "comfy": "ComfyUI (ComfyUI/models/<folder>)",
    "hf": "Hugging Face copy (HuggingFace/owner/name)",
    # quantised GGUFs to try with Colibri (https://justvugg.github.io/colibri/), kept apart from the archive
    "colibri": "Colibri test (Colibri_test/owner/name)",
}
COLIBRI_URL = "https://justvugg.github.io/colibri/"


def _secret_key():
    p = os.path.join(DATA_DIR, "secret.key")
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(p):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(p) as f:
        return f.read().strip()


app = Flask(__name__)
app.secret_key = _secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  # set COOKIE_SECURE=true once the app is only reached through HTTPS (see DEPLOY-NAS.md)
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes"))
storage.ensure()        # the first time: marks the archive folder, so an unplugged drive is recognised later


@app.template_filter("size")
def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


@app.template_filter("day")
def fmt_day(t):
    return datetime.fromtimestamp(t).strftime("%d/%m/%Y") if t else ""


@app.template_filter("timestamp")
def fmt_ts(t):
    return datetime.fromtimestamp(t).strftime("%d/%m %H:%M") if t else ""


def login_required(f):
    @wraps(f)
    def inner(*a, **kw):
        if PASSWORD and not session.get("ok"):
            if request.path.startswith("/api/"):
                abort(401)
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return inner


@app.before_request
def csrf():
    if request.method == "POST" and request.endpoint not in ("login", "api_pull_now", "api_pc_send_report", "api_join_smb", "api_join_register",
                                                          "api_join_helper", "api_pc_specs", "api_specs_report"):
        sent = request.form.get("csrf") or request.headers.get("X-CSRF")
        if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Form expired - reload the page and try again.")


@app.before_request
def local_only_host():
    """Only this computer (BIND_HOST 127.0.0.1): refuse other Host names, so a web page can't reach the app
    through DNS rebinding (a site whose name it points at 127.0.0.1). The NAS doesn't set BIND_HOST."""
    if os.environ.get("BIND_HOST") == "127.0.0.1":
        host = (request.host or "").lower()
        host = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
        if host not in ("localhost", "127.0.0.1", "::1"):
            abort(403)


@app.before_request
def first_run():
    """On a PC with no archive folder picked yet, every page leads to Settings."""
    if SETUP_NEEDED and request.endpoint not in ("setup_page", "static", "healthz", "login", "logout"):
        return redirect(url_for("setup_page"))


@app.context_processor
def inject():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "has_password": bool(PASSWORD), "standalone": STANDALONE,
            "setup_needed": SETUP_NEEDED, "app_version": VERSION, "archive": storage.status(), "scan": scanner.progress(), "navc": _nav_counts(),
            "sview": space.view(), "space_views": space.VIEW_NAMES, "space_ctx": _space_ctx, "space_nav": _space_nav}


def _space_ctx(key):
    """The space view's numbers for Home (key 'home') or one section's page. Never reads the archive while the
    page waits: the numbers are the last ones worked out, and a side thread works them out again when they're
    older than space.MAX_AGE (only when a page with a space view is opened)."""
    if _space_ok() and not nasload.busy_psi():      # a busy NAS (disks or memory) waits for the next page
        space.refresh(library.cached, still_ok=_space_ok)
    sm, running = _space_sm()
    view = space.view()
    smap = None
    if view == "c":
        if key == "home":
            smap = space.disk_map(sm)
        elif key in sm["by"] and sm["by"][key]["known"]:
            smap = space.part_map(sm["by"][key])
    return {"sm": sm, "running": running, "map": smap}


def _space_ok():
    return storage.ok() and not storage.is_paused()


def _space_sm():
    """The space summary for this request (worked out once, though view C uses it twice)."""
    if "space_sm" not in g:
        data, running = space.get()
        g.space_sm = (space.summary(_disk_cached(), data, space.live(library.cached(), data)), running)
    return g.space_sm


def _space_nav():
    """View C: each section's size in the menu, with its share of the disk (Mirror: of the second NAS)."""
    sm, _ = _space_sm()
    out = {s["key"]: (s["size"], 100 * s["size"] / sm["total"] if sm["total"] else 0, s["colour"])
           for s in sm["sections"] if s["known"] and s["size"]}
    m = sm["mirror"]
    if m and m.get("size"):
        out["mirror"] = (m["size"], 100 * m["size"] / m["total"] if m.get("total") else 0, sm["mirror_colour"])
    return out


@app.post("/space/view")
@login_required
def space_view():
    try:
        space.set_view(request.form.get("view", ""))
    except ValueError:
        abort(400)
    except OSError as e:
        flash(f"The space view couldn't be saved: {e}")
    return redirect(_local_next(request.form.get("next")))


@app.get("/api/space")
@login_required
def api_space():
    """Whether the space numbers are being worked out (the page then offers to show the new ones)."""
    data, running = space.get()
    return jsonify({"running": running, "at": (data or {}).get("at")})


@app.post("/space/refresh")
@login_required
def space_refresh():
    if storage.is_paused():
        flash("Everything is paused, so the sizes are worked out again once you resume.")
    elif not storage.ok():
        flash("The archive isn't connected, so the sizes can't be worked out now.")
    elif not space.refresh(library.cached, force=True, still_ok=_space_ok):
        flash("The sizes are already being worked out.")
    return redirect(_local_next(request.form.get("next")))


def _local_next(nxt):
    """Back to the page the form was on: only a path on this app (no scheme or host, no control characters,
    so no tab/newline trick turns it into //other.site)."""
    if not isinstance(nxt, str) or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return url_for("overview")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in nxt):      # a plain space is fine (a PC's name)
        return url_for("overview")
    u = urlsplit(nxt)
    if u.scheme or u.netloc or u.path.startswith("//"):
        return url_for("overview")
    return nxt


_disk_cache = {"at": 0.0, "val": {"free": 0, "total": 0}, "busy": False}


def _disk_cached():
    """Free space for the sidebar, at most a minute old. Read on a side thread so a stalled archive disk
    never holds up a page: until the first answer the box just shows nothing."""
    c = _disk_cache
    if time.time() - c["at"] > 60 and not c["busy"]:
        c["busy"] = True

        def work():
            try:
                c["val"] = disk()
                c["at"] = time.time()
            finally:
                c["busy"] = False
        threading.Thread(target=work, daemon=True).start()
    return c["val"]


def _nav_counts():
    """The small numbers in the sidebar and the activity pill in the top bar. Only cheap reads: the queue
    database, small settings files and the Library's last listing (never a walk of the archive)."""
    c = {"queue": 0, "models": 0, "pcs": 0, "servers": 0, "repos": 0, "flagged": 0, "gguf": 0, "now": "", "free": 0, "total": 0, "usedpct": 0}
    try:
        act = jobs.active()
        c["queue"] = sum(1 for j in act if j["status"] in ("queued", "running"))
        run = [j for j in act if j["status"] == "running"]
        if run and not jobs.paused():
            c["now"] = "Downloading " + run[0]["repo"].split("/")[-1] + (f" and {len(run) - 1} more" if len(run) > 1 else "")
        d = library.cached()
        if d:
            c["models"] = sum(len(v) for v in d.values())
        c["pcs"] = len(puller.load_cfg().get("pcs") or [])
        c["servers"] = len(servers.load())
        c["repos"] = len(repos.load().get("repos") or [])
        c["flagged"] = scanner.unapproved_count()
        if not STANDALONE:
            c["gguf"] = gguf.active_count()
        dk = _disk_cached()
        c["free"], c["total"] = dk["free"], dk["total"]
        c["usedpct"] = round(100 * (dk["total"] - dk["free"]) / dk["total"]) if dk["total"] else 0
    except Exception:
        traceback.print_exc()
    return c


_home_walk = {"started": False}
LIB_NAMES = {"lms": "LM Studio", "ollama": "Ollama", "comfy": "ComfyUI", "mag": "Magnitude", "hf": "Hugging Face copies", "colibri": "Colibri"}


@app.get("/")
@login_required
def overview():
    data = library.cached()
    if data is None and not _home_walk["started"]:      # first visit after a start: list the archive once,
        _home_walk["started"] = True                    # on a side thread; Home shows "Counting…" meanwhile

        def walk():
            try:
                library.scan(MODELS_ROOT)
            finally:
                _home_walk["started"] = False
        threading.Thread(target=walk, daemon=True).start()
    totals = {k: (len(v), sum(x["size"] for x in v)) for k, v in (data or {}).items() if v}
    ss = scanner.status()
    return render_template("home.html", totals=totals, counted=data is not None, names=LIB_NAMES,
                           disk=_disk_cached(),
                           pending=jobs.pending_bytes(), bymodel=jobs.by_model(), finished=jobs.finished_by_model()[:4],
                           pst=puller.status(), pcfg=puller.load_cfg(), mcfg=mirror.settings(), mlast=runstate.load("mirror"),
                           counts=ss.get("counts") or {}, flagged=ss.get("flagged") or [], scanned=ss.get("scanned") or 0,
                           paused=jobs.paused())


@app.get("/api/find")
@login_required
def api_find():
    """The top bar's search: models in the Library whose name has every word typed (from its last listing)."""
    words = [w for w in request.args.get("q", "").lower().split() if w]
    out = []
    if words:
        for k, rows in (library.cached() or {}).items():
            for m in rows:
                n = m["name"].lower()
                if all(w in n for w in words):
                    out.append({"name": m["name"], "app": LIB_NAMES.get(k, k), "tab": k, "size": fmt_size(m["size"])})
    return jsonify({"results": out[:8], "more": max(0, len(out) - 8)})


@app.route("/login", methods=["GET", "POST"])
def login():
    if not PASSWORD:
        return redirect(url_for("overview"))
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), PASSWORD):
            session["ok"] = True
            return redirect(_local_next(request.args.get("next") or "/"))
        time.sleep(1)
        flash("Wrong password.")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/healthz")
def healthz():
    """Health for Docker and the update commands. The X-App-Version header says which version is running,
    so an update can be checked with  curl -sI .../healthz  (the body stays "ok" for scripts that test it)."""
    body, code = _health()
    return body, code, {"X-App-Version": VERSION}


def _health():
    if SETUP_NEEDED:
        return "ok (waiting for setup)", 200
    if not STANDALONE:
        # NAS: report the last known state without touching the archive, so Docker's health check every
        # minute doesn't keep idle hard drives awake. Work starting and pages opening still check for real.
        return (_ok(), 200) if storage.cached() else ("archive not connected: " + storage.archive_reason(), 503)
    if not storage.connected():       # a pause is not a health problem
        return "archive not connected: " + storage.archive_reason(), 503
    ok = os.path.isdir(MODELS_ROOT) and os.access(MODELS_ROOT, os.W_OK)
    return (_ok(), 200) if ok else ("models folder not writable", 500)


def _ok():
    """ "ok", plus a warning that needs a person but isn't a health problem. No login is needed here, so it
    says only that the GitHub token needs attention; the Repos page has the details."""
    return "ok (warning: GitHub token needs attention, see the Repos page)" if repos.token_warning() else "ok"


PAUSE_FOR = {"1h": 3600, "3h": 3 * 3600, "8h": 8 * 3600}


@app.post("/pause")
@login_required
def pause_everything():
    """Pause everything: hold every download, pull, check and fetch until Resume everything (or a set time)."""
    how = request.form.get("for", "")
    if how in PAUSE_FOR:
        until = time.time() + PAUSE_FOR[how]
    elif how == "morning":          # tomorrow at 08:00, local time
        t = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
        until = (t if t > datetime.now() else t + timedelta(days=1)).timestamp()
    else:
        until = None
    storage.pause(until)         # the Paused banner on every page says the rest
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("downloads"))


@app.post("/resume")
@login_required
def resume_everything():
    storage.resume()
    flash("Resumed: downloads, pulls and checks carry on where they stopped.")
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("downloads"))


@app.post("/archive/adopt")
@login_required
def archive_adopt():
    """'This folder is my archive': mark it again (marker deleted, or an archive copied from elsewhere)."""
    try:
        storage.adopt()
        flash(f"{MODELS_ROOT} is the archive again. Paused work carries on by itself.")
    except storage.Offline as e:
        flash(str(e))
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("downloads"))


def disk():
    try:
        u = shutil.disk_usage(MODELS_ROOT)
        return {"free": u.free, "total": u.total}
    except OSError:
        return {"free": 0, "total": 0}


@app.get("/downloads")
@login_required
def downloads():
    return render_template("downloads.html", paused=jobs.paused(), targets=TARGETS, comfy=COMFY_FOLDERS, disk=disk(),
                           token=bool(hub.token()), dlog=jobs.LOG.lines(200))


GUIDE_PATHS = [os.environ.get("GUIDE_PATH", "/app/docs/SETUP-GUIDE.md"),
               os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs", "SETUP-GUIDE.md")]


def _guide_html():
    import markdown
    for p in GUIDE_PATHS:
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        md = markdown.Markdown(extensions=["tables", "fenced_code", "toc", "sane_lists"],
                               extension_configs={"toc": {"toc_depth": "2-3", "permalink": False}})
        html = md.convert(text)
        return html, md.toc
    return None, None


@app.get("/help")
@login_required
def help_page():
    guide, toc = _guide_html()
    return render_template("help.html", guide=guide, toc=toc, pull_token=bool(os.environ.get("PULL_TOKEN")))


@app.get("/api/search")
@login_required
def api_search():
    try:
        res = hub.search(request.args.get("q", ""), limit=20, gguf_only=request.args.get("gguf") == "1")
    except Exception as e:
        return jsonify(error=f"Couldn't reach Hugging Face: {e}", results=[]), 502
    return jsonify(results=res)


@app.post("/browse")
@login_required
def browse():
    rev = (request.form.get("revision") or "main").strip() or "main"
    try:
        repo = hub.parse_repo(request.form.get("repo"))
        files, _raw = hub.list_files(repo, rev)
    except hub.HubError as e:
        flash(str(e))
        return redirect(url_for("downloads"))
    except Exception as e:
        flash(f"Couldn't reach Hugging Face: {e}")
        return redirect(url_for("downloads"))
    srv = servers.load()
    grp = servers.groups([(f["path"], f["size"]) for f in files])
    for f in files:
        f["comfy"] = comfy_folder_in(f["path"])
        g = grp.get(f["path"])
        if g:      # which servers this file's quant (all its parts) or weights would run on
            f["fits"] = servers.summary([g], srv)
            f["fit_attr"] = servers.attr(f["fits"])
    try:
        rec = recommend.for_browse(files, srv)
    except Exception as e:          # a recommendation is a convenience: never block listing the files
        print(f"Recommended ticks for {repo} failed: {e}", flush=True)
        rec = {"run": set(), "archive": set(), "per_path": {}, "fallback": False, "run_why": "",
               "left_out": [], "master": "", "weights": set(), "gguf": False, "error": True}
    rec["specs"] = any(servers.has_specs(x) for x in srv)
    # A recommended file already at its destination is left unticked: ticking it again would re-check it, and
    # a file that changed upstream would then be downloaded over the archived copy. One listing per folder,
    # names compared case-folded and NFC-normalised (Windows / macOS in PC mode). When the archive isn't
    # connected, a path dest_for refuses, or a folder that can't be read: "couldn't check", not ticked either.
    seen = {}
    archive_ok = storage.connected()

    def _norm(name):
        return unicodedata.normalize("NFC", name).casefold()

    def on_nas(t, path):
        if not archive_ok:
            return None
        try:
            full = dest_for(t, repo, path, "")[1]
        except (OSError, ValueError, hub.HubError):
            return None
        d = os.path.dirname(full)
        if d not in seen:
            try:
                seen[d] = {_norm(n) for n in os.listdir(d)}
            except (FileNotFoundError, NotADirectoryError):
                seen[d] = set()
            except OSError:
                seen[d] = None
        return None if seen[d] is None else _norm(os.path.basename(full)) in seen[d]

    for f in files:
        # checked for both folders whenever either recommends the file, so a tick carried over by a Save to
        # change can be checked against the new folder too
        on = {t: on_nas(t, f["path"]) for t in ("lms", "hf")} \
            if f["path"] in rec["run"] or f["path"] in rec["archive"] else {}
        f["rec_arch"] = f["path"] in rec["archive"]
        # "lms" = already in the LM Studio folder, "lms?" = couldn't check: either way not ticked
        f["rec_on_nas"] = " ".join(t if v else t + "?" for t, v in on.items() if v is not False)
        f["rec_weight"] = f["path"] in rec["weights"]
        if f["path"] in rec["per_path"]:      # a size picked for servers ("s:GPU-SERVER s:DESKTOP"), or "~" when no specs
            names = rec["per_path"][f["path"]]
            f["rec_for"] = " ".join("s:" + n.replace(" ", "_") for n in names) or "~"
        elif f["path"] in rec["run"]:         # projector, README, imatrix: go with a size that is ticked
            f["rec_for"] = "*"
        else:
            f["rec_for"] = ""
    comfy_auto = any(f["comfy"] for f in files)
    if comfy_auto:
        target = "comfy"          # e.g. Comfy-Org repos: split_files/<diffusion_models|text_encoders|vae|loras>/...
    elif any(f["path"].lower().endswith(".gguf") for f in files):
        target = "lms"
    else:
        target = "hf"
    return render_template("browse.html", repo=repo, revision=rev, files=files, targets=TARGETS, colibri_url=COLIBRI_URL,
                           comfy=COMFY_FOLDERS, comfy_auto=comfy_auto, target=target, disk=disk(), servers=srv, rec=rec)


def dest_for(target, repo, path, comfy_folder):
    org, name = repo.split("/", 1)
    rel = hub.safe_rel(path)
    if target == "lms":
        base = os.path.join(MODELS_ROOT, "LM_Studio", "models", org, name)
        full = os.path.join(base, *rel.split("/"))
    elif target == "comfy":
        if comfy_folder == COMFY_AUTO:
            comfy_folder = comfy_folder_in(rel)
            if not comfy_folder:
                raise hub.HubError(f"{path} has no ComfyUI folder in its path. Untick it, or choose a folder.")
        if comfy_folder not in COMFY_FOLDERS:
            raise hub.HubError("Choose a ComfyUI folder.")
        base = os.path.join(MODELS_ROOT, "ComfyUI", "models", comfy_folder)
        full = os.path.join(base, rel.split("/")[-1])
    elif target == "hf":
        base = os.path.join(MODELS_ROOT, "HuggingFace", org, name)
        full = os.path.join(base, *rel.split("/"))
    elif target == "colibri":
        base = os.path.join(MODELS_ROOT, "Colibri_test", org, name)
        full = os.path.join(base, *rel.split("/"))
    else:
        raise hub.HubError("Unknown destination.")
    real_base = os.path.realpath(base)
    if os.path.commonpath([real_base, os.path.realpath(full)]) != real_base:
        raise hub.HubError(f"Unsafe file path: {path}")
    return base, full


@app.post("/queue")
@login_required
def queue():
    rev = (request.form.get("revision") or "main").strip() or "main"
    target = request.form.get("target", "")
    comfy_folder = request.form.get("comfy_folder", "")
    chosen = set(request.form.getlist("file"))
    stay = request.form.get("stay") == "1"     # "Add to queue": answer in JSON and let the page stay on this file list
    try:
        repo = hub.parse_repo(request.form.get("repo"))
        if not chosen:
            raise hub.HubError("Tick at least one file.")
        files, raw = hub.list_files(repo, rev)    # sizes and checksums come from Hugging Face, not the form
        picked = [f for f in files if f["path"] in chosen]
        skipped = []
        if target == "comfy" and comfy_folder == COMFY_AUTO:
            # README, scripts and the like have no ComfyUI folder: leave them out instead of failing
            skipped = [f["path"] for f in picked if not comfy_folder_in(f["path"])]
            picked = [f for f in picked if comfy_folder_in(f["path"])]
            if not picked:
                raise hub.HubError("None of the ticked files has a ComfyUI folder in its path. Choose a folder instead of Auto.")
        items, base = [], None
        for f in picked:
            base, full = dest_for(target, repo, f["path"], comfy_folder)
            items.append({"path": f["path"], "dest": full, "size": f["size"], "sha256": f["sha256"],
                          "git_oid": f.get("git_oid")})
        need = sum(f["size"] for f in picked) + jobs.pending_bytes()
        free = disk()["free"]
        if need > free:
            raise hub.HubError(f"Not enough free space on the NAS: needs {fmt_size(need)} "
                               f"(including the queue), {fmt_size(free)} free.")
    except hub.HubError as e:
        if stay:
            return jsonify(ok=False, error=str(e)), 400
        flash(str(e))
        return redirect(url_for("downloads"))
    batch = f"{repo}@{rev}"
    n = jobs.add(batch, repo, rev, items, target)
    library.invalidate()
    added_bytes = sum(it["size"] for it in items)
    msg = (f"Queued {n} file(s) from {repo}" + (f" ({fmt_size(added_bytes)})." if n == len(items) else ".")
           + ("" if n == len(items) else f" {len(items) - n} were already in the queue.")
           + (f" Left out (no ComfyUI folder in the path): {', '.join(skipped)}." if skipped else ""))
    if stay:
        return jsonify(ok=True, message=msg, added=n, queued_bytes=jobs.pending_bytes())
    flash(msg)
    return redirect(url_for("downloads"))


def _batch_done(rows):
    """Write LM Studio metadata only after the batch's files are on the NAS, and only if the
    file list still describes exactly the bytes that were downloaded."""
    first = rows[0]
    if first["target"] != "lms":
        return
    files, raw = hub.list_files(first["repo"], first["revision"])
    by_path = {f["path"]: f for f in files}
    for r in rows:
        f = by_path.get(r["path"])
        if not f or f["size"] != r["size"] or (f["sha256"] or None) != (r["sha256"] or None) \
                or (f.get("git_oid") or None) != (r.get("git_oid") or None):
            print(f"{first['batch']}: revision changed since download; HF_FILES.json not updated", flush=True)
            return
    base = first["dest"][: -len(first["path"])].rstrip("/\\")
    _write_metadata(base, first["repo"], first["revision"], raw)
    library.invalidate()


jobs.on_batch_done = _batch_done


def _write_metadata(base, repo, rev, raw):
    """Same files the PC backup engine writes, so its completeness check and model cards work."""
    os.makedirs(base, exist_ok=True)
    tmp = os.path.join(base, f".HF_FILES.json.{secrets.token_hex(4)}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f)
    os.replace(tmp, os.path.join(base, "HF_FILES.json"))
    card = os.path.join(base, "MODEL_CARD.md")
    if not os.path.exists(card):
        try:
            txt = hub.fetch_readme(repo, rev)
            if txt:
                with open(card, "w", encoding="utf-8") as f:
                    f.write(f"<!-- https://huggingface.co/{repo} (saved {time.strftime('%Y-%m-%d')}) -->\n" + txt)
        except Exception:
            pass


_last_rate = {"speed": 0.0, "at": 0.0}   # last non-zero total speed, so the ETA stays up while the next file starts
LAST_RATE_KEEP = 30 * 60                 # seconds a stale estimate is still shown


@app.get("/api/jobs")
@login_required
def api_jobs():
    js = jobs.listing()
    rate = sum(j["speed"] for j in js)
    now = time.time()
    if rate > 0:
        _last_rate.update(speed=rate, at=now)
    last = _last_rate["speed"] if now - _last_rate["at"] <= LAST_RATE_KEEP else 0
    models = jobs.by_model()
    left = sum(m["left"] for m in models)          # the whole queue, not only the rows shown
    return jsonify(jobs=js, disk=disk(), speed=rate, left=left, models=models, finished=jobs.finished_by_model(),
                   last_speed=last, parallel=jobs.parallel(),
                   paused=jobs.paused(), running=sum(j["status"] == "running" for j in js))


@app.post("/downloads/parallel")
@login_required
def downloads_parallel():
    try:
        n = jobs.set_parallel(request.form.get("n", "1"))
        flash(f"{n} file(s) now download at the same time.")
    except (ValueError, OSError) as e:
        flash(f"Couldn't change it: {e}")
    return redirect(url_for("downloads"))


@app.post("/downloads/pause")
@login_required
def downloads_pause():
    if request.form.get("action") == "resume":
        n, skipped = jobs.resume_all()
        flash("Downloads resumed" + (f", including {n} file(s) you had stopped." if n else ".")
              + (f" {skipped} stopped file(s) left stopped: a newer entry for the same file exists or it is queued, a "
                 "copy reached the archive after it was queued, or the archive drive isn't connected." if skipped else ""))
    else:
        n = jobs.pause_all()
        flash("All downloads paused" + (f": {n} stopped mid-file and will carry on from there" if n else "")
              + ". Nothing new starts until you press Resume all, even after a restart.")
    return redirect(url_for("downloads"))


def _downloads_tab():
    """Back to the Downloads tab the action was pressed on (Queue, Failed or Finished)."""
    tab = request.form.get("tab")
    return redirect(url_for("downloads") + ("#" + tab if tab in ("failed", "finished") else ""))


@app.post("/jobs/<int:job_id>/cancel")
@login_required
def job_cancel(job_id):
    jobs.cancel(job_id)
    return redirect(url_for("downloads"))


@app.post("/jobs/<int:job_id>/discard")
@login_required
def job_discard(job_id):
    state, freed = jobs.discard(job_id)
    if state == "removed":
        flash("Download cancelled and removed from the queue" + (
            "; its partial download was kept for another entry of the same file." if freed is None else
            f"; deleted {fmt_size(freed)} of partial download." if freed else "."))
    elif state == "stopping":
        flash("Cancelling: the download stops and its partial file is deleted in a few seconds (unless another entry "
              "of the same file still needs it).")
    elif state == "finished":
        flash("That file has finished downloading, so it was kept. Delete it from the NAS by hand if you don't want it.")
    return _downloads_tab()


@app.post("/jobs/<int:job_id>/retry")
@login_required
def job_retry(job_id):
    why = jobs.retry(job_id)
    if why == "newer":
        flash("Not retried: a newer entry for the same file exists or it is already queued again.")
    elif why == "there":
        flash("Not retried: a copy of this file reached the archive after it was queued, so it was kept. To replace "
              "it, queue the file again from the model's file list.")
    elif why == "offline":
        flash("Not retried: the archive drive isn't connected, so the archived copy can't be checked. Try again "
              "once it is back.")
    elif why == "gone":
        flash("Not retried: that entry is no longer failed or stopped.")
    return _downloads_tab()


@app.post("/jobs/retry-failed")
@login_required
def jobs_retry_failed():
    repo = (request.form.get("repo") or "").strip()
    res = jobs.retry_failed(repo or None)
    if res is None:
        flash("Nothing retried: the archive drive isn't connected, so the archived copies can't be checked. "
              "Try again once it is back.")
        return _downloads_tab()
    n, skipped = res
    msg = f"{n} failed file(s) back in the queue." if n else ("" if skipped else "Nothing failed to retry.")
    if skipped:
        msg += (f" {skipped} failed file(s) left as they are: a newer entry for the same file exists or it is queued, "
                "or a copy reached the archive after it was queued (queue the file again from the model's file list to "
                "replace it).")
    flash(msg.strip())
    return _downloads_tab()


@app.post("/jobs/clear")
@login_required
def jobs_clear():
    repo = (request.form.get("repo") or "").strip()
    jobs.clear_finished(repo or None)
    return redirect(url_for("downloads") + ("#finished" if request.form.get("tab") == "finished" else ""))


SAFETY_ROOTS = {"lms": "LM_Studio/models/", "mag": "Magnitude/models/", "hf": "HuggingFace/", "colibri": "Colibri_test/"}


def _model_safety(store, name, files=False):
    """Safety summary of one Library model, and with files=True also the files a per-model scan reads."""
    if store not in library.STORE_NAMES or not name or ".." in name.split("/"):
        return None, []
    m = next((x for x in library.scan(MODELS_ROOT).get(store, []) if x["name"] == name), None)
    if m is None:
        return None, []
    res = scanner.results()
    if store in SAFETY_ROOTS:
        prefix = SAFETY_ROOTS[store] + name
        return scanner.summarize(res, prefix=prefix), (scanner.files_under(prefix) if files else [])
    paths = (["ComfyUI/models/" + name] if store == "comfy"
             else (m.get("blobs") or []) + ([m["manifest"]] if m.get("manifest") else []))
    return scanner.summarize(res, paths=paths), paths


def _with_checks(data, safe=None):
    """A copy of the Library lists with each model's Checksum (verify) and Safety summaries added. Reads only
    the checksum and scan databases; the cached lists themselves are never changed."""
    results = integrity.by_path()
    folders = integrity.by_folder(results)
    safe = scanner.results() if safe is None else safe
    sfolders = scanner.by_folder(safe)
    roots = SAFETY_ROOTS
    out = {}
    for key, rows in data.items():
        out[key] = []
        for m in rows:
            m = dict(m)
            if key in roots:
                m["verify"] = integrity.summarize(results, folders, prefix=roots[key] + m["name"])
                m["safety"] = scanner.summarize(safe, sfolders, prefix=roots[key] + m["name"])
            elif key == "comfy":
                m["verify"] = integrity.summarize(results, paths=["ComfyUI/models/" + m["name"]])
                m["safety"] = scanner.summarize(safe, paths=["ComfyUI/models/" + m["name"]])
            elif key == "ollama":
                m["verify"] = integrity.summarize(results, paths=m.get("blobs") or [])
                m["safety"] = scanner.summarize(safe, paths=(m.get("blobs") or []) + ([m["manifest"]] if m.get("manifest") else []))
            out[key].append(m)
    return out


@app.get("/library")
@login_required
def library_page():
    if request.args.get("refresh"):
        library.invalidate()
    data = library.scan(MODELS_ROOT)
    totals = {k: sum(x["size"] for x in v) for k, v in data.items()}
    cc = completeness.status()
    queue_state(cc.get("findings"))
    vv = integrity.status()
    srv = servers.load()
    ss = scanner.status()
    safe = ss.pop("results")
    ss["vt"] = quarantine.results()
    ss["vt_status"] = quarantine.status()
    data = origins.annotate(_with_checks(data, safe))      # "From PC": which PC(s) each model came from
    for key, rows in data.items():       # which servers it runs on: the best of its quants / weights for each server
        for m in rows:
            vs = servers.variants(m.get("weights") or []) if key in SAFETY_ROOTS else [("", m["size"])]
            m["fits"] = servers.summary(vs, srv)
            m["fit_attr"] = servers.attr(m["fits"])
    inventory = os.path.exists(os.path.join(MODELS_ROOT, "inventory.csv"))    # only written by the old PowerShell PC app
    return render_template("library.html", data=data, totals=totals, disk=disk(), dd=dedup.status(), cc=cc, vv=vv, servers=srv,
                           inventory=inventory, ss=ss, ss_progress=scanner.progress(),
                           quick_mb=scanner.CLAMAV_QUICK // (1024 * 1024))


EXPORT_MAX_AGE = 600      # Download CSV reuses the Library's lists up to 10 minutes old instead of walking again


@app.get("/library/export.csv")
@login_required
def library_export():
    """Every model, GitHub repo and kept installer as one CSV file, for a record outside the app."""
    safe = scanner.results()
    data = origins.annotate(_with_checks(library.scan(MODELS_ROOT, max_age=EXPORT_MAX_AGE), safe))
    return Response(export.csv_bytes(data, safe), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{export.filename()}"',
                             "Cache-Control": "no-store"})


@app.get("/library/delete")
@login_required
def library_delete_preview():
    store, name = request.args.get("store", ""), request.args.get("name", "")
    try:
        plan = library.delete_plan(MODELS_ROOT, store, name)
    except library.DeleteError as e:
        return jsonify(ok=False, message=str(e))
    code = delcode.issue(("model", store, plan["name"]))
    msg = (f"Delete {library.STORE_NAMES[store]} model {plan['name']} from the NAS for good?\n\n"
           f"{len(plan['files'])} file(s), {fmt_size(plan['bytes'])}."
           + (f" {plan['kept']} blob(s) that other Ollama models also use are kept." if plan["kept"] else "")
           + (("\n\n" + (origins.delete_note(store, plan["name"])
                           or "If a PC still has this model, the next pull from that PC copies it back: delete it on "
                              "the PC too.")) if store in library.FROM_PCS else "")
           + f"\n\nThis can't be undone. To delete it, type this code: {code}")
    return jsonify(ok=True, message=msg, code_len=len(code))


@app.post("/library/delete")
@login_required
def library_delete():
    store, name = request.form.get("store", ""), request.form.get("name", "")
    back = redirect(url_for("library_page") + "#tab-" + (store if store in library.STORE_NAMES else "lms"))
    try:
        plan = library.delete_plan(MODELS_ROOT, store, name)
    except library.DeleteError as e:
        flash(f"Not deleted: {e}")
        return back
    if not delcode.take(("model", store, plan["name"]), request.form.get("code")):
        flash(f"Not deleted: the code didn't match (or it was more than 5 minutes old). {plan['name']} is still on "
              "the NAS; press Delete again for a new code.")
        return back
    why = _delete_blocked(plan)
    if why:
        flash(f"Not deleted: {why}")
        return back
    where = origins.summary(origins.lookup().get((store, plan["name"].lower()))) if store in library.FROM_PCS else None
    n, freed = library.delete(MODELS_ROOT, plan)
    integrity.forget(plan["files"])
    dedup.forget(plan["files"])
    scanner.forget(plan["files"])
    quarantine.forget(plan["files"])
    completeness.forget(plan["files"])
    integrity.LOG.add(f"Deleted {library.STORE_NAMES[store]} model {plan['name']} from the NAS on request "
                      f"({n} file(s), {fmt_size(freed)}); its checksum records were dropped"
                      + (f". Came from {', '.join(where['came'])}" if where and where["came"] else "")
                      + (f"; still on {', '.join(where['still'])} at the last pull" if where and where["still"] else ""))
    flash(f"Deleted {plan['name']} from the NAS: {n} file(s), {fmt_size(freed)} freed."
          + (f" It is still on {', '.join(where['still'])}: delete it there too, or the next pull copies it back."
             if where and where["still"] else ""))
    return back


def _delete_blocked(plan):
    """Why a model can't be deleted right now, or None."""
    if plan["store"] in library.FROM_PCS and puller.status()["running"]:
        return "a pull from the PCs is running. Delete when it has finished."
    if integrity.running():
        return "a checksum check is running and may be reading this model. Stop it (Checksums tab) or wait."
    if dedup.running():
        return "the duplicates check is running. Wait for it to finish."
    files = set(plan["files"])
    dirs = [d + os.sep for d in plan["dirs"]]
    for j in jobs.unfinished():
        if (j["dest"] in files or any(j["dest"].startswith(d) for d in dirs)):
            return (f"{j['repo']} still has files in the download queue for this folder (queued, downloading, "
                    "failed or stopped). Cancel them on Downloads first, or they would download it again.")
    return None


@app.get("/servers")
@login_required
def servers_page():
    items = servers.load()
    code = pairing.normalize(request.args.get("code", ""))
    rep = None
    rec = pairing.check(code, request.remote_addr or "") if code else None
    if rec and rec.get("via") == "specs":
        u = _nas_url()
        rep = {"code": code, "server": rec["server"], "expires": rec["expires"],
               "win": f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm {u}/specs/{code}/report.ps1 | iex"',
               "linux": f"curl -fsS {u}/specs/{code}/report.sh | bash"}
    return render_template("servers.html", items=items, seeded=not os.path.exists(servers.PATH), error=servers.error(),
                           offers=servers.offers, age=servers.report_age_days, stale=servers.STALE_DAYS, reporter=rep)


@app.post("/servers/use-reported")
@login_required
def servers_use_reported():
    name = request.form.get("name", "")
    flash(f"{name} now uses the specs it reported." if servers.use_reported(name) else f"{name} has no report to use.")
    return redirect(url_for("servers_page"))


@app.post("/servers/reporter")
@login_required
def servers_reporter():
    """A one-off "Report this machine's specs" for a machine that doesn't back up to the NAS (no PC helper)."""
    name = (request.form.get("name") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", name):
        flash("Give the machine a name for the Servers page (letters, numbers, spaces, . _ -).")
        return redirect(url_for("servers_page"))
    code, _exp = pairing.new_code(via="specs", server=name)
    return redirect(url_for("servers_page", code=code) + "#reporter")


def _specs_rec(code):
    who = request.remote_addr or ""
    rec = None if pairing.locked_out(who) else pairing.check(code, who)
    return rec if rec and rec.get("via") == "specs" and not rec.get("used") else None


def _spec_block(path, start, end):
    """The self-contained "machine specs" block of a PC script, so the one-off reporter runs the same code."""
    with open(path, encoding="utf-8-sig") as f:
        text = f.read().replace("\r\n", "\n")
    a, b = text.index(start), text.index(end)
    return text[a:b + len(end)]


@app.get("/specs/<code>/<name>")
def specs_script(code, name):
    rec = _specs_rec(code)
    if not rec:
        return Response("This code has expired or was already used. Make a new one on the NAS app's Servers page "
                        "(Report a machine's specs).\n", status=404, mimetype="text/plain")
    code = pairing.normalize(code)
    try:
        if name == "report.ps1":
            block = _spec_block(os.path.join(PC_SCRIPTS_DIR, "Get-Models-From-NAS.ps1"), "# >>> machine specs", "# <<< machine specs")
            body = render_template("report_specs.ps1", nas=_ps_quote(_nas_url()), code=_ps_quote(code),
                                   server=_ps_quote(rec["server"]), block=block)
            return Response(body.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"), mimetype="text/plain")
        if name == "report.sh":
            block = _spec_block(os.path.join(PC_SCRIPTS_DIR, "linux", "nas-fetch.sh"), "# >>> machine specs", "# <<< machine specs")
            body = render_template("report_specs.sh", nas=shlex.quote(_nas_url()), code=shlex.quote(code),
                                   server=shlex.quote(rec["server"]), block=block)
            return Response(body, mimetype="text/plain")
    except (OSError, ValueError):
        return Response(f"The PC scripts are not on the NAS (PC_SCRIPTS_DIR={PC_SCRIPTS_DIR}).\n", status=500,
                        mimetype="text/plain")
    if name in ("Report this machine's specs.cmd", "report-specs.cmd"):
        u = _nas_url()
        body = ("@echo off\r\necho Sending this machine's specs to the NAS app (Servers page)...\r\n"
                f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm {u}/specs/{code}/report.ps1 | iex"\r\npause\r\n')
        return Response(body.encode("ascii"), mimetype="application/octet-stream",
                        headers={"Content-Disposition": 'attachment; filename="Report this machine\'s specs.cmd"'})
    abort(404)


SPECS_MAX_BODY = 64 * 1024      # a machine's specs are well under 2 KB


def _small_json(limit):
    """(the request's JSON object, None) reading at most `limit` bytes, also without a Content-Length;
    (None, error response) if it is bigger (413) or isn't a JSON object (400)."""
    if (request.content_length or 0) > limit:
        return None, (jsonify(error="too much data"), 413)
    raw = request.stream.read(limit + 1)
    if len(raw) > limit:
        return None, (jsonify(error="too much data"), 413)
    try:
        body = json.loads(raw.decode("utf-8-sig") or "{}")
    except (ValueError, UnicodeDecodeError):
        body = None
    if not isinstance(body, dict):
        return None, (jsonify(error="not a JSON object"), 400)
    return body, None


@app.post("/api/specs/<code>")
def api_specs_report(code):
    """From the one-off reporter: this machine's specs for the Servers page. Uses the code up."""
    rec = _specs_rec(code)
    if not rec:
        return jsonify(error="This code has expired or was already used. Make a new one on the Servers page."), 404
    body, bad = _small_json(SPECS_MAX_BODY)
    if bad:
        return bad
    try:
        result = servers.report(rec["server"], body, by="reporter")
    except (ValueError, TypeError) as e:
        return jsonify(error=f"The specs didn't make sense: {e}"), 400
    pairing.use_up(code)
    word = {"added": "added to", "updated": "updated on", "same": "already up to date on"}[result]
    return jsonify(result=result, message=f"{rec['server']} {word} the NAS app's Servers page.")


@app.post("/servers/save")
@login_required
def servers_save():
    try:
        s = servers.upsert(request.form.get("old_name") or None, request.form)
        flash(f"Saved {s['name']}.")
    except ValueError as e:
        flash(f"Not saved: {e}")
    return redirect(url_for("servers_page"))


@app.post("/servers/delete")
@login_required
def servers_delete():
    servers.delete(request.form.get("name", ""))
    flash(f"Removed {request.form.get('name', '')} from the list.")
    return redirect(url_for("servers_page"))


@app.post("/library/verify")
@login_required
def library_verify():
    action = request.form.get("action")
    if action == "stop":
        integrity.stop()
        flash("Stopping the checksum check after the current file. The next check carries on from there.")
    elif integrity.start(due_only=action == "due"):
        flash("Checking checksums. This reads every file again and can take hours for terabytes; "
              "you can leave the page.")
    else:
        flash("A checksum check is already running.")
    return redirect(url_for("library_page") + "#verify")


@app.post("/library/verify/settings")
@login_required
def library_verify_settings():
    try:
        integrity.save_settings(auto=request.form.get("auto") == "1", days=request.form.get("days", "30"),
                                at=request.form.get("at", "10:00"))
        flash("Saved the checksum check schedule.")
    except (ValueError, TypeError) as e:
        flash(f"Not saved: {e}")
    return redirect(url_for("library_page") + "#verify")


@app.post("/library/verify/redownload")
@login_required
def library_verify_redownload():
    rel = request.form.get("path", "")
    p = integrity.problem(rel)
    if not p or not p.get("repo") or not p.get("hf_path") or p.get("kind") not in ("sha256", "git"):
        flash("That file has no Hugging Face source to download it from again.")
        return redirect(url_for("library_page") + "#verify")
    full = os.path.realpath(os.path.join(MODELS_ROOT, *rel.split("/")))
    if not full.startswith(os.path.realpath(MODELS_ROOT) + os.sep):
        abort(400)
    try:
        files, _raw = hub.list_files(p["repo"], p["revision"] or "main")
    except Exception as e:
        flash(f"Couldn't reach Hugging Face: {e}")
        return redirect(url_for("library_page") + "#verify")
    f = next((x for x in files if x["path"] == p["hf_path"]), None)
    if not f or (f["sha256"] or f.get("git_oid")) != p["expect"]:
        flash(f"{p['hf_path']} on Hugging Face is no longer the file that was downloaded, so it wasn't queued.")
        return redirect(url_for("library_page") + "#verify")
    if jobs.busy(full):
        flash(f"{p['hf_path']} is already in the download queue.")
        return redirect(url_for("library_page") + "#verify")
    # the damaged file may already be gone (deleted by hand): then there is nothing to set aside
    aside, prev = integrity.set_aside(rel) if os.path.exists(full) else (None, {})
    # fresh: download from Hugging Face, never reuse a copy on the NAS (it may share the same damaged data)
    n = jobs.add(f"verify-{int(time.time())}", p["repo"], p["revision"] or "main",
                 [{"path": f["path"], "dest": full, "size": f["size"], "sha256": f["sha256"],
                   "git_oid": f.get("git_oid"), "fresh": True}], p.get("target") or "hf")
    if not n:
        if aside:
            integrity.put_back(rel, aside, prev)
        flash(f"{p['hf_path']} couldn't be queued (it is already in the queue), so the file was left as it was.")
        return redirect(url_for("library_page") + "#verify")
    library.invalidate()
    flash(f"Queued {p['hf_path']} again." + (f" The damaged copy is kept as {os.path.basename(aside)}: "
          "delete it by hand once the new copy shows Verified." if aside else ""))
    return redirect(url_for("library_page") + "#verify")


@app.post("/library/verify/dismiss")
@login_required
def library_verify_dismiss():
    rel = request.form.get("path", "")
    if integrity.dismiss(rel):
        flash(f"Dismissed {rel}.")
    else:
        flash("That file is still on the NAS, so its finding stays until it is fixed.")
    return redirect(url_for("library_page") + "#verify")


@app.get("/api/verify")
@login_required
def api_verify():
    s = integrity.status()
    return jsonify(running=s["running"], done=s["done"], todo=s["todo"], bytes_done=s["bytes_done"],
                   bytes_todo=s["bytes_todo"], current=s["current"], busy=s.get("busy") if s["running"] else None)


@app.post("/library/scan")
@login_required
def library_scan():
    action = request.form.get("action")
    if action != "stop":
        scanner.release()           # a scan started here lets the automatic deep scan follow it again
    if action == "stop":
        scanner.stop()
        flash("Stopping the safety scan after the current file. Nothing starts by itself again until you start a "
              "scan or the daily scan runs; the next scan carries on from there.")
    elif scanner.start(full=action == "all"):
        flash("Scanning for malware and booby-trapped model files. Model files are only read at the start (their "
              "header and code part), so this is far quicker than a checksum check; you can leave the page.")
    else:
        flash("A safety scan is already running." if scanner.running() else f"Not started: {storage.reason()}")
    return redirect(url_for("library_page") + "#safety")


@app.post("/library/scan/model")
@login_required
def library_scan_model():
    """Scan one model now (the Scan button on a Library row). Answers JSON so the page doesn't jump."""
    store, name = request.form.get("store", ""), request.form.get("name", "")
    summary, paths = _model_safety(store, name, files=True)
    if summary is None:
        return jsonify(ok=False, message="That model isn't in the Library any more.")
    if store in SAFETY_ROOTS:
        try:
            scanner.prune_missing(SAFETY_ROOTS[store] + name)     # files deleted since the last scan
        except storage.Offline:
            return jsonify(ok=False, message=f"Not started: {storage.reason()}")
    r = scanner.scan_paths(paths)
    msg = {"started": f"Scanning {len(paths)} file(s)...",
           "queued": "Queued: starts when the current scan ends.",
           "empty": "No files to scan.",
           "offline": f"Not started: {storage.reason()}"}[r]
    return jsonify(ok=r in ("started", "queued"), state=r, message=msg, files=len(paths))


@app.get("/api/scan/model")
@login_required
def api_scan_model():
    summary, _ = _model_safety(request.args.get("store", ""), request.args.get("name", ""))
    return jsonify(progress=scanner.progress(), safety=summary)


@app.post("/library/scan/settings")
@login_required
def library_scan_settings():
    try:
        scanner.save_settings(auto=request.form.get("auto") == "1", days=request.form.get("days", "30"),
                              at=request.form.get("at", "11:00"))
        flash("Saved the safety scan schedule.")
    except (ValueError, TypeError) as e:
        flash(f"Not saved: {e}")
    return redirect(url_for("library_page") + "#safety")


@app.post("/library/scan/approve")
@login_required
def library_scan_approve():
    rels, on = [r for r in request.form.getlist("path") if r], request.form.get("on") != "0"
    done = [r for r in rels if scanner.approve(r, on)]
    if len(rels) > 1 and done:              # "Approve all" on a model's helper scripts
        flash(f"Approved {len(done)} of {len(rels)} files. If a file or its findings change, it is flagged again."
              if on else f"Took back the approval of {len(done)} files.")
    elif done:
        rel = done[0]
        flash(f"Approved {rel}: Send to PC can copy it again. If the file or its findings change, it is "
              "flagged again." if on else f"Took back the approval of {rel}.")
    else:
        flash("That file hasn't been scanned (or is no longer on the NAS), so there is nothing to approve.")
    return redirect(url_for("library_page") + "#safety")


@app.post("/library/scan/virustotal")
@login_required
def library_scan_virustotal():
    """Save or remove the VirusTotal API key, or look one quarantined file up again now."""
    action = request.form.get("action")
    if action == "clear":
        quarantine.clear_key()
        flash("Removed the saved VirusTotal API key." + (" The one in .env is used again." if quarantine.key() else ""))
    elif action == "check":
        rel = request.form.get("path", "")
        if not quarantine.key():
            flash("Add a VirusTotal API key first (under the list of flagged files).")
        elif rel in scanner.results():
            quarantine.check_now(rel)
            flash(f"Looking {rel} up on VirusTotal. Reload the page in a minute for the answer.")
    else:
        try:
            quarantine.save_key(request.form.get("key"))
            flash("Saved the VirusTotal API key. Quarantined files are looked up within a few minutes (only their "
                  "SHA-256 is sent; files are never uploaded).")
        except ValueError as e:
            flash(f"Not saved: {e}")
    return redirect(url_for("library_page") + "#safety")


@app.get("/library/scan/dispose")
@login_required
def library_scan_dispose_preview():
    rel = request.args.get("path", "")
    try:
        plan = quarantine.dispose_plan(rel)
    except quarantine.DisposeError as e:
        return jsonify(ok=False, message=f"Can't dispose of it: {e}")
    code = delcode.issue(("dispose", rel))
    vt = quarantine.results().get(rel) or {}
    seen = (f"\n\nVirusTotal: {vt['malicious']} of {vt['engines']} engines flag it." if vt.get("state") == "found" else "")
    msg = (f"Safely dispose of {rel} ({fmt_size(plan['size'])})?\n\nIt is deleted from the NAS for good, straight "
           "away (not into the recycle bin) and without being opened."
           + (" Its .sha256 file goes too." if plan["extra"] else "")
           + " The installers and Repos checks won't download this exact file again." + seen
           + "\n\nIf it came from a PC, delete it there too, or the next pull copies it back."
           + f"\n\nThis can't be undone. To dispose of it, type this code: {code}")
    return jsonify(ok=True, message=msg, code_len=len(code))


@app.post("/library/scan/dispose")
@login_required
def library_scan_dispose():
    rel = request.form.get("path", "")
    back = redirect(url_for("library_page") + "#safety")
    try:
        plan = quarantine.dispose_plan(rel)
    except quarantine.DisposeError as e:
        flash(f"Not disposed of: {e}")
        return back
    if not delcode.take(("dispose", rel), request.form.get("code")):
        flash(f"Not disposed of: the code didn't match (or it was more than 5 minutes old). {rel} is still on the "
              "NAS; press Safely dispose again for a new code.")
        return back
    full = os.path.join(MODELS_ROOT, *rel.split("/"))
    if any(j["dest"] == full for j in jobs.unfinished()):
        flash("Not disposed of: this file is still in the download queue. Cancel it on Downloads first, or it "
              "would download again.")
        return back
    try:
        quarantine.dispose(plan)
    except OSError as e:
        flash(f"Not disposed of: {e.strerror or e}")
        return back
    files = [full] + [os.path.join(MODELS_ROOT, *x.split("/")) for x in plan["extra"]]
    integrity.forget(files)
    dedup.forget(files)
    scanner.forget(files)
    completeness.forget(files)
    library.invalidate()
    flash(f"Disposed of {rel}: deleted from the NAS for good ({fmt_size(plan['size'])}).")
    return back


@app.get("/api/scan")
@login_required
def api_scan():
    p = scanner.progress()
    if request.args.get("counts"):            # the Safety tab's boxes, kept live while a scan runs
        c = scanner.counts()
        p.update(scanned=c["scanned"], last=fmt_ts(c["last"]) if c["last"] else None)
    return jsonify(p)


@app.post("/library/complete")
@login_required
def library_complete():
    if completeness.start(online=True):
        flash("Checking that every model has all its files...")
    else:
        flash("A completeness check is already running.")
    return redirect(url_for("library_page") + "#complete")


@app.get("/api/complete")
@login_required
def api_complete():
    s = completeness.status()
    return jsonify(running=s["running"], done=s["done"], todo=s["todo"])


def _fix_items(fix):
    for part in fix.get("parts") or [fix]:
        for it in part["items"]:
            yield part["repo"], it


def queue_state(findings):
    """Mark each finding's files that are already in the download queue (from any page: Downloads,
    Add to queue or here). A file matches a job with the same place on the NAS, or the same repo and
    file name. Sets f["inq"] = {files, of, done, size, running, failed} and f["todo"] = files still to queue."""
    act = jobs.active()
    by_dest = {j["dest"]: j for j in act}
    by_name = {(j["repo"], os.path.basename(j["path"]).lower()): j for j in act}
    for f in findings or []:
        if not f.get("fix"):
            continue
        hits, todo, todo_bytes = [], 0, 0
        for repo, it in _fix_items(f["fix"]):
            full = os.path.join(MODELS_ROOT, *it["dest"].split("/"))
            j = by_dest.get(full) or by_name.get((repo, os.path.basename(it["path"]).lower()))
            if j:
                hits.append(j)
            else:
                todo += 1
                todo_bytes += it["size"]
        f["inq"] = {"files": len(hits), "of": len(hits) + todo, "size": sum(j["size"] for j in hits),
                    "done": sum(j["done"] for j in hits), "running": any(j["status"] == "running" for j in hits),
                    "failed": sum(j["status"] == "failed" for j in hits)} if hits else None
        f["todo"], f["todo_bytes"] = todo, todo_bytes
    return findings


def _without_queued(fix):
    """The fix minus files already in the download queue."""
    act = jobs.active()
    dests = {j["dest"] for j in act}
    names = {(j["repo"], os.path.basename(j["path"]).lower()) for j in act}
    parts = []
    for part in fix.get("parts") or [fix]:
        items = [it for it in part["items"] if os.path.join(MODELS_ROOT, *it["dest"].split("/")) not in dests
                 and (part["repo"], os.path.basename(it["path"]).lower()) not in names]
        if items:
            parts.append(dict(part, items=items))
    if not parts:
        return None
    return parts[0] if len(parts) == 1 and not fix.get("parts") else dict(fix, parts=parts)


def queue_fix(fix):
    """Queue the files a completeness finding suggests. Each item names its own place on the NAS
    (next to the model it completes); it must stay inside the models folder."""
    parts = fix.get("parts") or [fix]
    root = os.path.realpath(MODELS_ROOT)
    plans = []
    for part in parts:
        items = []
        for it in part["items"]:
            rel = hub.safe_rel(it["dest"])
            full = os.path.join(MODELS_ROOT, *rel.split("/"))
            if os.path.commonpath([root, os.path.realpath(full)]) != root:
                raise hub.HubError(f"Unsafe file path: {it['dest']}")
            items.append({"path": it["path"], "dest": full, "size": it["size"], "sha256": it["sha256"],
                          "git_oid": it.get("git_oid")})
        plans.append((part["repo"], part.get("revision") or "main", items))
    need = sum(i["size"] for _r, _v, items in plans for i in items) + jobs.pending_bytes()
    if need > disk()["free"]:
        raise hub.HubError(f"Not enough free space on the NAS: needs {fmt_size(need)} (including the queue).")
    n = 0
    for repo, rev, items in plans:
        n += jobs.add(f"complete:{repo}@{rev}", repo, rev, items, "fix")
    return n


@app.post("/library/complete/queue")
@login_required
def library_complete_queue():
    which = request.form.get("id", "")
    s = completeness.status()
    if which == "all":
        picked = [f for f in s.get("findings") or [] if f.get("fix") and not f["fix"].get("guessed")]
    else:
        f = completeness.finding(int(which)) if which.isdigit() else None
        picked = [f] if f and f.get("fix") else []
    picked = completeness.current(picked)       # never recreate a model that was deleted since the check
    if not picked:
        flash("Nothing to queue. Run the check again.")
        return redirect(url_for("library_page") + "#complete")
    fixes = [x for x in (_without_queued(f["fix"]) for f in picked) if x]
    if not fixes:
        flash("Those files are already in the download queue.")
        return redirect(url_for("library_page") + "#complete")
    try:
        n = sum(queue_fix(x) for x in fixes)
    except hub.HubError as e:
        flash(str(e))
        return redirect(url_for("library_page") + "#complete")
    for f in picked:
        f["queued"] = True
    flash(f"Queued {n} missing file(s) for {len(picked)} model(s). They download on the Downloads page.")
    return redirect(url_for("library_page") + "#complete")


@app.post("/library/duplicates")
@login_required
def library_duplicates():
    share = request.form.get("action") == "share"
    if share and not dedup.reflink_supported():
        flash("This volume can't store shared copies (needs Btrfs). Delete the copy you don't need by hand.")
    elif dedup.start(do_share=share):
        flash("Sharing duplicate copies..." if share else "Checking for duplicates...")
    else:
        flash("A duplicate check is already running.")
    return redirect(url_for("library_page") + "#duplicates")


@app.get("/api/duplicates")
@login_required
def api_duplicates():
    s = dedup.status()
    return jsonify(running=s["running"], phase=s["phase"], done=s["done"], todo=s["todo"])


# ---------- PCs: the NAS pulls from their shared model folders ----------
def _clean_name(n):
    n = (n or "").strip().upper()
    if not n or not all(c.isalnum() or c in "-_" for c in n) or len(n) > 40:
        raise ValueError("PC name: letters, digits, - and _ only (e.g. GPU-PC).")
    return n


def _clean_src(p):
    p = (p or "").strip()
    if not p:
        return ""
    if p.startswith("\\\\"):
        if ".." in p.split("\\"):
            raise ValueError("Invalid share path.")
        try:
            puller.check_smb_host(p.lstrip("\\").split("\\")[0])
        except PermissionError as e:
            raise ValueError(str(e))
        return p.rstrip("\\")
    if os.path.isabs(p) and ".." not in re.split(r"[\\/]", p):     # also C:\... when running on Windows
        try:
            puller.check_local_source(p)
        except PermissionError as e:
            raise ValueError(str(e))
        return p if len(p) <= 3 else p.rstrip("/\\")
    raise ValueError(f"Use a share path like \\\\192.168.1.20\\ai-lmstudio-models (got {p}).")


SHARE_NAMES = {"lms": "ai-lmstudio-models", "ollama": "ai-ollama-models", "comfy": "ai-comfyui-models",
               "mag": "ai-magnitude-models"}


@app.get("/pcs")
@login_required
def pcs():
    cfg = puller.load_cfg()
    return render_template("pcs.html", cfg=cfg, st=puller.status(), stores=puller.STORES,
                           smb_user=os.environ.get("SMB_USERNAME", ""), share_names=SHARE_NAMES,
                           seen={p["name"]: sends.last_seen(p["name"]) for p in cfg["pcs"]},
                           this_pc_name=standalone.pc_name() if STANDALONE else "",
                           this_pc=STANDALONE and any(p["name"] == standalone.pc_name() for p in cfg["pcs"]),
                           pair=_pair_info(),
                           pair_ready=bool(os.environ.get("SMB_USERNAME") and os.environ.get("SMB_PASSWORD")))


def _pair_info():
    """The newest setup code still waiting, for the PCs page's Add a PC card."""
    act = pairing.active(via="command")
    if not act:
        return None
    code, until, pc, for_pc = act[0]
    url = _nas_url()
    return {"code": code, "until": until, "pc": pc, "for_pc": for_pc, "command": _setup_command(code), "url": url,
            "local_only": _local_only_url(url)}


@app.post("/pcs/save")
@login_required
def pcs_save():
    try:
        old = request.form.get("old_name", "")
        name = _clean_name(request.form.get("name"))
        pc = {"name": name, "enabled": request.form.get("enabled") == "on",
              "sources": {k: _clean_src(request.form.get(f"src_{k}")) for k in puller.STORES}}
        if not any(pc["sources"].values()):
            raise ValueError("Give at least one shared folder.")
        with puller.edit_cfg() as cfg:
            if old != name and any(p["name"] == name for p in cfg["pcs"]):
                raise ValueError(f"{name} is already in the list.")
            others = [p for p in cfg["pcs"] if p["name"] not in (old, name)]
            cfg["pcs"] = sorted(others + [pc], key=lambda p: p["name"])
        if old and old != name:
            origins.rename_pc(old, name)        # "From PC" follows the new name
        flash(f"Saved {name}.")
    except ValueError as e:
        flash(str(e))
    return redirect(url_for("pcs"))


@app.post("/pcs/delete")
@login_required
def pcs_delete():
    name = request.form.get("name", "")
    with puller.edit_cfg() as cfg:
        cfg["pcs"] = [p for p in cfg["pcs"] if p["name"] != name]
    flash(f"Removed {name} from the list. Its models stay on the NAS.")
    return redirect(url_for("pcs"))


@app.post("/pcs/schedule")
@login_required
def pcs_schedule():
    try:
        t = puller.normalize_time(request.form.get("daily_time"))
    except ValueError:
        flash("Time must look like 21:00.")
        return redirect(url_for("pcs"))
    with puller.edit_cfg() as cfg:
        cfg["daily_time"] = t
        cfg["enabled"] = request.form.get("enabled") == "on"
    flash("Schedule saved.")
    return redirect(url_for("pcs"))


@app.post("/pcs/pull")
@login_required
def pcs_pull():
    name = request.form.get("name")
    if puller.status()["running"]:
        flash("A pull is already running.")
    elif not storage.ok(max_age=0):
        flash("Not started: " + storage.reason())
    else:
        puller.run_async([name] if name else None)
        library.invalidate()
        flash(f"Pull started from {name or 'all PCs'}.")
    return redirect(url_for("pcs"))


PULL_TOKEN = (os.environ.get("PULL_TOKEN") or "").strip()


def _token_ok():
    sent = request.headers.get("Authorization", "")
    return bool(PULL_TOKEN) and sent.startswith("Bearer ") and hmac.compare_digest(sent[7:].strip(), PULL_TOKEN)


@app.route("/api/pull-now", methods=["GET", "POST"])
def api_pull_now():
    """For scripts on a PC ("back up this PC now"): POST starts a pull of one PC, GET reports on it.
    Needs PULL_TOKEN from .env as a Bearer token; no cookies, so no CSRF."""
    if not PULL_TOKEN:
        return jsonify(error="PULL_TOKEN is not set in the NAS app's .env"), 404
    if not _token_ok():
        return jsonify(error="wrong token"), 401
    name = (request.values.get("pc") or (request.get_json(silent=True) or {}).get("pc") or "").strip().upper()
    if not any(p["name"] == name for p in puller.load_cfg()["pcs"]):
        return jsonify(error=f"{name or '(no name)'} is not on the NAS app's PCs page"), 404
    st = puller.status()
    if request.method == "POST":
        if st["running"]:
            return jsonify(started=False, running=st["running"], error="a pull is already running"), 409
        puller.run_async([name])
        library.invalidate()
        return jsonify(started=True, pc=name), 202
    mine = [l for l in st["log"] if f"[{name}]" in l]
    return jsonify(running=st["running"], last=(st["last"] or {}).get(name), log=mine[-40:])


@app.post("/pcs/stop")
@login_required
def pcs_stop():
    puller.stop()
    flash("Stopping after the current read. Unfinished files resume next time.")
    return redirect(url_for("pcs"))


# ---------- one-command "Add a PC" (pairing.py) ----------
# The PC scripts served to a PC that is being set up: the repo folder (mounted read-only into the
# container, see compose.nas.yaml) or, on a PC/laptop, this checkout.
PC_SCRIPTS_DIR = os.environ.get("PC_SCRIPTS_DIR") or (
    "/app/repo" if os.path.isdir("/app/repo") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
PC_SCRIPTS = ("Share-Models-For-NAS.ps1", "Get-Models-From-NAS.ps1")


def _nas_url():
    """This app's address as the browser reached it, for the PC to call back. Only plain host[:port]."""
    host = (request.host or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?|\[[0-9A-Fa-f:]+\](:\d{1,5})?", host):
        host = "localhost"
    return f"{request.scheme if request.scheme in ('http', 'https') else 'http'}://{host}"


def _local_only_url(url):
    h = url.split("://", 1)[1].rsplit(":", 1)[0].strip("[]").lower()
    return h in ("localhost", "127.0.0.1", "::1")


def _setup_command(code):
    return f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm {_nas_url()}/join/{code} | iex"'


@app.post("/pcs/pair")
@login_required
def pcs_pair():
    if not (os.environ.get("SMB_USERNAME") and os.environ.get("SMB_PASSWORD")):
        flash("Set SMB_USERNAME and SMB_PASSWORD first" + (" in Settings." if STANDALONE else " in the app's .env (see DEPLOY-NAS.md)."))
        return redirect(url_for("pcs"))
    for_pc = (request.form.get("for_pc") or "").strip().upper() or None
    if for_pc and not any(p["name"] == for_pc for p in puller.load_cfg()["pcs"]):
        abort(404)
    pairing.new_code(for_pc)
    return redirect(url_for("pcs") + "#add")


def _join_error(msg, status=404):
    return jsonify(error=msg), status


def _join_rec(code):
    who = request.remote_addr or ""
    if pairing.locked_out(who):
        return None, _join_error("Too many wrong setup codes; wait a minute and try again.", 429)
    rec = pairing.check(code, who)
    if not rec or rec.get("via") == "specs":        # a specs code only reports specs: it can't set up a PC
        return None, _join_error("This setup code has expired or was already used. "
                                 "Make a new one on the PCs page (Add a PC).")
    return rec, None


def _ps_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


@app.get("/join/<code>")
def join_script(code):
    """What the one-line setup command runs (irm ... | iex): fetch the two PC scripts, then run them
    with the code. An expired code gets a script that only says so."""
    rec, bad = _join_rec(code)
    if bad:
        body = f"Write-Host {_ps_quote(bad[0].get_json()['error'])} -ForegroundColor Red\n"
    else:
        body = render_template("join.ps1", nas=_ps_quote(_nas_url()), code=_ps_quote(pairing.normalize(code)))
    return Response(body, mimetype="text/plain", headers={"Cache-Control": "no-store"})


@app.get("/join/<code>/files/<name>")
def join_file(code, name):
    rec, bad = _join_rec(code)
    if bad:
        return bad
    if name not in PC_SCRIPTS:
        abort(404)
    p = os.path.join(PC_SCRIPTS_DIR, name)
    if not os.path.isfile(p):
        return _join_error(f"{name} is not on the NAS (PC_SCRIPTS_DIR={PC_SCRIPTS_DIR}).", 500)
    return send_file(p, mimetype="text/plain", as_attachment=False, max_age=0)


# ---------- PC helper download (PCs page): the same setup, without a command line ----------
PC_HELPER_LINUX = ("share-models-for-nas.sh", "nas-fetch.sh")


def _cmd_file(lines):
    """A double-click .cmd file (CRLF, ASCII) that runs one of the PowerShell scripts next to it."""
    body = ["@echo off", "setlocal", 'cd /d "%~dp0"'] + lines + ["echo.", "pause"]
    return ("\r\n".join(body) + "\r\n").encode("ascii")


def _ps_call(script, args=""):
    return (r'"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass '
            rf'-File "%~dp0scripts\{script}"' + (f" {args}" if args else ""))


@app.post("/pcs/helper")
@login_required
def pcs_helper_zip():
    """The PC helper as a .zip: double-click files that set a PC up (shares + Send to PC helper),
    with a fresh one-time setup code inside when the SMB account is set, and by-hand files otherwise."""
    url = _nas_url()
    if _local_only_url(url):
        flash(f"This page was opened as {url}, which other computers can't reach. Open it with this "
              "computer's network address" + (" (and allow other computers in Settings)" if STANDALONE else "")
              + ", then download the PC helper again.")
        return redirect(url_for("pcs") + "#add")
    for_pc = (request.form.get("for_pc") or "").strip().upper() or None
    if for_pc and not any(p["name"] == for_pc for p in puller.load_cfg()["pcs"]):
        abort(404)
    missing = [n for n in PC_SCRIPTS if not os.path.isfile(os.path.join(PC_SCRIPTS_DIR, n))]
    if missing:
        flash(f"{', '.join(missing)} is not on the NAS (PC_SCRIPTS_DIR={PC_SCRIPTS_DIR}), so the PC helper can't be made.")
        return redirect(url_for("pcs") + "#add")
    auto = bool(os.environ.get("SMB_USERNAME") and os.environ.get("SMB_PASSWORD"))
    code = until = None
    if auto:
        code, until = pairing.new_code(for_pc, via="download")
    host = urlsplit(url).hostname or ""
    readme = render_template("pc_helper_readme.txt", url=url, host=host, auto=auto, code=code, until=until,
                             for_pc=for_pc, standalone=STANDALONE, smb_user=os.environ.get("SMB_USERNAME") or "nasbackup")
    top = "PC helper - " + (for_pc or "AI Models NAS Sync")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        def put(name, data):
            z.writestr(f"{top}/{name}", data)
        put("READ ME FIRST.txt", readme.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig"))
        if auto:
            put("Set up this PC (automatic).cmd", _cmd_file([_ps_call("Set-Up-This-PC.ps1")]))
            put("scripts/Set-Up-This-PC.ps1", render_template("join.ps1", nas=_ps_quote(url), code=_ps_quote(code), local=True))
        put("Share model folders (by hand).cmd", _cmd_file([_ps_call("Share-Models-For-NAS.ps1", f'-NasUrl "{url}"')]))
        put("Install Send to PC helper (by hand).cmd", _cmd_file([_ps_call("Get-Models-From-NAS.ps1", f'-Install -NasUrl "{url}"')]))
        put("Undo - stop sharing model folders.cmd", _cmd_file([_ps_call("Share-Models-For-NAS.ps1", "-Remove")]))
        put("Undo - remove Send to PC helper.cmd", _cmd_file([_ps_call("Get-Models-From-NAS.ps1", "-Uninstall")]))
        for n in PC_SCRIPTS:
            with open(os.path.join(PC_SCRIPTS_DIR, n), "rb") as f:
                put(f"scripts/{n}", f.read())
        for n in PC_HELPER_LINUX:
            p = os.path.join(PC_SCRIPTS_DIR, "linux", n)
            if os.path.isfile(p):
                info = zipfile.ZipInfo(f"{top}/Ubuntu/{n}", time.localtime()[:6])
                info.external_attr = 0o100755 << 16          # executable once unzipped on Ubuntu
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(p, "rb") as f:
                    z.writestr(info, f.read())
    buf.seek(0)
    name = "pc-helper" + (f"-{re.sub(r'[^A-Za-z0-9_-]', '', for_pc)}" if for_pc else "") + ".zip"
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=name, max_age=0)


@app.post("/api/join/<code>/smb")
def api_join_smb(code):
    """For Share-Models-For-NAS.ps1 -PairCode: the account the NAS signs in to the PC's shares with."""
    rec, bad = _join_rec(code)
    if bad:
        return bad
    user, pw = os.environ.get("SMB_USERNAME", ""), os.environ.get("SMB_PASSWORD", "")
    if not (user and pw):
        return _join_error("SMB_USERNAME / SMB_PASSWORD are not set on the NAS app.", 409)
    if not all(ch.isalnum() or ch in "._-" for ch in user) or len(user) > 20:
        return _join_error("SMB_USERNAME must be a plain Windows account name (letters, digits, . _ -; up to 20).", 409)
    return jsonify(username=user, password=pw)


@app.post("/api/join/<code>/register")
def api_join_register(code):
    """For Share-Models-For-NAS.ps1 -PairCode: add (or update) this PC with its new shares and start a pull.
    Only the app's own share names on the PC's private LAN address are accepted, never other paths."""
    rec, bad = _join_rec(code)
    if bad:
        return bad
    d = request.get_json(silent=True) or {}
    try:
        name = rec.get("for_pc") or _clean_name(d.get("name"))      # a code made for one PC keeps that PC's name
        address = str(d.get("address") or "").strip()
        try:
            ipaddress.IPv4Address(address)
            puller.check_smb_host(address)
        except (ValueError, PermissionError) as e:
            raise ValueError(f"The PC's address {address or '(none)'} can't be used: {e}")
        shares = set(d.get("shares") or [])
        sources = {k: f"\\\\{address}\\{share}" for k, share in SHARE_NAMES.items() if share in shares}
        if not sources:
            raise ValueError("No model folders were shared on the PC.")
    except ValueError as e:
        return _join_error(str(e), 400)
    with puller.edit_cfg() as cfg:
        pc = next((p for p in cfg["pcs"] if p["name"] == name), None)
        if pc and rec.get("for_pc") != name:
            # a plain code only adds a new PC; it never changes one already on the list (Set up again does)
            return _join_error(f"{name} is already on the NAS PCs page. To set it up again, press Set up again "
                               f"on {name}'s card there and use that command.", 409)
        if pc:
            pc.setdefault("sources", {}).update(sources)
            was = "updated"
        else:
            pc = {"name": name, "enabled": True, "sources": sources}
            cfg["pcs"] = sorted(cfg["pcs"] + [pc], key=lambda p: p["name"])
            was = "added"
        pc["track_address"] = True
        pc["address"] = address
    pairing.set_pc(code, name)
    puller._log(f"[{name}] {was} by the one-command setup ({address}: " + ", ".join(puller.STORES[k][0] for k in sources) + ")")
    started = False
    if not puller.status()["running"] and storage.ok(max_age=0):
        puller.run_async([name])
        library.invalidate()
        started = True
    if not PULL_TOKEN:
        pairing.use_up(code)
    return jsonify(ok=True, pc=name, added=was == "added", pull_started=started, helper=bool(PULL_TOKEN))


@app.post("/api/join/<code>/helper")
def api_join_helper(code):
    """For Get-Models-From-NAS.ps1 -Install -PairCode: the PC name and PULL_TOKEN. Uses the code up."""
    rec, bad = _join_rec(code)
    if bad:
        return bad
    if not PULL_TOKEN:
        return _join_error("PULL_TOKEN is not set on the NAS app, so the Send to PC helper can't be installed.", 409)
    if not rec.get("pc"):
        return _join_error("Share this PC's folders first (the setup command does both).", 409)
    # this PC's own secret: only a helper that has it can move this PC's share paths to a new address
    # (PULL_TOKEN is the same on every PC). The NAS keeps only its hash; a new setup replaces it.
    pc_secret = secrets.token_urlsafe(32)
    with puller.edit_cfg() as cfg:
        pc = next((p for p in cfg["pcs"] if p["name"] == rec["pc"]), None)
        if not pc:
            return _join_error(f"{rec['pc']} was removed from the PCs page meanwhile.", 409)
        pc["helper_hash"] = hashlib.sha256(pc_secret.encode()).hexdigest()
    pairing.use_up(code)
    return jsonify(pc=rec["pc"], token=PULL_TOKEN, pc_secret=pc_secret)


def _pc_secret_ok(name):
    """The helper sent this PC's own secret (from its setup command)."""
    sent = request.headers.get("X-PC-Secret", "").strip()
    if not sent:
        return False
    want = next((p.get("helper_hash") or "" for p in puller.load_cfg()["pcs"] if p["name"] == name), "")
    return bool(want) and hmac.compare_digest(hashlib.sha256(sent.encode()).hexdigest(), want)


@app.get("/log.txt")
@login_required
def log_txt():
    """Everything useful for diagnosing a problem, as plain text (no passwords or tokens)."""
    st = puller.status()
    cfg = puller.load_cfg()
    d = disk()
    out = [f"AI Models NAS Sync v{VERSION} diagnostic log, {datetime.now():%Y-%m-%d %H:%M:%S}",
           f"Models folder {MODELS_ROOT}: {fmt_size(d['free'])} free of {fmt_size(d['total'])}",
           f"Hugging Face token set: {'yes' if hub.token() else 'no'}; SMB user set: {'yes' if os.environ.get('SMB_USERNAME') else 'no'}",
           f"Daily pull: {'on' if cfg['enabled'] else 'off'} at {cfg['daily_time']}; last scheduled run {cfg['last_auto'] or 'never'}",
           f"Pull running now: {st['running'] or 'no'}", "", "== PCs =="]
    for pc in cfg["pcs"]:
        last = (st["last"] or {}).get(pc["name"]) or {}
        when = datetime.fromtimestamp(last["at"]).strftime("%Y-%m-%d %H:%M") if last.get("at") else "never"
        out.append(f"{pc['name']} ({'in' if pc.get('enabled', True) else 'not in'} daily pull), last pull {when}: {last.get('result', '-')}")
        for k, v in (pc.get("sources") or {}).items():
            if v:
                out.append(f"    {k}: {v}")
    out += ["", "== Hugging Face downloads (newest 100) =="]
    for j in jobs.listing(100):
        line = f"#{j['id']} {j['status']:9} {j['repo']}@{j['revision']} {j['path']} -> {j['target']} ({fmt_size(j['size'])})"
        if j.get("error"):
            line += f"  ERROR: {j['error']}"
        out.append(line)
    dd = dedup.status()
    out += ["", "== Duplicates ==",
            f"Shared copies supported (reflink): {'yes' if dd['supported'] else 'no'}; last check "
            + (datetime.fromtimestamp(dd['at']).strftime('%Y-%m-%d %H:%M') if dd['at'] else 'never')
            + f"; {len(dd['extra'])} group(s), {fmt_size(dd['wasted'])} stored more than once; "
            f"{len(dd['shared'])} already shared (no extra space)"]
    for g in (dd["extra"] + dd["shared"])[:50]:
        out.append(f"{fmt_size(g['size'])} sha256 {g['sha'][:16]}: " + ", ".join(
            p["path"] + (" (shared)" if p["shared"] else "") for p in g["paths"]))
    if dd["error"]:
        out.append(f"Last error: {dd['error']}")
    rc = repos.load()
    out += ["", "== GitHub repositories ==",
            f"Scheduled check: {'every ' + str(rc['every_hours']) + ' h' if rc['auto'] else 'off'}; last "
            + (datetime.fromtimestamp(rc['last_auto']).strftime('%Y-%m-%d %H:%M') if rc['last_auto'] else 'never')]
    for r in rc["repos"]:
        out.append(f"{r['slug']} ({'kept up to date' if r.get('enabled', True) else 'not updated'}"
                   + (", LFS" if r.get("lfs") else "") + (", releases" if r.get("releases") else "")
                   + f"): {r.get('result', '-')}"
                   + (f", checked {datetime.fromtimestamp(r['checked']):%Y-%m-%d %H:%M}" if r.get("checked") else ""))
    # Copy log is pasted into an AI chat: short tails. Download log is a file: the full kept logs.
    full = bool(request.args.get("download"))
    small, big = (512 * 1024, 2 * 1024 * 1024) if full else (64 * 1024, 256 * 1024)
    out += ["", "== Repos log ==", repos.LOG.text(small).rstrip()]
    out += ["", "== Downloads log ==", jobs.LOG.text(small).rstrip()]
    out += ["", "== Checksums log ==", integrity.LOG.text(small).rstrip()]
    out += ["", "== Safety scan log ==", f"ClamAV: {scanner.clam_version() or ('not reachable at ' + scanner.CLAMAV if scanner.CLAMAV else 'not set up')}",
            scanner.LOG.text(small).rstrip()]
    out += ["", "== Installers log ==", installers.LOG.text(small).rstrip()]
    out += ["", "== Pull log ==", puller.log_text(big).rstrip()]
    text = "\n".join(out) + "\n"
    headers = {}
    if request.args.get("download"):
        headers["Content-Disposition"] = f"attachment; filename=ai-models-nas-sync-log-{datetime.now():%Y%m%d-%H%M}.txt"
    return Response(text, mimetype="text/plain; charset=utf-8", headers=headers)


@app.get("/api/pull")
@login_required
def api_pull():
    return jsonify(puller.status())


jobs.start()
# ---------- send models from the NAS to a PC (the PC's helper fetches them; the NAS never writes to a PC) ----------
def _pc_or_404(name):
    name = (name or "").strip().upper()
    if not any(p["name"] == name for p in puller.load_cfg()["pcs"]):
        abort(404)
    return name


@app.get("/pcs/<name>/send")
@login_required
def send_page(name):
    name = _pc_or_404(name)
    cat = sends.catalog()
    # how well each model runs on this PC, from its entry on the Servers page (same estimate as Fits on)
    srv = servers.find(servers.load(), name)
    if servers.has_specs(srv):
        for k, rows in cat.items():
            for m in rows:
                vs = servers.variants(m.get("weights") or []) if k in sends.FOLDERS else [("", m["size"])]
                m["fit"] = servers.summary(vs, [srv]).get(srv["name"]) if vs else None
                m["nvar"] = len(vs)
    counts = {k: sum(1 for m in rows if (m.get("fit") or {}).get("rank") == 3 and not m.get("incomplete")
                     and not m["fit"].get("aux")) for k, rows in cat.items()}
    safe = scanner.results()
    for rows in cat.values():           # quarantined files can't be sent until they are approved
        for m in rows:
            m["blocked"] = scanner.blocked(m.get("srcs") or [], safe)
    return render_template("send.html", pc=name, cat=cat, kinds=sends.KINDS, items=sends.listing(name),
                           seen=sends.last_seen(name), token_set=bool(PULL_TOKEN), srv=srv,
                           specs=servers.has_specs(srv), best=counts)


@app.post("/pcs/<name>/send")
@login_required
def send_add(name):
    name = _pc_or_404(name)
    n, errors = 0, []
    safe = scanner.results()
    for v in request.form.getlist("m"):
        kind, _, key = v.partition("|")
        if kind not in sends.KINDS:
            continue
        bad = scanner.blocked([f["src"] for f in sends.files_for(kind, key)], safe)
        if bad:
            errors.append(f"{key} wasn't sent: the safety scan quarantined {bad[0]}" + (f" and {len(bad) - 1} more"
                          if len(bad) > 1 else "") + ". Review it on Library > Safety (Approve, or Delete).")
            continue
        try:
            if sends.add(name, kind, key):
                n += 1
        except ValueError as e:
            errors.append(str(e))
    flash(f"{n} model(s) will be sent to {name}." + (" " + " ".join(errors) if errors else "")
          + ("" if sends.last_seen(name) else f" {name}'s helper hasn't checked in yet: install it on the PC (Help > Send models to a PC)."))
    return redirect(url_for("send_page", name=name))


@app.post("/pcs/<name>/send/<int:sid>/<action>")
@login_required
def send_action(name, sid, action):
    name = _pc_or_404(name)
    if action == "cancel":
        sends.cancel(name, sid)
    elif action == "retry":
        sends.retry(name, sid)
    return redirect(url_for("send_page", name=name))


@app.post("/pcs/<name>/send/clear")
@login_required
def send_clear(name):
    sends.clear(_pc_or_404(name))
    return redirect(url_for("send_page", name=name))


@app.get("/api/pcs/<name>/sends")
@login_required
def api_send_status(name):
    name = _pc_or_404(name)
    return jsonify(seen=sends.last_seen(name), items=[{k: s[k] for k in ("id", "kind", "name", "total", "done", "status", "message")}
                                                     for s in sends.listing(name)])


def _helper_auth():
    if not PULL_TOKEN:
        return jsonify(error="PULL_TOKEN is not set in the NAS app's .env"), 404
    if not _token_ok():
        return jsonify(error="wrong token"), 401
    return None


@app.get("/api/pc/<name>/sends")
def api_pc_sends(name):
    """For the helper on a PC: the models waiting to be fetched, with each file's place in the PC's store."""
    bad = _helper_auth()
    if bad:
        return bad
    name = _pc_or_404(name)
    addr = request.headers.get("X-PC-Address", "").strip()
    if addr and _pc_secret_ok(name):            # only this PC's own helper, not any holder of PULL_TOKEN
        puller.update_address(name, addr)       # writes nothing unless the PC's address really changed
    if not storage.ok():        # paused, or the archive is away: nothing to fetch now; the helper asks again later
        return jsonify(items=[], paused=storage.is_paused(), reason=storage.reason())
    return jsonify(items=[{"id": s["id"], "kind": sends.HELPER_KIND.get(s["kind"], s["kind"]), "name": s["name"],
                           "total": s["total"], "status": s["status"],
                           "files": [{"i": i, "dest": f["dest"], "size": f["size"]} for i, f in enumerate(s["files"])]}
                          for s in sends.pending(name)])


@app.post("/api/pc/<name>/specs")
def api_pc_specs(name):
    """From the PC helper (at start, then once a day): this PC's GPUs, RAM, CPU and OS for the Servers page.
    A PC set up with the setup command or helper download must send its own secret; one added by hand
    (no secret on the NAS) is trusted with PULL_TOKEN, like its other helper calls."""
    bad = _helper_auth()
    if bad:
        return bad
    name = _pc_or_404(name)
    has_secret = any(p.get("helper_hash") for p in puller.load_cfg()["pcs"] if p["name"] == name)
    if has_secret and not _pc_secret_ok(name):
        return jsonify(error="this PC's own secret is missing or wrong"), 403
    body, bad = _small_json(SPECS_MAX_BODY)
    if bad:
        return bad
    try:
        result = servers.report(name, body, by="helper")
    except (ValueError, TypeError) as e:
        return jsonify(error=f"bad specs: {e}"), 400
    return jsonify(result=result)


SEND_CHUNK = 4 * 1024 * 1024


@app.get("/api/pc/<name>/sends/<int:sid>/file/<int:index>")
def api_pc_send_file(name, sid, index):
    """One file of an open request. Supports Range, so a PC can resume."""
    bad = _helper_auth()
    if bad:
        return bad
    name = _pc_or_404(name)
    if not storage.ok():        # the helper keeps its partial file and carries on after the pause
        r = jsonify(error=storage.reason(), paused=storage.is_paused())
        r.status_code, r.headers["Retry-After"] = 503, "300"
        return r
    fp = sends.source_path(name, sid, index)
    if not fp:
        abort(404)
    if scanner.blocked([os.path.relpath(fp, os.path.realpath(MODELS_ROOT)).replace(os.sep, "/")]):
        sends.report(name, sid, status="failed", message="Stopped: the safety scan quarantined this file after the "
                     "send was requested. Review it on the NAS (Library > Safety), then press Retry.")
        r = jsonify(error="quarantined by the safety scan")
        r.status_code = 403
        return r
    size = os.path.getsize(fp)
    start, status = 0, 200
    rng = request.range
    if rng and rng.units == "bytes" and len(rng.ranges) == 1:
        a, b = rng.ranges[0]
        if a is not None and a >= 0 and b is None:
            if a >= size:
                return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            start, status = a, 206

    def stream():
        # read in chunks, so Pause everything (or an unplugged drive) stops a transfer of many GB part-way;
        # the PC keeps what it has and resumes with Range after the pause
        with open(fp, "rb") as f:
            f.seek(start)
            while not storage.is_paused():
                chunk = f.read(SEND_CHUNK)
                if not chunk:
                    return
                yield chunk
    headers = {"Content-Length": str(size - start), "Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"
    return Response(stream(), status=status, headers=headers, mimetype="application/octet-stream",
                    direct_passthrough=True)


@app.post("/api/pc/<name>/sends/<int:sid>")
def api_pc_send_report(name, sid):
    bad = _helper_auth()
    if bad:
        return bad
    name = _pc_or_404(name)
    d = request.get_json(silent=True) or {}
    ok = sends.report(name, sid, status=d.get("status"), done=d.get("done"), message=d.get("message"))
    return jsonify(ok=ok, cancelled=(sends.get(name, sid) or {}).get("status") == "cancelled")


# ---------- installers of the AI apps, every version kept (or the newest N, per installer) ----------
@app.get("/installers")
@login_required
def installers_page():
    try:
        installers.settings(strict=True)
    except ValueError:
        flash("The installer settings file couldn't be read, so the boxes show the defaults. Press Save to fix it.")
    items = installers.listing()
    return render_template("installers.html", items=items, tabs=installers.tabs(items), st=installers.status(),
                           cfg=installers.settings(), where=installers.root(), total=installers.totals(items),
                           choices=installers.LIMIT_CHOICES)


def _limit_arg(v, follow_ok=False):
    """"all" or empty = every version; "default" (follow_ok) = as set for all installers; else a whole number
    (bad input raises LimitError). Returns (n, follow)."""
    v = (v or "").strip().lower()
    if follow_ok and v == "default":
        return None, True
    if v in ("", "all"):
        return None, False
    if not v.isdigit():
        raise installers.LimitError("Keep must be a number from 1 to 999, or every version.")
    return int(v), False


def _keep_words(n):
    return f"the newest {n}" if n else "every version"


@app.get("/installers/limit")
@login_required
def installers_limit_preview():
    try:
        sid, (n, follow) = request.args.get("id") or "", _limit_arg(request.args.get("keep"), True)
        if follow:
            n = installers.settings()["keep_all"]
        p = installers.limit_preview(sid, n)
    except installers.LimitError as e:
        return jsonify(ok=False, message=str(e)), 400
    src = installers._source(sid)
    name = f"{src['app']} {src['os']}"
    if p["files"]:
        vs = ", ".join(p["versions"][:6]) + (f" and {len(p['versions']) - 6} more" if len(p["versions"]) > 6 else "")
        msg = (f"Keep only the newest {n} version(s) of {name}"
               + (" (the setting for all installers)" if follow else "")
               + f"? This deletes {len(p['versions'])} older version(s) "
               f"({vs}), {p['files']} file(s), {fmt_size(p['bytes'])}, from the NAS now, and from now on the oldest "
               "goes each time a new version is kept. This can't be undone.")
    else:
        msg = ""
    return jsonify(dict(p, ok=True, message=msg))


@app.post("/installers/limit")
@login_required
def installers_limit():
    fetch = request.headers.get("X-Requested-With") == "fetch"
    try:
        sid, (n, follow) = request.form.get("id") or "", _limit_arg(request.form.get("keep"), True)
        gone = installers.set_limit(sid, n, request.form.get("plan") or None, follow=follow)
        if follow:
            n = installers.settings()["keep_all"]
        if gone["files"]:
            stuck = len(installers.index().get(sid, [])) > n
            msg = (f"Saved. Deleted {gone['versions']} older version(s), {fmt_size(gone['bytes'])}."
                   + (" Some files couldn't be deleted; the next check tries again." if stuck else ""))
        else:
            msg = f"Saved: keeps {_keep_words(n)}" + (", as set for all installers." if follow else ".")
        ok = True
    except installers.LimitError as e:
        msg, ok = str(e), False
    except ValueError:
        msg, ok = "The installer settings file couldn't be read. Press Save above to fix it, then try again.", False
    if fetch:
        items = installers.listing()
        it = next((x for x in items if x["id"] == request.form.get("id")), None)
        return jsonify(ok=ok, message=msg, size=fmt_size(it["size"]) if it else "",
                       versions=len(it["versions"]) if it else 0, total=fmt_size(installers.totals(items)["size"]))
    flash(msg)
    return redirect(url_for("installers_page"))


def _all_code_key(p):
    return ("installers-keep-all", p["keep"], p["override"], p["plan"])


@app.get("/installers/limit-all")
@login_required
def installers_limit_all_preview():
    """Preview of Keep for all installers: what each installer would lose, the totals, and (if anything is
    deleted) a one-time code to type back."""
    try:
        n, _f = _limit_arg(request.args.get("keep"))
        p = installers.all_preview(n, request.args.get("override") == "1")
    except installers.LimitError as e:
        return jsonify(ok=False, message=str(e)), 400
    except ValueError:
        return jsonify(ok=False, message="The installer settings file couldn't be read. Press Save above to fix it, "
                                         "then try again."), 400
    who = "every installer" if p["override"] else "every installer without its own setting"
    if p["files"]:
        code = delcode.issue(_all_code_key(p))
        msg = (f"Keeping {_keep_words(n)} of {who} deletes {p['versions']} older version(s) of "
               f"{len(p['installers'])} installer(s), {p['files']} file(s), {fmt_size(p['bytes'])}, from the NAS now. "
               "From then on the oldest goes each time a new version is kept. This can't be undone. "
               f"To go ahead, type {code}.")
    else:
        code = ""
        msg = (f"Keep {_keep_words(n)} of {who}: nothing is deleted now"
               + (" (none has more versions than that)." if n else ".")
               + ("" if p["changes"] else " Nothing changes."))
    if not p["override"] and p["own"]:
        msg += f" {p['own']} installer(s) with their own setting keep it."
    items = [dict(e, size=fmt_size(e["bytes"])) for e in sorted(p["installers"], key=lambda e: -e["bytes"])]
    return jsonify(ok=True, message=msg, files=p["files"], versions=p["versions"], bytes=p["bytes"],
                   size=fmt_size(p["bytes"]), installers=items, plan=p["plan"], code_needed=bool(code))


@app.post("/installers/limit-all")
@login_required
def installers_limit_all():
    fetch = request.headers.get("X-Requested-With") == "fetch"
    try:
        n, _f = _limit_arg(request.form.get("keep"))
        override = request.form.get("override") == "1"
        p = installers.all_preview(n, override)
        if p["files"]:
            if request.form.get("plan") != p["plan"]:
                raise installers.LimitError("What would be deleted changed since you looked (a check ran or a setting "
                                            "changed). Nothing was deleted; press Preview again to see what goes.")
            if not delcode.take(_all_code_key(p), request.form.get("code")):
                raise installers.LimitError("That isn't the code shown (or it ran out after 5 minutes or 5 tries). "
                                            "Nothing was deleted; press Preview again for a new code.")
        gone = installers.set_all(n, override, request.form.get("plan") or None)
        msg = (f"Saved: all installers{'' if override else ' without their own setting'} keep {_keep_words(n)}."
               + (f" Deleted {gone['versions']} older version(s) of {gone['installers']} installer(s), "
                  f"{fmt_size(gone['bytes'])}." if gone["files"] else "")
               + (" Some files couldn't be deleted; the next check tries again." if gone["files"] < p["files"] else ""))
        ok = True
    except installers.LimitError as e:
        msg, ok = str(e), False
    except ValueError:
        msg, ok = "The installer settings file couldn't be read. Press Save above to fix it, then try again.", False
    if fetch:
        return jsonify(ok=ok, message=msg)
    flash(msg)
    return redirect(url_for("installers_page"))


@app.post("/installers/check")
@login_required
def installers_check():
    sid = request.form.get("id") or None
    try:
        started = installers.start([sid] if sid else None)
    except ValueError:
        flash("The installer settings file couldn't be read. Press Save above to fix it, then check again.")
        return redirect(url_for("installers_page"))
    if started:
        flash("Checking for new installers. New versions are downloaded and kept next to the old ones.")
    else:
        flash("A check is already running.")
    return redirect(url_for("installers_page"))


@app.post("/installers/settings")
@login_required
def installers_settings():
    auto = request.form.get("auto") == "on"
    off = [x["id"] for x in installers.SOURCES if request.form.get("on_" + x["id"]) != "on"]
    try:
        installers.update_settings(lambda s: s.update(auto=auto, off=off))
        flash("Saved.")
    except ValueError:      # the file was unreadable: what you just saved replaces it
        with installers._settings_lock:
            installers.save_settings({"auto": auto, "last_auto": 0, "off": off})     # Keep settings start over
        flash("The settings file couldn't be read, so it was replaced with what you just saved.")
    return redirect(url_for("installers_page"))


@app.get("/api/installers")
@login_required
def api_installers():
    st = installers.status()
    return jsonify(running=st["running"], log=st["log"][-30:])


@app.get("/installers/file/<path:rel>")
@login_required
def installers_file(rel):
    fp = installers.safe_file(rel)
    if not fp:
        abort(404)
    return send_file(fp, as_attachment=True, download_name=os.path.basename(fp), conditional=True)


# ---------- GitHub repositories kept on the NAS, with their history ----------
def _repo_or_404(slug):
    r = repos.find(slug)
    if not r:
        abort(404)
    return r


@app.get("/repos")
@login_required
def repos_page():
    try:
        repos.load(strict=True)
    except ValueError:
        flash("The repository list (data/repos.json) couldn't be read. Nothing was changed; fix or remove the file.")
    c = repos.listing()
    repos.learn_token_expiry()
    return render_template("repos.html", cfg=c, items=c["repos"], st=repos.status(), next_auto=repos.next_auto(c),
                           hours=repos.HOURS, rel_files=repos.RELEASE_FILES, lfs_ok=repos.has_lfs(), token=bool(repos.token()), tok=repos.token_info(),
                           tok_exp=repos.token_expiry(), tok_warn=repos.token_warning(),
                           open_token=request.args.get("token") == "1",
                           min_free=repos.MIN_FREE, disk=disk())


@app.post("/repos/add")
@login_required
def repos_add():
    try:
        slug = repos.add(request.form.get("repo"), lfs=request.form.get("lfs") == "on",
                         releases=request.form.get("releases") == "on")
    except ValueError as e:      # RepoError, or an unreadable list
        flash(f"Not added: {e}")
        return redirect(url_for("repos_page"))
    if repos.start([slug]):
        flash(f"Added {slug}. Copying it now, with its whole history; big repos can take a while.")
    else:
        flash(f"Added {slug}. Another check is running, so it is copied at the next check (or press Check now later).")
    return redirect(url_for("repos_page"))


@app.post("/repos/check")
@login_required
def repos_check():
    slug = request.form.get("slug") or None
    if slug:
        _repo_or_404(slug)
    try:
        started = repos.start([slug] if slug else None)
    except ValueError:
        flash("The repository list couldn't be read, so nothing was checked.")
        return redirect(url_for("repos_page"))
    flash("Checking for new commits..." if started else
          "A check is already running." if repos.status()["running"] else "Nothing to check.")
    return redirect(url_for("repos_page"))


@app.post("/repos/stop")
@login_required
def repos_stop():
    repos.stop()
    flash("Stopping. A repo that was being copied for the first time is left out; updates carry on next time.")
    return redirect(url_for("repos_page"))


@app.post("/repos/options")
@login_required
def repos_options():
    r = _repo_or_404(request.form.get("slug"))
    lfs, rel = request.form.get("lfs") == "on", request.form.get("releases") == "on"
    fetch = request.headers.get("X-Requested-With") == "fetch"
    old_keep = repos.files_kept(r)
    try:
        if "release_files" in request.form:
            repos.set_options(r["slug"], request.form.get("enabled") == "on", lfs, rel, request.form.get("release_files"),
                              request.form.get("release_filter", r.get("release_filter") or ""))
        else:
            repos.set_options(r["slug"], request.form.get("enabled") == "on", lfs, rel)
    except repos.RepoError as e:
        if fetch:
            return jsonify(ok=False, error=str(e)), 400
        flash(f"{r['slug']}: not saved: {e}")
        return redirect(url_for("repos_page"))
    new_keep = repos.files_kept(repos.find(r["slug"]))
    added = [n for n, now, was in (("LFS files", lfs, r.get("lfs")), ("releases", rel, r.get("releases"))) if now and not was]
    if rel and r.get("releases") and (new_keep == 0 < old_keep or 0 < old_keep < new_keep):
        added.append("release files for the newer releases")
    new_flt = repos.find(r["slug"]).get("release_filter") or ""
    flt_changed = new_flt != (r.get("release_filter") or "")
    if rel and r.get("releases") and flt_changed:
        added.append("release files the new filter lets in")
    started = False
    if added and r.get("ok") is not None:
        # ticked on a repo that is already copied: fetch what is missing now, on top of the copy (no new clone)
        started = repos.start([r["slug"]])
        if started:
            msg = f"Saved. Fetching its {' and '.join(added)} now, on top of the copy already on the NAS."
        else:
            msg = (f"Saved. Another check is running, so its {' and '.join(added)} come with the next check "
                   "(or press Check now when it has finished).")
    else:
        msg = "Saved."
    if rel and ((new_keep and (old_keep == 0 or new_keep < old_keep)) or (flt_changed and new_flt)):
        msg += " Files already kept that this leaves out stay until you press Trim."
    if fetch:
        # the Repos page saves the boxes in place, so the page doesn't reload and jump to the top
        return jsonify(ok=True, message=msg, started=started)
    flash(f"{r['slug']}: {msg}")
    return redirect(url_for("repos_page"))


@app.get("/repos/trim")
@login_required
def repos_trim_preview():
    r = _repo_or_404(request.args.get("slug"))
    p = repos.trim_preview(r["slug"])
    if not p["files"]:
        msg = "Nothing to trim: every file kept is in the newest releases and passes the file filter."
    else:
        why = (f"older than the newest {p['keep']}" if p["keep"] else "") + (
            (" or " if p["keep"] else "") + "left out by the file filter" if r.get("release_filter") else "")
        msg = (f"Delete {p['files']} file(s), {fmt_size(p['bytes'])}, from {p['releases']} release(s) of {r['slug']} "
               f"({why})? Release notes stay. This can't be undone.")
    return jsonify(dict(p, message=msg))


@app.post("/repos/trim")
@login_required
def repos_trim():
    r = _repo_or_404(request.form.get("slug"))
    try:
        def num(k):
            v = request.form.get(k)
            return int(v) if v not in (None, "") and v.isdigit() else None
        d = repos.trim_releases(r["slug"], num("keep"), num("files"))
        msg = (f"Deleted {d['files']} file(s), {fmt_size(d['bytes'])}, from {d['releases']} older release(s). "
               "Notes kept." if d["files"] else "Nothing to trim.")
        ok = True
    except repos.RepoError as e:
        msg, ok = str(e), False
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=ok, message=msg, size=fmt_size(repos.find(r["slug"]).get("release_size") or 0))
    flash(f"{r['slug']}: {msg}")
    return redirect(url_for("repos_page"))


@app.get("/repos/trim-all")
@login_required
def repos_trim_all_preview():
    p = repos.trim_all_preview()
    if not p["files"]:
        msg = "Nothing to trim: every repo's files are in its newest releases and pass its file filter."
    else:
        each = ", ".join(f"{x['slug']} {fmt_size(x['bytes'])}" for x in sorted(p["repos"], key=lambda x: -x["bytes"])[:8])
        more = f" and {len(p['repos']) - 8} more" if len(p["repos"]) > 8 else ""
        msg = (f"Delete {p['files']} release file(s), {fmt_size(p['bytes'])}, from {len(p['repos'])} repo(s) "
               f"({each}{more})? Each repo keeps the files of its newest releases (its own setting) and what its "
               "file filter lets in. Release notes stay. This can't be undone.")
    return jsonify(files=p["files"], bytes=p["bytes"], repos=len(p["repos"]), plan=p["plan"], message=msg)


@app.post("/repos/trim-all")
@login_required
def repos_trim_all():
    try:
        d = repos.trim_all(request.form.get("plan") or "")
        msg, ok = (f"Deleted {d['files']} file(s), {fmt_size(d['bytes'])}, from {d['repos']} repo(s). Notes kept."
                   if d["files"] else "Nothing to trim."), True
    except repos.RepoError as e:
        msg, ok = str(e), False
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=ok, message=msg)
    flash(msg)
    return redirect(url_for("repos_page"))


@app.post("/repos/token")
@login_required
def repos_token():
    if STANDALONE:
        abort(404)
    if request.form.get("action") == "clear":
        repos.clear_token()
        flash("Removed the saved GitHub token." + (" The one in .env is used again." if repos.token() else ""))
        return redirect(url_for("repos_page", token=1))
    t = (request.form.get("token") or "").strip()
    try:
        if not repos.TOKEN_RE.match(t):
            raise repos.RepoError("That doesn't look like a GitHub token (they start with github_pat_ or ghp_).")
        ok = repos.check_token(t)
        if ok is False:
            raise repos.RepoError("GitHub didn't accept this token (wrong, expired or revoked). Nothing was saved.")
        repos.save_token(t)
        flash("Saved the GitHub token." + (" GitHub couldn't be reached to test it; it's used from the next check."
                                            if ok is None else " GitHub accepted it; it's used from the next check."))
    except repos.RepoError as e:
        flash(str(e))
    return redirect(url_for("repos_page", token=1))


LOGS = {"repos": lambda: repos.LOG, "installers": lambda: installers.LOG, "checksums": lambda: integrity.LOG,
        "downloads": lambda: jobs.LOG, "scans": lambda: scanner.LOG, "duplicates": lambda: dedup.LOG,
        "missing-files": lambda: completeness.LOG, "offline": lambda: offline.LOG,
        "mirror": lambda: mirror.LOG}


# ---------- Offline kit ----------
# this app's Docker image and GitHub repo, for "Ready for a day without internet?"
APP_IMAGE_FILE = offline._image_stem(os.environ.get("APP_IMAGE", "ai-models-nas-sync:local"))
APP_REPO = os.environ.get("APP_REPO", "buyu151/model-vault")


def _gb(n):
    return f"{n / 1e9:.1f} GB"


def _pc_vsix():
    """.vsix files saved by the PC-side script into offline/<PC>/vscode-extensions (not the app's own folder)."""
    base = os.path.join(MODELS_ROOT, "offline")
    out = []
    try:
        pcs = [n for n in os.listdir(base) if not n.startswith(".")]
    except OSError:
        return out
    for pc in pcs:
        d = os.path.join(base, pc, "vscode-extensions")
        try:
            out += [n for n in os.listdir(d) if n.lower().endswith(".vsix")]
        except OSError:
            pass
    return out


def _readiness(sm):
    """The page's "ready for a day without internet?" list: (what, kept?, where to fix it, why it's missing)."""
    idx = installers.index()
    have = lambda *ids: all(idx.get(i) for i in ids)
    lacking = lambda names: "Not kept yet: " + ", ".join(names) + "."
    slugs = {r["slug"].lower() for r in repos.load()["repos"] if os.path.isdir(repos.path_of(r["slug"]))}
    iso = lambda m: any(f["name"].lower().endswith(".iso") and not f["partial"] for f in m)
    win = next((m for m in sm["manual"] if m["path"] == "offline/os/windows"), {"files": []})
    rows = []

    def row(what, ok, link, why=""):
        rows.append((what, bool(ok), link, "" if ok else why))

    def inst(what, ids, link):
        src = {s["id"]: s for s in installers.SOURCES}
        miss = [f'{src[i]["app"]} ({src[i]["os"]})' if i in src else i for i in ids if not idx.get(i)]
        row(what, not miss, link, lacking(miss) + " Press Check now on the Installers page." if miss else "")

    row("Windows install ISO", iso(win["files"]), url_for("offline_page") + "#os",
        "No finished .iso in offline/os/windows yet (Microsoft only gives it to a browser: see the tab).")
    inst("Rufus, to make a bootable USB stick", ["rufus-win"], url_for("installers_page") + "#tab-rufus-usb-stick")
    row("Ubuntu install ISO", iso(sm["ubuntu"]), url_for("offline_page") + "#os",
        "Still downloading." if sm["ubuntu"] else "Not downloaded yet: press Get now on the Operating systems tab.")
    inst("NVIDIA GPU driver, Windows and Linux", ["nvidia-win", "nvidia-linux"], url_for("installers_page") + "#tab-nvidia-driver")
    nv = sm["nvidia"]
    done = lambda vs: any(v["files"] and not v["partial"] for v in vs)    # a version with a .part is still downloading
    nv_miss = [n for n, k in (("CUDA toolkit", "cuda"), ("cuDNN", "cudnn")) if not done(nv[k])]
    row("CUDA toolkit and cuDNN", not nv_miss, url_for("offline_page") + "#nvidia",
        lacking(nv_miss) + (" A download has started." if any(v["partial"] for k in nv for v in nv[k])
                            else " Nothing is in offline/nvidia yet: press Get now on the CUDA and cuDNN tab."))
    inst("Python for Windows", ["python312-win"], url_for("installers_page") + "#tab-python")
    inst("Visual C++ runtime and 7-Zip", ["vcredist-win", "7zip-win"], url_for("installers_page") + "#tab-tools")
    inst("Git and Git LFS", ["git-win", "git-linux"], url_for("installers_page") + "#tab-git")
    # ComfyUI portable brings its own Python and PyTorch; Comfy Desktop downloads PyTorch on its first start
    inst("LM Studio, Ollama and ComfyUI portable", ["lmstudio-win", "ollama-win", "comfy-portable-win"], url_for("installers_page"))
    inst("VS Code", ["vscode-win", "vscode-linux"], url_for("installers_page") + "#tab-vs-code")
    # extensions count from the app's own folder or from the PC script (offline/<PC>/vscode-extensions)
    listed = [e for e in sm["extensions"] if not e["needed"]]
    pc_vsix = _pc_vsix()
    no_file = [e["id"] for e in sm["extensions"] if not e["files"]]
    if listed and not no_file:
        row("Your VS Code extensions", True, "")
    elif pc_vsix and not listed:
        row("Your VS Code extensions", True, "")
    else:
        row("Your VS Code extensions", False, url_for("offline_page") + "#vscode",
            "No extensions are listed on the VS Code tab yet (paste them from code --list-extensions)." if not listed
            else lacking(no_file[:5] + (["..."] if len(no_file) > 5 else [])) + " Press Get now on the VS Code tab.")
    row("ComfyUI and its custom nodes (Repos)", "comfyanonymous/comfyui" in slugs or "comfy-org/comfyui" in slugs,
        url_for("offline_page") + "#comfyui", "ComfyUI isn't on the Repos page yet: add it from the ComfyUI nodes tab.")
    # Kiwix: the reader from Installers, or the one the hand-run script put in offline/kiwix/apps
    apps = [f["name"].lower() for f in offline._files_in(offline.folder("kiwix", "apps"))]
    reader = (idx.get("kiwix-win") or idx.get("kiwix-tools-linux")
              or any(n.startswith(("kiwix-desktop", "kiwix-tools")) and not n.endswith(".part") for n in apps))
    wiki = [k for k in sm["kiwix"] if k["book"].startswith("wikipedia_")]
    wiki_done = any(k["files"] for k in wiki)
    why = []
    if not reader:
        why.append("the Kiwix reader isn't kept (Installers > Kiwix, Check now)")
    if not wiki_done:
        part = sum(f["size"] for k in wiki for f in k["partial"])
        why.append(f"Wikipedia is still downloading ({_gb(part)} so far)" if part
                   else "no Wikipedia book is ticked on the Kiwix tab" if not wiki
                   else "Wikipedia isn't downloaded yet (Get now on the Kiwix tab)")
    row("Kiwix reader and offline Wikipedia", reader and wiki_done, url_for("offline_page") + "#kiwix",
        (lambda s: s[:1].upper() + s[1:])("; ".join(why)) + ".")
    row("Python packages (PyTorch, ComfyUI ...)", any(w["files"] for w in sm["wheels"]), url_for("offline_page") + "#wheels",
        "No packages downloaded yet: press Get now on the Python packages tab.")
    if not STANDALONE:
        row("Docker images of the NAS's apps", bool(sm["docker"]), url_for("offline_page") + "#docker",
            "No images saved yet: press Get now on the Docker images tab.")
        miss = []
        if not any(d["image"].startswith(APP_IMAGE_FILE) for d in sm["docker"] if not d["partial"]):
            miss.append(f"its image {os.environ.get('APP_IMAGE', 'ai-models-nas-sync:local')} (Docker images tab)")
        if APP_REPO.lower() not in slugs:
            miss.append(f"its code {APP_REPO} on Repos (a private repo needs GITHUB_TOKEN in .env)")
        if not any(w["files"] for w in sm["wheels"] if w["folder"].startswith("linux-")):
            miss.append("Linux Python packages (Python packages tab, tick Linux)")
        row("This app itself: its image, code (Repos) and packages", not miss, url_for("help_page") + "#offline",
            lacking(miss) if miss else "")
    return rows


def _offline_auto_note(cfg):
    nxt = offline.next_auto(cfg)
    if cfg["auto"] and nxt:
        tabs = [lbl for p, lbl in offline.PARTS if p in cfg.get("retry_parts", []) and p in offline._enabled(cfg)]
        regular = cfg["last_auto"] + cfg["every_days"] * 86400
        if (cfg.get("retry_at") and tabs and cfg["retry_at"] < regular and cfg["last_auto"] and not offline._state["running"]
                and cfg.get("retries", 0) < offline.RETRY_MAX):
            return f"Trying again what didn't finish ({', '.join(tabs)}) at {fmt_ts(int(nxt))}, then as usual."
        return "Next " + (fmt_ts(int(nxt)) if cfg["last_auto"] else "within 10 minutes") + "."
    return "Only when you press Get everything now (or Get now on a tab)."


def _offline_ctx():
    cfg = offline.settings()
    sm = offline.summary(cfg)
    known = {repos.parse(u).lower() for u in offline.COMFY_NODES}
    on_list = {r["slug"].lower() for r in repos.load()["repos"]}
    return dict(cfg=cfg, sm=sm, st=offline.status(), parts=offline.PARTS, every=offline.EVERY_CHOICES,
                books=offline.BOOKS, book_names=[b[0] for b in offline.BOOKS], ubuntu_kinds=offline.UBUNTU_KINDS,
                nv_platforms=offline.NV_PLATFORMS, pythons=offline.PYTHONS, wheel_systems=offline.WHEEL_SYSTEMS,
                cuda_choices=offline.CUDA_CHOICES, wheel_sets=offline.WHEEL_SETS, comfy_nodes=offline.COMFY_NODES, comfy_have=len(known & on_list),
                starter=offline.STARTER, targets=TARGETS, next_auto=offline.next_auto(cfg), auto_note=_offline_auto_note(cfg),
                min_free=offline.MIN_FREE,
                disk=disk(), ready=_readiness(sm))


@app.get("/offline")
@login_required
def offline_page():
    try:
        offline.settings(strict=True)
    except ValueError:
        flash("The Offline kit settings (data/offline.json) couldn't be read. Nothing was changed; fix or remove the file.")
    if storage.ok():
        try:
            offline.ensure_folders()
        except OSError:
            pass
    return render_template("offline.html", **_offline_ctx())


@app.get("/api/offline")
@login_required
def api_offline():
    return jsonify(offline.status())


# ---------- Mirror to a second NAS ----------
def _mirror_ctx():
    cfg = mirror.settings()
    data = library.scan(MODELS_ROOT) if storage.ok() else {}
    try:
        slugs = sorted((r["slug"] for r in repos.load().get("repos", [])), key=str.lower)
    except Exception:
        slugs = []
    last = runstate.load("mirror")
    prev = runstate.load("mirror-preview")
    newest = max((x for x in (last, prev) if x.get("items")), key=lambda x: x.get("at", 0), default={})
    by_item = {i["item"]: i for i in newest.get("items", [])}
    known = {"data"} | {"dir:" + n for n in mirror.top_folders()} | {"repo:" + s for s in slugs}
    for k in ("lms", "ollama", "comfy", "mag", "hf", "colibri"):
        known |= {f"{k}:{m['name']}" for m in data.get(k, [])}
    gone = [i for i in cfg["items"] if i not in known]
    return dict(cfg=cfg, st=mirror.status(), last=last, prev=prev, by_item=by_item, data=data, slugs=slugs,
                folders=mirror.top_folders(), gone_items=gone, every=mirror.EVERY_CHOICES, chk=mirror.last_check(),
                next_auto=mirror.next_auto(cfg), has_pw=bool(mirror.password()), label=mirror.label,
                removed=mirror.REMOVED, removed_days=mirror.REMOVED_DAYS, part=mirror.PART, marker=mirror.MARKER)


@app.get("/mirror")
@login_required
def mirror_page():
    try:
        mirror.settings(strict=True)
    except ValueError:
        flash("The Mirror settings (data/mirror.json) couldn't be read. Nothing was changed; fix or remove the file.")
    return render_template("mirror.html", **_mirror_ctx())


@app.get("/api/mirror")
@login_required
def api_mirror():
    return jsonify(mirror.status())


@app.post("/mirror/run")
@login_required
def mirror_run():
    mode = "preview" if request.form.get("mode") == "preview" else "copy"
    try:
        cfg = mirror.settings(strict=True)
        if not cfg["target"]:
            flash("Say where the copy goes first (Second NAS, below).")
        elif not cfg["items"]:
            flash("Tick what to mirror first (What to mirror, below).")
        elif mirror._state["running"]:
            flash("The mirror is already running.")
        elif not mirror.start(mode):
            flash(f"Not started: {storage.reason()}")
    except ValueError:
        flash("The Mirror settings (data/mirror.json) couldn't be read, so nothing was started.")
    return redirect(url_for("mirror_page"))


@app.post("/mirror/stop")
@login_required
def mirror_stop():
    mirror.stop(by_user=True)
    flash("Stopping the mirror. A file half copied carries on from where it stopped next time.")
    return redirect(url_for("mirror_page"))


@app.post("/mirror/settings")
@login_required
def mirror_settings():
    f = request.form
    what = f.get("what")

    def num(name, lo, hi, default):
        try:
            v = float(f.get(name, ""))
        except ValueError:
            return default
        return int(v) if lo <= v <= hi and v == int(v) else (v if lo <= v <= hi else default)

    def ch(s):
        if what == "target":
            t = f.get("target", "").strip()
            if t:
                mirror.parse_target(t)          # raises MirrorError with what's wrong
            if t != s["target"]:
                s["marker_id"] = ""             # a new place: it gets its own marker on first use
            s["target"] = t
            s["user"] = f.get("user", "").strip()[:200]
            s["keep_free_gb"] = num("keep_free_gb", 0, 100000, s["keep_free_gb"])
            s["max_mbps"] = num("max_mbps", 0, 10000, s["max_mbps"])
            s["verify"] = f.get("verify") == "on"
            s["remove_gone"] = f.get("remove_gone") == "on"
            s["secrets"] = f.get("secrets") == "on"
        elif what == "schedule":
            on = f.get("auto") == "on"
            if on and not s["auto"]:
                s["since"], s["last_auto"] = time.time(), 0
            s["auto"] = on
            d = int(f.get("every_days") or 0) if (f.get("every_days") or "").isdigit() else 0
            if d in mirror.EVERY_CHOICES:
                s["every_days"] = d
            try:
                s["at"] = puller.normalize_time(f.get("at", ""))
            except ValueError:
                pass
        elif what == "items":
            picked = [i for i in f.getlist("item") if mirror.parse_item(i)]
            s["items"] = list(dict.fromkeys(picked))
    try:
        mirror.update_settings(ch)
        if what == "target":            # only once the rest was accepted: the form is all or nothing
            pw = f.get("password", "")
            if f.get("clear_password") == "on":
                mirror.set_password("")
            elif pw:
                mirror.set_password(pw)
        flash({"target": "Saved.", "schedule": "Saved.", "items": "Saved what to mirror."}.get(what, "Saved."))
    except mirror.MirrorError as e:
        flash(str(e))
    except ValueError:
        flash("The Mirror settings (data/mirror.json) couldn't be read. Nothing was changed; fix or remove the file.")
    return redirect(url_for("mirror_page") + {"target": "#target", "items": "#what"}.get(what, ""))


@app.post("/mirror/check")
@login_required
def mirror_check():
    adopt = request.form.get("adopt") == "1"
    try:
        info = mirror.check(mirror.settings(strict=True), adopt=adopt, write=adopt)
    except ValueError:
        flash("The Mirror settings (data/mirror.json) couldn't be read.")
        return redirect(url_for("mirror_page") + "#target")
    mirror.save_check(info)
    if info["ok"]:
        flash(f"Connected: {fmt_size(info['free'])} free of {fmt_size(info['total'])}."
              + (" This folder is now the mirror." if adopt else ""))
    else:
        flash(info["msg"])
    return redirect(url_for("mirror_page") + "#target")


@app.post("/offline/run")
@login_required
def offline_run():
    part = request.form.get("part")
    parts = [part] if part in dict(offline.PARTS) else None
    try:
        started = offline.start(parts)
    except ValueError:
        started = False
        flash("The Offline kit settings (data/offline.json) couldn't be read, so nothing was started.")
    if started:
        flash("Started. It runs in the background at low priority; you can leave this page.")
    elif offline._state["running"]:
        flash("Already running.")
    elif not storage.ok():
        flash("Not started: " + storage.reason())
    return redirect(url_for("offline_page") + ("#" + ("os" if part == "ubuntu" else part) if parts else ""))


@app.post("/offline/docker-pull")
@login_required
def offline_docker_pull():
    """Pull and save: add an image to the pull list and start the Docker part (or take one off the list)."""
    gone = request.form.get("remove")
    if gone is not None:
        try:
            offline.update_settings(lambda s: s["docker"].update(pull=[x for x in s["docker"]["pull"] if x != gone],
                                                                 pulled=[x for x in s["docker"]["pulled"] if x != gone]))
            flash(f"{gone} is off the list. Copies already saved in offline/docker-images are kept.")
        except ValueError:
            flash("The Offline kit settings (data/offline.json) couldn't be read. Nothing was changed; fix or remove the file.")
        return redirect(url_for("offline_page") + "#docker")
    good, bad = offline.parse_images(request.form.get("image", ""))
    if bad or not good:
        flash("Not an image name this can pull: " + (", ".join(bad[:5]) or "nothing typed")
              + ". Type it as on Docker Hub, e.g. vaultwarden/server, vaultwarden/server:1.34.3 or ghcr.io/kiwix/kiwix-serve:3.7.0."
              " Only from Docker Hub or " + ", ".join(r for r in dockerpull.REGISTRIES if "docker.io" not in r)
              + " (PULL_REGISTRIES in .env), and no digests.")
        return redirect(url_for("offline_page") + "#docker")
    if not offline.DOCKER_API or not offline.DOCKER_PULL_API:
        flash("Not set up yet: this needs the docker-proxy and docker-pull containers. Update the app with the usual commands, then try again.")
        return redirect(url_for("offline_page") + "#docker")

    def add(s):     # pressing Pull and save again pulls it again if Docker no longer has it
        s["docker"]["pull"] = list(dict.fromkeys(s["docker"]["pull"] + good))[-200:]
        s["docker"]["pulled"] = [x for x in s["docker"]["pulled"] if x not in good]
    try:
        offline.update_settings(add)
    except ValueError:
        flash("The Offline kit settings (data/offline.json) couldn't be read. Nothing was changed; fix or remove the file.")
        return redirect(url_for("offline_page") + "#docker")
    names = ", ".join(good)
    if offline.start(["docker"]):
        flash(f"Pulling {names} and saving it to offline/docker-images. It runs in the background; you can leave this page.")
    elif offline._state["running"]:
        flash(f"{names} is on the list. The Offline kit is busy right now: press Get now on this tab when it has finished.")
    else:
        flash(f"{names} is on the list, but nothing was started: " + (storage.reason() if not storage.ok() else "press Get now."))
    return redirect(url_for("offline_page") + "#docker")


@app.post("/offline/stop")
@login_required
def offline_stop():
    offline.stop()
    flash("Stopping after the current few MB. Half-downloaded files are kept and carried on next time.")
    return redirect(url_for("offline_page"))


@app.post("/offline/settings")
@login_required
def offline_settings():
    f = request.form
    what = f.get("what")
    msgs = []

    def keep(s, k):
        try:
            n = int(f.get("keep_" + k, ""))
        except ValueError:
            return
        if 1 <= n <= 10:
            s["keep"][k] = n

    def ch(s):
        if what == "main":
            s["auto"] = f.get("auto") == "on"
            if not s["auto"]:
                offline.clear_retry(s)      # off cancels a booked re-run (it mustn't fire when it's turned on again)
            try:
                d = int(f.get("every_days", ""))
            except ValueError:
                d = 0
            if d in offline.EVERY_CHOICES:
                s["every_days"] = d
            for p, _ in offline.PARTS:
                s["parts"][p] = f.get("part_" + p) == "on"
        elif what == "kiwix":
            books, bad = offline.parse_books(" ".join(f.getlist("book")) + " " + f.get("more_books", ""))
            s["books"] = books
            keep(s, "kiwix")
            if bad:
                msgs.append("Not names of Kiwix books, left out: " + ", ".join(bad))
        elif what == "ubuntu":
            vers, bad = offline.parse_ubuntu(f.get("ubuntu", ""))
            s["ubuntu"] = vers
            s["ubuntu_kinds"] = [k for k in f.getlist("ubuntu_kind") if k in offline.UBUNTU_KINDS]
            keep(s, "ubuntu")
            if bad:
                msgs.append("Ubuntu versions look like 24.04; left out: " + ", ".join(bad))
        elif what == "nvidia":
            s["nv_platforms"] = [k for k in f.getlist("nv_platform") if k in offline.NV_PLATFORMS]
            keep(s, "nvidia")
        elif what == "wheels":
            w = s["wheels"]
            w["pythons"] = [v for v in f.getlist("python") if v in offline.PYTHONS] or w["pythons"]
            w["systems"] = [v for v in f.getlist("system") if v in offline.WHEEL_SYSTEMS]
            if f.get("cuda") in offline.CUDA_CHOICES:
                w["cuda"] = f.get("cuda")
            w["sets"] = {k: f.get("set_" + k) == "on" for k, _, _ in offline.WHEEL_SETS}
            pk, bad = offline.parse_packages(f.get("extra", ""))
            w["extra"] = pk
            keep(s, "wheels")
            if bad:
                msgs.append("Not pip package names, left out: " + ", ".join(bad[:10]))
        elif what == "docker":
            s["docker"]["skip"] = [x for x in re.split(r"[\s,]+", f.get("skip", "")) if x and offline.IMAGE_RE.match(x)]
            keep(s, "docker")
        elif what == "vscode":
            ids, bad = offline.parse_extensions(f.get("extensions", ""))
            s["extensions"] = ids
            keep(s, "vscode")
            if bad:
                msgs.append("Not extension ids (publisher.name), left out: " + ", ".join(bad[:10]))
    bad_file = "The Offline kit settings (data/offline.json) couldn't be read. Nothing was changed; fix or remove the file."
    if request.headers.get("X-Requested-With") == "fetch":     # the main row saves in place as soon as a box changes
        if what != "main":
            return jsonify(ok=False, error="Unknown setting."), 400
        try:
            was = offline.settings(strict=True)["auto"]
            offline.update_settings(ch)
        except ValueError:
            return jsonify(ok=False, error=bad_file), 500
        cfg = offline.settings()
        if cfg["auto"] != was:
            offline.LOG.add("Looking for new versions by itself: " + (f"on, every {cfg['every_days']} days." if cfg["auto"] else "off."))
        return jsonify(ok=True, auto=cfg["auto"], next=_offline_auto_note(cfg))
    try:
        offline.update_settings(ch)
        flash("Saved." + (" " + " ".join(msgs) if msgs else ""))
    except ValueError:
        flash(bad_file)
    anchor = {"kiwix": "kiwix", "ubuntu": "os", "nvidia": "nvidia", "vscode": "vscode", "wheels": "wheels",
              "docker": "docker"}.get(what, "")
    return redirect(url_for("offline_page") + ("#" + anchor if anchor else ""))


@app.post("/offline/comfy-nodes")
@login_required
def offline_comfy_nodes():
    added, there, bad = [], 0, []
    for line in (request.form.get("repos") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            slug = repos.parse(line)
        except ValueError:
            bad.append(line)
            continue
        if repos.find(slug):
            there += 1
            continue
        try:
            added.append(repos.add(slug, releases=False))
        except ValueError as e:
            bad.append(f"{line} ({e})")
    msg = f"Added {len(added)} to Repos" + (f"; {there} were there already" if there else "") + "."
    if added:
        msg += (" Copying them now." if repos.start(added) else " Another check is running: they are copied at the next one (or press Check all now on Repos).")
    if bad:
        msg += " Not added: " + "; ".join(bad[:10])
    flash(msg)
    return redirect(url_for("offline_page") + "#comfyui")


@app.post("/offline/starter")
@login_required
def offline_starter():
    import fnmatch
    queued, have, problems, need = 0, 0, [], 0
    plans = []
    for s in offline.STARTER:
        try:
            files, _ = hub.list_files(s["repo"], "main")
            picked = [f for f in files if not s["files"] or any(fnmatch.fnmatch(f["path"].rsplit("/", 1)[-1], p) for p in s["files"])]
            if not picked:
                raise hub.HubError("no matching files")
            items = []
            for f in picked:
                _, full = dest_for(s["target"], s["repo"], f["path"], "")
                if os.path.isfile(full) and os.path.getsize(full) == f["size"]:
                    have += 1
                    continue
                items.append({"path": f["path"], "dest": full, "size": f["size"], "sha256": f["sha256"], "git_oid": f.get("git_oid")})
            plans.append((s, items))
            need += sum(i["size"] for i in items)
        except (hub.HubError, requests.RequestException) as e:
            problems.append(f"{s['repo']}: {e}")
    if need + jobs.pending_bytes() > disk()["free"]:
        flash(f"Not queued: needs {fmt_size(need)} plus the queue, and only {fmt_size(disk()['free'])} is free.")
        return redirect(url_for("offline_page") + "#starter")
    for s, items in plans:
        if items:
            queued += jobs.add(f"{s['repo']}@main", s["repo"], "main", items, s["target"])
    library.invalidate()
    flash(f"Queued {queued} file(s) ({fmt_size(need)})" + (f"; {have} already in the archive" if have else "") + "."
          + (" Couldn't queue: " + "; ".join(problems) if problems else ""))
    return redirect(url_for("downloads") if queued else url_for("offline_page") + "#starter")


@app.get("/logs/<name>.txt")
@login_required
def log_file(name):
    """One activity log as plain text, for the Copy log buttons (no tokens are ever logged)."""
    if name not in LOGS:
        abort(404)
    return Response(LOGS[name]().text(), mimetype="text/plain; charset=utf-8")


@app.get("/repos/delete")
@login_required
def repos_delete_preview():
    r = _repo_or_404(request.args.get("slug"))
    p = repos.delete_preview(r["slug"])
    code = delcode.issue(("repo", r["slug"]))
    parts = ", ".join(f"{x['what']} {fmt_size(x['bytes'])}" for x in p["parts"]) or "nothing copied yet"
    msg = (f"Delete {r['slug']} from the NAS for good?\n\nThis deletes its copy ({parts}; {fmt_size(p['bytes'])} in "
           "all) and takes it off the list. Use Download .zip first if you want to keep the files somewhere else."
           f"\n\nThis can't be undone. To delete it, type this code: {code}")
    return jsonify(ok=True, message=msg, code_len=len(code))


@app.post("/repos/delete")
@login_required
def repos_delete():
    r = _repo_or_404(request.form.get("slug"))
    if not delcode.take(("repo", r["slug"]), request.form.get("code")):
        flash(f"Not deleted: the code didn't match (or it was more than 5 minutes old). {r['slug']} is still on "
              "the NAS; press Delete again for a new code.")
        return redirect(url_for("repos_page"))
    try:
        d = repos.delete(r["slug"])
        flash(f"Deleted {r['slug']} from the NAS ({fmt_size(d['bytes'])} freed) and took it off the list.")
    except (repos.RepoError, OSError) as e:
        flash(f"{r['slug']}: not deleted: {e}")
    return redirect(url_for("repos_page"))


@app.post("/repos/remove")
@login_required
def repos_remove():
    r = _repo_or_404(request.form.get("slug"))
    repos.remove(r["slug"])
    flash(f"Took {r['slug']} off the list. Its copy stays on the NAS in {repos.FOLDER}/{r['slug']}.git; "
          "delete that folder by hand if you don't want it.")
    return redirect(url_for("repos_page"))


@app.post("/repos/settings")
@login_required
def repos_settings():
    try:
        repos.save_schedule(request.form.get("auto") == "on", request.form.get("every_hours", "24"),
                            request.form.get("release_files"))
        flash("Saved the schedule.")
    except ValueError as e:
        flash(f"Not saved: {e}")
    return redirect(url_for("repos_page"))


@app.get("/api/repos")
@login_required
def api_repos():
    st = repos.status()
    return jsonify(running=st["running"], current=st["current"], log=st["log"][-40:])


@app.get("/repos/zip/<owner>/<name>")
@login_required
def repos_zip(owner, name):
    r = _repo_or_404(f"{owner}/{name}")
    if not r.get("head"):
        abort(404)
    try:
        body = repos.archive_stream(r["slug"])
    except ValueError:
        abort(404)
    fname = f"{name}-{r['head'][:7]}.zip"
    return Response(body, mimetype="application/zip", headers={"Content-Disposition": f"attachment; filename={fname}"})


# ---------- Settings: running on a PC or laptop (no NAS) ----------
def _restart_soon():
    """Exit with RESTART_CODE once this response is out; desktop/launcher.py starts the app again."""
    if os.environ.get("APP_NO_RESTART") == "1":     # tests
        return
    threading.Timer(1.0, lambda: os._exit(RESTART_CODE)).start()


@app.route("/setup", methods=["GET", "POST"])
@login_required
def setup_page():
    if not STANDALONE:
        abort(404)
    cfg = standalone.load()
    found = standalone.detect_model_folders()
    if request.method == "POST":
        f = request.form
        try:
            raw = os.path.expanduser((f.get("archive") or "").strip().strip('"'))
            sources = {k: found[k] for k in puller.STORES if found.get(k) and f.get(f"local_{k}")}
            for k, v in sources.items():    # checked before check_archive creates the folder
                if raw and os.path.isabs(raw) and (standalone._inside(v, raw) or standalone._inside(raw, v)):
                    raise ValueError(f"The archive can't be inside the {puller.STORES[k][0]} folder or hold it.")
            if cfg.get("archive") and raw and os.path.normcase(os.path.normpath(raw)) == os.path.normcase(cfg["archive"]):
                archive, warnings = cfg["archive"], []      # unchanged: save the rest even while the drive is unplugged
            else:
                archive, warnings = standalone.check_archive(raw)
            reserve = (f.get("reserve_gb") or "").strip()
            if reserve:
                try:
                    reserve = int(reserve)
                except ValueError:
                    raise ValueError("Free space to keep: a whole number of GB.")
                if not 0 <= reserve <= 100000:
                    raise ValueError("Free space to keep: 0 to 100000 GB.")
            listen = "network" if f.get("listen") == "network" else "local"
            password = f.get("password") or cfg.get("password") or ""
            if listen == "network" and len(password) < 8:
                raise ValueError("To open the app to other computers, set a password of at least 8 characters.")
            try:
                port = int(f.get("port") or standalone.DEFAULT_PORT)
            except ValueError:
                port = 0
            if not 1024 <= port <= 65535:
                raise ValueError("Port: a number from 1024 to 65535.")
            changed = os.path.normcase(archive) != os.path.normcase(cfg.get("archive") or "")
            cfg.update(archive=archive, reserve_gb=None if reserve == "" else reserve, listen=listen, password=password, port=port)
            for k in ("hf_token", "github_token", "smb_password", "pull_token"):
                if f.get(f"clear_{k}"):
                    cfg[k] = ""
                elif (f.get(k) or "").strip():
                    cfg[k] = f.get(k).strip()
            if f.get("new_pull_token"):
                cfg["pull_token"] = secrets.token_hex(32)
            cfg["smb_username"] = (f.get("smb_username") or "").strip()
            want_auto = bool(f.get("autostart"))
            if want_auto != standalone.autostart_on():
                standalone.set_autostart(want_auto, os.environ.get("START_FILE", ""))
            if sources:
                _save_this_pc(sources)
            standalone.save(cfg)
            if changed:
                try:        # the new folder is marked (or its marker adopted) when the app starts again
                    os.remove(storage.RECORD)
                except OSError:
                    pass
            _restart_soon()
            if listen == "local" and cfg.get("pull_token"):
                warnings.append("The helper token is set, but only this computer can open the app, so other PCs' "
                                "helpers can't reach it. Choose 'Other computers on my network too' for Send to PC.")
            return render_template("restarting.html", warnings=warnings, archive=archive,
                                   port=port, listen=listen, then=url_for("pcs") if sources else url_for("downloads"))
        except ValueError as e:
            flash(str(e))
    this_pc = next((p for p in puller.load_cfg()["pcs"] if p["name"] == standalone.pc_name()), None)
    return render_template("setup.html", cfg=cfg, drives=standalone.drives(), found=found, stores=puller.STORES,
                           this_pc=this_pc, pc_name=standalone.pc_name(), system=standalone.system_label(),
                           autostart=standalone.autostart_on(), pull_token=cfg.get("pull_token") or "",
                           reserve_auto=standalone.default_reserve_gb(cfg["archive"]) if cfg.get("archive") else None)


@app.post("/setup/stop")
@login_required
def setup_stop():
    """Stop the app (for when it runs in the background after sign-in, with no window to close)."""
    if not STANDALONE:
        abort(404)
    if os.environ.get("APP_NO_RESTART") != "1":
        threading.Timer(1.0, lambda: os._exit(0)).start()
    return render_template("stopped.html")


def _save_this_pc(sources):
    """Add (or update) this computer on the PCs page with its own model folders as sources."""
    name = standalone.pc_name()
    with puller.edit_cfg() as c:
        pc = next((p for p in c["pcs"] if p["name"] == name), None)
        if pc:
            pc.setdefault("sources", {}).update(sources)
        else:
            c["pcs"] = sorted(c["pcs"] + [{"name": name, "enabled": True, "sources": sources}], key=lambda p: p["name"])


@app.post("/pcs/add-this-pc")
@login_required
def pcs_add_this_pc():
    if not STANDALONE:
        abort(404)
    found = {k: v for k, v in standalone.detect_model_folders().items() if v}
    if not found:
        flash("No LM Studio, Ollama, ComfyUI or Magnitude model folders found on this computer. Add them by hand below.")
    else:
        try:
            for v in found.values():
                puller.check_local_source(v)
        except PermissionError as e:
            flash(str(e))
            return redirect(url_for("pcs"))
        _save_this_pc(found)
        flash(f"Added {standalone.pc_name()} with " + ", ".join(puller.STORES[k][0] for k in found) +
              ". Press Pull now to back it up.")
    return redirect(url_for("pcs"))


# ---------- Make GGUF (v5.23): Hugging Face copies into GGUFs for LM Studio, done by the gguf-worker container ----------
def _gguf_pending(rel):
    """Files of this Hugging Face copy still queued or downloading."""
    base = os.path.join(MODELS_ROOT, rel) + os.sep
    return sum(1 for j in jobs.unfinished() if j["dest"].startswith(base))    # failed or stopped shards count too


def _gguf_check(name, quants=(), keep_bf16=False):
    """(info, blockers, worker) for one model."""
    w = gguf.worker()
    info = gguf.inspect(name)
    safety = None
    if info.get("ok"):
        safety, _ = _model_safety("hf", name)
        safety = safety or {"state": "none"}
    bl = gguf.blockers(info, supported=w.get("supported") if w.get("ok") else None, safety=safety,
                       pending=_gguf_pending(info["rel"]) if info.get("ok") else 0, quants=quants, keep_bf16=keep_bf16)
    info["safety"] = safety
    return info, bl, w


@app.get("/gguf")
@login_required
def gguf_page():
    name = (request.args.get("model") or "").strip()
    ctx = {"models": [], "model": name, "jobs": [], "quants": gguf.QUANTS, "contexts": gguf.CONTEXTS,
           "standalone": STANDALONE, "info": None, "blockers": [], "rows": [], "servers": [], "fix": None}
    if STANDALONE:
        return render_template("gguf.html", **ctx)
    ctx.update(models=[m["name"] for m in (library.cached() or library.scan(MODELS_ROOT)).get("hf", [])],
               jobs=gguf.listing())
    w = gguf.worker()
    ctx.update(worker=w, fix=None if w["ok"] else gguf.fix_commands(w["why"]), unwritable=gguf.writable(),
               host_app_dir=gguf.HOST_APP_DIR, host_app_dir_sh=gguf._sh(gguf.HOST_APP_DIR + "/nas"))
    if name:
        info, bl, _ = _gguf_check(name, quants=gguf.DEFAULT_QUANTS)
        ctx.update(info=info, blockers=[b for b in bl if not b.startswith("Tick")])
        if info.get("ok"):
            rows, names = gguf.table(info)
            have = gguf.existing(info)
            ctx.update(rows=rows, servers=names, have=have, out_name=gguf.out_name(info), free=gguf.free_bytes(),
                       min_free=gguf.MIN_FREE_GB, bf16=gguf.bf16_bytes(info), mm_made=gguf.has_mmproj(info),
                       mmproj=0 if gguf.has_mmproj(info) else gguf.mmproj_bytes(info),
                       rates=gguf.rates(),
                       picked=[q for q in gguf.DEFAULT_QUANTS if q not in have] or [])
    return render_template("gguf.html", **ctx)


@app.post("/gguf/make")
@login_required
def gguf_make():
    if STANDALONE:
        abort(404)
    name = (request.form.get("model") or "").strip()
    quants = [q for q in request.form.getlist("q") if q in gguf.BPW and q != "BF16"]
    keep = request.form.get("keep_bf16") == "1"
    back = redirect(url_for("gguf_page", model=name))
    info, bl, w = _gguf_check(name, quants=quants, keep_bf16=keep)
    if bl:
        flash("Not queued: " + " ".join(bl))
        return back
    err = gguf.writable()
    if err:
        flash(f"Not queued: the app can't write its Make GGUF folder (data/gguf): {err}. See Help > Make GGUF.")
        return back
    replace = request.form.get("replace") == "1"
    again = gguf.again(info, quants, keep_bf16=keep)
    if again and not replace:
        flash(f"Not queued: {', '.join(again)} {'is' if len(again) == 1 else 'are'} already made or queued for this model. "
              "Untick it, or tick \"Make ticked sizes again\" (the old file is kept beside the new one as .old-<date>).")
        return back
    # the vision projector: made once; again only with "Make ticked sizes again"
    mmproj = request.form.get("text_only") != "1" and bool(info.get("vision")) and (replace or not gguf.has_mmproj(info))
    need = gguf.space_needed(info, quants, keep, mmproj)
    free = gguf.free_bytes()
    if free is not None and free - need < gguf.MIN_FREE_GB * gguf.GIB:
        flash(f"Not queued: it needs about {need / gguf.GIB:.0f} GB while converting and "
              f"{free / gguf.GIB:.0f} GB is free ({gguf.MIN_FREE_GB:.0f} GB is always kept free for downloads).")
        return back
    job = gguf.submit(info, quants, keep_bf16=keep, mmproj=mmproj, replace=replace)
    sizes = ", ".join(quants + (["BF16"] if keep else []))
    flash(f"Queued {name} ({sizes}). It goes to LM_Studio/models/nas-converted/{job['name']}-GGUF/"
          + ("" if w.get("ok") else ". The converter isn't running yet: it starts once the gguf-worker container is up."))
    return redirect(url_for("gguf_page") + "#jobs")


@app.post("/gguf/cancel")
@login_required
def gguf_cancel():
    if STANDALONE:
        abort(404)
    flash("Stopping it: the half-made files are removed; files already in the LM Studio folder are kept." if gguf.cancel(request.form.get("id")) else "Nothing to stop.")
    return redirect(url_for("gguf_page") + "#jobs")


@app.post("/gguf/clear")
@login_required
def gguf_clear():
    if STANDALONE:
        abort(404)
    n = gguf.clear_finished()
    flash(f"Cleared {n} finished job(s). The GGUF files stay in the LM Studio folder.")
    return redirect(url_for("gguf_page") + "#jobs")


@app.get("/gguf/log/<jid>")
@login_required
def gguf_log(jid):
    text = gguf.log_text(jid) if not STANDALONE else None
    if text is None:
        abort(404)
    r = Response(text or "(nothing logged yet)", mimetype="text/plain; charset=utf-8")
    r.headers["X-Content-Type-Options"] = "nosniff"       # the converter wrote it: never let a browser sniff it as HTML
    return r


@app.get("/api/gguf")
@login_required
def api_gguf():
    if STANDALONE:
        abort(404)
    w = gguf.worker()
    return jsonify(jobs=gguf.listing(), worker={"ok": w["ok"], "why": w["why"], "busy": w.get("busy"),
                                                "paused": w.get("paused"), "build": w.get("build")})


def _gguf_done(jid, st):
    """A finished job: show the new files in the Library and safety-scan them."""
    outs = [o for o in st.get("outputs") or [] if isinstance(o, str)
            and posixpath.normpath(o) == o and o.startswith(gguf.OUT_REL + "/") and "/.gguf-work/" not in o]
    library.invalidate()
    if outs:
        try:
            scanner.scan_paths(outs)
        except Exception:
            traceback.print_exc()

if not SETUP_NEEDED:
    # in-memory "is anything running?" for the heartbeat; never touches the disks
    storage.set_busy(lambda: jobs.downloading() or bool(puller._state["running"]) or integrity._state["running"]
                     or scanner._state["running"] or dedup._state["running"] or repos._state["running"] or installers._state["running"]
                     or offline._state["running"] or mirror._state["running"])
    # PC: watch for an unplugged USB drive. NAS: nothing in the background, so idle disks can spin down
    storage.start(watch=STANDALONE)

    def _hold_everything():         # Pause everything: running work stops at its next safe point
        jobs.hold()
        puller.stop()
        integrity.stop()
        scanner.stop()
        repos.stop()
        offline.stop(by_hand=False)     # a pause only delays the Offline kit's re-run
        mirror.stop()
    storage.on_pause(_hold_everything)
    puller.start()
    if os.environ.get("INTEGRITY_AUTO", "1") != "0":
        integrity.start_scheduler()   # re-checks files that are due, once a day at the set time
    if os.environ.get("SCAN_AUTO", "1") != "0":
        scanner.start_scheduler()     # scans new downloads and PC copies, plus what is due once a day
        quarantine.start()            # looks each quarantined file up on VirusTotal (hash only)
    if not STANDALONE:
        try:
            gguf.ensure_dirs()          # before the gguf-worker container's first start, so it isn't root's
        except OSError:
            pass
        # LM_Studio/models/nas-converted (the one archive folder the worker may write) is made by the watcher once
        # the archive is connected; nothing is brought in while it isn't
        if os.environ.get("GGUF_WATCH", "1") != "0":     # tests turn it off and call finish_ready themselves
            gguf.start_watcher(_gguf_done, paused=storage.paused, connected=storage.connected)
    installers.start_auto()
    repos.start_auto()          # brings the GitHub copies up to date at the set interval
    offline.start_auto()        # the Offline kit's monthly update, only once it is turned on
    mirror.start_auto()         # the mirror's scheduled run once turned on, and carrying on an interrupted one
    if os.environ.get("INSTALLERS_AUTO", "1") != "0":
        installers.start([])     # at start: move v5.5's Installers folder into installers, list what is already there

def register_thread_dump():
    """`docker kill -s USR1 <container>` writes what every thread is doing to the container log, for a hang.
    Linux/macOS only: Windows has no SIGUSR1 (PC mode starts this file there too)."""
    import faulthandler
    import signal
    if hasattr(signal, "SIGUSR1") and hasattr(faulthandler, "register"):
        faulthandler.register(signal.SIGUSR1, all_threads=True)
        return True
    return False


if __name__ == "__main__":
    register_thread_dump()
    from waitress import serve
    serve(app, host=os.environ.get("BIND_HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")), threads=8)

