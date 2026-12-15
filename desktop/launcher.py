"""Start AI Models NAS Sync on this PC or laptop (no NAS, no Docker).

Started by the start file for your system (Start AI Models NAS Sync.cmd, start-macos.command, start-linux.sh),
which sets up Python the first time. This script:
- installs or updates the app's Python packages when nas/requirements.txt changes,
- starts the app (nas/app/main.py) with the settings from the Settings page (standalone.py),
- opens it in the browser, and starts it again when Settings asks for a restart.

Options: --no-browser (don't open the browser; used when it starts at sign-in)
         --background (write the app's output to app.log instead of this window)
"""
import hashlib
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
APP = os.path.join(REPO, "nas", "app")
REQS = os.path.join(REPO, "nas", "requirements.txt")
sys.path.insert(0, APP)
import standalone  # noqa: E402

RESTART_CODE = 75
LOG_MAX = 5 * 1024 * 1024


def say(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ensure_packages():
    """pip install -r requirements.txt, only when it changed since the last time."""
    with open(REQS, "rb") as f:
        want = hashlib.sha256(f.read() + sys.version.encode()).hexdigest()
    stamp = os.path.join(sys.prefix, "ai-models-nas-sync-requirements.sha256")
    try:
        with open(stamp) as f:
            if f.read().strip() == want:
                return
    except OSError:
        pass
    say("Installing the app's Python packages (first start or after an update)...")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", REQS])
    if r.returncode:
        say("Could not install the packages (see above). Check the internet connection and start again.")
        sys.exit(1)
    with open(stamp, "w") as f:
        f.write(want)


def url(cfg, path="/"):
    return f"http://localhost:{int(cfg.get('port') or standalone.DEFAULT_PORT)}{path}"


def running(cfg):
    try:
        with urllib.request.urlopen(url(cfg, "/healthz"), timeout=2) as r:
            return r.status in (200, 503)
    except urllib.error.HTTPError as e:
        return e.code == 503        # up, archive drive not connected
    except Exception:
        return False


def open_when_up(cfg):
    for _ in range(60):
        if running(cfg):
            webbrowser.open(url(cfg))
            return
        time.sleep(0.5)


def log_file():
    p = os.path.join(standalone.config_dir(), "app.log")
    try:
        if os.path.getsize(p) > LOG_MAX:
            os.replace(p, p + ".1")
    except OSError:
        pass
    return open(p, "ab")


def main(argv):
    browser = "--no-browser" not in argv
    background = "--background" in argv
    os.makedirs(standalone.data_dir(), exist_ok=True)
    cfg = standalone.load()
    if running(cfg):
        say(f"The app is already running at {url(cfg)}")
        if browser:
            webbrowser.open(url(cfg))
        return 0
    ensure_packages()
    first = True
    while True:
        cfg = standalone.load()
        env = dict(os.environ, **standalone.env_for(cfg, APP), PYTHONUNBUFFERED="1")
        env["START_FILE"] = os.environ.get("START_FILE", "")
        if first:
            say(f"AI Models NAS Sync: {url(cfg)}" + ("" if cfg.get("archive") else " (first start: pick the archive folder)"))
            say(f"Archive: {cfg.get('archive') or 'not set yet'}. Settings and queue: {standalone.config_dir()}")
            say("Keep this window open (minimise it) while the app runs. Close it, or press Ctrl+C, to stop the app.")
            if browser:
                threading.Thread(target=open_when_up, args=(cfg,), daemon=True).start()
        out = log_file() if background else None
        try:
            p = subprocess.run([sys.executable, os.path.join(APP, "main.py")], cwd=APP, env=env,
                               stdout=out, stderr=subprocess.STDOUT if out else None)
        except KeyboardInterrupt:
            say("Stopped.")
            return 0
        finally:
            if out:
                out.close()
        if p.returncode == RESTART_CODE:
            say("Restarting with the new settings...")
            first = False
            continue
        if p.returncode not in (0, -2, 130):
            say(f"The app stopped with code {p.returncode}. If the port is taken, change it in "
                f"{standalone.config_path()} (\"port\"), then start again.")
        return p.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
