"""Offline kit: what it takes to set everything up again with no internet, kept in Local_AI_models/offline.

- Kiwix: offline Wikipedia, Stack Overflow, DevDocs, iFixit ... as .zim files (read with Kiwix), newest kept.
- Ubuntu install media (.iso), checked against Ubuntu's SHA256SUMS.
- NVIDIA CUDA toolkit and cuDNN, as NVIDIA's offline archives (redist), each file checked against its SHA-256.
- VS Code extensions (.vsix) from a list you paste in (the VS Code installers are on the Installers page).
- Folders for what can only be downloaded by hand (the Windows ISO, the NAS firmware), listed on the page.

Downloads resume where they stopped (a pause, a restart, the NAS going off), step aside while the NAS is busy,
and stop for Pause everything. An older version is deleted only after its newer one is complete and checked,
and only past the "keep newest" number. Nothing runs by itself unless monthly updates are turned on.
"""
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote, urlparse

import requests

import applog
import dockerpull
import nasload
import storage

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
KIWIX = os.environ.get("KIWIX_MIRROR", "https://download.kiwix.org/zim").rstrip("/")
UBUNTU = os.environ.get("UBUNTU_RELEASES", "https://releases.ubuntu.com").rstrip("/")
CUDA_REDIST = os.environ.get("CUDA_REDIST", "https://developer.download.nvidia.com/compute/cuda/redist").rstrip("/")
CUDNN_REDIST = os.environ.get("CUDNN_REDIST", "https://developer.download.nvidia.com/compute/cudnn/redist").rstrip("/")
PYTORCH_INDEX = os.environ.get("PYTORCH_INDEX", "https://download.pytorch.org/whl").rstrip("/")
PYPI_INDEX = os.environ.get("PYPI_INDEX", "https://pypi.org/simple")
COMFY_REQS = os.environ.get("COMFY_REQS", "https://raw.githubusercontent.com/comfyanonymous/ComfyUI/master/requirements.txt")
# Docker's API through the read-only docker-proxy container (lists and exports images, nothing else). Empty: no Docker
DOCKER_API = os.environ.get("DOCKER_API", "").rstrip("/")
# The pull-only proxy (compose service docker-pull): pulls an image the NAS doesn't have yet, nothing else. Empty: the
# "Pull and save" box says how to set it up
DOCKER_PULL_API = os.environ.get("DOCKER_PULL_API", "").rstrip("/")
PIP_TIMEOUT = int(os.environ.get("OFFLINE_PIP_TIMEOUT_MIN", "120")) * 60
VSCODE_GALLERY = os.environ.get("VSCODE_GALLERY", "https://marketplace.visualstudio.com/_apis/public/gallery").rstrip("/")
# keep this much free on the archive for models; a file that would go below it is left for later
MIN_FREE = float(os.environ.get("OFFLINE_MIN_FREE_GB", "100")) * 1024 ** 3
UA = "ai-models-nas-sync/1.0"
CHUNK = 4 * 1024 * 1024
BUSY_EVERY = 256 * 1024 * 1024      # look at how busy the NAS is after this much
EVERY_CHOICES = (7, 14, 30, 60, 90)

PARTS = [("docker", "Docker images"), ("nvidia", "NVIDIA CUDA and cuDNN"), ("ubuntu", "Ubuntu install media"),
         ("vscode", "VS Code extensions"), ("wheels", "Python packages"), ("kiwix", "Kiwix offline knowledge")]

# name, what it is, rough size (only where we know it), on by default
BOOKS = [
    ("wikipedia_en_all_maxi", "Wikipedia, English, with pictures", "about 110 GB", True),
    ("wikipedia_en_all_nopic", "Wikipedia, English, no pictures (smaller)", "about 50 GB", False),
    ("stackoverflow.com_en_all", "Stack Overflow, every question and answer", "about 75 GB", True),
    ("askubuntu.com_en_all", "Ask Ubuntu", "", True),
    ("superuser.com_en_all", "Super User (Windows and PC questions)", "", True),
    ("unix.stackexchange.com_en_all", "Unix and Linux", "", True),
    ("serverfault.com_en_all", "Server Fault (servers and networks)", "", False),
    ("ifixit_en_all", "iFixit repair guides", "", True),
    ("devdocs_en_python", "DevDocs: Python", "", True),
    ("devdocs_en_pytorch", "DevDocs: PyTorch", "", True),
    ("devdocs_en_numpy", "DevDocs: NumPy", "", True),
    ("devdocs_en_docker", "DevDocs: Docker", "", True),
    ("devdocs_en_git", "DevDocs: Git", "", True),
    ("devdocs_en_bash", "DevDocs: Bash", "", True),
    ("devdocs_en_javascript", "DevDocs: JavaScript", "", False),
    ("wikivoyage_en_all_maxi", "Wikivoyage travel guide", "", False),
    ("wiktionary_en_all_nopic", "Wiktionary dictionary", "", False),
    ("gutenberg_en_all", "Project Gutenberg books (very large)", "", False),
]
# ComfyUI custom nodes suggested for the Repos page: widely used ones (paste your own list on the page)
COMFY_NODES = [
    "https://github.com/Comfy-Org/ComfyUI-Manager",
    "https://github.com/ltdrdata/ComfyUI-Impact-Pack",
    "https://github.com/ltdrdata/ComfyUI-Inspire-Pack",
    "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite",
    "https://github.com/Kosinkadink/ComfyUI-AnimateDiff-Evolved",
    "https://github.com/Kosinkadink/ComfyUI-Advanced-ControlNet",
    "https://github.com/Fannovel16/comfyui_controlnet_aux",
    "https://github.com/rgthree/rgthree-comfy",
    "https://github.com/kijai/ComfyUI-KJNodes",
    "https://github.com/kijai/ComfyUI-WanVideoWrapper",
    "https://github.com/city96/ComfyUI-GGUF",
    "https://github.com/cubiq/ComfyUI_essentials",
    "https://github.com/cubiq/ComfyUI_IPAdapter_plus",
    "https://github.com/pythongosssss/ComfyUI-Custom-Scripts",
    "https://github.com/ssitu/ComfyUI_UltimateSDUpscale",
    "https://github.com/yolain/ComfyUI-Easy-Use",
    "https://github.com/crystian/ComfyUI-Crystools",
]

# Starter models: small helpers that make local AI tools work offline. files: name patterns (None = every file)
STARTER = [
    {"repo": "Systran/faster-whisper-large-v3", "what": "Speech to text (Whisper large v3, for faster-whisper)", "target": "hf", "files": None},
    {"repo": "hexgrad/Kokoro-82M", "what": "Text to speech (small, runs on a CPU)", "target": "hf", "files": None},
    {"repo": "BAAI/bge-m3", "what": "Embeddings, for searching your own documents (RAG)", "target": "hf", "files": None},
    {"repo": "Qwen/Qwen3-4B-GGUF", "what": "Small chat model that runs on a laptop CPU", "target": "lms",
     "files": ["*Q4_K_M.gguf", "*Q8_0.gguf"]},
]

# Python packages kept as wheels, for installing with pip and no internet
PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")
WHEEL_SYSTEMS = {"linux": ("Linux", ["manylinux_2_28_x86_64", "manylinux_2_27_x86_64", "manylinux_2_17_x86_64",
                                    "manylinux2014_x86_64", "linux_x86_64"]),
                 "windows": ("Windows", ["win_amd64"])}
CUDA_CHOICES = ("auto", "cu130", "cu129", "cu128", "cu126", "cpu")
WHEEL_SETS = [  # id, what, on by default
    ("torch", "PyTorch with CUDA (torch, torchvision, torchaudio)", True),
    ("comfyui", "Everything ComfyUI needs (its requirements.txt)", True),
    ("vllm", "vLLM (Linux only)", True),
    ("unsloth", "Unsloth (fine-tuning)", True),
    ("comfy_nodes", "What your ComfyUI custom nodes need (the requirements.txt of each ComfyUI repo on the Repos page)", True),
    ("app", "This app's own packages (to rebuild its Docker image)", True),
    ("tools", "Everyday tools: huggingface_hub, hf_xet, transformers, accelerate, safetensors, sentencepiece, "
              "jupyterlab, pip, setuptools, wheel", True),
]
TOOLS = ["huggingface_hub", "hf_xet", "transformers", "accelerate", "safetensors", "sentencepiece", "jupyterlab",
         "pip", "setuptools", "wheel"]
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?([<>=!~]=?[A-Za-z0-9.*+!-]+(,[<>=!~]=?[A-Za-z0-9.*+!-]+)*)?$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@*-]{0,200}$")
BOOK_DIRS = {"wikipedia", "wiktionary", "wikibooks", "wikivoyage", "wikiquote", "wikisource", "wikiversity", "wikinews",
             "devdocs", "ifixit", "gutenberg", "freecodecamp", "libretexts", "ted", "phet", "vikidia", "mooc", "zimit",
             "videos", "maps", "other"}
BOOK_RE = re.compile(r"^(?:([a-z_]+)/)?([a-z0-9][a-z0-9._-]{1,80})$")
EXT_RE = re.compile(r"^([a-z0-9][a-z0-9-]*)\.([a-z0-9][a-z0-9._-]*)$", re.I)
UBUNTU_RE = re.compile(r"^\d{2}\.\d{2}$")
NV_PLATFORMS = {"linux-x86_64": "Linux", "windows-x86_64": "Windows"}
VSIX_PLATFORMS = ("win32-x64", "linux-x64")
UBUNTU_KINDS = {"desktop": "desktop", "live-server": "server"}

LOG = applog.Log(os.path.join(DATA_DIR, "logs", "offline.log"), keep=300, stamp="%d/%m %H:%M:%S ")
_lock = threading.Lock()
_settings_lock = threading.Lock()
_stop = threading.Event()
_stop_by_hand = [False]         # Stop pressed (cancels the early re-run), as opposed to Pause everything (delays it)
# a mirror that stalls or drops the connection mid-file: ask again from where it stopped, this many times in a row
# without progress, waiting longer each time (seconds), before the file counts as failed for this run.
# A server that can't be reached at all (or answers 429/5xx) gets one short try more, so an outage doesn't hold the run.
STALL_RETRIES = int(os.environ.get("OFFLINE_STALL_RETRIES", "5"))
STALL_WAIT = 30
STALL_MAX_TOTAL = 30            # tries per file in one run; a drop after STALL_GAIN or more, joined on, doesn't count
STALL_GAIN = 1024 ** 3          # 1 GB: a connection that brought this much before it dropped was real progress
_RETRY_STATUS = (429, 500, 502, 503, 504)
# after a run with failures (or one cut short by a restart), the scheduled check runs again this many hours later,
# up to RETRY_MAX times in a row, so a part download isn't left waiting a whole month
RETRY_HOURS = 6
RETRY_MAX = 8
_NET_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
               requests.exceptions.ChunkedEncodingError)
_state = {"running": False, "part": None, "file": None, "done": 0, "total": 0, "speed": 0.0, "waiting": None,
          "at": 0, "error": None, "failures": 0, "retryable": 0}
_auto_started = False


class Stopped(Exception):
    pass


class NoRetry(RuntimeError):
    """A failure that won't go away by itself in a few hours (no free space, a checksum that doesn't match):
    logged, but no early re-run is booked for it (the regular run tries again)."""


# ---------- folders ----------
def root():
    return os.path.join(MODELS_ROOT, "offline")


def folder(*parts):
    return os.path.join(root(), *parts)


MANUAL = [  # folders for what can only be downloaded by hand: (sub-folder, what goes there, where to get it)
    (("os", "windows"), "Windows 11 (and 10) install ISO",
     "https://www.microsoft.com/software-download/windows11",
     "Microsoft only gives the ISO to a browser (the link lasts 24 hours), so the app can't fetch it: download it once "
     "there, or with Rufus's Download button (Rufus is on the Installers page). Re-download it once or twice a year "
     "for the latest updates. To install with no internet, write it to a USB stick with Rufus and tick \"Remove "
     "requirement for an online Microsoft account\" and \"Create a local account\" when Rufus asks."),
    (("os", "nas-firmware"), "Your NAS's firmware or system image",
     "", "From your NAS maker's download centre, for your exact model."),
    (("nvidia", "installers"), "NVIDIA CUDA toolkit installers (.exe, .run), if you prefer them to the archives",
     "https://developer.nvidia.com/cuda-downloads", "Pick the \"local\" installer, not \"network\"."),
    (("drivers",), "Drivers for each PC (network, Wi-Fi, chipset, storage), one folder per PC",
     "", "From each motherboard or laptop maker's support page. A fresh Windows may have no network driver, and "
     "then nothing else can be downloaded: keep at least the network driver for every PC."),
    (("other",), "Anything else you want kept for a day without internet", "", ""),
]


# ---------- settings ----------
RENAMED_BOOKS = {"wiktionary_en_all_maxi": "wiktionary_en_all_nopic"}


def _settings_path():
    return os.path.join(DATA_DIR, "offline.json")


def settings(strict=False):
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            s = json.load(f)
        if not isinstance(s, dict):
            raise ValueError("offline.json is not an object")
    except FileNotFoundError:
        s = {}
    except (OSError, ValueError):
        if strict:
            raise
        s = {}
    s.setdefault("auto", False)          # big downloads: monthly updates only once turned on
    s.setdefault("last_auto", 0)
    s.setdefault("retry_at", 0)          # an early re-run after failures (0 = none)
    s.setdefault("retries", 0)
    # the tabs that failed or didn't finish: the early re-run does only these (a hand-edited file can't break a run)
    s["retry_parts"] = [p for p, _ in PARTS if isinstance(s.get("retry_parts"), list) and p in s["retry_parts"]]
    for k in ("retry_at", "retries"):
        if not isinstance(s.get(k), (int, float)) or isinstance(s.get(k), bool) or not math.isfinite(s[k]) or s[k] < 0:
            s[k] = 0
    if s.get("every_days") not in EVERY_CHOICES:
        s["every_days"] = 30
    if not isinstance(s.get("parts"), dict):
        s["parts"] = {}
    for p, _ in PARTS:
        s["parts"].setdefault(p, True)
    if not isinstance(s.get("books"), list):
        s["books"] = [b[0] for b in BOOKS if b[3]]
    # Kiwix publishes English Wiktionary only as _nopic: an older preset name is carried over
    s["books"] = list(dict.fromkeys(RENAMED_BOOKS.get(b, b) for b in s["books"]))
    if not isinstance(s.get("ubuntu"), list):
        s["ubuntu"] = ["26.04", "24.04"]
    if not isinstance(s.get("ubuntu_kinds"), list):
        s["ubuntu_kinds"] = list(UBUNTU_KINDS)
    if not isinstance(s.get("nv_platforms"), list):
        s["nv_platforms"] = list(NV_PLATFORMS)
    if not isinstance(s.get("extensions"), list):
        s["extensions"] = []
    w = s.get("wheels") if isinstance(s.get("wheels"), dict) else {}
    s["wheels"] = {
        "pythons": [v for v in w.get("pythons", ["3.12"]) if v in PYTHONS] or ["3.12"],
        "systems": [v for v in w.get("systems", list(WHEEL_SYSTEMS)) if v in WHEEL_SYSTEMS],
        "cuda": w.get("cuda") if w.get("cuda") in CUDA_CHOICES else "auto",
        "sets": {k: bool((w.get("sets") or {}).get(k, on)) for k, _, on in WHEEL_SETS},
        "extra": [x for x in w.get("extra", []) if isinstance(x, str) and PKG_RE.match(x)],
    }
    d = s.get("docker") if isinstance(s.get("docker"), dict) else {}
    s["docker"] = {"skip": [x for x in d.get("skip", []) if isinstance(x, str) and IMAGE_RE.match(x)],
                   # well-formed entries are kept even if the registry list changed (the proxy decides at pull time)
                   "pull": [x for x in d.get("pull", []) if isinstance(x, str) and parse_image(x, True) == x][:200]}
    # pulled once already: not pulled again by itself (you may have removed it from Docker on purpose), only when
    # you press Pull and save for it again
    s["docker"]["pulled"] = [x for x in d.get("pulled", []) if x in s["docker"]["pull"]]
    if not isinstance(s.get("keep"), dict):
        s["keep"] = {}
    for k, n in (("kiwix", 1), ("ubuntu", 1), ("nvidia", 2), ("vscode", 2), ("wheels", 2), ("docker", 2)):
        v = s["keep"].get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 10:
            s["keep"][k] = n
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


def parse_books(text):
    """Book names, one per line or comma-separated: 'wikipedia_en_all_maxi', or 'dir/name' for a Kiwix folder
    the name doesn't give away. Dates and .zim are taken off. Returns (names, problems)."""
    out, bad = [], []
    for t in re.split(r"[\s,]+", text or ""):
        t = t.strip().lower()
        if not t:
            continue
        t = re.sub(r"\.zim$", "", t)
        t = re.sub(r"_\d{4}-\d{2}$", "", t)         # a file name with its date: keep the book's name
        m = BOOK_RE.match(t)
        if not m or (m.group(1) and m.group(1) not in BOOK_DIRS and m.group(1) != "stack_exchange"):
            bad.append(t)
        elif t not in out:
            out.append(t)
    return out, bad


def parse_extensions(text):
    """VS Code extension ids (publisher.name), e.g. the output of `code --list-extensions --show-versions`.
    Returns (ids, problems)."""
    out, bad = [], []
    for t in re.split(r"[\s,]+", text or ""):
        t = t.strip().split("@", 1)[0]
        if not t:
            continue
        if EXT_RE.match(t) and len(t) <= 120:
            if t.lower() not in (x.lower() for x in out):
                out.append(t)
        else:
            bad.append(t)
    return out, bad


def parse_ubuntu(text):
    out, bad = [], []
    for t in re.split(r"[\s,]+", text or ""):
        if not t:
            continue
        (out if UBUNTU_RE.match(t) else bad).append(t)
    return sorted(set(out), reverse=True), bad


# ---------- downloading ----------
def _session():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    return s


def _check_stop():
    if _stop.is_set():
        raise Stopped("stopped")
    if storage.is_paused():
        raise Stopped("everything is paused")


def _free(path):
    d = path
    while not os.path.isdir(d):
        d = os.path.dirname(d)
    return shutil.disk_usage(d).free


def _hash_file(path, h):
    with open(path, "rb") as f:
        n = 0
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
            n += len(b)
            if n % BUSY_EVERY < len(b):
                _check_stop()
                nasload.wait_quiet(_stop, note=_note_busy)
    return h


def _note_busy(why):
    _state["waiting"] = f"the NAS is busy ({why})" if why else None     # None: the wait is over


def _sidecar(dest):
    return dest + ".sha256"


def _have(dest, size=None, sha256=None):
    """A finished copy: the file is there (no .part), with the right size, and the right SHA-256 when we know it
    (from the .sha256 written when it was downloaded; a file put there by hand is trusted on its size)."""
    if not os.path.isfile(dest) or os.path.exists(dest + ".part"):
        return False
    if size is not None and os.path.getsize(dest) != size:
        return False
    if sha256:
        try:
            with open(_sidecar(dest), encoding="utf-8") as f:
                got = f.read().split()[0].lower()
            return got == sha256.lower()
        except (OSError, IndexError):
            return True             # put there by hand (e.g. the tonight script): the size matched
    return True


def fetch(http, url, dest, sha256=None, size=None, resume=True):
    """Download url to dest, resuming a .part left by an earlier try. Checks size and SHA-256 when known,
    writes <dest>.sha256, and only then moves the file into place. Returns 'have' or 'new'."""
    if _have(dest, size, sha256):
        return "have"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    name = os.path.basename(dest)
    _check_stop()
    have = os.path.getsize(part) if resume and os.path.isfile(part) else 0
    if have and size is not None and have > size:
        have = 0
    if size is not None and size > have and _free(dest) - (size - have) < MIN_FREE:
        raise NoRetry(f"{name}: not enough free space (keeping {MIN_FREE / 1024 ** 3:.0f} GB free for models), left for later")
    h = hashlib.sha256()
    if have:
        # the SHA-256 covers the whole file: read the part we have once (not again after a busy-NAS wait)
        _state.update(file=f"{name} (checking the part already downloaded)", done=0, total=have)
        _hash_file(part, h)
    tries, total_tries, best, streamed = 0, 0, have, False
    at, joined = have, True     # where the current connection started (kept over a busy-NAS re-ask), and no restart
    while True:
        _check_stop()
        headers = {"Range": f"bytes={have}-"} if have else {}
        waited, streaming = False, False
        try:
            with http.get(url, stream=True, timeout=60, headers=headers, allow_redirects=True) as r:
                encoded = "Content-Encoding" in r.headers
                if have and r.status_code == 416:
                    mode = None                         # the part is already the whole file
                else:
                    r.raise_for_status()
                    if have and r.status_code != 206:
                        have, h = 0, hashlib.sha256()    # the server ignored the range: start again (not progress)
                        joined = False
                    mode = "ab" if have else "wb"
                    left = int(r.headers.get("Content-Length") or 0) if "Content-Encoding" not in r.headers else 0
                    total = have + left if left else (size or 0)
                    if size is not None and left and total != size:
                        raise NoRetry(f"{name}: the server offers {total} bytes, expected {size}")
                    if _free(dest) - max(left, 0) < MIN_FREE:
                        raise NoRetry(f"{name}: not enough free space (keeping {MIN_FREE / 1024 ** 3:.0f} GB free for models), left for later")
                if mode:
                    _state.update(file=name, done=have, total=total, speed=0.0, waiting=None)
                    t0, d0, since = time.time(), have, have
                    streaming = True
                    with open(part, mode) as out:
                        for b in r.iter_content(CHUNK):
                            _check_stop()
                            if not b:
                                continue
                            out.write(b)
                            h.update(b)
                            have += len(b)
                            dt = time.time() - t0
                            if dt >= 2:
                                _state.update(speed=(have - d0) / dt)
                                t0, d0 = time.time(), have
                            _state["done"] = have
                            if have - since >= BUSY_EVERY:
                                since = have
                                if _free(dest) < MIN_FREE:
                                    raise NoRetry(f"{name}: stopped, free space went below {MIN_FREE / 1024 ** 3:.0f} GB (kept the part)")
                                if nasload.wait_quiet(_stop, note=_note_busy):
                                    waited = True       # the connection sat idle: ask again from where we are
                                    break
        except _NET_ERRORS + (requests.HTTPError,) as e:
            if isinstance(e, requests.exceptions.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise                           # a certificate problem won't go away by asking again
            if isinstance(e, requests.HTTPError) and getattr(e.response, "status_code", None) not in _RETRY_STATUS:
                raise
            # everything written so far is in the part and in the hash: carry on from there
            streamed = streamed or streaming
            if have > best:
                tries, best = 0, have           # further than ever before: a fresh set of tries
            tries += 1
            # a try that brought 1 GB or more since the last drop (busy-NAS re-asks included) was real progress: a slow,
            # flaky mirror can then finish a big book in one run. Only when this try joined on to the part and the next
            # one will ask from here (resume on, reply not compressed), never after the file started again from 0.
            if not (have - at >= STALL_GAIN and joined and resume and not encoded):
                total_tries += 1
            if total_tries > STALL_MAX_TOTAL:
                raise                           # small steps or restarts from 0 can't hold the run for days
            limit = STALL_RETRIES if streamed else 1    # it never started sending: one more short try
            what = (f"connection lost at {have / 1024 ** 3:.1f} GB" if streamed else "the server didn't answer")
            if streaming and (not resume or encoded):
                # no checksum to catch a bad join (resume=False), or a compressed reply whose byte offsets aren't
                # the file's: start the file again rather than join it
                have, h = 0, hashlib.sha256()
            at, joined = have, True     # the next connection starts here
            if tries > limit:
                raise
            wait = STALL_WAIT * 2 ** (tries - 1)
            _log(f"{name}: {what} ({type(e).__name__}), trying again in {wait} s ({tries} of {limit})")
            _state.update(waiting=f"{what}, trying again in {wait} s")
            _stop.wait(wait)
            _check_stop()
            _state.update(waiting=None)
            continue
        if waited:
            continue
        got = os.path.getsize(part)
        if size is not None and got != size:
            os.remove(part)
            raise NoRetry(f"{name}: got {got} bytes, expected {size}; downloading again next time")
        sha = h.hexdigest()
        if sha256 and sha != sha256.lower():
            os.remove(part)
            raise NoRetry(f"{name}: SHA-256 doesn't match the publisher's checksum, not kept")
        with open(_sidecar(dest) + ".tmp", "w", encoding="utf-8") as f:
            f.write(f"{sha}  {name}\n")
        os.replace(_sidecar(dest) + ".tmp", _sidecar(dest))
        os.replace(part, dest)
        _state.update(file=None, waiting=None)
        return "new"


def _remove(path):
    for p in (path, _sidecar(path), path + ".part"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def _listing(http, url):
    """File and folder names in a web server's directory listing."""
    r = http.get(url, timeout=30)
    r.raise_for_status()
    if len(r.content) > 20 * 1024 * 1024:
        raise RuntimeError(f"{url}: listing too large")
    names = []
    # double, single or no quotes: NVIDIA's redist listing uses href='...'
    for groups in re.findall(r"""href\s*=\s*(?:"([^"?#]*)"|'([^'?#]*)'|([^\s"'<>?#]+))""", r.text, re.I):
        href = next((g for g in groups if g), "")
        n = unquote(href.rstrip("/").rsplit("/", 1)[-1])
        if n and n not in (".", "..") and n not in names:
            names.append(n)
    return names


def _vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def _safe_rel(rel):
    """A relative path from a publisher's list, refused if it could leave its folder."""
    parts = (rel or "").replace("\\", "/").split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts) \
            or not all(re.fullmatch(r"[A-Za-z0-9._+-]+", p) for p in parts):
        raise RuntimeError(f"unsafe file name in the publisher's list: {rel!r}")
    return parts


def _log(msg):
    LOG.add(msg)


# pip output that means the network, not the package, was the problem
_PIP_NET = re.compile(r"Read timed out|ConnectionError|Connection (?:reset|refused|aborted)|Max retries exceeded|"
                      r"Temporary failure in name resolution|NewConnectionError|IncompleteRead|HTTP error 5\d\d", re.I)
# the same for Docker's own error text (registry network trouble)
_NET_TEXT = re.compile(_PIP_NET.pattern + r"|i/o timeout|TLS handshake timeout|connection reset by peer|"
                       r"no such host|toomanyrequests|unexpected EOF|50[234] ", re.I)


def _transient(e):
    """A network hiccup that asking again in a few hours may fix (a stall, a dropped or refused connection, a busy
    server). Not found, no free space, a checksum mismatch or a certificate problem won't change by themselves."""
    if isinstance(e, requests.exceptions.SSLError):
        return "CERTIFICATE_VERIFY_FAILED" not in str(e)
    if isinstance(e, _NET_ERRORS):
        return True
    return isinstance(e, requests.HTTPError) and getattr(e.response, "status_code", None) in _RETRY_STATUS


def _fail(msg, retry=None):
    """Log something that didn't work. Only a network hiccup (retry=None: judged from the exception being handled)
    books the tab's early re-run; anything else waits for the regular run."""
    _state["failures"] += 1
    if retry if retry is not None else _transient(sys.exc_info()[1]):
        _state["retryable"] += 1
    LOG.add(msg)


# ---------- Kiwix ----------
def book_dir(name):
    """The download.kiwix.org folder of a book: wikipedia_en_all_maxi -> wikipedia, stackoverflow.com_en_all ->
    stack_exchange. 'dir/name' names it."""
    if "/" in name:
        return name.split("/", 1)
    first = name.split("_", 1)[0]
    if re.search(r"\.(com|net|org)$", first) or "stackexchange" in first:
        return "stack_exchange", name
    return (first if first in BOOK_DIRS else "other"), name


def _book_files(name):
    """Local files of a book, newest first: [(date, file name)]."""
    d = folder("kiwix")
    rx = re.compile(re.escape(name) + r"_(\d{4}-\d{2})\.zim$")
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return []
    return sorted(((m.group(1), n) for n in names if (m := rx.match(n))), reverse=True)


def _run_kiwix(http, cfg):
    listings = {}
    keep = cfg["keep"]["kiwix"]
    for book in cfg["books"]:
        _check_stop()
        try:
            sub, name = book_dir(book)
            if sub not in listings:
                listings[sub] = _listing(http, f"{KIWIX}/{sub}/")
            rx = re.compile(re.escape(name) + r"_(\d{4}-\d{2})\.zim$")
            found = sorted((m.group(1), n) for n in listings[sub] if (m := rx.match(n)))
            if not found:
                stem = name.rsplit("_", 1)[0] + "_"         # wiktionary_en_all_maxi -> wiktionary_en_all_
                near = sorted({re.sub(r"_\d{4}-\d{2}\.zim$", "", n) for n in listings[sub]
                               if n.startswith(stem) and n.endswith(".zim")})
                _fail(f"Kiwix {name}: not found in {KIWIX}/{sub}/"
                      + (f" (there is: {', '.join(near[:5])})" if near else " (check the name on library.kiwix.org)"),
                      retry=False)
                continue
            date, fname = found[-1]
            url = f"{KIWIX}/{sub}/{quote(fname)}"
            sha = None
            try:
                s = http.get(url + ".sha256", timeout=30)
                if s.ok and len(s.content) < 4096:
                    m = re.match(r"\s*([0-9a-fA-F]{64})\b", s.text)
                    sha = m.group(1).lower() if m else None
            except requests.RequestException:
                pass
            dest = folder("kiwix", fname)
            got = fetch(http, url, dest, sha256=sha)
            _log(f"Kiwix {name}: {date} " + ("already kept" if got == "have" else
                 f"kept ({os.path.getsize(dest) / 1024 ** 3:.1f} GB{', SHA-256 checked' if sha else ''})"))
            for _, old in _book_files(name)[keep:]:
                storage.require(max_age=0)
                _remove(folder("kiwix", old))
                _log(f"Kiwix {name}: deleted older {old} (keeping the newest {keep})")
            # a half download of an older month (the mirror moved on) is never finished: tidy it
            for n in os.listdir(folder("kiwix")):
                if n.endswith(".zim.part") and rx.match(n[:-5]) and n[:-5] != fname:
                    os.remove(folder("kiwix", n))
        except Stopped:
            raise
        except Exception as e:
            _fail(f"Kiwix {book}: failed: {e}")


# ---------- Ubuntu ----------
def _run_ubuntu(http, cfg):
    keep = cfg["keep"]["ubuntu"]
    for rel in cfg["ubuntu"]:
        _check_stop()
        if not UBUNTU_RE.match(rel):
            continue
        try:
            names = _listing(http, f"{UBUNTU}/{rel}/")
            sums = {}
            r = http.get(f"{UBUNTU}/{rel}/SHA256SUMS", timeout=30)
            if r.ok:
                for m in re.finditer(r"^([0-9a-f]{64})\s+\*?(\S+)\s*$", r.text, re.M):
                    sums[m.group(2)] = m.group(1)
            for kind in cfg["ubuntu_kinds"]:
                if kind not in UBUNTU_KINDS:
                    continue
                rx = re.compile(r"^ubuntu-(" + re.escape(rel) + r"(?:\.\d+)*)-" + re.escape(kind) + r"-amd64\.iso$")
                found = sorted(((m.group(1), n) for n in names if (m := rx.match(n))), key=lambda x: _vkey(x[0]))
                if not found:
                    _log(f"Ubuntu {rel} {UBUNTU_KINDS[kind]}: no ISO found")
                    continue
                ver, fname = found[-1]
                if fname not in sums:
                    _log(f"Ubuntu {fname}: not in SHA256SUMS, skipped (can't be checked)")
                    continue
                dest = folder("os", "ubuntu", fname)
                got = fetch(http, f"{UBUNTU}/{rel}/{quote(fname)}", dest, sha256=sums[fname])
                _log(f"Ubuntu {fname}: " + ("already kept" if got == "have" else "kept, SHA-256 checked"))
                with open(folder("os", "ubuntu", f"SHA256SUMS-{rel}"), "w", encoding="utf-8") as f:
                    f.write(r.text)
                mine = sorted(((m.group(1), n) for n in os.listdir(folder("os", "ubuntu")) if (m := rx.match(n))),
                              key=lambda x: _vkey(x[0]), reverse=True)
                for _, old in mine[keep:]:
                    storage.require(max_age=0)
                    _remove(folder("os", "ubuntu", old))
                    _log(f"Ubuntu: deleted older {old} (keeping the newest {keep})")
        except Stopped:
            raise
        except Exception as e:
            _fail(f"Ubuntu {rel}: failed: {e}")


# ---------- NVIDIA CUDA and cuDNN ----------
def _redist(http, base):
    """NVIDIA's newest redistrib_<version>.json in a redist folder: (version, manifest)."""
    names = _listing(http, base + "/")
    vers = [m.group(1) for n in names if (m := re.fullmatch(r"redistrib_(\d+(?:\.\d+)+)\.json", n))]
    if not vers:
        raise RuntimeError(f"no redistrib_<version>.json in {base}/")
    ver = max(vers, key=_vkey)
    r = http.get(f"{base}/redistrib_{ver}.json", timeout=60)
    r.raise_for_status()
    j = r.json()
    if not isinstance(j, dict):
        raise RuntimeError("unexpected manifest")
    return ver, j


def _redist_files(manifest, platforms):
    """[(relative_path, sha256, size)] for the platforms. A component can have one archive per platform, or one per
    CUDA major version under the platform (cuDNN: cuda12, cuda13): then the newest CUDA's is taken."""
    out = []
    for comp, info in manifest.items():
        if not isinstance(info, dict):
            continue
        for plat in platforms:
            e = info.get(plat)
            if not isinstance(e, dict):
                continue
            if "relative_path" not in e:
                variants = sorted((k for k, v in e.items() if isinstance(v, dict) and "relative_path" in v), key=_vkey)
                if not variants:
                    continue
                e = e[variants[-1]]
            sha = str(e.get("sha256") or "").lower()
            try:
                size = int(e.get("size")) if e.get("size") is not None else None
            except (TypeError, ValueError):
                size = None
            out.append((e["relative_path"], sha if re.fullmatch(r"[0-9a-f]{64}", sha) else None, size))
    return out


NV_README = """NVIDIA {what} {ver}, as NVIDIA's offline archives (no installer, nothing to download later).
Each archive has a .sha256 next to it. Every archive holds one top folder (e.g. cuda_nvcc-windows-x86_64-...-archive)
with bin, include, lib ... inside: install by merging all of those into one folder.

Windows (PowerShell, in this folder):
  $d = "C:\\CUDA\\{ver}"; $t = "$env:TEMP\\cuda-unpack"; New-Item -ItemType Directory -Force $d, $t | Out-Null
  Get-ChildItem -Recurse -Filter *windows-x86_64*.zip | ForEach-Object {{ Expand-Archive $_.FullName $t -Force }}
  Get-ChildItem $t -Directory | ForEach-Object {{ Copy-Item "$($_.FullName)\\*" $d -Recurse -Force }}
  Then add C:\\CUDA\\{ver}\\bin to PATH and set CUDA_PATH=C:\\CUDA\\{ver}.
Linux (in this folder):
  sudo mkdir -p /usr/local/cuda-{ver}
  find . -path '*linux-x86_64*' -name '*.tar.xz' -exec sudo tar -xJf {{}} -C /usr/local/cuda-{ver} --strip-components=1 \\;
  Then add /usr/local/cuda-{ver}/bin to PATH and /usr/local/cuda-{ver}/lib to LD_LIBRARY_PATH.

PyTorch wheels bring their own CUDA and cuDNN: you need these only to build things (llama.cpp, flash-attn, ...).
The GPU driver itself is on the Installers page (NVIDIA driver tab).
"""


def _run_nvidia(http, cfg):
    plats = [p for p in cfg["nv_platforms"] if p in NV_PLATFORMS]
    keep = cfg["keep"]["nvidia"]
    for what, base, sub in (("CUDA", CUDA_REDIST, "cuda"), ("cuDNN", CUDNN_REDIST, "cudnn")):
        _check_stop()
        try:
            ver, man = _redist(http, base)
            label = str(man.get("release_label") or ver)
            if not re.fullmatch(r"[0-9][0-9A-Za-z._-]{0,40}", label):
                label = ver
            files = _redist_files(man, plats)
            if not files:
                raise RuntimeError("no archives for the chosen systems in the manifest")
            vdir = folder("nvidia", sub, label)
            new = have = 0
            for rel, sha, size in files:
                parts = _safe_rel(rel)
                if fetch(http, f"{base}/{rel}", os.path.join(vdir, *parts), sha256=sha, size=size) == "new":
                    new += 1
                else:
                    have += 1
            with open(os.path.join(vdir, "HOW-TO-INSTALL.txt"), "w", encoding="utf-8") as f:
                f.write(NV_README.format(what=what, ver=label))
            with open(os.path.join(vdir, f"redistrib_{ver}.json"), "w", encoding="utf-8") as f:
                json.dump(man, f, indent=1)
            _log(f"{what} {label}: " + (f"kept {new} new archive(s)" if new else "already kept") + f", {len(files)} in all")
            # older versions go only now that this one is complete
            # only folders this app made (they hold NVIDIA's manifest): anything put there by hand stays
            olds = sorted((n for n in os.listdir(folder("nvidia", sub)) if os.path.isdir(folder("nvidia", sub, n))
                           and not n.startswith(".") and any(re.fullmatch(r"redistrib_[\d.]+\.json", x)
                                                             for x in os.listdir(folder("nvidia", sub, n)))),
                          key=_vkey, reverse=True)
            for old in olds[keep:]:
                if old == label:
                    continue
                storage.require(max_age=0)
                shutil.rmtree(folder("nvidia", sub, old))
                _log(f"{what}: deleted older {old} (keeping the newest {keep})")
        except Stopped:
            raise
        except Exception as e:
            _fail(f"{what}: failed: {e}")


# ---------- VS Code extensions ----------
def _vsix_versions(http, ext):
    """The newest release (not pre-release) of an extension: (version, [(target platform or None, url)])."""
    body = {"filters": [{"criteria": [{"filterType": 7, "value": ext}, {"filterType": 8, "value": "Microsoft.VisualStudio.Code"}],
                         "pageNumber": 1, "pageSize": 1}], "flags": 0x1 | 0x2 | 0x10 | 0x80}
    r = http.post(f"{VSCODE_GALLERY}/extensionquery", json=body, timeout=60,
                  headers={"Accept": "application/json;api-version=3.0-preview.1"})
    r.raise_for_status()
    try:
        exts = r.json()["results"][0]["extensions"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"unexpected answer from the Marketplace ({e})") from e
    if not exts:
        raise RuntimeError("not found on the Marketplace")
    newest, picks, needs = None, [], []
    for v in exts[0].get("versions") or []:
        props = {p.get("key"): p.get("value") for p in v.get("properties") or []}
        if str(props.get("Microsoft.VisualStudio.Code.PreRelease", "")).lower() == "true":
            continue
        ver = str(v.get("version") or "")
        if not re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,40}", ver):
            continue
        if newest is None:
            newest = ver
        if ver != newest:
            if _vkey(ver) < _vkey(newest):
                break
            continue
        tp = v.get("targetPlatform") or None
        if tp not in (None, "universal") + VSIX_PLATFORMS:
            continue
        # extensions this one needs (ms-python.python -> pylance, debugpy ...) or bundles (an extension pack)
        for key in ("Microsoft.VisualStudio.Code.ExtensionDependencies", "Microsoft.VisualStudio.Code.ExtensionPack"):
            for d in str(props.get(key) or "").split(","):
                d = d.strip()
                if d and EXT_RE.match(d) and d.lower() != ext.lower() and d.lower() not in (x.lower() for x in needs):
                    needs.append(d)
        tp = None if tp == "universal" else tp
        if any(p[0] == tp for p in picks):
            continue
        url = next((f.get("source") for f in v.get("files") or []
                    if f.get("assetType") == "Microsoft.VisualStudio.Services.VSIXPackage" and f.get("source")), None)
        if not url:
            pub, name = ext.split(".", 1)
            url = f"{VSCODE_GALLERY}/publishers/{quote(pub)}/vsextensions/{quote(name)}/{quote(ver)}/vspackage"
            if tp:
                url += f"?targetPlatform={tp}"
        if urlparse(url).scheme not in ("https", urlparse(VSCODE_GALLERY).scheme):
            continue
        picks.append((tp, url))
    if not newest or not picks:
        raise RuntimeError("no release version for Windows or Linux")
    return newest, picks, needs


def _run_vscode(http, cfg):
    keep = cfg["keep"]["vscode"]
    base = folder("vscode", "extensions")
    if cfg["extensions"]:
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "extensions.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(cfg["extensions"]) + "\n")
        with open(os.path.join(base, "HOW-TO-INSTALL.txt"), "w", encoding="utf-8") as f:
            f.write("Install offline: code --install-extension <file>.vsix\n"
                    "(or in VS Code: Extensions > ... > Install from VSIX). Files with @win32-x64 or @linux-x64 are for\n"
                    "that system only; the others work everywhere.\n")
    todo = [e for e in cfg["extensions"] if EXT_RE.match(e)]
    seen = {e.lower() for e in todo}
    needed_by = {}
    while todo:
        ext = todo.pop(0)
        _check_stop()
        try:
            ver, picks, needs = _vsix_versions(http, ext)
            for d in needs:         # what it needs comes along, so it installs with no internet
                if d.lower() not in seen and len(seen) < 300:
                    seen.add(d.lower())
                    todo.append(d)
                    needed_by[d] = ext
            new = 0
            for tp, url in picks:
                fname = f"{ext}-{ver}" + (f"@{tp}" if tp else "") + ".vsix"
                if fetch(http, url, os.path.join(base, ext, fname), resume=False) == "new":
                    new += 1
            _log(f"VS Code {ext} {ver}: " + (f"kept {new} file(s)" if new else "already kept")
                 + (f" (needed by {needed_by[ext]})" if ext in needed_by else ""))
            vers = sorted({re.sub(r"(@[a-z0-9-]+)?\.vsix$", "", n)[len(ext) + 1:] for n in os.listdir(os.path.join(base, ext))
                           if n.endswith(".vsix")}, key=_vkey, reverse=True)
            for old in vers[keep:]:
                storage.require(max_age=0)
                for n in os.listdir(os.path.join(base, ext)):
                    if n.endswith(".vsix") and re.sub(r"(@[a-z0-9-]+)?\.vsix$", "", n) == f"{ext}-{old}":
                        _remove(os.path.join(base, ext, n))
                _log(f"VS Code {ext}: deleted older {old} (keeping the newest {keep})")
        except Stopped:
            raise
        except Exception as e:
            _fail(f"VS Code {ext}: failed: {e}")


# ---------- Python packages (wheels) ----------
def parse_packages(text):
    """Extra pip packages, e.g. 'llama-cpp-python', 'open-webui', 'numpy<2'. Returns (packages, problems)."""
    out, bad = [], []
    for t in re.split(r"[\s,]+", text or ""):
        t = t.strip()
        if not t or t in out:
            continue
        (out if PKG_RE.match(t) and len(t) <= 120 else bad).append(t)
    return out, bad


def _req_lines(text):
    """Package lines of a requirements.txt (comments, options and URLs left out)."""
    out = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip().replace(" ", "")
        if line and not line.startswith("-") and "://" not in line and PKG_RE.match(line):
            out.append(line)
    return out


def _torch_index(http, choice):
    if choice == "cpu":
        return f"{PYTORCH_INDEX}/cpu"
    if choice != "auto":
        return f"{PYTORCH_INDEX}/{choice}"
    last = None
    for cu in ("cu130", "cu129", "cu128", "cu126"):
        try:
            r = http.get(f"{PYTORCH_INDEX}/{cu}/torch/", timeout=30)
            if r.ok:
                return f"{PYTORCH_INDEX}/{cu}"
            if r.status_code in _RETRY_STATUS:
                last = requests.HTTPError(f"{r.status_code} from the PyTorch index", response=r)
        except requests.RequestException as e:
            last = e
    if last is not None:
        raise last              # a network hiccup or a busy server: worth an early re-run
    raise RuntimeError("no PyTorch CUDA index answered")


def wheel_dir(system, py):
    return folder("python-wheels", f"{system}-py{py}")


_SAVED_RE = re.compile(r"(?:Saved|File was already downloaded)\s+(\S+)\s*$")


def _pip(dest, system, py, pkg, index=None, extra_index=None):
    """pip download one package (and everything it needs) as wheels for that system and Python.
    Returns (ok, [file names it used], last lines of its output)."""
    args = [sys.executable, "-m", "pip", "download", "--dest", dest, "--no-cache-dir", "--disable-pip-version-check",
            "--only-binary=:all:", "--python-version", py, "--implementation", "cp", "--progress-bar", "off"]
    for plat in WHEEL_SYSTEMS[system][1]:
        args += ["--platform", plat]
    if index:
        args += ["--index-url", index]
    if extra_index:
        args += ["--extra-index-url", extra_index]
    args.append(pkg)
    tmp = folder("python-wheels", ".tmp")
    os.makedirs(tmp, exist_ok=True)
    env = dict(os.environ, TMPDIR=tmp, PIP_NO_INPUT="1", HOME=tmp)   # big wheels pass through TMPDIR: not in RAM
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True, errors="replace")
    used, tail, t0 = [], [], time.time()
    try:
        for line in p.stdout:
            line = line.rstrip()
            m = _SAVED_RE.search(line)
            if m:
                used.append(os.path.basename(m.group(1)))
                _state.update(file=f"{system} py{py}: {os.path.basename(m.group(1))}")
            tail = (tail + [line])[-6:]
            if _stop.is_set() or storage.is_paused() or time.time() - t0 > PIP_TIMEOUT:
                p.kill()
                p.wait()
                if time.time() - t0 > PIP_TIMEOUT:
                    return False, used, [f"took over {PIP_TIMEOUT // 60} minutes, stopped"]
                raise Stopped("stopped" if _stop.is_set() else "everything is paused")
        p.wait()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    return p.returncode == 0, used, tail


def _wheel_jobs(http, cfg):
    """[(label, package, index, extra index, systems)] for the ticked sets."""
    w = cfg["wheels"]
    jobs = []
    torch_idx = None
    if any(w["sets"].get(k) for k in ("torch", "comfyui", "comfy_nodes", "unsloth", "vllm")):
        torch_idx = _torch_index(http, w["cuda"])
        _log(f"Python packages: PyTorch from {torch_idx}")
    if w["sets"].get("torch"):
        for pkg in ("torch", "torchvision", "torchaudio"):
            jobs.append(("PyTorch", pkg, torch_idx, PYPI_INDEX, ("linux", "windows")))
    if w["sets"].get("comfyui"):
        r = http.get(COMFY_REQS, timeout=30)
        r.raise_for_status()
        os.makedirs(folder("python-wheels", "requirements"), exist_ok=True)
        with open(folder("python-wheels", "requirements", "comfyui.txt"), "w", encoding="utf-8") as f:
            f.write(r.text)
        for pkg in _req_lines(r.text):
            jobs.append(("ComfyUI", pkg, PYPI_INDEX, torch_idx, ("linux", "windows")))
    if w["sets"].get("comfy_nodes"):
        for slug, text in _comfy_node_requirements():
            for pkg in _req_lines(text):
                jobs.append((f"ComfyUI node {slug}", pkg, PYPI_INDEX, torch_idx, ("linux", "windows")))
    if w["sets"].get("app"):
        here = os.path.dirname(os.path.abspath(__file__))
        for p in (os.path.join(here, "requirements.txt"), os.path.join(here, "..", "requirements.txt")):
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    for pkg in _req_lines(f.read()):
                        jobs.append(("This app", pkg, PYPI_INDEX, None, ("linux",)))
                break
    if w["sets"].get("vllm"):
        jobs.append(("vLLM", "vllm", PYPI_INDEX, None, ("linux",)))
    if w["sets"].get("unsloth"):
        jobs.append(("Unsloth", "unsloth", PYPI_INDEX, torch_idx, ("linux", "windows")))
    if w["sets"].get("tools"):
        for pkg in TOOLS:
            jobs.append(("Tools", pkg, PYPI_INDEX, None, ("linux", "windows")))
    for pkg in w["extra"]:
        jobs.append(("Yours", pkg, PYPI_INDEX, torch_idx, ("linux", "windows")))
    return jobs


def _comfy_node_requirements():
    """[(slug, requirements.txt)] of the ComfyUI repos kept on the Repos page (names with "comfy" in them),
    read from their Git copies, so nothing is downloaded for it."""
    import repos
    out = []
    try:
        items = repos.load()["repos"]
    except Exception:
        return out
    for r in items:
        slug = r.get("slug") or ""
        path = repos.path_of(slug)
        if "comfy" not in slug.lower() or slug.lower() in ("comfyanonymous/comfyui", "comfy-org/comfyui") or not os.path.isdir(path):
            continue
        try:
            p = subprocess.run(["git", "--git-dir", path, "show", "HEAD:requirements.txt"], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if p.returncode == 0 and len(p.stdout) < 256 * 1024:
            out.append((slug, p.stdout.decode("utf-8", "replace")))
    return out


WHEELS_README = """Python packages kept as wheels, to install with pip and no internet.
Folders: <system>-py<version>, e.g. windows-py3.12 for Windows with Python 3.12 (Python itself is on the Installers page).

  pip install --no-index --find-links <this folder>/windows-py3.12 torch torchvision torchaudio
  pip install --no-index --find-links <this folder>/linux-py3.12 -r requirements/comfyui.txt
  pip install --no-index --find-links <this folder>/linux-py3.12 vllm

Use a virtual environment (python -m venv venv) as usual. On Windows the folder can be the share itself:
  --find-links \\\\NAS\\Local_AI_models\\offline\\python-wheels\\windows-py3.12
"""


def _runs_path():
    return os.path.join(DATA_DIR, "offline-wheels-runs.json")


def _run_wheels(http, cfg):
    w = cfg["wheels"]
    systems = [x for x in w["systems"] if x in WHEEL_SYSTEMS]
    if not systems:
        _log("Python packages: no system ticked")
        return
    jobs = _wheel_jobs(http, cfg)
    os.makedirs(folder("python-wheels"), exist_ok=True)
    with open(folder("python-wheels", "HOW-TO-INSTALL.txt"), "w", encoding="utf-8") as f:
        f.write(WHEELS_README)
    used = {}           # folder -> file names this run used
    failed = []
    for py in w["pythons"]:
        for system in systems:
            dest = wheel_dir(system, py)
            os.makedirs(dest, exist_ok=True)
            used.setdefault(dest, set())
            done = 0
            for label, pkg, idx, extra, only in jobs:
                if system not in only:
                    continue
                _check_stop()
                nasload.wait_quiet(_stop, note=_note_busy)
                _state.update(file=f"{system} py{py}: {pkg}")
                ok, files, tail = _pip(dest, system, py, pkg, idx, extra)
                used[dest].update(files)
                if ok:
                    done += 1
                else:
                    failed.append(f"{system} py{py} {pkg}")
                    why = " | ".join(t for t in tail if t)[-400:]
                    _fail(f"Python packages {system} py{py}: {pkg} failed: " + why, retry=bool(_PIP_NET.search(why)))
            n = len([x for x in os.listdir(dest) if x.endswith(".whl")])
            _log(f"Python packages {system} py{py}: {done} package(s) up to date, {n} wheel(s) in the folder")
    # tidy: wheels none of the last N runs needed go (a newer version replaced them); never after a failure
    try:
        with open(_runs_path(), encoding="utf-8") as f:
            runs = json.load(f)
    except (OSError, ValueError):
        runs = []
    runs = [r for r in runs if isinstance(r, dict)][-(cfg["keep"]["wheels"] - 1):] if cfg["keep"]["wheels"] > 1 else []
    if cfg.get("_retry"):
        return          # an early re-run isn't one of the "runs" replaced wheels are kept for: no history, no tidying
    runs.append({d: sorted(v) for d, v in used.items()})
    with open(_runs_path() + ".tmp", "w", encoding="utf-8") as f:
        json.dump(runs, f)
    os.replace(_runs_path() + ".tmp", _runs_path())
    if failed:
        _log(f"Python packages: {len(failed)} failed, so no old wheels were deleted this time")
        return
    removed = 0
    for dest in used:
        keep = set().union(*[set(r.get(dest, [])) for r in runs])
        if not keep:
            continue            # nothing recorded for this folder: never empty it
        for n in os.listdir(dest):
            if n.endswith(".whl") and n not in keep:
                storage.require(max_age=0)
                os.remove(os.path.join(dest, n))
                removed += 1
    if removed:
        _log(f"Python packages: deleted {removed} wheel(s) that newer versions replaced")


# ---------- Docker images ----------
def parse_image(text, any_registry=False):
    """'vaultwarden/server' -> 'vaultwarden/server:latest'; None if it isn't an image name with an optional tag
    (digests aren't taken: a pull by digest has no name to save it under)."""
    t = (text or "").strip()
    for pre in ("https://", "http://"):
        if t.lower().startswith(pre):
            t = t[len(pre):]
    # a Docker Hub page address, e.g. hub.docker.com/r/vaultwarden/server or hub.docker.com/_/nginx
    m = re.match(r"^hub\.docker\.com/(?:r/([^/?#]+/[^/?#]+)|_/([^/?#]+))(?:/tags)?/?(?:[?#].*)?$", t, re.I)
    if m:
        t = m.group(1) or m.group(2)
    name, tag = t, "latest"
    last = t.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = t[:len(t) - len(last)] + last.split(":", 1)[0], last.split(":", 1)[1]
    if not dockerpull.valid_name(name, any_registry) or not dockerpull.TAG_RE.fullmatch(tag):
        return None
    return _canon(f"{name}:{tag}")


def parse_images(text):
    good, bad = [], []
    for x in re.split(r"[\s,]+", text or ""):
        if x:
            r = parse_image(x)
            (good if r else bad).append(r or x)
    return list(dict.fromkeys(good)), bad


def _canon(ref):
    """The name Docker shows for an image (its RepoTags): docker.io/library/nginx:latest and library/nginx:latest
    are both nginx:latest."""
    for pre in ("docker.io/", "index.docker.io/"):
        if ref.startswith(pre):
            ref = ref[len(pre):]
            break
    if ref.startswith("library/") and ref.count("/") == 1:
        ref = ref[len("library/"):]
    return ref


def _pull(http, ref):
    """docker pull <ref> through the pull-only proxy, with progress. True if pulled."""
    name, tag = ref.rsplit(":", 1)
    _state.update(file=f"{ref} (docker pull)", done=0, total=0, speed=0.0)
    layers, t0 = {}, time.time()
    url = f"{DOCKER_PULL_API}/images/create?fromImage={quote(name, safe='')}&tag={quote(tag, safe='')}"
    with http.post(url, stream=True, timeout=(30, 1800)) as r:
        if r.status_code != 200:
            try:
                msg = r.json().get("message") or r.text[:300]
            except ValueError:
                msg = r.text[:300]
            _fail(f"Docker {ref}: not pulled: {msg[:200]}",
                  retry=r.status_code in _RETRY_STATUS or bool(_NET_TEXT.search(msg or "")))
            return False
        err, finished = None, False
        for line in r.iter_lines():
            _check_stop()           # leaving the with block closes the connection, and Docker stops the pull
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("error"):
                err = str(ev.get("error"))[:300]
                continue
            # Docker's last line: "Status: Downloaded newer image for ..." or "Status: Image is up to date for ..."
            if str(ev.get("status", "")).startswith(("Status: Downloaded newer image", "Status: Image is up to date")):
                finished = True
            pd = ev.get("progressDetail") if isinstance(ev.get("progressDetail"), dict) else {}
            if ev.get("status") == "Downloading" and isinstance(pd.get("total"), int) and ev.get("id"):
                layers[ev["id"]] = (pd.get("current") or 0, pd["total"])
            elif ev.get("status") in ("Download complete", "Pull complete", "Already exists") and ev.get("id") in layers:
                layers[ev["id"]] = (layers[ev["id"]][1], layers[ev["id"]][1])
            done, total = sum(c for c, _ in layers.values()), sum(t for _, t in layers.values())
            _state.update(done=done, total=total, speed=done / max(time.time() - t0, 0.1))
    if err:
        _fail(f"Docker {ref}: pull failed: {err[:200]}", retry=bool(_NET_TEXT.search(err)))
        return False
    if not finished:        # the stream was cut (Docker or the proxy restarted): tried again at the next run
        _fail(f"Docker {ref}: the pull didn't finish; it is tried again at the next run", retry=True)
        return False
    _log(f"Docker {ref}: pulled onto the NAS")
    return True


def _pull_wanted(http, cfg):
    """Pull each image on the "Pull and save" list that the NAS doesn't have yet and that wasn't pulled before. One
    already there is left as it is (pulling it again could change the image a project on the NAS runs); it is saved
    like any other. One pulled before and since removed from Docker isn't pulled back by itself."""
    wanted = [r for r in cfg["docker"]["pull"] if r not in cfg["docker"]["pulled"]]
    if not wanted:
        return
    if not DOCKER_PULL_API:
        _log("Docker images: the pull list needs the docker-pull container (update the app with the usual commands)")
        return
    have = {_canon(t) for im in _docker_get(http, "/images/json").json() for t in (im.get("RepoTags") or []) if t}
    for ref in wanted:
        _check_stop()
        if _canon(ref) in have:     # already on the NAS: counts as pulled (a later docker rmi doesn't bring it back)
            update_settings(lambda s: s["docker"].update(
                pulled=list(dict.fromkeys(s["docker"]["pulled"] + [ref])) if ref in s["docker"]["pull"]
                else s["docker"]["pulled"]))
            continue
        nasload.wait_quiet(_stop, note=_note_busy)
        try:
            if _pull(http, ref):
                update_settings(lambda s: s["docker"].update(
                    pulled=list(dict.fromkeys(s["docker"]["pulled"] + [ref])) if ref in s["docker"]["pull"]
                    else s["docker"]["pulled"]))
        except Stopped:
            raise
        except Exception as e:
            _fail(f"Docker {ref}: not pulled: {e}")


def _docker_get(http, path, **kw):
    r = http.get(DOCKER_API + path, timeout=kw.pop("timeout", 30), **kw)
    r.raise_for_status()
    return r


class _HashWriter:
    def __init__(self, f, h):
        self.f, self.h = f, h

    def write(self, b):
        self.h.update(b)
        return self.f.write(b)

    def flush(self):
        self.f.flush()


def _image_stem(tag):
    """The start of an image's file name. "/" and ":" become "_"; a name that has "_" of its own gets a short hash
    of the whole name too, so two images never share a name (and the "keep newest N" of each)."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", tag)
    # also when it could pass for another name's hashed form, or has a registry port (host:5000/a vs host/5000/a)
    if "_" in tag or re.search(r"-h[0-9a-f]{8}$", stem) or tag.count(":") > 1:
        stem += "-h" + hashlib.sha256(tag.encode()).hexdigest()[:8]
    return stem


def _image_file(tag, image_id):
    return _image_stem(tag) + "__" + image_id.split(":")[-1][:12] + ".tar.gz"


def _run_docker(http, cfg):
    if not DOCKER_API:
        _log("Docker images: not set up (needs the docker-proxy container and DOCKER_API, see the page)")
        return
    import fnmatch
    _pull_wanted(http, cfg)
    images = _docker_get(http, "/images/json").json()
    d = folder("docker-images")
    os.makedirs(d, exist_ok=True)
    keep = cfg["keep"]["docker"]
    skip = cfg["docker"]["skip"]
    wanted = {_canon(x) for x in cfg["docker"]["pull"]}     # what you asked for is saved even if "leave out" matches
    tags = []
    for im in images:
        for t in im.get("RepoTags") or []:
            if t and "<none>" not in t and (_canon(t) in wanted or not any(fnmatch.fnmatch(t, p) for p in skip)):
                tags.append((t, im.get("Id", ""), im.get("Size") or 0))
    new = 0
    for tag, iid, size in sorted(tags):
        _check_stop()
        name = _image_file(tag, iid)
        dest = os.path.join(d, name)
        if os.path.isfile(dest):
            continue
        if _free(dest) - size < MIN_FREE:
            _fail(f"Docker {tag}: not enough free space, left for later", retry=False)
            continue
        nasload.wait_quiet(_stop, note=_note_busy)
        _state.update(file=f"{tag} (docker save)", done=0, total=size, speed=0.0)
        part = dest + ".part"
        h, n, t0 = hashlib.sha256(), 0, time.time()
        try:
            with _docker_get(http, f"/images/{quote(tag, safe='')}/get", stream=True, timeout=120) as r, \
                    open(part, "wb") as raw:
                out = _HashWriter(raw, h)       # the .sha256 is of the .tar.gz as written, with no second read
                with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=1, mtime=0) as gz:
                    for b in r.iter_content(CHUNK):
                        _check_stop()
                        gz.write(b)
                        n += len(b)
                        _state.update(done=n, speed=n / max(time.time() - t0, 0.1))
        except BaseException:
            if os.path.exists(part):
                os.remove(part)     # a half export can't be carried on: the next run starts it again
            raise
        with open(_sidecar(dest), "w", encoding="utf-8") as f:
            f.write(f"{h.hexdigest()}  {name}\n")
        os.replace(part, dest)
        new += 1
        _log(f"Docker {tag}: saved ({os.path.getsize(dest) / 1024 ** 3:.1f} GB compressed)")
    with open(os.path.join(d, "image-list.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(t for t, _, _ in sorted(tags)) + "\n")
    with open(os.path.join(d, "HOW-TO-RESTORE.txt"), "w", encoding="utf-8") as f:
        f.write("Load an image into Docker with no internet:\n"
                "  gunzip -c <file>.tar.gz | docker load\n"
                "All of them:  for f in *.tar.gz; do gunzip -c \"$f\" | docker load; done\n"
                "Then start each project as usual, with --pull never so compose doesn't try the internet:\n"
                "  docker compose up -d --pull never\n"
                "\n"
                "This app: its image is saved here as it was built, so load it and start it WITHOUT building\n"
                "(a build needs the internet for its base image, git and pip):\n"
                "  cd <the app's project folder>/nas && sudo sh prepare-dirs.sh\n"
                "  docker compose -f compose.nas.yaml up -d --no-build --pull never\n"
                "(prepare-dirs.sh makes the folders the containers write to, owned by the app's user; without it\n"
                "Docker makes them as root.) If no llama.cpp image was saved here (a kit from before Make GGUF),\n"
                "start everything but the converter:\n"
                "  docker compose -f compose.nas.yaml up -d --no-build --pull never ai-models-nas-sync clamav docker-proxy docker-pull\n"
                "Its code is on the Repos page if it's on the list (git clone from GitHub/<owner>/<name>.git), and its\n"
                "Python packages are in python-wheels/linux-py3.12. ClamAV's signatures folder (nas/clamav-db) can be\n"
                "copied as it is; without it ClamAV waits for the internet to fetch new ones.\n")
    # older saves of the same image name go once a newer one is there, past the newest N
    by_tag = {}
    for n in os.listdir(d):
        m = re.match(r"^(.*)__[0-9a-f]{12}\.tar\.gz$", n)
        if m:
            by_tag.setdefault(m.group(1), []).append(n)
    removed = 0
    for t, files in by_tag.items():
        files.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)), reverse=True)
        for old in files[keep:]:
            storage.require(max_age=0)
            _remove(os.path.join(d, old))
            removed += 1
    _log(f"Docker images: {len(tags)} image(s), {new} saved now" + (f", {removed} older save(s) deleted" if removed else ""))


RUNNERS = {"nvidia": _run_nvidia, "ubuntu": _run_ubuntu, "vscode": _run_vscode, "kiwix": _run_kiwix,
           "wheels": _run_wheels, "docker": _run_docker}


# ---------- what is kept (for the page) ----------
def _files_in(d, recursive=False):
    out = []
    if not os.path.isdir(d):
        return out
    for dirpath, dirs, names in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".")] if recursive else []
        for n in names:
            if n.startswith(".") or n.endswith((".sha256", ".tmp")):
                continue
            p = os.path.join(dirpath, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"name": os.path.relpath(p, d).replace(os.sep, "/"), "size": st.st_size, "at": st.st_mtime,
                        "partial": n.endswith(".part")})
    return sorted(out, key=lambda f: f["name"])


def summary(cfg=None):
    """What the page shows: per part, its files and sizes, read from the folders (no network)."""
    cfg = cfg or settings()
    kiwix = []
    for b in cfg["books"]:
        _, name = book_dir(b)
        files = _book_files(name)
        part = [n for n in (os.listdir(folder("kiwix")) if os.path.isdir(folder("kiwix")) else [])
                if n.startswith(name + "_") and n.endswith(".zim.part")]
        kiwix.append({"book": b, "label": next((x[1] for x in BOOKS if x[0] == name), ""),
                      "files": [{"name": n, "date": d, "size": os.path.getsize(folder("kiwix", n))} for d, n in files],
                      "partial": [{"name": n, "size": os.path.getsize(folder("kiwix", n))} for n in part]})
    nv = {}
    for sub in ("cuda", "cudnn"):
        d = folder("nvidia", sub)
        vers = []
        if os.path.isdir(d):
            for v in sorted((n for n in os.listdir(d) if os.path.isdir(os.path.join(d, n)) and not n.startswith(".")),
                            key=_vkey, reverse=True):
                fs = [f for f in _files_in(os.path.join(d, v), recursive=True) if f["name"].endswith((".zip", ".tar.xz", ".tar.gz", ".part"))]
                vers.append({"version": v, "files": len(fs), "size": sum(f["size"] for f in fs),
                             "partial": sum(1 for f in fs if f["partial"])})
        nv[sub] = vers
    ext_dir = folder("vscode", "extensions")
    exts = []
    listed = {e.lower() for e in cfg["extensions"]}
    extra = sorted(n for n in (os.listdir(ext_dir) if os.path.isdir(ext_dir) else [])
                   if os.path.isdir(os.path.join(ext_dir, n)) and n.lower() not in listed and EXT_RE.match(n))
    for e in cfg["extensions"] + extra:
        fs = _files_in(os.path.join(ext_dir, e))
        exts.append({"id": e, "files": [f for f in fs if f["name"].endswith(".vsix")], "size": sum(f["size"] for f in fs),
                     "needed": e in extra})
    manual = [{"path": "offline/" + "/".join(p), "what": what, "url": url, "note": note,
               "files": _files_in(folder(*p))} for p, what, url, note in MANUAL]
    ubuntu = _files_in(folder("os", "ubuntu"))
    ubuntu = [f for f in ubuntu if f["name"].endswith((".iso", ".iso.part"))]
    wheels = []
    for py in cfg["wheels"]["pythons"]:
        for system in WHEEL_SYSTEMS:
            fs = [f for f in _files_in(wheel_dir(system, py)) if f["name"].endswith(".whl")]
            if fs or system in cfg["wheels"]["systems"]:
                wheels.append({"folder": f"{system}-py{py}", "system": WHEEL_SYSTEMS[system][0], "python": py,
                               "files": len(fs), "size": sum(f["size"] for f in fs),
                               "at": max((f["at"] for f in fs), default=0)})
    docker = [dict(f, image=re.sub(r"__[0-9a-f]{12}\.tar\.gz(\.part)?$", "", f["name"]))
              for f in _files_in(folder("docker-images")) if f["name"].endswith((".tar.gz", ".tar.gz.part"))]
    saved = {f["image"] for f in docker if not f["partial"]}
    pulls = [{"ref": r, "saved": _image_stem(_canon(r)) in saved, "pulled": r in cfg["docker"]["pulled"]}
             for r in cfg["docker"]["pull"]]
    parts = {"kiwix": sum(f["size"] for k in kiwix for f in k["files"] + k["partial"]),
             "wheels": sum(x["size"] for x in wheels), "docker": sum(f["size"] for f in docker),
             "ubuntu": sum(f["size"] for f in ubuntu),
             "nvidia": sum(v["size"] for vs in nv.values() for v in vs),
             "vscode": sum(e["size"] for e in exts),
             "manual": sum(f["size"] for m in manual for f in m["files"])}
    return {"kiwix": kiwix, "ubuntu": ubuntu, "nvidia": nv, "extensions": exts, "manual": manual, "wheels": wheels,
            "docker": docker, "docker_ready": bool(DOCKER_API), "pull_ready": bool(DOCKER_PULL_API), "pulls": pulls,
            "registries": [r for r in dockerpull.REGISTRIES if "docker.io" not in r],
            "sizes": parts, "total": sum(parts.values())}


def ensure_folders():
    """The hand-download folders, so they can be found on the share (made when the page is opened)."""
    for p, *_ in MANUAL:
        os.makedirs(folder(*p), exist_ok=True)


# ---------- runs ----------
def _run(parts, retry=False):
    http = _session()
    ok_parts, stopped_by_hand = set(), False
    try:
        cfg = settings()
        cfg["_retry"] = retry
        for p, label in PARTS:
            if p not in parts:
                continue
            if not storage.ok(max_age=0):
                _log("Stopped: " + storage.reason())
                break
            _state.update(part=label, file=None, waiting=None)
            f0 = _state["retryable"]
            try:
                RUNNERS[p](http, cfg)
            except Stopped as e:
                _log(f"Stopped ({e}); the next run carries on where it stopped")
                break
            except Exception as e:
                _fail(f"{label}: failed: {e}")
            if _state["retryable"] == f0:
                ok_parts.add(p)         # finished, or failed only in ways an early re-run wouldn't fix
        else:
            _log("Done." if not _state["failures"] else "Done, but something failed (see above).")
    finally:
        # Stop cancels the early re-run; Pause everything (which also sets the stop flag) only delays it: it is booked
        # RETRY_HOURS on, and nothing starts while paused
        stopped_by_hand = _stop.is_set() and _stop_by_hand[0]
        try:
            _after_run(parts, ok_parts, stopped_by_hand)
        finally:
            _state.update(running=False, part=None, file=None, waiting=None, at=time.time())


def clear_retry(cur):
    cur["retry_at"], cur["retries"], cur["retry_parts"] = 0, 0, []


def _after_run(parts, ok_parts, stopped_by_hand):
    """Book or clear the early re-run. The tabs of this run that failed or didn't finish are added to it and the ones
    that finished well are taken off (a run of one tab leaves the others' re-run as it was). With nothing left, after
    Stop, or with automatic runs off, it is cleared; otherwise it is RETRY_HOURS later, RETRY_MAX times in a row."""
    try:
        with _settings_lock:
            cur = settings(strict=True)
            # a tab switched off since isn't pending any more (only this run's own tabs and enabled ones are)
            pending = ((set(cur["retry_parts"]) | set(parts)) & set(_enabled(cur))) - set(ok_parts)
            if stopped_by_hand or not cur["auto"] or not pending:
                clear_retry(cur)
            elif cur["retry_at"] and pending <= set(cur["retry_parts"]) and not set(parts) - set(ok_parts):
                cur["retry_parts"] = [p for p, _ in PARTS if p in pending]   # a clean run of another tab: the
                                                                              # booked re-run keeps its time
            elif cur["retries"] < RETRY_MAX:
                cur["retry_at"], cur["retry_parts"] = time.time() + RETRY_HOURS * 3600, [p for p, _ in PARTS if p in pending]
                labels = ", ".join(dict(PARTS)[p] for p in cur["retry_parts"])
                _log(f"Not finished: {labels}. Trying again at "
                     f"{time.strftime('%d/%m %H:%M', time.localtime(cur['retry_at']))} ({cur['retries'] + 1} of {RETRY_MAX}); "
                     "part downloads carry on where they stopped")
            else:
                clear_retry(cur)
                _log(f"Not finished; the {RETRY_MAX} early re-runs are used up, so it waits for the next regular run")
            save_settings(cur)
    except (OSError, ValueError):
        pass


def _due(cur, now=None):
    """'run' (the regular check), 'retry' (the early re-run after failures) or None."""
    now = time.time() if now is None else now
    if not cur["auto"]:
        return None
    if now - cur["last_auto"] >= cur["every_days"] * 86400:
        return "run"
    if cur.get("retry_at") and now >= cur["retry_at"]:
        return "retry"
    return None


def _enabled(cfg):
    return [p for p, _ in PARTS if cfg["parts"].get(p) and (p != "docker" or DOCKER_API)]


def start(parts=None, auto=False):
    """Fetch what is missing or new, in the background. parts=None: every part that is on.
    auto: the scheduled run (or the early re-run of what didn't finish); only if turned on and due."""
    retry = False
    with _lock:
        if _state["running"]:
            return False
        if auto:
            with _settings_lock:
                cur = settings(strict=True)
                if not cur["auto"]:
                    if cur["retry_at"] or cur["retry_parts"]:
                        clear_retry(cur)           # turned off: a stale re-run must not fire when it's turned on again
                        save_settings(cur)
                    return False
                due = _due(cur)
                if not due:
                    return False
                if not storage.ok():
                    return False
                if due == "run":
                    parts = _enabled(cur)
                    if not parts:
                        return False
                    cur["last_auto"], cur["retries"] = time.time(), 0
                else:
                    parts = [p for p in _enabled(cur) if p in cur["retry_parts"]]
                    if not parts or cur["retries"] >= RETRY_MAX:
                        clear_retry(cur)           # nothing left to retry, or tried enough: the regular run does it
                        save_settings(cur)
                        return False
                    cur["retries"] += 1
                    retry = True
                # booked before the run, so a run cut short by a restart is tried again too (cleared when it ends well)
                cur["retry_at"] = time.time() + RETRY_HOURS * 3600
                cur["retry_parts"] = [p for p, _ in PARTS if p in set(cur["retry_parts"]) | set(parts)]
                save_settings(cur)
        elif not storage.ok():
            return False
        else:
            cfg = settings(strict=parts is None)
            parts = [p for p in _enabled(cfg)] if parts is None else [p for p, _ in PARTS if p in parts]
        if not parts:
            return False
        _stop.clear()
        _stop_by_hand[0] = False
        _state.update(running=True, error=None, done=0, total=0, speed=0.0, failures=0, retryable=0)
        _log(("Trying again: " if retry else "Starting: ") + ", ".join(dict(PARTS)[p] for p in parts))
    threading.Thread(target=_run, args=(parts, retry), daemon=True).start()
    return True


def stop(by_hand=True):
    _stop_by_hand[0] = _stop_by_hand[0] or by_hand     # Stop stays Stop if Pause everything follows
    _stop.set()


def status():
    return dict(_state, log=LOG.lines())


def next_auto(cfg=None):
    cfg = cfg or settings()
    if not cfg["auto"]:
        return None
    nxt = cfg["last_auto"] + cfg["every_days"] * 86400
    if (cfg.get("retry_at") and not _state["running"] and cfg.get("retries", 0) < RETRY_MAX
            and set(cfg.get("retry_parts") or []) & set(_enabled(cfg))):     # while running, it's only the marker for a cut-short run
        nxt = min(nxt, cfg["retry_at"])
    return max(time.time(), nxt)


def _auto_loop():
    while True:
        try:
            start(auto=True)
        except Exception:
            pass
        time.sleep(600)


def start_auto():
    global _auto_started
    if os.environ.get("OFFLINE_AUTO", "1") == "0":
        return
    if not _auto_started:
        _auto_started = True
        threading.Thread(target=_auto_loop, daemon=True).start()
