"""One lock per destination file, shared by the Hugging Face downloader and the PC puller,
so two writers never stage or publish the same model file at the same time."""
import os
import threading
from contextlib import contextmanager

_guard = threading.Lock()
_locks = {}   # path -> [lock, users]


@contextmanager
def dest_lock(path):
    key = os.path.normcase(os.path.abspath(path))
    with _guard:
        entry = _locks.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    entry[0].acquire()
    try:
        yield
    finally:
        entry[0].release()
        with _guard:
            entry[1] -= 1
            if entry[1] == 0:
                _locks.pop(key, None)
