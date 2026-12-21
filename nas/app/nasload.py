"""How busy the whole machine's disks and memory are, so background checks (the safety scan, checksum checks)
step aside while other work keeps the NAS busy, and carry on once it calms down.

Reads Linux's pressure stall information (/proc/pressure, machine-wide even inside a container). Without it
(older kernels, Windows, macOS) it falls back to the share of CPU time spent waiting for disks (/proc/stat);
with neither, nothing ever counts as busy.
"""
import os
import time

# Pause when, over the last 10 seconds, every running task was stalled on disk at least this % of the time
# ("full" I/O pressure), or on memory at least MEM %. Carry on once it is back under half of that for a minute.
IO_FULL = float(os.environ.get("NAS_BUSY_IO_PCT", "25"))
MEM_FULL = float(os.environ.get("NAS_BUSY_MEM_PCT", "10"))
IOWAIT = float(os.environ.get("NAS_BUSY_IOWAIT_PCT", "40"))      # fallback without pressure info
CALM_SECS = 60
CHECK_SECS = 15
# The pressure figures count this app's own reads too: a checksum pass alone on HDDs can stall the disks over
# the limit by itself. So the first time it looks busy, the caller stops reading for PROBE_SECS (long enough for
# the 10-second average to fade) and looks again. Calm by then = it was our own reading: carry on at once and
# don't look again for OWN_SECS. Still busy with us idle = something else is swamping the NAS: wait for calm.
PROBE_SECS = 25
OWN_SECS = 300
OFF = os.environ.get("NAS_BUSY_CHECK", "1") == "0"
PROC = "/proc"

_last_stat = None
_own_until = 0.0


def _psi(kind):
    """'full' avg10 of /proc/pressure/<kind> in %, or None."""
    try:
        with open(os.path.join(PROC, "pressure", kind), encoding="ascii") as f:
            for line in f:
                if line.startswith("full "):
                    return float(dict(p.split("=") for p in line.split()[1:])["avg10"])
    except (OSError, ValueError, KeyError):
        return None
    return None


def _iowait():
    """% of CPU time waiting for disks since the last call, or None."""
    global _last_stat
    try:
        with open(os.path.join(PROC, "stat"), encoding="ascii") as f:
            v = [int(x) for x in f.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    now = (sum(v), v[4] if len(v) > 4 else 0)
    prev, _last_stat = _last_stat, now
    if not prev or now[0] <= prev[0]:
        return None
    return 100.0 * (now[1] - prev[1]) / (now[0] - prev[0])


def busy_psi():
    """Like busy(), from the kernel's pressure info only, or None without it. Reads nothing that busy()'s
    fallback keeps between calls, so calling it often never shortens the scanner's own sampling."""
    if OFF:
        return None
    io = _psi("io")
    if io is None:
        return None
    if io >= IO_FULL:
        return f"disks {io:.0f}%"
    mem = _psi("memory")
    if mem is not None and mem >= MEM_FULL:
        return f"memory {mem:.0f}%"
    return None


def busy(calm=False):
    """Why the NAS counts as busy right now ('disks 41%', 'memory 15%'), or None. calm=True uses the lower
    'carry on' thresholds, so a level hovering at the limit doesn't start and stop the work every few seconds."""
    if OFF:
        return None
    f = 0.5 if calm else 1.0
    io = _psi("io")
    if io is not None:
        if io >= IO_FULL * f:
            return f"disks {io:.0f}%"
        mem = _psi("memory")
        if mem is not None and mem >= MEM_FULL * f:
            return f"memory {mem:.0f}%"
        return None
    w = _iowait()
    if w is not None and w >= IOWAIT * f:
        return f"disks {w:.0f}%"
    return None


def wait_quiet(stop, note=None, sleep=None):
    """Return at once if the NAS isn't busy. Otherwise stop for a short probe; if that shows the load was our
    own, carry on. If not, wait until it has been calm for a minute (or stop is set), calling note(reason) while
    waiting. True if it had to wait at all. sleep defaults to stop.wait, so Stop takes effect at once."""
    global _own_until
    if time.time() < _own_until:
        return False
    why = busy()
    if not why:
        return False
    nap = sleep or stop.wait
    nap(PROBE_SECS)                         # idle probe: nothing noted or logged, it may be our own reading
    if stop.is_set():
        return True
    why = busy(calm=True)
    if not why:
        _own_until = time.time() + OWN_SECS
        return True
    calm_since = None
    while not stop.is_set():
        if note:
            note(why)
        nap(CHECK_SECS)
        why2 = busy(calm=True)
        if why2:
            why, calm_since = why2, None
        else:
            calm_since = calm_since or time.time()
            if time.time() - calm_since >= CALM_SECS:
                break
    if note:
        note(None)
    return True
