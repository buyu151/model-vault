"""Download queue kept in SQLite, worked through by one background thread.
One job = one file. Jobs left 'running' when the NAS powered off go back to 'queued'
on the next start and resume from their .part file."""
import json
import os
import shutil
import sqlite3
import threading
import time
import traceback

import applog
import hub
import integrity
import scanner
import storage
from locks import dest_lock

DB_PATH = os.path.join(os.environ.get("DATA_DIR", "/data"), "queue.db")
LOG = applog.Log("logs/downloads.log", keep=500)   # kept in nas/data: survives updates
_lock = threading.Lock()
_settings_lock = threading.Lock()
_cancel = set()
_speed = {}          # job id -> [(monotonic time, bytes done)], the last few seconds of progress
SPEED_WINDOW = 8.0
MAX_PARALLEL = 4
# Free space the queue always leaves on the archive drive (GB). 0 = none (a NAS volume); a laptop sets one.
MIN_FREE = float(os.environ.get("DOWNLOADS_MIN_FREE_GB", "0") or 0) * 1024 ** 3
SETTINGS = os.path.join(os.environ.get("DATA_DIR", "/data"), "downloads.json")
_active = set()     # files being downloaded right now (in memory: asking costs no disk access)
_pausing = set()     # running jobs stopped by Pause all: they go back to 'queued', not 'stopped'
_discard = set()     # running jobs to delete (partial file and queue entry) once they stop
_wake = threading.Event()
on_batch_done = None   # set by the web app: called with a batch's jobs once every one of them is done


def _db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with _db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch TEXT NOT NULL,
            repo TEXT NOT NULL,
            revision TEXT NOT NULL,
            path TEXT NOT NULL,
            dest TEXT NOT NULL,
            target TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT,
            status TEXT NOT NULL DEFAULT 'queued',
            done INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created REAL NOT NULL,
            updated REAL NOT NULL)""")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
        if "git_oid" not in cols:
            con.execute("ALTER TABLE jobs ADD COLUMN git_oid TEXT")
        if "fresh" not in cols:     # 1 = always download from Hugging Face, never reuse a copy already on the NAS
            con.execute("ALTER TABLE jobs ADD COLUMN fresh INTEGER NOT NULL DEFAULT 0")
        con.execute("UPDATE jobs SET status='queued', updated=? WHERE status='running'", (time.time(),))


def busy(dest):
    """True if a job for this destination is queued or running."""
    with _db() as con:
        return con.execute("SELECT 1 FROM jobs WHERE dest=? AND status IN ('queued','running')", (dest,)).fetchone() is not None


def add(batch, repo, revision, items, target):
    """items: [{path, dest, size, sha256, git_oid}]. Skips a file already queued or running for the same dest."""
    import quarantine
    now = time.time()
    added = 0
    disposed = [it for it in items if quarantine.is_disposed(it.get("sha256"))]
    if disposed:       # disposed of as malware on the Safety tab: never downloaded again
        LOG.add(f"{repo}: not queued, disposed of as malware: " + ", ".join(it["path"] for it in disposed[:5])
                + (f" and {len(disposed) - 5} more" if len(disposed) > 5 else ""))
        items = [it for it in items if it not in disposed]
    with _lock, _db() as con:
        for it in items:
            busy = con.execute("SELECT 1 FROM jobs WHERE dest=? AND status IN ('queued','running')", (it["dest"],)).fetchone()
            if busy:
                continue
            con.execute("""INSERT INTO jobs (batch, repo, revision, path, dest, target, size, sha256, git_oid, fresh,
                           created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (batch, repo, revision, it["path"], it["dest"], target, it["size"], it["sha256"],
                         it.get("git_oid"), 1 if it.get("fresh") else 0, now, now))
            added += 1
    if added:
        LOG.add(f"{repo}: {added} file(s) added to the queue ({target})")
    _wake.set()
    return added


def pending_bytes():
    with _db() as con:
        r = con.execute("SELECT COALESCE(SUM(size - done), 0) FROM jobs WHERE status IN ('queued','running')").fetchone()
    return int(r[0] or 0)


def by_model():
    """What is still to download, per model, in download order: [{repo, files, left}]."""
    with _db() as con:
        rows = con.execute("""SELECT repo, COUNT(*) AS files, COALESCE(SUM(MAX(size - done, 0)), 0) AS remaining, MIN(id) AS first
            FROM jobs WHERE status IN ('queued','running') GROUP BY repo ORDER BY first""").fetchall()
    return [{"repo": r["repo"], "files": r["files"], "left": int(r["remaining"] or 0)} for r in rows]


FINISHED = ("done", "skipped", "linked")


def finished_by_model():
    """Finished files per model, most recently finished first: [{repo, files, size, last, pending}].
    pending = files of that model still queued, downloading, failed or stopped (0 = the model is complete)."""
    with _db() as con:
        rows = con.execute("""SELECT repo, COUNT(*) AS files, COALESCE(SUM(size), 0) AS size, MAX(updated) AS last
            FROM jobs WHERE status IN ('done','skipped','linked') GROUP BY repo ORDER BY last DESC""").fetchall()
        pend = dict(con.execute("""SELECT repo, COUNT(*) FROM jobs WHERE status IN ('queued','running','failed','cancelled')
            GROUP BY repo""").fetchall())
    return [{"repo": r["repo"], "files": r["files"], "size": int(r["size"] or 0), "last": r["last"] or 0,
             "pending": pend.get(r["repo"], 0)} for r in rows]


def active():
    """Jobs still in the queue (queued, running or failed), for matching against other pages."""
    with _db() as con:
        rows = con.execute("SELECT id, repo, path, dest, size, done, status FROM jobs WHERE status IN ('queued','running','failed')").fetchall()
    return [dict(r) for r in rows]


def unfinished():
    """Jobs that are not done: queued, running, failed or stopped (Retry would download them)."""
    with _db() as con:
        rows = con.execute("SELECT id, repo, path, dest, status FROM jobs "
                           "WHERE status IN ('queued','running','failed','cancelled')").fetchall()
    return [dict(r) for r in rows]


def listing(limit=2000):
    """Every job still to do, in the order they download (running, then queued oldest first), then
    every failed or stopped job and the newest `limit` finished ones, newest first. Nothing still to do is
    left out, however long the queue is."""
    with _db() as con:
        rows = con.execute("""SELECT * FROM jobs WHERE status IN ('running','queued')
            ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, id""").fetchall()
        rows += con.execute("""SELECT * FROM jobs WHERE status IN ('failed','cancelled') OR id IN
            (SELECT id FROM jobs WHERE status NOT IN ('running','queued','failed','cancelled') ORDER BY id DESC LIMIT ?)
            ORDER BY id DESC""", (limit,)).fetchall()
    out = [dict(r) for r in rows]
    for j in out:
        j["speed"] = speed(j["id"]) if j["status"] == "running" else 0
    return out


def cancel(job_id):
    with _lock, _db() as con:
        con.execute("UPDATE jobs SET status='cancelled', updated=? WHERE id=? AND status='queued'", (time.time(), job_id))
        _cancel.add(job_id)


def retry(job_id):
    with _lock, _db() as con:
        con.execute("UPDATE jobs SET status='queued', error=NULL, updated=? WHERE id=? AND status IN ('failed','cancelled')",
                    (time.time(), job_id))
    _cancel.discard(job_id)
    _wake.set()


def discard(job_id):
    """Cancel a job for good: stop it, delete its partial download and take it off the queue.
    Only the job's own '<file>.part' is deleted. A finished file, or a file that was already
    on the NAS before, is never touched. Returns (state, freed_bytes): state is 'removed',
    'stopping' (it is downloading; the worker cleans up once it has stopped), 'finished'
    (refused: the file is complete) or None (no such job)."""
    with _lock, _db() as con:
        r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            return None, 0
        if r["status"] in ("done", "skipped", "linked"):
            return "finished", 0
        if r["status"] == "running":
            _discard.add(job_id)
            _cancel.add(job_id)
            con.execute("UPDATE jobs SET error=?, updated=? WHERE id=?",
                        ("Cancelling: deleting the partial file...", time.time(), job_id))
            return "stopping", 0
        con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        dest = r["dest"]
    _cancel.discard(job_id)
    return "removed", _remove_part(dest)


def _remove_part(dest):
    """Delete dest + '.part' unless another queued or running job still needs it."""
    with dest_lock(dest):
        with _db() as con:
            busy = con.execute("SELECT 1 FROM jobs WHERE dest=? AND status IN ('queued','running')", (dest,)).fetchone()
        part = dest + ".part"
        if busy or not os.path.isfile(part):
            return 0
        size = os.path.getsize(part)
        os.remove(part)
        return size


def _purge(job):
    with _db() as con:
        con.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
    _remove_part(job["dest"])
    _discard.discard(job["id"])
    _cancel.discard(job["id"])


def clear_finished(repo=None):
    """Clear finished (and stopped) files from the list. With repo: only that model's finished files.
    Files on the NAS are never touched."""
    with _lock, _db() as con:
        if repo:
            con.execute("DELETE FROM jobs WHERE repo=? AND status IN ('done','skipped','linked')", (repo,))
        else:
            con.execute("DELETE FROM jobs WHERE status IN ('done','skipped','linked','cancelled')")


def _set(job_id, **kw):
    kw["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    with _db() as con:
        con.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), job_id))


def _status(job_id):
    with _db() as con:
        r = con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
    return r["status"] if r else None


def _settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_settings(**kw):
    with _settings_lock:        # read-modify-write: changing "At once" during Pause all can't undo the pause
        d = _settings()
        d.update(kw)
        tmp = SETTINGS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, SETTINGS)


def parallel():
    """How many files download at the same time (1 to MAX_PARALLEL; default 1)."""
    try:
        return max(1, min(MAX_PARALLEL, int(_settings().get("parallel", 1))))
    except (ValueError, TypeError):
        return 1


def set_parallel(n):
    n = max(1, min(MAX_PARALLEL, int(n)))
    _save_settings(parallel=n)
    _wake.set()
    return n


def paused():
    """True while every download is paused (Pause all). Kept across restarts."""
    return bool(_settings().get("paused"))


def pause_all():
    """Stop starting new files and stop the ones downloading now. They go back to 'queued' and keep
    their .part file, so Resume all carries on where each one stopped. Returns how many were stopped."""
    with _lock, _db() as con:
        _save_settings(paused=True)
        ids = [r[0] for r in con.execute("SELECT id FROM jobs WHERE status='running'")]
    LOG.add(f"Pause all ({len(ids)} file(s) stopped)")
    _pausing.update(ids)
    _cancel.update(ids)
    return len(ids)


def hold():
    """Pause everything: stop the files downloading now at once. They go back to 'queued' and keep their
    .part file; nothing new starts while storage says paused. Downloads' own Pause all is left as it is."""
    with _lock, _db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM jobs WHERE status='running'")]
    _pausing.update(ids)
    _cancel.update(ids)
    if ids:
        LOG.add(f"Pause everything: {len(ids)} download(s) stopped, they carry on after the pause")


def resume_all():
    """Start downloading again, including files stopped one by one with Stop. Returns how many were stopped."""
    with _lock, _db() as con:
        _save_settings(paused=False)
        n = con.execute("UPDATE jobs SET status='queued', error=NULL, updated=? WHERE status='cancelled'",
                        (time.time(),)).rowcount
        _cancel.difference_update(_pausing)     # a file Pause all hadn't stopped yet just keeps going
        _pausing.clear()
    LOG.add("Resume all")
    _wake.set()
    return n


def _progress(jid, done):
    now = time.monotonic()
    s = _speed.setdefault(jid, [])
    s.append((now, done))
    while len(s) > 2 and now - s[0][0] > SPEED_WINDOW:
        s.pop(0)
    _set(jid, done=done)


def speed(jid):
    """Bytes per second over the last few seconds, or 0."""
    s = _speed.get(jid) or []
    if len(s) < 2 or s[-1][0] - s[0][0] <= 0 or time.monotonic() - s[-1][0] > SPEED_WINDOW:
        return 0
    return max(0, (s[-1][1] - s[0][1]) / (s[-1][0] - s[0][0]))


def _next():
    with _lock, _db() as con:
        if paused():        # checked under the lock, so Pause all can't miss a file that is just starting
            return None
        running = con.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
        if running >= parallel():
            return None
        r = con.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        # the archive is only looked at when there is a file to fetch: an idle queue never touches the disks
        if r and not storage.ok():      # archive drive unplugged / not mounted: wait, carry on when it is back
            return None
        if r:
            con.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (time.time(), r["id"]))
        return dict(r) if r else None


def _worker():
    while True:
        job = _next()
        if not job:
            _wake.wait(30)
            _wake.clear()
            continue
        jid = job["id"]
        _cancel.discard(jid)
        _active.add(jid)
        try:
            storage.require(max_age=0)      # checked again right before writing: never into an empty mount folder
            _check_space(job)
            result = hub.download(job["repo"], job["revision"], job["path"], job["dest"], job["size"], job["sha256"],
                                  progress=lambda d: _progress(jid, d),
                                  should_stop=lambda: jid in _cancel, git_oid=job.get("git_oid"),
                                  fresh=bool(job.get("fresh")))
            try:        # the file was just checked against Hugging Face: keep that checksum as its reference
                # "linked" reused a copy already on the NAS by its cached checksum without reading it: keep the
                # reference, but leave it unchecked so the next checksum run reads it.
                # Recorded before the job shows as finished, so anything waiting on the queue sees the record.
                integrity.record_download(job["dest"], job["repo"], job["revision"], job["path"], job["target"],
                                          job["sha256"], job.get("git_oid"), checked=result != "linked")
            except Exception:
                traceback.print_exc()
            _set(jid, status={"skipped": "skipped", "linked": "linked"}.get(result, "done"), done=job["size"], error=None)
            if result != "skipped":
                scanner.scan_soon([job["dest"]])     # safety scan of the new file, a minute or so later
            LOG.add(f"#{jid} {job['repo']} {job['path']}: " + {"skipped": "already in the archive",
                    "linked": "same file already in the archive, stored once"}.get(result, "downloaded and verified"))
            _maybe_batch_done(job)
        except hub.Cancelled:
            if jid in _pausing and jid not in _discard:
                _set(jid, status="queued", error=None)      # Pause all: Resume all carries on from the .part
            else:
                _set(jid, status="cancelled", error="Stopped. Retry resumes where it left off.")
                LOG.add(f"#{jid} {job['repo']} {job['path']}: stopped")
        except Exception as e:  # keep the worker alive whatever happens
            if not storage.ok(max_age=0):
                # the archive drive went away mid-file: back in the queue, resumed from the .part when it returns
                _set(jid, status="queued", error=None)
                LOG.add(f"#{jid} {job['repo']} {job['path']}: back in the queue, {storage.reason()}")
            elif isinstance(e, hub.HubError):
                _set(jid, status="failed", error=str(e))
                LOG.add(f"#{jid} {job['repo']} {job['path']}: FAILED: {e}")
            else:
                traceback.print_exc()
                _set(jid, status="failed", error=f"{type(e).__name__}: {e}")
                LOG.add(f"#{jid} {job['repo']} {job['path']}: FAILED: {type(e).__name__}: {e}")
        _speed.pop(jid, None)
        _active.discard(jid)
        _pausing.discard(jid)
        _cancel.discard(jid)
        _wake.set()                     # another worker may start the next file
        if jid in _discard:
            try:
                if _status(jid) in ("done", "skipped", "linked"):
                    _discard.discard(jid)       # finished before the cancel landed: keep the file
                else:
                    _purge(job)
            except Exception:
                traceback.print_exc()


def downloading():
    """True while a file is being downloaded (in memory: asking costs no disk access)."""
    return bool(_active)


def _check_space(job):
    if not MIN_FREE:
        return
    root = os.environ.get("MODELS_ROOT", "/models")
    need = max(0, (job.get("size") or 0) - (job.get("done") or 0))
    free = shutil.disk_usage(root).free
    if free - need < MIN_FREE:
        raise hub.HubError(f"Not enough free space: this file needs {_amount(need)} more, {_amount(free)} is free "
                           f"and {_amount(MIN_FREE)} is kept free. Make room on the archive drive, then Retry.")


def _amount(n):
    """Bytes as GB, or as MB below 1 GB (so a small file never reads "0.0 GB")."""
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{max(1, round(n / 1024 ** 2)) if n else 0} MB"


def _maybe_batch_done(job):
    """Once every file of a batch is on the NAS, let the app write the metadata that describes them."""
    if not on_batch_done:
        return
    with _db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM jobs WHERE batch=? AND target=?",
                                                (job["batch"], job["target"]))]
    if rows and all(r["status"] in ("done", "skipped", "linked") for r in rows):
        try:
            on_batch_done(rows)
        except Exception:
            traceback.print_exc()


def start():
    init()
    storage.on_back(_wake.set)
    for i in range(MAX_PARALLEL):   # idle workers wait; parallel() decides how many download at once
        threading.Thread(target=_worker, name=f"downloader-{i}", daemon=True).start()
