"""One-time codes for deleting something from the NAS for good. The question on the page shows a short code
that has to be typed back, so a stray click (or someone passing by) can't delete a repo or a model."""
import hmac
import secrets
import threading
import time

TTL = 300                  # a code is good for 5 minutes
TRIES = 5                  # wrong codes before it is dropped and a new one is needed
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O or 1/I to mix up
_codes = {}                # what -> [code, expires, tries left]
_lock = threading.Lock()


def issue(what):
    """A new code for `what` (a tuple naming the thing to delete). Replaces any earlier code for it."""
    code = "".join(secrets.choice(_ALPHABET) for _ in range(5))
    now = time.time()
    with _lock:
        for k in [k for k, v in _codes.items() if v[1] < now]:
            del _codes[k]
        _codes[what] = [code, now + TTL, TRIES]
    return code


def take(what, typed):
    """True once, if `typed` is the live code for `what`. A wrong code uses up a try; the code is gone after
    it is used, after TRIES wrong codes, or after TTL seconds."""
    typed = (typed or "").strip().upper()
    with _lock:
        c = _codes.get(what)
        if not c or c[1] < time.time():
            _codes.pop(what, None)
            return False
        if typed and hmac.compare_digest(c[0], typed):
            del _codes[what]
            return True
        c[2] -= 1
        if c[2] <= 0:
            del _codes[what]
        return False
