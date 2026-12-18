"""Keep GitHub repositories on the NAS, with their whole history, and bring them up to date now and then.

Each repo is a bare Git copy at  <MODELS_ROOT>/GitHub/<owner>/<name>.git  holding every branch and tag.
Anyone can make a working folder from it later:  git clone <that folder> <new folder>.

Nothing that was archived is ever lost:
  - a branch or tag that is deleted upstream, or rewritten (force-pushed), keeps its old commit under
    refs/archived/<date>/heads/<branch> (or .../tags/<tag>) before it is updated;
  - taking a repo off the list keeps its folder;
  - if a repo disappears from GitHub, the copy stays and the page says so.
Pull requests (refs/pull/*) are not copied: they can be bigger than the repo itself.
Git LFS files are fetched too when the repo's LFS box is ticked (they can be huge).
GitHub Releases (the built files, such as installers, and the release notes) are not part of Git: with a
repo's Releases box ticked they are kept in  <MODELS_ROOT>/GitHub/<owner>/<name>.releases/<tag>/ ,
the notes for every release and the files for the newest few (release_files; 0 = all).

The list and the schedule are in  <DATA_DIR>/repos.json.
"""
import base64
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

import applog
import nasload
import quarantine
import storage

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
GIT_BASE = os.environ.get("REPOS_GIT_BASE", "https://github.com")     # tests point this at local folders
TOKEN_FILE = os.path.join(DATA_DIR, "secrets", "github_token")   # saved from the Repos page (readable by the app only)
TOKEN_RE = re.compile(r"^(github_pat_|ghp_|gho_|ghu_|ghs_)[A-Za-z0-9_]{20,250}$")


_saved = {"loaded": False, "token": ""}    # the saved token, read once; this app is its only writer


def _saved_token():
    if not _saved["loaded"]:
        try:
            with open(TOKEN_FILE, encoding="utf-8") as f:
                _saved["token"] = f.read().strip()
        except OSError:
            _saved["token"] = ""
        _saved["loaded"] = True
    return _saved["token"]


def token():
    """Optional GitHub token (private repos, a higher API limit): one saved on the Repos page wins (so it can be
    replaced from the page), else GITHUB_TOKEN in .env."""
    return _saved_token() or (os.environ.get("GITHUB_TOKEN") or "").strip()


def token_info():
    """For the page: which token is in use and its last 4 characters (never the token itself), and whether
    .env also has one."""
    env = bool((os.environ.get("GITHUB_TOKEN") or "").strip())
    t = token()
    source = "saved" if _saved_token() else ("env" if env else None)
    return {"source": source, "tail": t[-4:] if t else "", "env_too": env and source == "saved"}


def check_token(t):
    """True/False if GitHub accepts the token, None if GitHub couldn't be reached to tell. Also notes its expiry."""
    try:
        r = requests.get(f"{GITHUB_API}/rate_limit", timeout=15,
                         headers={"Authorization": f"Bearer {t}", "Accept": "application/vnd.github+json",
                                  "User-Agent": "ai-models-nas-sync/1.0"})
    except requests.RequestException:
        return None
    _note_token(r, t)
    if r.status_code == 401:
        return False
    return True if r.ok else None


# What GitHub last said about the token in use: its expiry date (sent with every API answer when the token has
# one) or that it was refused. Kept in data/secrets next to the token, written only when it changes, and keyed
# by a hash of the token so a new token starts fresh. Never holds the token itself.
TOKEN_META = os.path.join(DATA_DIR, "secrets", "github_token_meta.json")
EXPIRY_WARN_DAYS = 14
EXPIRED_MSG = ("GitHub refused the token: it has expired or was revoked. Make a new one and paste it at the top of "
               "the Repos page")
_tok_meta = {"loaded": False, "data": {}}
_tok_checking = set()


def _tid(t):
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:16]


def _parse_expiry(v):
    """GitHub's github-authentication-token-expiration header ("2027-01-12 00:00:00 UTC" or "... -0700")."""
    v = (v or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S"):
        try:
            d = datetime.strptime(v, fmt)
        except ValueError:
            continue
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _read_meta():
    if not _tok_meta["loaded"]:
        try:
            with open(TOKEN_META, encoding="utf-8") as f:
                _tok_meta["data"] = json.load(f)
        except (OSError, ValueError):
            _tok_meta["data"] = {}
        _tok_meta["loaded"] = True
    return _tok_meta["data"]


def _note_token(r, t=None):
    """Record what GitHub's answer `r` says about the token it was sent with (expiry, or refused)."""
    t = t or token()
    if not t or r is None or (r.status_code != 401 and not r.ok):
        return
    old = _read_meta()
    m = dict(old) if old.get("id") == _tid(t) else {"id": _tid(t)}
    if r.status_code == 401:
        m["refused"] = True
    else:
        m.update(refused=False, known=True,
                 expires=_parse_expiry(r.headers.get("github-authentication-token-expiration")))
    if m == old:
        return
    _tok_meta.update(loaded=True, data=m)
    try:
        os.makedirs(os.path.dirname(TOKEN_META), mode=0o700, exist_ok=True)
        with open(TOKEN_META + ".tmp", "w", encoding="utf-8") as f:
            json.dump(m, f)
        os.replace(TOKEN_META + ".tmp", TOKEN_META)
    except OSError:
        pass


def token_expiry():
    """{} without a token; else known (GitHub answered with it), expires (epoch or None = no expiry date),
    days left and expired."""
    t = token()
    if not t:
        return {}
    m = _read_meta()
    if m.get("id") != _tid(t):
        return {"known": False, "expired": False, "expires": None, "days": None}
    exp = m.get("expires")
    days = (exp - time.time()) / 86400 if exp else None
    return {"known": bool(m.get("known") or m.get("refused")), "expires": exp, "days": days,
            "expired": bool(m.get("refused")) or (days is not None and days <= 0)}


def token_warning():
    """One line for the Repos page and the health check when the token has expired or expires within
    EXPIRY_WARN_DAYS days; "" otherwise."""
    e = token_expiry()
    if e.get("expired"):
        return EXPIRED_MSG + "."
    d = e.get("days")
    if d is not None and d < EXPIRY_WARN_DAYS:
        when = datetime.fromtimestamp(e["expires"]).strftime("%d %b %Y")
        left = "today" if d < 1 else f"in {int(d)} day{'s' if int(d) != 1 else ''}"
        return f"The GitHub token expires {left} ({when}). Make a new one and paste it at the top of the Repos page."
    return ""


def learn_token_expiry():
    """Ask GitHub once, in the background, about a token whose expiry isn't known yet (one set in .env)."""
    t = token()
    if not t or token_expiry().get("known") or _tid(t) in _tok_checking:
        return
    _tok_checking.add(_tid(t))
    threading.Thread(target=check_token, args=(t,), daemon=True).start()


def save_token(t):
    t = (t or "").strip()
    if not TOKEN_RE.match(t):
        raise RepoError("That doesn't look like a GitHub token (they start with github_pat_ or ghp_).")
    os.makedirs(os.path.dirname(TOKEN_FILE), mode=0o700, exist_ok=True)
    tmp = TOKEN_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(t)
    os.replace(tmp, TOKEN_FILE)
    _saved.update(loaded=True, token=t)


def clear_token():
    try:
        os.remove(TOKEN_FILE)
    except FileNotFoundError:
        pass
    _saved.update(loaded=True, token="")


MIN_FREE = float(os.environ.get("REPOS_MIN_FREE_GB", "50")) * 1024 ** 3
FOLDER = "GitHub"
DEFAULTS = {"auto": True, "every_hours": 24, "last_auto": 0, "release_files": 5, "repos": []}
RELEASE_FILES = (0, 1000)            # newest releases whose files are downloaded; 0 = all
RELEASE_PAGES = 10                   # 100 releases a page: GitHub's list stops at 1,000 releases
LIST_CAP = 1000                      # older releases are looked up one tag at a time (_older_by_tag)
TAG_LOOKUPS = 300                    # at most this many tag lookups per repo per check (API limit)
NO_RELEASE_RECHECK = 90 * 86400      # a tag that had no release is asked again after this long
INDEX_EVERY = 200                    # releases.json is written after this many changed releases (and at the end)
CHUNK = 4 * 1024 * 1024
HOURS = (1, 168)                     # check interval allowed on the page: 1 hour to a week
LOG_KEEP = 300
PASS_ENV = {"http_proxy", "https_proxy", "no_proxy", "all_proxy", "ssl_cert_file", "ssl_cert_dir", "git_ssl_cainfo"}

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")

_lock = threading.Lock()             # one run at a time
_cfg_lock = threading.RLock()        # repos.json is read-modify-written by the page and the runner
_stop = threading.Event()
_state = {"running": False, "current": "", "at": None}
LOG = applog.Log(os.path.join(DATA_DIR, "logs", "repos.log"), keep=LOG_KEEP, stamp="%d/%m %H:%M:%S ", echo="repos: ")
_proc = {"p": None}
_auto_started = False


class RepoError(ValueError):
    pass


# ---------- names and places ----------
def parse(text):
    """'owner/name', 'https://github.com/owner/name(.git)(/tree/...)', 'git@github.com:owner/name.git'
    -> 'owner/name'. Anything else raises RepoError."""
    t = (text or "").strip()
    t = re.sub(r"^git@github\.com:", "", t, flags=re.I)
    t = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", t, flags=re.I)
    if "://" in t:
        raise RepoError("Only GitHub repositories: paste a github.com link or owner/name.")
    parts = [p for p in t.split("?")[0].split("#")[0].split("/") if p]
    if len(parts) < 2:
        raise RepoError("Give the repository as owner/name or a github.com link.")
    owner, name = parts[0], parts[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not OWNER_RE.match(owner) or not NAME_RE.match(name) or name in (".", ".."):
        raise RepoError(f"{owner}/{name} isn't a valid GitHub repository name.")
    return f"{owner}/{name}"


def root():
    return os.path.join(MODELS_ROOT, FOLDER)


def path_of(slug):
    owner, name = slug.split("/", 1)
    return os.path.join(root(), owner, name + ".git")


def _url(slug):
    return f"{GIT_BASE.rstrip('/')}/{slug}.git"


# ---------- settings and list ----------
def _cfg_path():
    return os.path.join(DATA_DIR, "repos.json")


def load(strict=False):
    """strict: a file that exists but can't be read raises, so it is never replaced by an empty list."""
    try:
        with open(_cfg_path(), encoding="utf-8") as f:
            c = json.load(f)
        if not isinstance(c, dict) or not isinstance(c.get("repos", []), list):
            raise ValueError("repos.json is not in the expected shape")
    except FileNotFoundError:
        c = {}
    except (OSError, ValueError):
        if strict:
            raise
        c = {}
    for k, v in DEFAULTS.items():
        c.setdefault(k, list(v) if isinstance(v, list) else v)
    return c


def _save(c):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = _cfg_path() + f".{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=1)
    os.replace(tmp, _cfg_path())


def update(change):
    with _cfg_lock:
        c = load(strict=True)
        out = change(c)
        _save(c)
        return out


def _update_repo(slug, **kw):
    def ch(c):
        for r in c["repos"]:
            if r["slug"] == slug:
                r.update(kw)
    update(ch)


def find(slug):
    return next((r for r in load()["repos"] if r["slug"].lower() == (slug or "").lower()), None)


def add(text, lfs=False, releases=False):
    slug = parse(text)

    def ch(c):
        if any(r["slug"].lower() == slug.lower() for r in c["repos"]):
            raise RepoError(f"{slug} is already on the list.")
        c["repos"].append({"slug": slug, "enabled": True, "lfs": bool(lfs), "releases": bool(releases), "added": time.time(),
                           "checked": 0, "changed": 0, "ok": None, "result": "Not copied yet"})
        c["repos"].sort(key=lambda r: r["slug"].lower())
    update(ch)
    return slug


def remove(slug):
    """Take a repo off the list. Its folder on the NAS stays."""
    def ch(c):
        before = len(c["repos"])
        c["repos"] = [r for r in c["repos"] if r["slug"] != slug]
        return before != len(c["repos"])
    return update(ch)


def _inside_root(p):
    r = os.path.realpath(root())
    return os.path.realpath(p).startswith(r + os.sep)


def delete_preview(slug):
    """What Delete would remove for a repo: its code copy (with LFS files) and its release files and notes."""
    r = find(slug)
    if not r:
        raise RepoError(f"{slug} isn't on the list.")
    parts = []
    for p, what in ((path_of(r["slug"]), "code copy"), (releases_dir(r["slug"]), "releases")):
        if os.path.isdir(p) and not os.path.islink(p):
            parts.append({"path": p, "what": what, "bytes": _dir_size(p)})
    return {"slug": r["slug"], "parts": parts, "bytes": sum(x["bytes"] for x in parts)}


def delete(slug):
    """Take a repo off the list AND delete its copy from the NAS: the bare repo (with LFS files) and its
    release files and notes. Only after the person typed the code the page showed them."""
    with _lock:
        if _state["running"]:
            raise RepoError("A check is running; delete when it has finished, or press Stop first.")
        p = delete_preview(slug)
        freed = 0
        for part in p["parts"]:
            if not _inside_root(part["path"]):
                raise RepoError(f"{part['path']} isn't inside the {FOLDER} folder; nothing was deleted.")
        for part in p["parts"]:
            shutil.rmtree(part["path"])
            freed += part["bytes"]
        remove(p["slug"])
        try:
            os.rmdir(os.path.dirname(path_of(p["slug"])))      # the owner's folder, only if nothing else is in it
        except OSError:
            pass
    _log(f"{p['slug']}: deleted from the NAS ({freed / 1024 ** 3:.2f} GB: "
         f"{', '.join(x['what'] for x in p['parts']) or 'nothing was copied yet'}) and taken off the list")
    return {"slug": p["slug"], "bytes": freed, "parts": [x["what"] for x in p["parts"]]}


_KEEP = object()


def _release_files_value(v):
    """'' or None = use the page's setting; otherwise 0 (all) to RELEASE_FILES[1]."""
    if v in (None, ""):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise RepoError(f"Release files: a number from 0 (all) to {RELEASE_FILES[1]}, or empty for the default.")
    if not RELEASE_FILES[0] <= n <= RELEASE_FILES[1]:
        raise RepoError(f"Release files: 0 (all) to {RELEASE_FILES[1]} releases, or empty for the default.")
    return n


FILTER_TOKEN = re.compile(r"^!?[A-Za-z0-9_.*?+\-\[\]]{1,100}$")


def _filter_value(v):
    """Release file filter: wildcard patterns separated by spaces or commas, case-insensitive.
    Plain patterns keep only matching files; !pattern leaves matching files out. Empty = every file."""
    toks = [t for t in re.split(r"[\s,]+", (v or "").strip()) if t]
    if len(toks) > 30 or any(not FILTER_TOKEN.match(t) for t in toks):
        raise RepoError("File filter: wildcard patterns like *windows-amd64* or !*darwin*, separated by spaces "
                        "(letters, digits and . _ - + * ? [ ] only).")
    return " ".join(toks)


def wanted(name, flt):
    """Does the release file `name` pass the repo's file filter?"""
    toks = (flt or "").split()
    if not toks:
        return True
    n = (name or "").lower()
    inc = [t.lower() for t in toks if not t.startswith("!")]
    exc = [t[1:].lower() for t in toks if t.startswith("!")]
    if inc and not any(fnmatch.fnmatchcase(n, t) for t in inc):
        return False
    return not any(fnmatch.fnmatchcase(n, t) for t in exc)


def set_options(slug, enabled, lfs, releases=False, release_files=_KEEP, release_filter=_KEEP):
    kw = dict(enabled=bool(enabled), lfs=bool(lfs), releases=bool(releases))
    if release_files is not _KEEP:
        kw["release_files"] = _release_files_value(release_files)
    if release_filter is not _KEEP:
        kw["release_filter"] = _filter_value(release_filter)
    _update_repo(slug, **kw)


def files_kept(r, cfg=None):
    """How many of a repo's newest releases keep their files: its own number, or the page's (0 = all)."""
    n = r.get("release_files")
    return (cfg or load())["release_files"] if n is None else n


def save_schedule(auto, every_hours, release_files=None):
    h = int(every_hours)
    if not HOURS[0] <= h <= HOURS[1]:
        raise RepoError(f"Check every {HOURS[0]} to {HOURS[1]} hours.")
    n = None
    if release_files not in (None, ""):
        n = int(release_files)
        if not RELEASE_FILES[0] <= n <= RELEASE_FILES[1]:
            raise RepoError(f"Release files: 0 (all) to {RELEASE_FILES[1]} releases.")

    def ch(c):
        c.update(auto=bool(auto), every_hours=h)
        if n is not None:
            c["release_files"] = n
    update(ch)


# ---------- running git ----------
def _env():
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": tempfile.gettempdir(),
           "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_LFS_SKIP_SMUDGE": "1"}
    if os.name == "nt":
        # Windows programs need these to start at all; the user's own git config is still left out (HOME)
        env.update({k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
                    if k in os.environ})
        env["HOME"] = env["USERPROFILE"] = tempfile.gettempdir()
    else:
        env["GIT_ASKPASS"] = "/bin/false"
    # a proxy or CA set for the container still applies; the app's other secrets (.env) are not passed on
    env.update({k: v for k, v in os.environ.items() if k.lower() in PASS_ENV})
    conf = [("safe.directory", "*"),
            # give up on a connection that stalls (under 1 KB/s for 10 minutes), never on a slow big one
            ("http.lowSpeedLimit", "1000"), ("http.lowSpeedTime", "600")]
    if token() and GIT_BASE.startswith("https://github.com"):
        # in the environment, not on the command line, so it never shows in a process list or the log
        basic = base64.b64encode(f"x-access-token:{token()}".encode()).decode()
        conf.append(("http.https://github.com/.extraheader", f"Authorization: Basic {basic}"))
    env["GIT_CONFIG_COUNT"] = str(len(conf))
    for i, (k, v) in enumerate(conf):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _signal(p, sig):
    """Signal git and the helpers it started (git-remote-https, git-lfs), which keep its output open."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(p.pid, sig)
        elif sig == getattr(signal, "SIGKILL", None):
            p.kill()
        else:
            p.terminate()
    except (ProcessLookupError, PermissionError):
        pass


def _end(p):
    """Ask git to stop (SIGTERM lets it remove its .lock files); kill it only if it doesn't within 10 s."""
    if p.poll() is None:
        _signal(p, signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            _signal(p, getattr(signal, "SIGKILL", signal.SIGTERM))


def _low_space():
    return _free() < MIN_FREE


PROGRESS_EVERY = 60                  # a long fetch logs its size this often (seconds)
STALL = int(os.environ.get("REPOS_STALL_MIN", "30")) * 60     # a fetch whose folder doesn't grow this long is stopped
GIT_TIMEOUT = 20 * 60                # any other git step (local work, or a quick question to GitHub) gets this long
# optional ceiling for one fetch or LFS fetch, however busy (0 = none: the stall check already ends a hung one,
# and a first copy that is stopped starts again from nothing, so a ceiling could keep a huge copy from ever finishing)
MAX_COPY = int(os.environ.get("REPOS_MAX_HOURS", "0")) * 3600
QUIET_LOG = 600                      # with nothing logged for this long, the log says which step is running
WATCH_EVERY = 30


def git(args, cwd=None, check=True, timeout=None, guard_space=False):
    """Run git; returns stdout. Stop (the button) ends a running fetch.
    guard_space (the long fetches): also stop it if the models volume drops below the free-space floor,
    log the copy's size every minute, and stop it if the folder hasn't grown for STALL (a hang)."""
    if timeout is None:              # nothing may run forever: a hung step would hold up every repo after it
        timeout = (MAX_COPY or None) if guard_space else GIT_TIMEOUT
    _state.update(step="git " + " ".join(args[:2] if args[:1] == ["lfs"] else args[:1]), step_at=time.time())
    p = subprocess.Popen(["git", *args], cwd=cwd, env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, start_new_session=hasattr(os, "killpg"))
    _proc["p"] = p
    start = time.monotonic()
    end = start + timeout if timeout else None
    low = stalled = False
    what = "fetching LFS files" if args[:2] == ["lfs", "fetch"] else f"running git {args[0]}"
    label = _state.get("current") or "git"
    size = last_size = _dir_size(cwd) if guard_space and cwd else 0
    life = _group_activity(p.pid) if guard_space else None
    last_report = grew_at = start
    try:
        while True:
            try:
                out, err = p.communicate(timeout=5)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if end and now > end:
                    _end(p)
                    p.communicate()
                    raise RepoError(f"git {args[0]} took too long")
                if not guard_space:
                    continue
                if _low_space():
                    low = True
                    _end(p)
                    continue
                if now - last_report >= PROGRESS_EVERY:
                    size = _dir_size(cwd) if cwd else 0
                    busy = _group_activity(p.pid)       # CPU or reads/writes: git indexing a big pack
                    if size != last_size or (busy is not None and busy != life):
                        grew_at = now
                    life = busy
                    _log(f"{label}: still {what} ({(now - start) / 60:.0f} min, {_human(size)} so far, "
                         f"+{_human(max(size - last_size, 0))} in the last minute)")
                    last_size, last_report = size, now
                    if now - grew_at >= STALL:          # no growth and no CPU or disk work at all
                        stalled = True
                        _end(p)
    finally:
        _proc["p"] = None
    if stalled:
        raise RepoError(f"Stopped {what}: the copy hadn't grown for {STALL // 60} minutes (a stuck connection?). "
                        "It starts again at the next check.")
    if low:
        raise RepoError(f"Stopped: free space fell below the {MIN_FREE / 1024 ** 3:.0f} GB kept for models "
                        "(REPOS_MIN_FREE_GB in .env).")
    if _stop.is_set() and p.returncode:
        raise RepoError("stopped")
    if check and p.returncode:
        raise RepoError(_clean_error((err or out).decode("utf-8", "replace"), f"git {args[0]} failed ({p.returncode})"))
    return out.decode("utf-8", "replace")


def _group_activity(pgid):
    """CPU ticks plus bytes read and written by git and its helpers (its process group), from /proc; None where
    there is no /proc. Lets the stall check tell git working (resolving deltas after a big fetch, which doesn't
    grow the folder) from git hung."""
    if not os.path.isdir("/proc"):
        return None
    total = 0
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            if int(fields[2]) != pgid:                  # field 5 of stat (pgrp), counted after the ") "
                continue
            total += int(fields[11]) + int(fields[12])  # utime + stime
            with open(f"/proc/{pid}/io", encoding="utf-8") as f:
                for line in f:
                    if line.startswith(("rchar:", "wchar:")):
                        total += int(line.split()[1])
        except (OSError, ValueError, IndexError):
            continue
    return total


def _human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


STALE_LOCK = 3600


def _clear_stale_locks(path):
    """Only this app writes to these copies, one run at a time, so a .lock file an hour old is
    left over from a run that was killed. Left in place, it would make every later check fail."""
    now = time.time()
    found = [os.path.join(path, f) for f in os.listdir(path) if f.endswith(".lock")]     # packed-refs, config, HEAD
    for dp, _ds, fs in os.walk(os.path.join(path, "refs")):
        found += [os.path.join(dp, f) for f in fs if f.endswith(".lock")]
    for fp in found:
        try:
            if now - os.lstat(fp).st_mtime > STALE_LOCK:
                os.remove(fp)
                _log(f"Removed a stale lock left by a stopped run: {os.path.relpath(fp, path)}")
        except OSError:
            pass


def _clean_error(text, fallback):
    """One readable line from git's error output."""
    t = text.lower()
    if token() and ("invalid username or token" in t or "invalid credentials" in t
                    or ("authentication failed" in t and token_expiry().get("expired"))):
        return EXPIRED_MSG + "."
    if ("repository not found" in t or "does not appear to be a git repository" in t
            or "could not read username" in t or "authentication failed" in t):
        return "Not found on GitHub (deleted, renamed or private)."
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    msg = next((x for x in lines if x.lower().startswith(("fatal:", "error:"))), lines[-1] if lines else fallback)
    if "could not resolve host" in t or "unable to access" in t:
        return "Couldn't reach GitHub: " + msg
    return msg


def has_lfs():
    return shutil.which("git-lfs") is not None


def _refs(path, prefix="refs/"):
    """{refs/heads/x or refs/tags/y: sha} under prefix (refs/ = the archive's own; refs/incoming/ = just fetched)."""
    out = git(["for-each-ref", "--format=%(refname) %(objectname)", prefix + "heads", prefix + "tags"], cwd=path)
    pairs = (line.split(" ", 1) for line in out.splitlines() if " " in line)
    return {"refs/" + r[len(prefix):]: sha for r, sha in pairs}


def _git_stdin(args, text, cwd):
    _state.update(step="git " + args[0], step_at=time.time())
    try:
        p = subprocess.run(["git", *args], cwd=cwd, env=_env(), input=text.encode(), capture_output=True,
                           timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RepoError(f"git {args[0]} took too long") from None
    if p.returncode:
        raise RepoError(_clean_error(p.stderr.decode("utf-8", "replace"), f"git {args[0]} failed"))


def _is_ancestor(path, old, new):
    try:
        p = subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=path, env=_env(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False                 # unsure: the old version is kept under refs/archived, which is always safe
    return p.returncode == 0


def _dir_size(path):
    n = 0
    for dp, _ds, fs in os.walk(path):
        for f in fs:
            try:
                n += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return n


def _meta(slug):
    """Description, size (bytes) and archived flag from GitHub's API; {} when it can't be reached."""
    try:
        h = {"Accept": "application/vnd.github+json", "User-Agent": "ai-models-nas-sync/1.0"}
        if token():
            h["Authorization"] = f"Bearer {token()}"
        r = requests.get(f"{GITHUB_API}/repos/{slug}", headers=h, timeout=15)
        _note_token(r)
        if r.status_code != 200:
            return {}
        j = r.json()
        return {"description": (j.get("description") or "")[:300], "remote_size": int(j.get("size") or 0) * 1024,
                "upstream_archived": bool(j.get("archived")), "stars": int(j.get("stargazers_count") or 0)}
    except Exception:
        return {}


def _free():
    try:
        return shutil.disk_usage(MODELS_ROOT).free
    except OSError:
        return 0


def _log(msg):
    LOG.add(msg)
    _state["logged"] = time.time()


def _step(name):
    """What the check is doing now, for the "still working" line (git() sets it for each git command)."""
    _state.update(step=name, step_at=time.time())


def _watch(run_id):
    """While check `run_id` runs: if nothing was logged for QUIET_LOG, say which repo and step it is on, so a
    slow or stuck step is visible (and Stop can be pressed) instead of a silent "checking..." line. Ends with
    its run, even if a new check starts while it sleeps."""
    while _state["running"] and _state.get("run") == run_id:
        time.sleep(WATCH_EVERY)
        now = time.time()
        if (_state["running"] and _state.get("run") == run_id and _state.get("current")
                and now - _state.get("logged", now) >= QUIET_LOG):
            mins = (now - _state.get("step_at", now)) / 60
            _log(f"{_state['current']}: still working ({_state.get('step') or 'starting'}, {mins:.0f} min so far)")


# ---------- one repo ----------
def sync_one(slug, lfs=False):
    """Copy a repo the first time, or bring it up to date. Returns (changed, summary, info for the list)."""
    final = path_of(slug)
    real_root = os.path.realpath(root())
    if os.path.commonpath([real_root, os.path.realpath(final)]) != real_root:
        raise RepoError("Unsafe folder name.")
    _step("asking GitHub about the repo")
    meta = _meta(slug)
    new = not os.path.isdir(final)
    need = meta.get("remote_size", 0) if new else 0     # GitHub's size is a rough guide for a first copy
    if _free() - need < MIN_FREE:
        raise RepoError(f"Not enough free space: the NAS keeps {MIN_FREE / 1024 ** 3:.0f} GB free for models "
                        f"(REPOS_MIN_FREE_GB in .env).")
    work = final
    if new:
        os.makedirs(os.path.dirname(final), exist_ok=True)
        work = os.path.join(os.path.dirname(final), f".{os.path.basename(final)}.partial-{secrets.token_hex(3)}")
        git(["init", "--bare", "--quiet", work])
        git(["remote", "add", "origin", _url(slug)], cwd=work)
        git(["config", "gc.pruneExpire", "never"], cwd=work)   # never drop history, even unreachable bits
    else:
        _clear_stale_locks(work)
        git(["remote", "set-url", "origin", _url(slug)], cwd=work)
    try:
        # fetch into refs/incoming first; the archive's own branches and tags only change in step 3, all at once,
        # so a stop or a crash part-way leaves them as they were and the next check starts again cleanly
        git(["fetch", "--prune", "--no-tags", "--quiet", "origin",
             "+refs/heads/*:refs/incoming/heads/*", "+refs/tags/*:refs/incoming/tags/*"], cwd=work, guard_space=True)
        before = _refs(work)
        after = _refs(work, "refs/incoming/")
        # keep whatever upstream deleted or rewrote
        stamp = time.strftime("%Y%m%d-%H%M%S")
        kept = 0
        for ref, old in before.items():
            cur = after.get(ref)
            if cur == old or (cur and _is_ancestor(work, old, cur)):
                continue
            git(["update-ref", f"refs/archived/{stamp}/{ref[len('refs/'):]}", old], cwd=work)
            kept += 1
        moves = [f"update {r} {sha}" for r, sha in after.items() if before.get(r) != sha]
        moves += [f"delete {r} {sha}" for r, sha in before.items() if r not in after]
        if moves:
            _git_stdin(["update-ref", "--stdin"], "\n".join(moves) + "\n", cwd=work)   # all or nothing
        # HEAD follows upstream's default branch
        try:                         # a quick question to GitHub; if it doesn't answer, HEAD stays as it was
            head = git(["ls-remote", "--symref", "origin", "HEAD"], cwd=work, check=False, timeout=120)
        except RepoError:
            head = ""
        m = re.search(r"^ref: (refs/heads/\S+)\s+HEAD", head, re.M)
        if m and m.group(1) in after:
            git(["symbolic-ref", "HEAD", m.group(1)], cwd=work)
        elif after and git(["symbolic-ref", "-q", "HEAD"], cwd=work, check=False).strip() not in after:
            first = next((r for r in ("refs/heads/main", "refs/heads/master") if r in after),
                         next((r for r in sorted(after) if r.startswith("refs/heads/")), None))
            if first:
                git(["symbolic-ref", "HEAD", first], cwd=work)
        lfs_note = ""
        if lfs:
            if has_lfs():
                if _low_space():
                    raise RepoError(f"Not enough free space for the LFS files: the NAS keeps {MIN_FREE / 1024 ** 3:.0f} GB "
                                    "free for models (REPOS_MIN_FREE_GB in .env).")
                git(["lfs", "fetch", "--all", "origin"], cwd=work, guard_space=True)
                lfs_note = ", LFS files fetched"
            else:
                lfs_note = ", LFS skipped (git-lfs isn't installed)"
        if meta.get("description"):
            with open(os.path.join(work, "description"), "w", encoding="utf-8") as f:
                f.write(meta["description"] + "\n")
    except BaseException:
        if new:
            shutil.rmtree(work, ignore_errors=True)
        raise
    if new:
        os.replace(work, final)
    added = sum(1 for r in after if r not in before)
    moved = sum(1 for r in after if r in before and after[r] != before[r])
    gone = sum(1 for r in before if r not in after)
    changed = new or bool(added or moved or gone)
    info = {"branches": sum(r.startswith("refs/heads/") for r in after),
            "tags": sum(r.startswith("refs/tags/") for r in after), "size": _dir_size(final)}
    last = git(["log", "-1", "--format=%H %ct", "HEAD"], cwd=final, check=False).split()
    if len(last) == 2:
        info.update(head=last[0], head_date=int(last[1]))
    info.update({k: v for k, v in meta.items() if k in ("description", "upstream_archived", "stars")})
    if new:
        summary = f"Copied: {info['branches']} branch(es), {info['tags']} tag(s){lfs_note}"
    elif changed:
        bits = [f"{added} new", f"{moved} updated"] + ([f"{gone} deleted upstream"] if gone else [])
        summary = "Updated: " + ", ".join(bits) + (f"; {kept} old version(s) kept under refs/archived" if kept else "") + lfs_note
    else:
        summary = "Up to date" + lfs_note
    return changed, summary, info


# ---------- GitHub Releases: built files and release notes ----------
def releases_dir(slug):
    owner, name = slug.split("/", 1)
    return os.path.join(root(), owner, name + ".releases")


def _trim_plan(slug, keep, flt=""):
    """Release files outside the newest `keep` releases, and files the repo's filter leaves out:
    [(folder, [(path, size)])]. Notes (RELEASE*.md) and releases.json are never in it.
    keep 0 = every release keeps its files, so only the filter can trim."""
    base = releases_dir(slug)
    if (not keep and not flt) or not os.path.isdir(base):
        return []
    try:
        with open(os.path.join(base, "releases.json"), encoding="utf-8") as f:
            idx = json.load(f)
    except (OSError, ValueError):
        return []
    # the same order the last check used to pick which releases get files (releases-rank.json), then any
    # release it didn't list (deleted upstream, or older), newest first
    try:
        with open(os.path.join(base, "releases-rank.json"), encoding="utf-8") as f:
            rank = [str(x) for x in json.load(f)]
    except (OSError, ValueError):
        rank = []
    pos = {rid: i for i, rid in enumerate(rank)}
    ids = sorted(idx, key=lambda rid: (0, pos[rid], "") if rid in pos else (1, 0, _neg(idx[rid].get("published"))))
    real_base = os.path.realpath(base)
    plan = []
    for i, rid in enumerate(ids):
        old = bool(keep) and i >= keep
        if not old and not flt:
            continue
        folder = idx[rid].get("folder")
        d = os.path.join(base, folder or "")
        # never follow a link: the folder must really be a folder directly inside this repo's .releases folder
        if (not folder or os.path.islink(d) or not os.path.isdir(d)
                or os.path.dirname(os.path.realpath(d)) != real_base):
            continue
        files = []
        for n in sorted(os.listdir(d)):
            fp = os.path.join(d, n)
            if n.startswith("RELEASE") or not os.path.isfile(fp) or os.path.islink(fp):
                continue
            base_name = n[:-len(".sha256")] if n.endswith(".sha256") else n
            if not old and wanted(base_name, flt):
                continue
            files.append((fp, os.path.getsize(fp)))
        if files:
            plan.append((folder, files))
    return plan


def _neg(date):
    """Sort key: newest date first when sorting ascending."""
    return "".join(chr(0x10FFFF - ord(c)) for c in (date or ""))


def trim_preview(slug):
    r = find(slug)
    keep = files_kept(r)
    plan = _trim_plan(slug, keep, r.get("release_filter") or "")
    return {"keep": keep, "releases": len(plan), "files": sum(1 for _, f in plan for fp, _ in f if not fp.endswith(".sha256")),
            "bytes": sum(sz for _, f in plan for _, sz in f)}


def trim_releases(slug, expect_keep=None, expect_files=None):
    """Delete the release files of releases older than the repo's newest N (its setting). Release notes and
    releases.json stay; the index marks the files as trimmed. Only ever run when the person asks for it."""
    base = releases_dir(slug)
    idx_path = os.path.join(base, "releases.json")
    with _lock:
        if _state["running"]:
            raise RepoError("A check is running; trim when it has finished.")
        r = find(slug)
        keep = files_kept(r)
        plan = _trim_plan(slug, keep, r.get("release_filter") or "")
        n_files = sum(1 for _, f in plan for fp, _ in f if not fp.endswith(".sha256"))
        if (expect_keep is not None and expect_keep != keep) or (expect_files is not None and expect_files != n_files):
            raise RepoError("Something changed since the preview; press Trim release files again to see the new list.")
        try:
            with open(idx_path, encoding="utf-8") as f:
                idx = json.load(f)
        except (OSError, ValueError):
            idx = {}
        by_folder = {e.get("folder"): e for e in idx.values()}
        files = freed = 0
        for folder, items in plan:
            e = by_folder.get(folder) or {}
            for fp, size in items:
                try:
                    os.remove(fp)
                except FileNotFoundError:
                    continue
                files += not fp.endswith(".sha256")      # a file's .sha256 goes with it, not counted apart
                freed += size
                name = os.path.basename(fp)
                if name in e.get("files", {}):
                    e.setdefault("trimmed", {})[name] = dict(e["files"].pop(name), trimmed_at=time.time())
        if plan:
            with open(idx_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(idx, f, indent=1)
            os.replace(idx_path + ".tmp", idx_path)
    _update_repo(slug, release_size=_dir_size(base))
    _log(f"{slug}: trimmed {files} release file(s) ({freed / 1024 ** 3:.2f} GB) from {len(plan)} release(s) "
         f"older than the newest {keep}; release notes kept")
    return {"keep": keep, "releases": len(plan), "files": files, "bytes": freed}


def trim_all_preview():
    """Trim release files for every repo at once: what each repo's own Trim would delete, and the totals."""
    out = []
    for r in load()["repos"]:
        if not r.get("releases"):
            continue
        p = trim_preview(r["slug"])
        if p["files"]:
            out.append(dict(p, slug=r["slug"]))
    plan_id = hashlib.sha256("\n".join(sorted(f"{p['slug']}:{p['keep']}:{p['files']}" for p in out)).encode()).hexdigest()[:16]
    return {"repos": out, "files": sum(p["files"] for p in out), "bytes": sum(p["bytes"] for p in out),
            "releases": sum(p["releases"] for p in out), "plan": plan_id}


def trim_all(expect_plan):
    """Run each repo's Trim, as previewed. Nothing is deleted if the plan changed since the preview (a check
    ran, or a setting changed): the person is asked again. Stops at the first repo that can't be trimmed."""
    plan = trim_all_preview()
    if not expect_plan or expect_plan != plan["plan"]:      # every repo's count, not only the total, as previewed
        raise RepoError("What would be trimmed changed since you looked (a check ran or a setting changed). "
                        "Nothing was deleted; press Trim all again to see the new numbers.")
    done = {"repos": 0, "files": 0, "bytes": 0, "releases": 0}
    for p in plan["repos"]:
        try:
            d = trim_releases(p["slug"], p["keep"], p["files"])
        except RepoError as e:
            if not done["repos"]:
                raise
            raise RepoError(f"Trimmed {done['files']} file(s), {done['bytes'] / 1024 ** 3:.2f} GB, from "
                            f"{done['repos']} repo(s), then stopped at {p['slug']}: {e}") from None
        done["repos"] += 1
        for k in ("files", "bytes", "releases"):
            done[k] += d[k]
    return done


def _safe_name(n, fallback):
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(n or "")).strip(" .")
    return n[:150] or fallback


def _gh_headers(accept="application/vnd.github+json"):
    h = {"Accept": accept, "User-Agent": "ai-models-nas-sync/1.0"}
    if token():
        h["Authorization"] = f"Bearer {token()}"
    return h


def _rate_left(r, left):
    try:
        return int(r.headers.get("X-RateLimit-Remaining"))
    except (TypeError, ValueError):
        return left


def _list_releases(slug, known, newest_files=5):
    """Releases from GitHub's API, newest first. Stops paging at a page that holds only releases already kept,
    once it has the newest `newest_files` (0 = all: then every page is read, so raising the number later
    still reaches older releases). Returns (releases, capped, API calls left): capped = GitHub's list ended at
    its 1,000-release limit (it answers 422 past it), so older releases need a lookup per tag."""
    out, capped, left = [], False, None
    for page in range(1, RELEASE_PAGES + 2):
        if (page - 1) * 100 >= LIST_CAP:
            capped = True
            break
        r = requests.get(f"{GITHUB_API}/repos/{slug}/releases?per_page=100&page={page}", headers=_gh_headers(),
                         timeout=30)
        left = _rate_left(r, left)
        _note_token(r)
        if r.status_code == 401 and token():
            raise RepoError(EXPIRED_MSG)
        if r.status_code == 404:
            raise RepoError("GitHub has no releases list for this repo (deleted, renamed or private)")
        if r.status_code in (403, 429):
            raise RepoError("GitHub's API limit was reached; it tries again at the next check "
                            "(a GitHub token, set at the top of the Repos page, raises the limit)")
        if r.status_code == 422 and page > 1:       # past the list's limit: the normal end, not an error
            capped = True
            break
        r.raise_for_status()
        rows = [x for x in r.json() if not x.get("draft")]
        out += rows
        enough = newest_files and len(out) >= newest_files
        if len(r.json()) < 100 or (enough and rows and all(str(x.get("id")) in known for x in rows)):
            break
    return out, capped, left


def _older_by_tag(slug, have_tags, no_release, budget):
    """Releases past GitHub's 1,000-release list, found by looking up the copy's tags one at a time, newest
    tag first. Tags without a release go into no_release ({tag: when}) and are asked again only after
    NO_RELEASE_RECHECK, once the new tags are done. Returns (releases found, tags still to look up)."""
    path = path_of(slug)
    if not os.path.isdir(path):
        return [], 0
    tags = git(["for-each-ref", "--sort=-creatordate", "--format=%(refname:strip=2)", "refs/tags"],
               cwd=path).splitlines()
    due = time.time() - NO_RELEASE_RECHECK
    todo = [t for t in tags if t and t not in have_tags and t not in no_release]
    todo += [t for t in tags if t and t not in have_tags and t in no_release and no_release[t] < due]
    found, looked = [], 0
    for t in todo:
        if looked >= budget or _stop.is_set():
            break
        try:
            r = requests.get(f"{GITHUB_API}/repos/{slug}/releases/tags/{quote(t, safe='')}",
                             headers=_gh_headers(), timeout=30)
        except requests.RequestException as ex:
            _log(f"{slug}: looking up releases by tag stopped: {ex}")
            break
        _note_token(r)
        if r.status_code in (401, 403, 429) or r.status_code >= 500:
            break                                    # API limit or GitHub trouble: carry on next check
        looked += 1
        if r.status_code == 404:
            no_release[t] = time.time()
            continue
        if r.ok:
            rel = r.json()
            if rel.get("draft"):
                no_release[t] = time.time()
            else:
                no_release.pop(t, None)
                found.append(rel)
    return found, len(todo) - looked


def _notes(rel):
    when = (rel.get("published_at") or rel.get("created_at") or "")[:10]
    head = f"# {rel.get('name') or rel.get('tag_name')}\n\n"
    meta = (f"Tag: `{rel.get('tag_name')}`  \nPublished: {when}" + ("  \n**Pre-release**" if rel.get("prerelease") else "")
            + f"  \nSource: {rel.get('html_url') or ''}\n\n")
    return head + meta + (rel.get("body") or "_No release notes._") + "\n"


def _get_asset(a, dest):
    """Download one release file to dest, checked against GitHub's SHA-256 when it lists one."""
    url = a["browser_download_url"]
    h = {"User-Agent": "ai-models-nas-sync/1.0"}
    if token() and url.startswith("https://github.com/"):
        h["Authorization"] = f"Bearer {token()}"
    size = int(a.get("size") or 0)
    if _free() - size < MIN_FREE:
        raise RepoError(f"{a['name']}: not enough free space (the NAS keeps {MIN_FREE / 1024 ** 3:.0f} GB free for models)")
    part = dest + f".part-{secrets.token_hex(3)}"
    sha, got = hashlib.sha256(), 0
    label = f"{_state.get('current') or 'release'}: {a['name']}"
    _log(f"{label}: downloading" + (f" ({_human(size)})" if size else ""))
    start = last = time.monotonic()
    try:
        with requests.get(url, headers=h, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for b in r.iter_content(CHUNK):
                    if _stop.is_set():
                        raise RepoError("stopped")
                    f.write(b)
                    sha.update(b)
                    got += len(b)
                    if time.monotonic() - last >= PROGRESS_EVERY:      # a long file says how far it is
                        last = time.monotonic()
                        _log(f"{label}: {_human(got)}" + (f" of {_human(size)} ({got * 100 // size}%)" if size else "")
                             + f", {(last - start) / 60:.0f} min")
                    if got % (16 * CHUNK) < len(b) and _low_space():
                        raise RepoError(f"{a['name']}: stopped, free space fell below {MIN_FREE / 1024 ** 3:.0f} GB")
        want = str(a.get("digest") or "")
        if want.startswith("sha256:") and want[7:].lower() != sha.hexdigest():
            raise RepoError(f"{a['name']}: SHA-256 doesn't match GitHub's, not kept")
        if size and got != size:
            raise RepoError(f"{a['name']}: size doesn't match GitHub's, not kept")
        if os.path.exists(dest):   # a different file under the same name: only now, once the new one is checked, keep it beside
            os.replace(dest, dest + f".before-{time.strftime('%Y%m%d-%H%M%S')}")
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)
    with open(dest + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{sha.hexdigest()}  {os.path.basename(dest)}\n")
    return got


def _matches(path, a):
    """Is the file at path the asset a? Same size, and the same SHA-256 when GitHub lists one."""
    try:
        if os.path.getsize(path) != int(a.get("size") or -1):
            return False
        want = str(a.get("digest") or "")
        if not want.startswith("sha256:"):
            return True
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(CHUNK), b""):
                h.update(b)
        return h.hexdigest() == want[7:].lower()
    except OSError:
        return False


def sync_releases(slug, newest_files=5, flt=""):
    """Keep the notes of every release and the files of the newest `newest_files` (0 = all).
    Nothing kept is ever deleted. Returns (changed, summary, info for the list)."""
    base = releases_dir(slug)
    real_root = os.path.realpath(root())
    if os.path.commonpath([real_root, os.path.realpath(base)]) != real_root:
        raise RepoError("Unsafe folder name.")
    os.makedirs(base, exist_ok=True)
    idx_path = os.path.join(base, "releases.json")
    try:
        with open(idx_path, encoding="utf-8") as f:
            idx = json.load(f)
    except (OSError, ValueError):
        idx = {}
    _step("checking releases")
    _log(f"{slug}: checking releases" + (f" (files for the newest {newest_files})" if newest_files else " (files for all)"))
    rels, capped, left = _list_releases(slug, idx, newest_files)
    by_date = lambda x: x.get("published_at") or x.get("created_at") or ""
    rels.sort(key=by_date, reverse=True)
    # releases past GitHub's 1,000-release list: a lookup per tag, a few hundred per check, until all are done
    tag_path = os.path.join(base, "releases-tags.json")
    try:
        with open(tag_path, encoding="utf-8") as f:
            tag_state = json.load(f)
    except (OSError, ValueError):
        tag_state = {}
    tag_state["capped"] = bool(tag_state.get("capped") or capped)
    to_look_up = 0
    if tag_state["capped"]:
        nr = tag_state.get("no_release") or {}
        no_release = {t: time.time() for t in nr} if isinstance(nr, list) else dict(nr)
        have = {e.get("tag") for e in idx.values()} | {str(x.get("tag_name")) for x in rels}
        budget = TAG_LOOKUPS if left is None else min(TAG_LOOKUPS, left - 10)
        older, to_look_up = _older_by_tag(slug, have, no_release, budget)
        older.sort(key=by_date, reverse=True)
        rels += older
        tag_state["no_release"] = dict(sorted(no_release.items()))
        with open(tag_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(tag_state, f)
        os.replace(tag_path + ".tmp", tag_path)
    rank_path = os.path.join(base, "releases-rank.json")
    rank = [str(x.get("id")) for x in rels[:RELEASE_FILES[1]]]
    try:
        with open(rank_path, encoding="utf-8") as f:
            old_rank = json.load(f)
    except (OSError, ValueError):
        old_rank = None
    if rank and rank != old_rank:      # Trim uses the same order, so a trimmed release isn't fetched again
        with open(rank_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(rank, f)
        os.replace(rank_path + ".tmp", rank_path)
    new_notes = new_files = new_bytes = failed = 0
    used = set()
    pending = 0                        # changed releases not yet written to releases.json

    def save_index():
        nonlocal pending
        with open(idx_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(idx, f, indent=1)
        os.replace(idx_path + ".tmp", idx_path)
        pending = 0
    try:
        for i, rel in enumerate(rels):
            tag = str(rel.get("tag_name") or rel.get("id"))
            folder = _safe_name(tag, str(rel.get("id")))
            if folder in used:
                folder = f"{folder}_{rel.get('id')}"
            used.add(folder)
            d = os.path.join(base, folder)
            os.makedirs(d, exist_ok=True)
            before = json.dumps(idx.get(str(rel.get("id"))), sort_keys=True)
            e = idx.setdefault(str(rel.get("id")), {"tag": tag, "folder": folder, "files": {}})
            e.update(name=rel.get("name") or tag, published=rel.get("published_at") or rel.get("created_at"),
                     prerelease=bool(rel.get("prerelease")))
            notes = _notes(rel)
            npath = os.path.join(d, "RELEASE.md")
            old = None
            if os.path.exists(npath):
                with open(npath, encoding="utf-8") as f:
                    old = f.read()
            if old != notes:
                if old is not None:                # edited upstream: keep the old text too
                    os.replace(npath, os.path.join(d, f"RELEASE.before-{time.strftime('%Y%m%d-%H%M%S')}.md"))
                with open(npath, "w", encoding="utf-8") as f:
                    f.write(notes)
                new_notes += old is None
            if newest_files and i >= newest_files:
                assets = []
            else:
                assets = rel.get("assets") or []
            for a in assets:
                if not wanted(a.get("name"), flt):      # the repo's file filter leaves it out
                    continue
                if _stop.is_set():
                    raise RepoError("stopped")
                name = _safe_name(a.get("name"), f"asset-{a.get('id')}")
                bad = quarantine.is_disposed(a.get("digest"))
                if bad and not os.path.exists(os.path.join(d, name)):
                    continue                    # this exact file was disposed of as malware (Safety tab)
                if not (e["files"].get(name) and os.path.exists(os.path.join(d, name))):
                    _wait_quiet(slug)          # a new file to write: not while the NAS's disks are swamped
                    if _stop.is_set():
                        raise RepoError("stopped")
                dest = os.path.join(d, name)
                done = e["files"].get(name)
                same_digest = not (done or {}).get("digest") or not a.get("digest") or done["digest"] == a.get("digest")
                if done and os.path.exists(dest) and done.get("size") == a.get("size") and same_digest:
                    continue
                if not done and os.path.exists(dest) and _matches(dest, a):
                    # already here (releases.json lost or rebuilt): record it instead of downloading it again
                    e["files"][name] = {"size": os.path.getsize(dest), "digest": a.get("digest"), "at": time.time()}
                    continue
                try:
                    n = _get_asset(a, dest)
                except RepoError as ex:
                    if _stop.is_set() or "free space" in str(ex):
                        raise
                    failed += 1
                    _log(f"{slug}: release {tag}: {ex}")
                    continue
                except requests.RequestException as ex:
                    failed += 1
                    _log(f"{slug}: release {tag}: {a.get('name')}: {ex}")
                    continue
                e["files"][name] = {"size": n, "digest": a.get("digest"), "at": time.time()}
                new_files += 1
                new_bytes += n
                save_index()               # a downloaded file is recorded straight away
            if json.dumps(e, sort_keys=True) != before:
                pending += 1
                if pending >= INDEX_EVERY:
                    save_index()
    finally:
        if pending or not os.path.exists(idx_path):
            save_index()
    info = {"releases_count": len(idx), "release_size": _dir_size(base)}
    bits = [f"{len(idx)} release(s)"]
    if new_notes:
        bits.append(f"{new_notes} new")
    if new_files:
        bits.append(f"{new_files} file(s) downloaded")
    if failed:
        bits.append(f"{failed} file(s) failed, tried again next time")
    if to_look_up:
        bits.append(f"{to_look_up} older tag(s) still to look up (GitHub lists only the newest 1,000 releases; "
                    "a few hundred are looked up each check"
                    + (", or about 40 without a token: add a GitHub token at the top of the Repos page to finish sooner)" if not token() else ")"))
    return bool(new_notes or new_files), "Releases: " + ", ".join(bits), info


def _wait_quiet(slug):
    """Repo checks run in the background with nobody waiting: step aside while other work keeps the NAS's disks
    (or memory) busy, and carry on once it calms down."""
    said = []

    def note(why):
        if why and not said:
            said.append(1)
            _log(f"{slug}: waiting, the NAS is busy ({why}); carries on by itself once it calms down")
    nasload.wait_quiet(_stop, note)


# ---------- runs ----------
def _run(slugs, restore=None):
    try:
        for slug in slugs:
            if _stop.is_set():
                _log("Stopped.")
                break
            _wait_quiet(slug)                  # git fetches write a lot too: one repo at a time, and not into a busy NAS
            if _stop.is_set():
                _log("Stopped.")
                break
            if not storage.ok(max_age=0):
                _log("Stopped: " + storage.reason())
                break
            r = find(slug)
            if not r:
                continue
            _state["current"] = slug
            _log(f"{slug}: checking...")
            now = time.time()
            try:
                changed, summary, info = sync_one(slug, r.get("lfs"))
                ok = True
                if r.get("releases") and not _stop.is_set():
                    try:
                        new_rel, rel_summary, rel_info = sync_releases(slug, files_kept(r), r.get("release_filter") or "")
                        changed = changed or new_rel
                        info.update(rel_info)
                        summary += "; " + rel_summary
                    except Exception as e:
                        if storage.is_paused():     # Pause everything, not a problem with the repo
                            ok = None
                            summary += "; releases: paused, checked again after the pause"
                        else:
                            ok = False
                            summary += "; releases not checked: " + ("stopped" if _stop.is_set() else str(e) or e.__class__.__name__)
                kw = dict(info, checked=now, ok=ok, result=summary)
                if ok is None:                      # keep the repo's last result and colour
                    kw = dict(info, checked=now)
                if changed:
                    kw["changed"] = now
                _update_repo(slug, **kw)
                _log(f"{slug}: {summary}")
            except Exception as e:
                if not storage.ok(max_age=0):     # the drive went away mid-fetch: not the repo's fault
                    _log(f"{slug}: stopped, {storage.reason()}")
                    break
                msg = "Stopped" if _stop.is_set() else str(e) or e.__class__.__name__
                if os.path.isdir(path_of(slug)) and not _stop.is_set():
                    msg += " The copy on the NAS is kept as it was."
                _update_repo(slug, checked=now, ok=False, result=msg)
                _log(f"{slug}: {msg}")
    finally:
        if restore is not None and storage.is_paused():   # a scheduled check cut short by a pause runs again after it
            try:
                update(lambda x: x.update(last_auto=restore))
            except Exception as e:
                print("repos: could not reset the schedule:", e, flush=True)
        _state.update(running=False, current="", at=time.time())


def start(slugs=None, auto=False):
    """Check now in the background. slugs=None: every repo that is kept up to date.
    auto: the scheduled check; starts only if on and due. False if a run is already going."""
    with _lock:
        if _state["running"]:
            return False
        c = load(strict=True)
        if auto and (not c["auto"] or time.time() - float(c["last_auto"] or 0) < c["every_hours"] * 3600):
            return False
        if not storage.ok():        # looked at only once a check is due or asked for
            return False
        restore = c["last_auto"] if auto else None
        if auto:
            update(lambda x: x.update(last_auto=time.time()))
        if slugs is None:
            slugs = [r["slug"] for r in c["repos"] if r.get("enabled", True)]
        else:
            known = {r["slug"] for r in c["repos"]}
            slugs = [s for s in slugs if s in known]
        if not slugs:
            return False
        _stop.clear()
        _state.update(running=True, current="", run=_state.get("run", 0) + 1)
        _log(("Scheduled check: " if auto else "Checking: ") + ", ".join(slugs))
    threading.Thread(target=_run, args=(slugs, restore), name="repos", daemon=True).start()
    threading.Thread(target=_watch, args=(_state["run"],), name="repos-watch", daemon=True).start()
    return True


def stop():
    _stop.set()
    p = _proc["p"]
    if p:
        threading.Thread(target=_end, args=(p,), daemon=True).start()


def status():
    return dict(_state, log=LOG.lines())


def _auto_loop():
    while True:
        try:
            start(auto=True)
        except Exception as e:
            print("repos: scheduled check failed:", e, flush=True)
        time.sleep(300)


IN_PROGRESS = ("checking...", "checking releases", ": downloading (", ": still ", "Checking: ")


def note_restart():
    """At app start: if the saved log ends part-way through a check (the app was updated or restarted while
    it ran), say so, so the last "checking..." line isn't mistaken for a check that is still running."""
    lines = LOG.lines(1)
    if lines and any(k in lines[-1] for k in IN_PROGRESS):
        _log("The app restarted (an update or a restart of the NAS or container) while this check was running, "
             "so it stopped here. Press Check all now to finish it, or it runs at the next scheduled check.")


def start_auto():
    global _auto_started
    if os.environ.get("REPOS_AUTO", "1") == "0" or _auto_started:
        return
    _auto_started = True
    try:
        note_restart()
    except Exception as e:
        print("repos: could not read the log:", e, flush=True)
    threading.Thread(target=_auto_loop, name="repos-schedule", daemon=True).start()


def next_auto(c=None):
    c = c or load()
    if not c["auto"]:
        return None
    return float(c["last_auto"] or 0) + c["every_hours"] * 3600


# ---------- a zip of the current files ----------
def archive_stream(slug, ref="HEAD"):
    """Yield a .zip of the files at ref (default: upstream's default branch)."""
    path = path_of(slug)
    if not os.path.isdir(path):
        raise RepoError("Not copied yet.")
    if ref != "HEAD" and ref not in _refs(path):
        raise RepoError("Unknown branch or tag.")
    name = slug.split("/", 1)[1]
    p = subprocess.Popen(["git", "archive", "--format=zip", f"--prefix={name}/", ref], cwd=path, env=_env(),
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def gen():
        try:
            while True:
                b = p.stdout.read(1024 * 1024)
                if not b:
                    break
                yield b
        finally:
            p.stdout.close()
            if p.poll() is None:
                p.kill()
            p.wait()
    return gen()


def listing():
    c = load()
    for r in c["repos"]:
        r["present"] = os.path.isdir(path_of(r["slug"]))
        r["where"] = f"{FOLDER}\\{r['slug'].replace('/', chr(92))}.git"
    return c
