"""Running the app on an ordinary PC or laptop (no NAS, no Docker).

The archive (models, installers, repos) goes to a folder on this computer's own disk or on a USB drive;
the app's own data (queue, settings, checksums) stays on this computer, so the app still opens while the
drive is unplugged. desktop/launcher.py reads the settings below and starts the app with them.
Nothing here is used when the app runs in Docker on a NAS.
"""
import json
import os
import platform
import re
import shutil
import socket
import string
import subprocess
import sys

APP_NAME = "AI Models NAS Sync"
ARCHIVE_DIR_NAME = "AI Models Archive"      # suggested folder name on a drive
DEFAULT_PORT = 3104
FAT_TYPES = {"fat", "fat32", "vfat", "msdos", "fat16"}


# ---------- where settings live ----------
def config_dir():
    if os.environ.get("APP_HOME"):
        return os.environ["APP_HOME"]
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", APP_NAME)
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "ai-models-nas-sync")


def config_path():
    return os.environ.get("APP_CONFIG") or os.path.join(config_dir(), "config.json")


def data_dir():
    return os.path.join(config_dir(), "data")


DEFAULTS = {"archive": "", "port": DEFAULT_PORT, "listen": "local", "password": "", "hf_token": "",
            "github_token": "", "reserve_gb": None, "open_browser": True,
            "smb_username": "", "smb_password": "", "pull_token": ""}


def load():
    try:
        with open(config_path(), encoding="utf-8") as f:
            c = json.load(f)
        if not isinstance(c, dict):
            c = {}
    except (OSError, ValueError):
        c = {}
    return {**DEFAULTS, **c}


def save(c):
    p = config_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)    # holds tokens and the password
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({k: c.get(k, v) for k, v in DEFAULTS.items()}, f, indent=1)
    os.replace(tmp, p)


def pc_name():
    return re.sub(r"[^A-Z0-9_-]", "", (socket.gethostname().split(".")[0] or "THIS-PC").upper())[:40] or "THIS-PC"


# ---------- disks ----------
def _usage(p):
    try:
        u = shutil.disk_usage(p)
        return u.free, u.total
    except OSError:
        return None, None


def fs_type(path):
    """File system of the drive holding path ('ntfs', 'exfat', 'vfat', 'apfs', 'ext4', ...), or ''."""
    try:
        if os.name == "nt":
            import ctypes
            buf, fsbuf = ctypes.create_unicode_buffer(300), ctypes.create_unicode_buffer(64)
            p = path
            while p and not os.path.exists(p):
                p = os.path.dirname(p.rstrip("\\/")) if os.path.dirname(p.rstrip("\\/")) != p else ""
            if not p or not ctypes.windll.kernel32.GetVolumePathNameW(p, buf, 300):
                return ""
            if ctypes.windll.kernel32.GetVolumeInformationW(buf.value, None, 0, None, None, None, fsbuf, 64):
                return fsbuf.value.lower()
            return ""
        m = mount_of(path)
        return m[1] if m else ""
    except Exception:
        return ""


def _mounts():
    """[(mount point, fs type)] on Linux and macOS."""
    out = []
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 3:
                        out.append((parts[1].replace("\\040", " "), parts[2].lower()))
        elif sys.platform == "darwin":
            txt = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=5).stdout
            for line in txt.splitlines():
                m = re.match(r"^.+? on (.+) \(([^,)]+)", line)
                if m:
                    out.append((m.group(1), m.group(2).lower()))
    except Exception:
        pass
    return out


def mount_of(path):
    """(mount point, fs type) of the mount that holds path (the longest matching mount point), or None."""
    real = os.path.realpath(path)
    best = None
    for mp, fs in _mounts():
        if real == mp or real.startswith(mp.rstrip("/") + "/") or mp == "/":
            if not best or len(mp) > len(best[0]):
                best = (mp, fs)
    return best


def drives():
    """Places to put the archive: every drive (Windows) or mounted volume (macOS, Linux), plus the home folder."""
    out = []
    home = os.path.expanduser("~")
    if os.name == "nt":
        try:
            import ctypes
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            kinds = {2: "removable", 3: "fixed", 4: "network", 6: "ram"}
            for i, letter in enumerate(string.ascii_uppercase):
                if not mask & (1 << i):
                    continue
                root = f"{letter}:\\"
                t = ctypes.windll.kernel32.GetDriveTypeW(root)
                if t not in kinds:
                    continue        # CD/DVD and unknown
                free, total = _usage(root)
                if total:
                    out.append({"path": root, "kind": kinds[t], "free": free, "total": total, "fs": fs_type(root)})
        except Exception:
            pass
    else:
        cands = []
        if sys.platform == "darwin":
            try:
                cands = [os.path.join("/Volumes", n) for n in sorted(os.listdir("/Volumes"))]
            except OSError:
                pass
        else:
            user = os.environ.get("USER") or os.path.basename(home)
            for base in (f"/media/{user}", f"/run/media/{user}", "/media", "/mnt"):
                try:
                    cands += [os.path.join(base, n) for n in sorted(os.listdir(base))]
                except OSError:
                    pass
        seen = set()
        for c in cands:
            real = os.path.realpath(c)
            if real in seen or real == "/" or not os.path.ismount(c):
                continue        # only drives that are really mounted (and not the system disk again)
            seen.add(real)
            free, total = _usage(c)
            if total:
                out.append({"path": c, "kind": "drive", "free": free, "total": total, "fs": fs_type(c)})
    free, total = _usage(home)
    out.append({"path": home, "kind": "home", "free": free or 0, "total": total or 0, "fs": fs_type(home)})
    for d in out:
        d["suggest"] = os.path.join(d["path"], ARCHIVE_DIR_NAME)
        d["fat"] = d["fs"] in FAT_TYPES
    return out


def default_reserve_gb(path):
    """Free space to leave on the archive drive: 5% of it, at least 5 GB and at most 50 GB (the NAS default)."""
    _free, total = _usage(path if os.path.exists(path) else os.path.dirname(path) or path)
    if not total:
        return 20
    return int(max(5, min(50, round(total / 1024 ** 3 * 0.05))))


def _inside(a, b):
    a, b = os.path.normcase(os.path.realpath(a)), os.path.normcase(os.path.realpath(b))
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def on_mounted_drive(p):
    """True if p (or the folder above it that exists) is on a drive mounted below / (not the system disk)."""
    d = p
    while d and not os.path.exists(d):
        d = os.path.dirname(d)
    d = os.path.realpath(d or "/")
    while d not in ("/", "") and d != "/System/Volumes/Data":
        if os.path.ismount(d):
            return True
        d = os.path.dirname(d)
    return False


def check_archive(path):
    """Clean up and check an archive folder typed on the setup page. Returns (path, warnings).
    Raises ValueError with a plain message if it can't be used. Creates the folder if its drive is there."""
    p = os.path.expanduser((path or "").strip().strip('"'))
    if not p:
        raise ValueError("Pick a folder for the archive.")
    if not os.path.isabs(p):
        raise ValueError("Give the full path of the folder, e.g. E:\\AI Models Archive or /Volumes/MyDrive/AI Models Archive.")
    p = os.path.normpath(p)
    if _inside(p, config_dir()) or _inside(config_dir(), p):
        raise ValueError("Pick a folder outside the app's own settings folder.")
    anchor = os.path.splitdrive(p)[0] + os.sep if os.name == "nt" else "/"
    if not os.path.exists(anchor):
        raise ValueError(f"Drive {anchor} isn't there. Plug it in first.")
    if os.name != "nt":
        # /media/<user>/X, /run/media/... and /Volumes/X only exist as drives while mounted
        if p.startswith(("/media/", "/run/media/", "/Volumes/", "/mnt/")) and not on_mounted_drive(p):
            raise ValueError(f"{p} isn't on a mounted drive (it would land on the system disk). "
                             "Plug in and open the drive first.")
    try:
        os.makedirs(p, exist_ok=True)
    except OSError as e:
        raise ValueError(f"Can't create {p}: {e.strerror or e}")
    test = os.path.join(p, ".write-test")
    try:
        with open(test, "w") as f:
            f.write("ok")
        os.remove(test)
    except OSError as e:
        raise ValueError(f"Can't write to {p}: {e.strerror or e}")
    warnings = []
    if os.path.exists(os.path.join(p, ".model-archive.json")):
        warnings.append("This folder is already an archive, so the app will use what is in it. If another copy of the "
                        "app (a NAS or another computer) also works on it, the two must not run at the same time: "
                        "this one pauses while the other is active.")
    if p.startswith("\\\\"):
        warnings.append("This is a network folder. If a NAS copy of the app already keeps it, add this computer "
                        "on that app's PCs page instead of running a second copy on the same folder.")
    fs = fs_type(p)
    if fs in FAT_TYPES:
        warnings.append(f"This drive is formatted {fs.upper()}, which can't hold files over 4 GB (most models are bigger). "
                        "Reformat it as exFAT (works on Windows and Mac) or NTFS first, after copying off anything on it.")
    free, total = _usage(p)
    if total and total < 200 * 1024 ** 3:
        warnings.append("This drive is small for an AI model archive; one large model can be 100 GB or more.")
    return p, warnings


# ---------- this computer's model folders ----------
def _first_dir(cands):
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return ""


def lmstudio_models(home=None):
    home = home or os.path.expanduser("~")
    lms = os.path.join(home, ".lmstudio")
    pointer = os.path.join(home, ".lmstudio-home-pointer")
    try:
        with open(pointer, encoding="utf-8") as f:
            p = f.read().strip()
        if p and os.path.isdir(p):
            lms = p
    except OSError:
        legacy = os.path.join(home, ".cache", "lm-studio")
        if not os.path.isdir(lms) and os.path.isdir(legacy):
            lms = legacy
    try:
        with open(os.path.join(lms, "settings.json"), encoding="utf-8") as f:
            s = json.load(f)
        for k in ("downloadsFolder", "modelsDirectory", "modelsFolder"):
            v = s.get(k)
            if isinstance(v, str) and os.path.isdir(v):
                return v
    except (OSError, ValueError, AttributeError):
        pass
    return _first_dir([os.path.join(lms, "models")])


def ollama_models(home=None, env=None):
    home = home or os.path.expanduser("~")
    env = os.environ if env is None else env
    return _first_dir([env.get("OLLAMA_MODELS", ""), os.path.join(home, ".ollama", "models"),
                       "/usr/share/ollama/.ollama/models", "/var/lib/ollama/.ollama/models"])


def comfy_models(home=None, env=None):
    home = home or os.path.expanduser("~")
    env = os.environ if env is None else env
    c = []
    if os.name == "nt":
        local = env.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        c += [os.path.join(local, "Comfy-Desktop", "ComfyUI-Shared", "models")]
    c += [os.path.join(home, "Documents", "ComfyUI", "models"), os.path.join(home, "ComfyUI", "models"),
          os.path.join(home, "comfy", "ComfyUI", "models"), os.path.join(home, "AI", "ComfyUI", "models"),
          os.path.join(home, ".config", "Comfy-Desktop", "ComfyUI-Shared", "models"),
          os.path.join(home, "Library", "Application Support", "ComfyUI", "models")]
    if os.name != "nt":
        c.append("/opt/ComfyUI/models")
    return _first_dir(c)


def magnitude_models(home=None):
    """The downloads in Magnitude's model storage (the folder chosen in its Settings > Storage, else ~/.magnitude/models):
    its hub folder only, since a chosen folder can hold anything else too."""
    base = os.path.join(home or os.path.expanduser("~"), ".magnitude")
    moved = ""
    try:
        with open(os.path.join(base, "config.json"), encoding="utf-8-sig") as f:
            v = json.load(f).get("modelsDirectory")
        if isinstance(v, str) and os.path.isabs(v.strip()):
            moved = v.strip()
    except (OSError, ValueError, AttributeError):
        pass
    store = _first_dir([moved, os.path.join(base, "models")])
    return _first_dir([os.path.join(store, "hub")]) if store else ""


def detect_model_folders(home=None, env=None):
    """{'lms': path, 'ollama': path, 'comfy': path, 'mag': path}; '' where nothing was found."""
    return {"lms": lmstudio_models(home), "ollama": ollama_models(home, env), "comfy": comfy_models(home, env),
            "mag": magnitude_models(home)}


# ---------- start at sign-in ----------
def _autostart_file():
    home = os.path.expanduser("~")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", f"{APP_NAME}.cmd")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "LaunchAgents", "com.proscientia.ai-models-nas-sync.plist")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
                        "autostart", "ai-models-nas-sync.desktop")


def autostart_on():
    return os.path.exists(_autostart_file())


def set_autostart(on, start_file):
    """Start the app (without opening the browser, output to app.log) when this user signs in."""
    p = _autostart_file()
    if not on:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        return
    if not start_file or not os.path.exists(start_file):
        raise ValueError("Start the app with its start file once, then tick this again.")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if os.name == "nt":
        body = f'@echo off\r\nstart "{APP_NAME}" /min "{start_file}" --no-browser --background\r\n'
    elif sys.platform == "darwin":
        from xml.sax.saxutils import escape
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n'
                '<key>Label</key><string>com.proscientia.ai-models-nas-sync</string>\n'
                '<key>ProgramArguments</key><array><string>/bin/bash</string>'
                f'<string>{escape(start_file)}</string><string>--no-browser</string><string>--background</string></array>\n'
                '<key>RunAtLoad</key><true/>\n</dict></plist>\n')
    else:
        q = start_file.replace("\\", "\\\\").replace('"', '\\"')
        body = ("[Desktop Entry]\nType=Application\n"
                f"Name={APP_NAME}\nExec=bash \"{q}\" --no-browser --background\n"
                "Terminal=false\nX-GNOME-Autostart-enabled=true\n")
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(body)


# ---------- what the launcher passes to the app ----------
def env_for(c, app_dir=None):
    """Environment for nas/app/main.py from the settings."""
    data = data_dir()
    archive = (c.get("archive") or "").strip()
    reserve = c.get("reserve_gb")
    if reserve in (None, ""):
        reserve = default_reserve_gb(archive) if archive else 20
    env = {
        "STANDALONE": "1",
        "ALLOW_LOCAL_SOURCES": "1",         # this computer's own model folders can be backed up
        "DATA_DIR": data,
        "MODELS_ROOT": archive or os.path.join(data, "no-archive-yet"),
        "PORT": str(int(c.get("port") or DEFAULT_PORT)),
        "BIND_HOST": "0.0.0.0" if c.get("listen") == "network" else "127.0.0.1",
        "APP_PASSWORD": c.get("password") or "",
        "HF_TOKEN": c.get("hf_token") or "",
        "GITHUB_TOKEN": c.get("github_token") or "",
        "SMB_USERNAME": c.get("smb_username") or "",      # reading other PCs' shared model folders
        "SMB_PASSWORD": c.get("smb_password") or "",
        "PULL_TOKEN": c.get("pull_token") or "",          # other PCs' helpers (Send to PC, "back up now")
        "INSTALLERS_MIN_FREE_GB": str(reserve),
        "REPOS_MIN_FREE_GB": str(reserve),
        "DOWNLOADS_MIN_FREE_GB": str(reserve),
        "APP_CONFIG": config_path(),
        "IMPORT_ROOT": os.path.join(data, "import"),
    }
    if not archive:
        env["SETUP_NEEDED"] = "1"
    if app_dir:
        env["GUIDE_PATH"] = os.path.join(app_dir, "..", "..", "docs", "SETUP-GUIDE.md")
    return env


def system_label():
    return f"{platform.system()} {platform.release()}".strip()
