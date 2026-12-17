"""The last results of the Library tools (Duplicates, Missing files, Checksums, Safety scan), kept
across restarts and updates.

Each tool's last run is a small JSON file in DATA_DIR/state/ (nas/data on the NAS, which an update
keeps). It is written only when a run ends or its results change, never on a timer, and DATA_DIR is
not the models folder, so an idle NAS leaves the archive disks alone.
"""
import json
import os
import threading
import traceback

_lock = threading.Lock()


def _path(name):
    return os.path.join(os.environ.get("DATA_DIR", "/data"), "state", name + ".json")


def load(name):
    """The saved state of one tool, or {} when it has never run (or the file can't be read)."""
    try:
        with open(_path(name), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        traceback.print_exc()
        return {}


def save(name, data):
    """Write one tool's state in full (a temp file, then a rename, so a crash never leaves half a file)."""
    p = _path(name)
    tmp = p + ".tmp"
    try:
        with _lock:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, p)
    except (OSError, TypeError, ValueError):     # never take a run down over its record
        traceback.print_exc()


class Restorer:
    """Fills a tool's in-memory state from its saved file once, the first time the state is read."""

    def __init__(self, name, keys):
        self.name, self.keys, self.done = name, keys, False

    def __call__(self, state):
        if self.done:
            return
        self.done = True
        saved = load(self.name)
        if state.get("at") is None and not state.get("running"):
            state.update({k: saved[k] for k in self.keys if k in saved})

    def save(self, state):
        self.done = True        # what's in memory is now newer than the file
        save(self.name, {k: state.get(k) for k in self.keys})
