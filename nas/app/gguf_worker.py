"""Make GGUF: the converter that runs in its own container (compose service gguf-worker, llama.cpp's image).

It runs Python that can come with a model, so it is treated as untrusted. It has no network, reads the archive
read-only, and can write only to two places: its work folder (LM_Studio/models/nas-converted/.gguf-work) and
its own outbox (data/gguf/out). The app's requests come in through data/gguf/in, which this container sees
read-only. Nothing else of the app's data folder is visible here.

  in/jobs/<id>.json    a job the app asked for                         (app writes, read-only here)
  in/cancel/<id>       the app asks to stop a job                       (app writes, read-only here)
  in/pause.json        "Pause everything" in the app                    (app writes, read-only here)
  out/state/<id>.json  where the job is: queued / running / ready / failed / cancelled, step, %, message
  out/logs/<id>.log    everything the converter and llama-quantize printed
  out/worker.json      llama.cpp build, the model types the converter knows; rewritten every 10 s only while
                       there is work (nothing is written while idle, so disks can sleep)

Each job: check the tokenizer (--vocab-only), convert to one full-precision BF16 GGUF, make each size from it
with llama-quantize, make the vision projector (mmproj) at F16 for a vision model. The files stay in
.gguf-work/<id>/ and the job is marked "ready": the APP then checks each file and moves it into
nas-converted/<name>-GGUF/ (never overwriting, never following a link), so this container can't touch any
finished GGUF. After a restart a job carries on from its last finished file.

Pausing: "Pause everything" in the app, or the NAS being swamped by other work (same rule as the safety scan,
nasload.py), freezes the converter on the spot (SIGSTOP) and lets it carry on (SIGCONT) without losing work.

Standard library only: this runs on the python3 inside llama.cpp's image.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nasload  # noqa: E402  (same folder: the app's own busy check)

GGUF_DIR = os.environ.get("GGUF_DIR", "/gguf")
MODELS = os.environ.get("MODELS_ROOT", "/models")
LLAMA = os.environ.get("LLAMA_DIR", "/app")              # where llama.cpp's image keeps its tools
try:        # GGUF_THREADS=2.5 or 0 (no cap) must not stop the worker
    THREADS = int(float(os.environ.get("GGUF_THREADS") or 0))
except ValueError:
    THREADS = 0
THREADS = THREADS if THREADS > 0 else max(1, (os.cpu_count() or 2) // 2)


def _env_gb(name, default):
    """A number of GB from .env; a value that isn't a number (e.g. "50GB") falls back to the default."""
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except ValueError:
        return float(default)


MIN_FREE_GB = _env_gb("GGUF_MIN_FREE_GB", 50)
MEM_LIMIT = os.environ.get("GGUF_MEM_LIMIT", "8g")
OUT_REL = "LM_Studio/models/nas-converted"
WORK_REL = OUT_REL + "/.gguf-work"          # the only archive folder this container may write (its own mount)
QUANTS = ("Q8_0", "Q6_K", "Q5_K_M", "Q4_K_M", "Q3_K_M")
BEAT = 10
POLL = 2

_stop = threading.Event()
_info = {"build": "", "supported": [], "mmproj": [], "job": None, "busy": None, "paused": False, "pending": 0,
         "started": time.time()}


# ---------- files ----------
def _p(*a):
    """Our outbox (data/gguf/out): the only part of the app's data folder we can write."""
    return os.path.join(GGUF_DIR, "out", *a)


def _in(*a):
    """The app's requests (data/gguf/in), read-only here."""
    return os.path.join(GGUF_DIR, "in", *a)


def _read(path, default=None, cap=1024 * 1024):
    """A JSON file, or default when it's missing, broken or bigger than cap (model code can write out/)."""
    try:
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
        if len(raw) > cap:
            return default
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return default


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"     # threads never share a temp file
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)          # a full disk leaves no half-written temp files behind
        except OSError:
            pass
        raise


_state_lock = threading.Lock()      # progress lines and the pause check both update a job's state


def _safe_id(i):
    return bool(re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9]{4}", str(i or "")))


def _safe_rel(rel, under):
    """rel (a path under MODELS) if it is inside `under`, else None."""
    rel = str(rel or "").strip("/")
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") for p in parts) or not (rel + "/").startswith(under.rstrip("/") + "/"):
        return None
    return rel


def set_state(jid, **kw):
    path = _p("state", jid + ".json")
    with _state_lock:
        st = _read(path, {}) or {}
        st.update(kw, id=jid, updated=time.time())
        _write(path, st)
    return st


LOG_MAX = 20 * 1024 ** 2


def log(jid, text):
    """Append to the job's log. Never raises: a full or read-only disk must not stop the tool's output being read
    (its pipe would fill and the job would hang)."""
    path = _p("logs", jid + ".log")
    try:
        os.makedirs(_p("logs"), exist_ok=True)
        try:
            if os.path.getsize(path) > LOG_MAX:      # a chatty converter can't fill the disk; the app shows the tail
                return
        except OSError:
            pass
        with open(path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass


def cancelled(jid):
    return os.path.exists(_in("cancel", jid))


def paused():
    """'Pause everything' in the app (the copy it keeps in data/gguf/pause.json), honouring a timed pause's end."""
    p = _read(_in("pause.json"))
    if not isinstance(p, dict) or not p.get("on"):
        return False
    until = p.get("until")
    return not (until and time.time() >= float(until))


# ---------- what this llama.cpp can do ----------
def probe():
    """llama.cpp's build and the model types its converter knows (TEXT and MMPROJ lists)."""
    try:
        out = subprocess.run([sys.executable, os.path.join(LLAMA, "convert_hf_to_gguf.py"), "--print-supported-models"],
                             capture_output=True, text=True, timeout=300, env=_env())
        text = (out.stdout or "") + (out.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        text = f"error: {e}"
    text_models, mmproj, cur = [], [], None
    for line in text.splitlines():
        s = line.strip()
        if s.endswith("models:"):
            cur = mmproj if s.startswith("MMPROJ") else text_models if s.startswith("TEXT") else None
        elif s.startswith("- ") and cur is not None:
            cur.append(s[2:].strip())
    build = ""
    try:        # llama-cli prints "version: 13499 (abc1234)"; llama-quantize has no --version
        out = subprocess.run([os.path.join(LLAMA, "llama-cli"), "--version"], capture_output=True, text=True,
                             timeout=60, env=_env())
        m = re.search(r"version:\s*(\d+)\s*\(([0-9a-f]+)\)", (out.stdout or "") + (out.stderr or ""))
        build = f"b{m.group(1)} ({m.group(2)})" if m else ""
    except (OSError, subprocess.SubprocessError):
        pass
    _info.update(build=build, supported=sorted(set(text_models)), mmproj=sorted(set(mmproj)))


def _beat_data():
    return {"pid": os.getpid(), "build": _info["build"], "supported": _info["supported"], "mmproj": _info["mmproj"],
            "job": _info["job"], "busy": _info["busy"], "paused": _info["paused"], "pending": _info["pending"],
            "threads": THREADS, "started": _info["started"]}


HB_RETRY = 300     # seconds between heartbeat tries while the outbox can't be written


def heartbeat():
    """worker.json: at the start, when something changes, and every 10 s while there is work. Never while idle."""
    last, last_at = None, 0.0
    while not _stop.is_set():
        data = _beat_data()
        # timed beats only while it is working; paused or idle it writes only when something changes
        active = bool(_info["job"] or _info["pending"]) and not _info["paused"]
        if data != last or (active and time.time() - last_at >= BEAT):
            try:
                _write(_p("worker.json"), dict(data, at=time.time()))
                last, last_at = data, time.time()
            except OSError:             # the outbox can't be written: try again in 5 minutes, not every second
                _stop.wait(HB_RETRY)
                continue
        _stop.wait(1)


# ---------- running one tool ----------
def _env():
    env = dict(os.environ)
    # never reach out (there is no network anyway), and keep every cache in the container's /tmp
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", HOME="/tmp",
               HF_HOME="/tmp/hf", XDG_CACHE_HOME="/tmp/cache", PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1",
               PYTHONNOUSERSITE="1")       # a .pth dropped in /tmp by one model's code never runs for the next
    return env


class Cancelled(Exception):
    pass


def _group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (OSError, ProcessLookupError):
        pass


KILL_STRAYS = os.environ.get("GGUF_KILL_STRAYS", "0") == "1"     # compose sets 1: only inside its own container
CLEAN_TMP = os.environ.get("GGUF_CLEAN_TMP") == "1"     # empty /tmp between jobs (set in compose)
TMP = "/tmp"


def kill_strays():
    """Code that comes with a model can slip out of the tool's process group (fork + setsid) and keep running into
    later jobs. In this container the only processes that belong are init (1) and this worker, so after every tool
    and on Cancel everything else is killed, and the next step waits until none is left. Never outside the
    container (GGUF_KILL_STRAYS=1 is set only by compose)."""
    if not KILL_STRAYS:
        return
    me = os.getpid()
    for _ in range(50):
        others = []
        try:
            for n in os.listdir("/proc"):
                if n.isdigit() and int(n) not in (1, me):
                    others.append(int(n))
        except OSError:
            return
        if not others:
            return
        for pid in others:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for pid in others:          # reap our own children so they don't linger as zombies
            try:
                os.waitpid(pid, os.WNOHANG)
            except OSError:
                pass
        time.sleep(0.1)


def run(jid, cmd, progress=None):
    """Run one tool, logging its output. progress(line) is called for each line or progress-bar update.
    Freezes it while paused or the NAS is swamped; stops it on Cancel. Returns its exit code."""
    log(jid, "$ " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=_env(), cwd="/tmp",
                            start_new_session=True)       # its own process group: freeze and stop it whole
    tail = []

    def reader():
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                if progress:
                    try:
                        progress(line)
                    except Exception:      # a progress line we can't read never stops the job
                        pass
                if not re.search(r"\d+%\|", line):        # progress bars go to the page, not the log
                    log(jid, line)
                    tail.append(line)
                    del tail[:-40]
        if buf.strip():
            log(jid, buf.decode("utf-8", "replace"))
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    frozen = False
    last_check = 0.0
    last_why = None
    try:
        while proc.poll() is None:
            if cancelled(jid) or _stop.is_set():
                if frozen:
                    _group(proc, signal.SIGCONT)
                _group(proc, signal.SIGTERM)
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    _group(proc, signal.SIGKILL)
                    proc.wait()
                kill_strays()
                raise Cancelled()
            if time.time() - last_check >= nasload.CHECK_SECS:
                last_check = time.time()
                why = "paused" if paused() else None
                if not why and nasload.busy(calm=frozen):
                    why = _busy_after_probe(proc, frozen)
                if why and not frozen:
                    _group(proc, signal.SIGSTOP)
                    frozen = True
                elif not why and frozen:
                    _group(proc, signal.SIGCONT)
                    frozen = False
                _info.update(paused=why == "paused", busy=why if why and why != "paused" else None)
                if why != last_why:         # written only when it changes (display only: a failed write
                    try:                    # never leaves the tool running unwatched)
                        set_state(jid, frozen=why)
                        last_why = why
                    except OSError:
                        pass
            time.sleep(POLL)
    except BaseException:
        if proc.poll() is None:             # leaving by an error: the tool never runs on unwatched
            if frozen:
                _group(proc, signal.SIGCONT)
            _group(proc, signal.SIGTERM)
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                _group(proc, signal.SIGKILL)
                proc.wait()
            kill_strays()
        raise
    finally:
        if frozen and proc.poll() is None:
            _group(proc, signal.SIGCONT)
        _info.update(paused=False, busy=None)
    kill_strays()           # anything the tool left behind: its stdout then closes too
    t.join(10)
    if last_why:
        set_state(jid, frozen=None)
    proc.last_lines = tail
    _last_tail[jid] = tail
    return proc.returncode


_last_tail = {}
_own_until = [0.0]


def _busy_after_probe(proc, frozen):
    """The NAS looks busy. Our own converting can be what makes it look busy, so (as nasload does for the scan)
    freeze for a short probe first: calm by then = it was us, carry on and don't look again for a while."""
    if frozen:
        return nasload.busy(calm=True)
    if time.time() < _own_until[0]:
        return None
    _group(proc, signal.SIGSTOP)
    _stop.wait(nasload.PROBE_SECS)
    why = nasload.busy(calm=True)
    _group(proc, signal.SIGCONT)
    if not why:
        _own_until[0] = time.time() + nasload.OWN_SECS
    return why


# ---------- one job ----------
def _free_gb(path):
    try:
        return shutil.disk_usage(path).free / 1024 ** 3
    except OSError:
        return None


def _flag(work, name):
    return os.path.exists(os.path.join(work, name + ".done"))


def _mark(work, name):
    with open(os.path.join(work, name + ".done"), "w", encoding="ascii") as f:
        f.write("done\n")
    jid = os.path.basename(work)
    if _safe_id(jid):           # a step finished: the job is making progress, so earlier restarts weren't a loop
        set_state(jid, crashes=0)


def _pct_tqdm(line):
    m = re.search(r"(\d{1,3})%\|", line)
    return int(m.group(1)) if m else None


def _pct_quant(line):
    m = re.search(r"\[\s*(\d+)\s*/\s*(\d+)\s*\]", line)
    return int(100 * int(m.group(1)) / max(1, int(m.group(2)))) if m else None


def process(job):
    jid = job["id"]
    src = _safe_rel(job.get("src"), "HuggingFace")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(job.get("name") or ""))[:120].strip("-.")   # as the app: cut, trim
    quants = [q for q in QUANTS if q in (job.get("quants") or [])]
    if not src or not name or not (quants or job.get("keep_bf16")):
        set_state(jid, status="failed", message="The request was not valid.", finished=time.time())
        return
    src_abs = os.path.join(MODELS, src)
    work = os.path.join(MODELS, WORK_REL, jid)       # made only once the outbox took the first state (below)
    threads = max(1, min(64, int(job.get("threads") or THREADS)))
    bf16 = os.path.join(work, f"{name}-BF16.gguf")
    only_q8 = quants == ["Q8_0"] and not job.get("keep_bf16")
    steps = ["check"] + (["q8"] if only_q8 else ["bf16"] + [q for q in quants if q != "BF16"]) \
        + (["mmproj"] if job.get("mmproj") else []) + ["finish"]       # "finish" = the app moves the files
    started = time.time()
    st = _read(_p("state", jid + ".json"), {}) or {}
    rates = dict(st.get("rates") or {})
    set_state(jid, status="running", steps=steps, started=st.get("started") or started, message="", frozen=None)
    os.makedirs(work, exist_ok=True)    # after it: with an outbox that can't be written, the archive is never touched
    _info["job"] = jid

    def step(key, label, pct=0):
        set_state(jid, step=key, step_n=steps.index(key) + 1, step_label=label, pct=pct)

    if not os.path.isdir(src_abs):
        raise RuntimeError(f"The model folder {src} is not in the archive any more.")
    need = float(job.get("need_gb") or 0)
    free = _free_gb(os.path.join(MODELS, WORK_REL))
    if free is not None and need and free - need < MIN_FREE_GB and not _flag(work, "bf16"):
        raise RuntimeError(f"Not enough free space: about {need:.0f} GB needed, {free:.0f} GB free, and "
                           f"{MIN_FREE_GB:.0f} GB is kept free for downloads.")
    convert = [sys.executable, os.path.join(LLAMA, "convert_hf_to_gguf.py")]
    extra = ["--mistral-format"] if job.get("mistral_format") else []

    # 1. the tokenizer: quick, and catches a model type or tokenizer this llama.cpp can't handle before hours of work
    if not _flag(work, "check"):
        step("check", "Checking the tokenizer")
        rc = run(jid, convert + extra + ["--vocab-only", "--outfile", os.path.join(work, "vocab-check.gguf"), src_abs])
        if rc != 0:
            if rc in (-9, 137):
                raise _failed(jid, "Checking the tokenizer", rc)
            raise RuntimeError("llama.cpp can't read this model's tokenizer or doesn't know its type. "
                               + _why(jid))
        _rm(os.path.join(work, "vocab-check.gguf"))
        _mark(work, "check")

    def prog(key):
        last = {"pct": None, "at": 0.0}

        def f(line):            # a write only when the whole % changes, and at most every 3 s
            pct = _pct_tqdm(line) if key in ("bf16", "q8", "mmproj") else _pct_quant(line)
            if pct is None:
                return
            pct = min(100, int(pct))
            if pct != last["pct"] and (pct == 100 or time.time() - last["at"] >= 3):
                last.update(pct=pct, at=time.time())
                set_state(jid, pct=pct)
        return f

    outputs = []
    if only_q8:
        q8 = os.path.join(work, f"{name}-Q8_0.gguf")
        if not _flag(work, "Q8_0"):
            step("q8", "Converting straight to Q8_0")
            t0 = time.time()
            rc = run(jid, convert + extra + ["--outtype", "q8_0", "--outfile", q8, src_abs], prog("q8"))
            if rc != 0:
                raise _failed(jid, "The conversion", rc)
            rates["convert_s_per_gb"] = (time.time() - t0) / max(0.1, float(job.get("src_gb") or 1))
            _mark(work, "Q8_0")
        outputs.append(q8)
    else:
        if not _flag(work, "bf16"):
            step("bf16", "Converting to a full-precision GGUF (BF16)")
            t0 = time.time()
            rc = run(jid, convert + extra + ["--outtype", "bf16", "--outfile", bf16, src_abs], prog("bf16"))
            if rc != 0:
                raise _failed(jid, "The conversion", rc)
            rates["convert_s_per_gb"] = (time.time() - t0) / max(0.1, float(job.get("src_gb") or 1))
            _mark(work, "bf16")
        set_state(jid, rates=rates)
        for q in quants:
            dest = os.path.join(work, f"{name}-{q}.gguf")
            if not _flag(work, q):
                step(q, f"Making {q}")
                t0 = time.time()
                rc = run(jid, [os.path.join(LLAMA, "llama-quantize"), bf16, dest, q, str(threads)], prog(q))
                if rc != 0:
                    raise _failed(jid, f"Making {q}", rc)
                bf16_gb = os.path.getsize(bf16) / 1024 ** 3
                rates["quant_s_per_gb"] = (time.time() - t0) / max(0.1, bf16_gb)
                set_state(jid, rates=rates)
                _mark(work, q)
            outputs.append(dest)
        if job.get("keep_bf16"):
            outputs.append(bf16)
    if job.get("mmproj"):
        mm = os.path.join(work, f"mmproj-{name}-F16.gguf")
        if not _flag(work, "mmproj"):
            step("mmproj", "Making the vision projector (mmproj, F16)")
            rc = run(jid, convert + extra + ["--mmproj", "--outtype", "f16", "--outfile", mm, src_abs], prog("mmproj"))
            if rc != 0:
                # the text model is still good: keep it, say the projector failed
                log(jid, "The vision projector could not be made; the text model is kept.")
                set_state(jid, warning="The vision projector (mmproj) could not be made: the model works for text only. "
                                       + ("It ran out of memory: raise GGUF_MEM_LIMIT in .env." if rc in (-9, 137)
                                          else _why(jid)))
            else:
                _mark(work, "mmproj")
        if _flag(work, "mmproj"):
            outputs.append(mm)

    # 5. ready: the app checks the files and copies them into nas-converted/<name>-GGUF/ (this container can't).
    # The BF16 goes first when it isn't kept, so the app's copy never needs room for it as well.
    if not only_q8 and not job.get("keep_bf16"):
        _rm(bf16)
    step("finish", "Handing the files to the app")
    set_state(jid, status="ready", pct=100, files=[os.path.basename(f) for f in outputs], rates=rates,
              message="Moving into the LM Studio folder")


def _failed(jid, what, rc):
    """The error for a tool that failed: running out of memory (killed: rc -9 / 137) says what to change."""
    if rc in (-9, 137):
        return RuntimeError(f"{what} ran out of memory (the container may use {MEM_LIMIT}): raise GGUF_MEM_LIMIT "
                            f"in .env (now {MEM_LIMIT}), run `docker compose up -d gguf-worker`, then make it again.")
    return RuntimeError(f"{what} failed. " + _why(jid))


def _why(jid):
    tail = [x for x in _last_tail.get(jid, []) if x.strip()]
    errs = [x for x in tail if re.search(r"(?i)error|exception|not supported|unsupported", x)]
    return (errs or tail or ["See the log."])[-1][:300]


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


# ---------- the loop ----------
def next_job():
    """The oldest job that isn't finished, or None."""
    try:
        names = sorted(n for n in os.listdir(_in("jobs")) if n.endswith(".json"))
    except OSError:
        return None
    for n in names:
        jid = n[:-5]
        if not _safe_id(jid):
            continue
        st = _read(_p("state", n), {}) or {}
        if st.get("status") in ("done", "failed", "cancelled", "ready"):
            continue
        job = _read(_in("jobs", n))
        if isinstance(job, dict):
            job["id"] = jid
            return job
    return None


def pending_count():
    """Jobs not finished yet (reads only: a directory listing and small files)."""
    try:
        names = [n for n in os.listdir(_in("jobs")) if n.endswith(".json") and _safe_id(n[:-5])]
    except OSError:
        return 0
    return sum(1 for n in names if isinstance(_read(_in("jobs", n)), dict)
               and (_read(_p("state", n), {}) or {}).get("status") not in ("done", "failed", "cancelled", "ready"))


def recover(crash=True):
    """After a restart: a job that was running carries on from its last finished file. crash=False after the
    outbox could not be written (the job was stopped on purpose, not by the container dying)."""
    try:
        names = os.listdir(_p("state"))
    except OSError:
        return
    for n in names:
        st = _read(_p("state", n), {}) or {}
        if n.endswith(".json") and st.get("status") == "running":
            # left running = this container died mid-job (a normal stop requeues it itself). Three times in a
            # row is almost always memory: stop retrying instead of looping for ever.
            crashes = int(st.get("crashes") or 0) + (1 if crash else 0)
            if crashes >= 3:
                set_state(n[:-5], status="failed", crashes=crashes, finished=time.time(), frozen=None,
                          message=f"The converter stopped {crashes} times during this job, most likely out of "
                                  f"memory (the container may use {MEM_LIMIT}): raise GGUF_MEM_LIMIT in .env, run "
                                  "`docker compose up -d gguf-worker`, then make it again.")
            else:
                set_state(n[:-5], status="queued", crashes=crashes, message="Carrying on after a restart",
                          frozen=None)


def finish_cancel(jid):
    shutil.rmtree(os.path.join(MODELS, WORK_REL, jid), ignore_errors=True)
    set_state(jid, status="cancelled", message="Cancelled", finished=time.time(), frozen=None)


def clean_tmp(root=None):
    """Empty the scratch tmpfs (caches, tokenizer files, anything model code left there) between jobs.
    Only in the container (GGUF_CLEAN_TMP=1 in compose): its /tmp is a tmpfs of its own."""
    root = root or (TMP if CLEAN_TMP else None)
    if not root:
        return
    try:
        names = os.listdir(root)
    except OSError:
        return
    for n in names:
        p = os.path.join(root, n)
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                os.remove(p)
        except OSError:
            pass


def start_outbox(wait=300, crash=True):
    """Make out/state and out/logs and pick up after a restart. If out/ can't be written (made by Docker as root
    because prepare-dirs.sh wasn't run), say so once and try again every 5 minutes: never exit, or the container
    would restart for ever and the disks would never sleep."""
    said = False
    while not _stop.is_set():
        try:
            for d in ("state", "logs"):
                os.makedirs(_p(d), exist_ok=True)
                fd, t = tempfile.mkstemp(dir=_p(d), prefix=".write-test-")    # a folder that exists can still
                try:                                                            # be read-only or full: a real
                    os.write(fd, b"x" * 65536)                                  # write (an empty file needs no
                    os.fsync(fd)                                                # space at all)
                finally:
                    os.close(fd)
                    os.remove(t)
            recover(crash)
            return True
        except OSError as e:
            if not said:
                print(f"Can't write {_p()} ({e}): run `sudo sh prepare-dirs.sh` in the app's nas folder. "
                      f"Trying again every {wait // 60} minutes.", flush=True)
                said = True
            _stop.wait(wait)
    return False


def outbox_down(wait=300):
    """A state write failed (data volume full or read-only): always wait first, then wait until a real write works.
    False when the worker is stopping."""
    _info["job"] = None
    print(f"Can't write {_p()}: waiting {wait // 60} minutes before trying again.", flush=True)
    _stop.wait(wait)
    return not _stop.is_set() and start_outbox(wait, crash=False)


def loop():
    if not start_outbox():
        return
    while not _stop.is_set():
        job = next_job()
        _info["pending"] = pending_count()
        if not job:
            _info.update(job=None, paused=False)
            _stop.wait(5)
            continue
        jid = job["id"]
        try:
            if cancelled(jid):
                finish_cancel(jid)
                continue
        except OSError:
            if not outbox_down():
                return
            continue
        if paused():         # don't start new work while everything is paused
            _info["paused"] = True
            _stop.wait(15)
            continue
        _info["paused"] = False
        clean_tmp()                     # each job starts with an empty /tmp: nothing one model left behind
        try:
            process(job)
        except Cancelled:
            try:
                if _stop.is_set():      # the container is stopping: carry on after the restart
                    set_state(jid, status="queued", message="Carrying on after a restart", frozen=None)
                else:
                    finish_cancel(jid)
            except OSError:
                if not outbox_down():
                    return
                continue
        except Exception as e:          # one bad job never stops the queue
            try:
                log(jid, f"FAILED: {e}")
                set_state(jid, status="failed", message=str(e)[:500], finished=time.time(), frozen=None)
            except Exception:           # its outbox can't be written: leave the work as it is and wait for the
                if not outbox_down():   # outbox (every 5 minutes), never a loop on the archive or the data disk
                    return
                continue
            if not os.environ.get("GGUF_KEEP_FAILED"):
                shutil.rmtree(os.path.join(MODELS, WORK_REL, jid), ignore_errors=True)
        _info["job"] = None


def main():
    signal.signal(signal.SIGTERM, lambda *a: _stop.set())
    os.makedirs(GGUF_DIR, exist_ok=True)
    try:        # the lowest priority for CPU and disk: the NAS's own work always comes first
        os.nice(19)
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
    probe()
    threading.Thread(target=heartbeat, daemon=True).start()
    print(f"Make GGUF worker ready: llama.cpp {_info['build'] or '?'}, {len(_info['supported'])} model types", flush=True)
    loop()


if __name__ == "__main__":
    main()
