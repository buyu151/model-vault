"""One-command "Add a PC": the PCs page makes a short-lived pairing code, and a PowerShell
one-liner carrying it sets the PC up (shares, NAS sign-in account, registration, Send-to-PC helper).

The code is the only thing protecting the SMB password and PULL_TOKEN it hands out, so it is:
- random (8 characters from a 32-character alphabet, about 40 bits),
- valid for 30 minutes, and used up once the helper has its token (or after the PC registers,
  if PULL_TOKEN is not set),
- refused to a device for a minute after it sent 10 wrong codes in a minute (and to everyone after
  50 wrong codes in a minute), so one noisy device can't block setting up another PC.
A code can be tied to one PC already on the list ("Set up again" on that PC's card): then it can
only update that PC. A plain code can only add a new PC.
Codes live in memory only: an app restart simply cancels them (make a new one)."""
import secrets
import threading
import time

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I
TTL = 30 * 60
MAX_BAD = 10           # wrong codes per device per minute
MAX_BAD_ALL = 50       # wrong codes from all devices per minute

_lock = threading.Lock()
_codes = {}           # code -> {"expires": t, "pc": name or None, "for_pc": name or None, "used": bool}
_bad = []             # (time, device address) of wrong guesses


def _now():
    return time.time()


def _prune(now):
    for c in [c for c, v in _codes.items() if v["expires"] < now or v["used"]]:
        del _codes[c]
    while _bad and _bad[0][0] < now - 60:
        _bad.pop(0)


def new_code(for_pc=None, via="command", server=None):
    """A fresh code (older unused codes stay valid until they expire). Returns (code, expires_at).
    for_pc: the code can only set up that PC again (it keeps its name on the NAS).
    via: "command" (shown on the PCs page), "download" (inside a PC helper .zip, not shown) or "specs" (only
    reports one machine's specs to the Servers page under the name `server`; it can't set up a PC)."""
    with _lock:
        now = _now()
        _prune(now)
        code = "".join(secrets.choice(ALPHABET) for _ in range(8))
        _codes[code] = {"expires": now + TTL, "pc": None, "for_pc": for_pc, "used": False, "via": via, "server": server}
        return code, now + TTL


def normalize(code):
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def _locked(who):
    return len(_bad) >= MAX_BAD_ALL or sum(1 for _, w in _bad if w == who) >= MAX_BAD


def check(code, who=""):
    """The code's record if it is valid now, else None. Wrong guesses count towards the lock-out
    of the device that sent them (who = its address)."""
    code = normalize(code)
    with _lock:
        now = _now()
        _prune(now)
        if _locked(who):
            return None
        rec = _codes.get(code)
        if not rec:
            _bad.append((now, who))
            return None
        return rec


def locked_out(who=""):
    with _lock:
        _prune(_now())
        return _locked(who)


def set_pc(code, name):
    with _lock:
        rec = _codes.get(normalize(code))
        if rec:
            rec["pc"] = name


def use_up(code):
    with _lock:
        rec = _codes.get(normalize(code))
        if rec:
            rec["used"] = True


def active(via=None):
    """Codes still waiting, newest first: [(code, expires_at, pc_or_None, for_pc_or_None)].
    via: only codes made that way ("command" or "download"); None = all."""
    with _lock:
        _prune(_now())
        return sorted(((c, v["expires"], v["pc"], v["for_pc"]) for c, v in _codes.items()
                       if via is None or v.get("via") == via), key=lambda x: -x[1])


def _reset_for_tests():
    with _lock:
        _codes.clear()
        _bad.clear()
