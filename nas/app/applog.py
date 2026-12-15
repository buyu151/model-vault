"""Activity logs that survive restarts and updates.

Each log is a text file in DATA_DIR (nas/data on the NAS, which an update keeps), rotated at
MAX_BYTES into one .1 file, so a log never takes more than about twice that. The newest lines are
read back when the app starts, so the pages show history straight after an update.

Files are only written when something happens (a pull, a download, a check), never on a timer, and
DATA_DIR is not the models folder, so an idle NAS leaves the archive disks alone.
"""
import os
import threading
import time

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MAX_BYTES = 2 * 1024 * 1024


class Log:
    def __init__(self, path, keep=300, stamp="%Y-%m-%d %H:%M:%S  ", echo=None):
        self.path = path if os.path.isabs(path) else os.path.join(DATA_DIR, path)
        self.keep = keep
        self.stamp = stamp
        self.echo = echo            # prefix for a copy on stdout (docker logs); None = no copy
        self._lock = threading.Lock()
        self._lines = None          # loaded from disk on first use

    def _load(self):
        if self._lines is None:
            self._lines = self.text(max_bytes=256 * 1024).splitlines()[-self.keep:]
        return self._lines

    def add(self, msg):
        line = time.strftime(self.stamp) + msg
        if self.echo is not None:
            print(self.echo + line, flush=True)
        with self._lock:
            lines = self._load()
            lines.append(line)
            del lines[:-self.keep]
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                if os.path.exists(self.path) and os.path.getsize(self.path) > MAX_BYTES:
                    os.replace(self.path, self.path + ".1")
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        return line

    def lines(self, n=None):
        with self._lock:
            lines = list(self._load())
        return lines if n is None else lines[-n:]

    def text(self, max_bytes=MAX_BYTES):
        """The newest part of the log from disk (the rotated .1 file first, when the current one is short)."""
        parts, left = [], max_bytes
        for p in (self.path, self.path + ".1"):
            if left <= 0:
                break
            try:
                with open(p, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - left))
                    data = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            if size > left:
                data = data.split("\n", 1)[-1]      # drop the cut-off first line
            parts.insert(0, data)
            left -= size
        text = "".join(parts)
        if not text and self._lines:
            text = "\n".join(self._lines) + "\n"
        return text
