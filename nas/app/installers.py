"""Keep the installers of the AI apps on the NAS, every version, so a PC can be set up again or rolled back.

Files go to  <MODELS_ROOT>/Installers/<App>/<OS>/<version>/<file>  with a SHA-256 next to them, and an
index in  <MODELS_ROOT>/Installers/installers.json. A new version is added beside the old ones, and
every version is kept unless the person sets a limit ("keep the newest N"), for all installers at once or
for one installer: then the versions past the newest N are deleted (after a preview when the limit is set,
by itself after each check).

Each source says where "latest" lives:
  - "github": the repo's latest release; assets picked by a regex; version = release tag.
  - "url":    a fixed download link that redirects to the current file; version = taken from the final
              file name (or, if the name has none, from the date, and only kept if the bytes changed).
"""
import hashlib
import json
import os
import re
import shutil
import struct
import threading
import time
from urllib.parse import quote, unquote, urlparse
from xml.etree import ElementTree

import requests

import applog
import storage

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
NPM_REGISTRY = os.environ.get("NPM_REGISTRY", "https://registry.npmjs.org")
CLAUDE_CODE_RELEASES = os.environ.get("CLAUDE_CODE_RELEASES", "https://downloads.claude.ai/claude-code-releases")
# NVIDIA's own driver pages: the Linux "latest" pointer, and the lookup the driver download page uses (GeForce, Windows 10/11 64-bit, DCH)
NVIDIA_LINUX = os.environ.get("NVIDIA_LINUX", "https://download.nvidia.com/XFree86/Linux-x86_64")
NVIDIA_WIN_LOOKUP = os.environ.get(
    "NVIDIA_WIN_LOOKUP", "https://gfwsl.geforce.com/services_toolkit/services/com/nvidia/services/AjaxDriverService.php"
    "?func=DriverManualLookup&psid=120&pfid=929&osID=57&languageCode=1033&isWHQL=1&dch=1&sort1=0&numberOfResults=1")
PYTHON_FTP = os.environ.get("PYTHON_FTP", "https://www.python.org/ftp/python").rstrip("/")
GIT_KERNEL = os.environ.get("GIT_KERNEL", "https://mirrors.edge.kernel.org/pub/software/scm/git")
UA = "ai-models-nas-sync/1.0"
CHUNK = 4 * 1024 * 1024
AUTO_EVERY = 24 * 3600        # automatic check once a day (when on)
# leave this much free on the models volume for model downloads and pulls; an installer that would go below it is refused
MIN_FREE = float(os.environ.get("INSTALLERS_MIN_FREE_GB", "50")) * 1024 ** 3

# id: app, os, label, how to find the latest version
SOURCES = [
    {"id": "lmstudio-win", "app": "LM Studio", "os": "Windows", "kind": "url",
     "url": "https://lmstudio.ai/download/latest/win32/x64", "note": "Installer (.exe)"},
    {"id": "lmstudio-linux", "app": "LM Studio", "os": "Linux", "kind": "url",
     "url": "https://lmstudio.ai/download/latest/linux/x64", "note": "AppImage, for Ubuntu"},
    {"id": "ollama-win", "app": "Ollama", "os": "Windows", "kind": "github", "repo": "ollama/ollama",
     "assets": [r"^OllamaSetup\.exe$"], "fallback": "https://ollama.com/download/OllamaSetup.exe", "note": "Installer (.exe)"},
    {"id": "ollama-linux", "app": "Ollama", "os": "Linux", "kind": "github", "repo": "ollama/ollama",
     "assets": [r"^ollama-linux-amd64\.(tar\.zst|tgz)$", r"^ollama-linux-amd64-rocm\.(tar\.zst|tgz)$"],
     "fallback": "https://ollama.com/download/ollama-linux-amd64.tar.zst",
     "note": "amd64 (+ ROCm for AMD GPUs). Install: sudo tar x -C /usr -f <file>"},
    {"id": "comfy-desktop-win", "app": "ComfyUI", "os": "Windows", "kind": "github", "repo": "Comfy-Org/desktop",
     "assets": [r"(?i)\.exe$"], "fallback": "https://download.comfy.org/windows/nsis/x64", "note": "Comfy Desktop installer"},
    {"id": "comfy-portable-win", "app": "ComfyUI", "os": "Windows", "kind": "github", "repo": "comfyanonymous/ComfyUI",
     "assets": [r"(?i)^ComfyUI_windows_portable_nvidia\.7z$"], "note": "Portable (NVIDIA), .7z"},
    {"id": "comfy-linux", "app": "ComfyUI", "os": "Linux", "kind": "github", "repo": "comfyanonymous/ComfyUI",
     "assets": [], "source_tarball": True, "note": "Source of the release (Linux runs ComfyUI from source)"},
    # LM Studio Bionic: LM Studio's agent app, a separate product from LM Studio
    {"id": "bionic-win", "app": "LM Studio Bionic", "os": "Windows", "kind": "url",
     "url": "https://lmstudio.ai/download/bionic/latest/win32/x64?redirectVersion=2", "note": "Installer (.exe)"},
    {"id": "bionic-linux", "app": "LM Studio Bionic", "os": "Linux", "kind": "url",
     "url": "https://lmstudio.ai/download/bionic/latest/linux/x64?redirectVersion=2", "note": "Linux build, for Ubuntu"},
    # Cline: one GitHub repo publishes the VS Code extension (v4.x tags), the desktop app (desktop-v tags) and more
    {"id": "cline-vscode", "app": "Cline", "os": "VS Code", "kind": "github", "repo": "cline/cline", "tag_re": r"^v\d",
     "assets": [r"^cline-.*\.vsix$"], "note": "VS Code extension (.vsix). Install: Extensions > ... > Install from VSIX"},
    {"id": "cline-desktop-win", "app": "Cline Desktop", "os": "Windows", "kind": "github", "repo": "cline/cline",
     "tag_re": r"^desktop-v", "assets": [r"(?i)_x64-setup\.exe$"], "note": "Installer (.exe)"},
    {"id": "cline-desktop-linux", "app": "Cline Desktop", "os": "Linux", "kind": "github", "repo": "cline/cline",
     "tag_re": r"^desktop-v", "assets": [r"(?i)_amd64\.deb$"], "note": "amd64 .deb. Install: sudo apt install ./<file>"},
    {"id": "cline-cli", "app": "Cline CLI", "os": "npm", "kind": "npm", "package": "cline",
     "note": "npm package (.tgz). Install: npm install -g <file> (needs Node.js, and the internet for its dependencies)"},
    # OpenCode: the terminal app and the desktop app
    {"id": "opencode-win", "app": "OpenCode", "os": "Windows", "kind": "github", "repo": "anomalyco/opencode",
     "assets": [r"^opencode-windows-x64\.zip$"], "note": "Terminal app (.zip with opencode.exe)"},
    {"id": "opencode-linux", "app": "OpenCode", "os": "Linux", "kind": "github", "repo": "anomalyco/opencode",
     "assets": [r"^opencode-linux-x64\.tar\.gz$"], "note": "Terminal app. Install: tar xzf <file> and put opencode on your PATH"},
    {"id": "opencode-desktop-win", "app": "OpenCode Desktop", "os": "Windows", "kind": "github", "repo": "anomalyco/opencode",
     "assets": [r"^opencode-desktop-win-x64\.exe$"], "note": "Desktop app installer (.exe)"},
    {"id": "opencode-desktop-linux", "app": "OpenCode Desktop", "os": "Linux", "kind": "github", "repo": "anomalyco/opencode",
     "assets": [r"^opencode-desktop-linux-x86_64\.AppImage$", r"^opencode-desktop-linux-amd64\.deb$"],
     "note": "Desktop app: AppImage and .deb"},
    # Magnitude: the desktop app doesn't include its inference engine. On first start it downloads the engine named in the
    # release's magnitude-release.json, so both are kept next to the installer for a PC with no internet
    {"id": "magnitude-win", "app": "Magnitude", "os": "Windows", "kind": "github", "repo": "magnitudedev/magnitude",
     "tag_re": r"^@magnitudedev/cli@\d",
     "assets": [r"^magnitude-desktop-windows-x64-.*\.exe$", r"^magnitude-icn-base-windows-x64-msvc\.tar\.gz$",
                r"^magnitude-release\.json$"],
     "need": 3, "note": "Installer (.exe), plus the inference engine it downloads on first start (.tar.gz) and the release list (.json). "
                        "New versions come out most days: consider Keep newest 3"},
    {"id": "magnitude-linux", "app": "Magnitude", "os": "Linux", "kind": "github", "repo": "magnitudedev/magnitude",
     "tag_re": r"^@magnitudedev/cli@\d",
     "assets": [r"^magnitude-desktop_.*_amd64\.deb$", r"^magnitude-icn-base-linux-x64-gnu\.tar\.gz$",
                r"^magnitude-release\.json$"],
     "need": 3, "note": "amd64 .deb (install: sudo apt install ./<file>), plus its inference engine (.tar.gz) and the release list (.json). "
                        "New versions come out most days: consider Keep newest 3"},
    # Claude: the desktop app (it includes Claude Code) and the Claude Code terminal app
    {"id": "claude-desktop-win", "app": "Claude", "os": "Windows", "kind": "url",
     "url": "https://claude.ai/api/desktop/win32/x64/msix/latest/redirect",
     "note": "Claude desktop app (.msix, includes Claude Code). Install: double-click, or Add-AppxPackage <file>"},
    {"id": "claude-code-win", "app": "Claude Code", "os": "Windows", "kind": "claude-code", "platform": "win32-x64",
     "note": "Terminal app (claude.exe). Checked against Anthropic's signed manifest"},
    {"id": "claude-code-linux", "app": "Claude Code", "os": "Linux", "kind": "claude-code", "platform": "linux-x64",
     "note": "Terminal app (claude). Checked against Anthropic's signed manifest"},
    # ChatGPT: OpenAI publishes the Windows app as an MSIX, with a licence file for offline installs
    {"id": "chatgpt-win", "app": "ChatGPT", "os": "Windows", "kind": "url",
     "urls": ["https://persistent.oaistatic.com/codex-app-prod/ChatGPT-x64.msix",
              "https://persistent.oaistatic.com/codex-app-prod/ChatGPT-License.xml"],
     "note": "ChatGPT desktop app (.msix) and its offline licence file"},
    # Hermes: Nous Research's Hermes Agent. The desktop app ships as an MSIX (through an .appinstaller feed),
    # Hermes-Setup.exe is its bootstrap installer (builds the app from source), and the agent itself is on GitHub
    {"id": "hermes-desktop-win", "app": "Hermes Desktop", "os": "Windows", "kind": "appinstaller",
     "url": "https://hermes-assets.nousresearch.com/releases/win32/stable/stable.appinstaller",
     "note": "Hermes desktop app (.msixbundle). Install: double-click, or Add-AppxPackage <file>"},
    {"id": "hermes-setup-win", "app": "Hermes Desktop", "os": "Windows setup", "kind": "url",
     "url": "https://hermes-assets.nousresearch.com/Hermes-Setup.exe",
     "note": "Bootstrap installer (.exe); it downloads and builds the app, so it needs the internet"},
    {"id": "hermes-agent-src", "app": "Hermes Agent", "os": "Source", "kind": "github", "repo": "NousResearch/hermes-agent",
     "assets": [], "source_tarball": True, "note": "Source of each release (the terminal agent, for Windows and Linux)"},
    # Colibri: open-source C engine that streams huge models from GPU, RAM and SSD (https://justvugg.github.io/colibri/)
    {"id": "colibri-win", "app": "Colibri", "os": "Windows", "kind": "github", "repo": "JustVugg/colibri",
     "assets": [r"^colibri-v[\d.]+-windows-x86_64\.zip$", r"^colibri-v[\d.]+-windows-x86_64-cuda\.zip$", r"^SHA256SUMS\.txt$"],
     "need": 1, "note": "CPU and CUDA builds (.zip). Unzip, install Python 3, run .\\coli.cmd info"},
    {"id": "colibri-linux", "app": "Colibri", "os": "Linux", "kind": "github", "repo": "JustVugg/colibri",
     "assets": [r"^colibri-v[\d.]+-linux-x86_64\.tar\.gz$", r"^SHA256SUMS\.txt$"],
     "need": 1, "note": "x86_64 build (.tar.gz). Unpack, then python3 coli info"},
    # NVIDIA's own GPU drivers, every version kept so a PC can roll back after a bad driver
    {"id": "nvidia-win", "app": "NVIDIA driver", "os": "Windows", "kind": "nvidia-win",
     "note": "GeForce Game Ready driver, Windows 10/11 64-bit (DCH). Rollback: run an older one and tick Custom > Clean install"},
    {"id": "nvidia-linux", "app": "NVIDIA driver", "os": "Linux", "kind": "nvidia-linux",
     "note": "NVIDIA's Linux x86_64 .run installer (latest branch). On Ubuntu, prefer apt's nvidia-driver packages; keep this for rollback"},
    # nvdriver: open-source Rust kernel driver for NVIDIA GPUs. Experimental: kept as an archive only, never installed by anything here
    {"id": "nvdriver-linux", "app": "nvdriver", "os": "Linux", "kind": "github", "repo": "nvdriver/nvdriver",
     "assets": [], "source_tarball": True,
     "note": "EXPERIMENTAL open-source Linux kernel driver (Rust). Archive only: source of each release. Read its README before trying it"},
    {"id": "nvdriver-win", "app": "nvdriver", "os": "Windows", "kind": "github", "repo": "nvdriver/nvdriver-windows",
     "assets": [], "source_tarball": True,
     "note": "EXPERIMENTAL Windows version. Archive only: source of each release. Read its README before trying it"},
    # Git and Git LFS, so the Git copies on the Repos page can be used on a PC with no internet.
    # "keep": the first check also fetches the newest few releases, not only the latest
    {"id": "git-win", "app": "Git", "os": "Windows", "kind": "github", "repo": "git-for-windows/git", "keep": 4,
     "tag_re": r"^v\d+\.\d+\.\d+\.windows\.\d+$",
     "assets": [r"^Git-\d+(\.\d+)+-64-bit\.exe$", r"^PortableGit-\d+(\.\d+)+-64-bit\.7z\.exe$"], "need": 1,
     "note": "Git for Windows installer (.exe) and portable Git (self-extracting .7z.exe, no install needed)"},
    {"id": "git-linux", "app": "Git", "os": "Linux", "kind": "kernel-git", "keep": 4,
     "note": "Git source (.tar.xz) from kernel.org, checked against its SHA-256 list. Ubuntu: sudo apt install git if online; offline, build it (see Help)"},
    {"id": "git-lfs-win", "app": "Git LFS", "os": "Windows", "kind": "github", "repo": "git-lfs/git-lfs", "keep": 4,
     "tag_re": r"^v\d", "assets": [r"^git-lfs-windows-v[\d.]+\.exe$"],
     "note": "Git LFS installer (.exe). Git for Windows already includes Git LFS"},
    {"id": "git-lfs-linux", "app": "Git LFS", "os": "Linux", "kind": "github", "repo": "git-lfs/git-lfs", "keep": 4,
     "tag_re": r"^v\d", "assets": [r"^git-lfs-linux-amd64-v[\d.]+\.tar\.gz$"],
     "note": "amd64 (.tar.gz). Install: tar xzf <file>, then sudo ./git-lfs-*/install.sh"},
    # VS Code, so the extensions kept on the Offline kit page have something to go into
    {"id": "vscode-win", "app": "VS Code", "os": "Windows", "kind": "url",
     "url": "https://update.code.visualstudio.com/latest/win32-x64-user/stable", "note": "User installer (.exe)"},
    {"id": "vscode-win-zip", "app": "VS Code", "os": "Windows zip", "kind": "url",
     "url": "https://update.code.visualstudio.com/latest/win32-x64-archive/stable", "note": "Portable (.zip, no install needed)"},
    {"id": "vscode-linux", "app": "VS Code", "os": "Linux", "kind": "url",
     "url": "https://update.code.visualstudio.com/latest/linux-deb-x64/stable", "note": "amd64 .deb. Install: sudo apt install ./<file>"},
    # Kiwix, to read the offline Wikipedia, Stack Overflow ... kept on the Offline kit page
    {"id": "kiwix-win", "app": "Kiwix", "os": "Windows", "kind": "listing", "url": "https://download.kiwix.org/release/kiwix-desktop/",
     "pattern": r"^kiwix-desktop_windows_x64_(\d+(?:\.\d+)+)\.zip$", "note": "Kiwix desktop app (.zip). Unzip and run kiwix-desktop.exe"},
    {"id": "kiwix-tools-linux", "app": "Kiwix", "os": "Linux", "kind": "listing", "url": "https://download.kiwix.org/release/kiwix-tools/",
     "pattern": r"^kiwix-tools_linux-x86_64-(\d+(?:\.\d+)+)\.tar\.gz$",
     "note": "kiwix-serve and tools (.tar.gz): kiwix-serve --port 8090 *.zim serves them to a browser"},
    # Rufus: makes a bootable USB stick from the Windows or Ubuntu ISO kept on the Offline kit page, with no internet.
    # Its options can also drop Windows 11's Microsoft-account and TPM demands, for an install with no network at all
    {"id": "rufus-win", "app": "Rufus", "os": "Windows", "kind": "github", "repo": "pbatard/rufus",
     "assets": [r"^rufus-\d+(\.\d+)+\.exe$", r"^rufus-\d+(\.\d+)+p\.exe$"], "need": 1,
     "note": "USB stick maker (.exe, and the portable p.exe). Pick the ISO from Local_AI_models\\offline\\os"},
    # 7-Zip opens ComfyUI's portable .7z and most archives here
    {"id": "7zip-win", "app": "7-Zip", "os": "Windows", "kind": "github", "repo": "ip7z/7zip",
     "assets": [r"^7z\d+-x64\.exe$"], "note": "Installer (.exe). Opens the ComfyUI portable .7z"},
    # Python itself, for the wheels kept on the Offline kit page (python.org's Windows installers; Ubuntu has Python)
    {"id": "python312-win", "app": "Python", "os": "Windows 3.12", "kind": "python-org", "series": "3.12",
     "note": "python.org installer (.exe). 3.12 is what ComfyUI and most AI tools expect"},
    {"id": "python313-win", "app": "Python", "os": "Windows 3.13", "kind": "python-org", "series": "3.13",
     "note": "python.org installer (.exe)"},
    # Microsoft's C++ runtime: PyTorch and many Windows AI apps need it and would otherwise download it
    {"id": "vcredist-win", "app": "VC++ runtime", "os": "Windows", "kind": "url",
     "url": "https://aka.ms/vs/17/release/vc_redist.x64.exe", "note": "Microsoft Visual C++ Redistributable x64 (.exe)"},
    # this project's own PC app, as saved by the PC app; no online check
    {"id": "nas-sync-pc", "app": "AI Models NAS Sync (PC app)", "os": "Windows", "kind": "local",
     "note": "This project's PC app (.zip), kept from the installers folder"},
    # kept only from the installers folder (the PC app saves them there); no online check
    {"id": "kimi-win", "app": "Kimi", "os": "Windows", "kind": "local",
     "note": "Kept from the installers folder; no online check"},
    {"id": "other", "app": "Other installers", "os": "Any", "kind": "local",
     "note": "Other installers found in the installers folder"},
]

# Installers that the PC app (or you) put straight into the installers folder: which app each one belongs to
IMPORT_RULES = [
    (r"^LM-Studio-.*\.exe$", "lmstudio-win"), (r"^LM-Studio-.*\.AppImage$", "lmstudio-linux"),
    (r"^Bionic-.*\.exe$", "bionic-win"), (r"^Bionic-.*\.AppImage$", "bionic-linux"),
    (r"^VSCodeUserSetup-.*\.exe$", "vscode-win"), (r"^OllamaSetup.*\.exe$", "ollama-win"), (r"^ollama-linux-amd64.*\.(tar\.zst|tgz)$", "ollama-linux"),
    (r"^ComfyUI.*\.7z$", "comfy-portable-win"), (r"^Comfy.*\.exe$", "comfy-desktop-win"),
    (r"^Cline_.*\.exe$", "cline-desktop-win"), (r"^Cline_.*\.deb$", "cline-desktop-linux"),
    (r"^cline-.*\.vsix$", "cline-vscode"),
    (r"^opencode-windows.*\.zip$", "opencode-win"), (r"^opencode-linux.*\.tar\.gz$", "opencode-linux"),
    (r"^(opencode-desktop-win|OpenCode[ _-]Desktop|opencode).*\.exe$", "opencode-desktop-win"),
    (r"^Claude.*\.(exe|msix)$", "claude-desktop-win"), (r"^ChatGPT.*\.(exe|msix)$", "chatgpt-win"),
    (r"^kimi_.*\.exe$", "kimi-win"),
    (r"^magnitude-desktop-windows-x64-.*\.exe$", "magnitude-win"),
    (r"^magnitude-desktop_.*_amd64\.deb$", "magnitude-linux"),
    (r"^Hermes.*Setup.*\.exe$", "hermes-setup-win"), (r"^Hermes.*\.(msix|msixbundle)$", "hermes-desktop-win"),
    (r"^hermes-agent-.*\.(tar\.gz|zip)$", "hermes-agent-src"),
    (r"^AI-Models-NAS-Sync.*\.zip$", "nas-sync-pc"),
    (r"^\d{3}\.\d+.*-win1\d.*\.exe$", "nvidia-win"), (r"^NVIDIA-Linux-x86_64-.*\.run$", "nvidia-linux"),
    (r"^Git-\d+(\.\d+)+-64-bit\.exe$", "git-win"), (r"^PortableGit-\d+(\.\d+)+-64-bit\.7z\.exe$", "git-win"),
    (r"^git-\d+(\.\d+)+\.tar\.(xz|gz)$", "git-linux"),
    (r"^git-lfs-windows-.*\.exe$", "git-lfs-win"), (r"^git-lfs-linux-amd64-.*\.tar\.gz$", "git-lfs-linux"),
    (r"^colibri-.*windows.*\.zip$", "colibri-win"), (r"^colibri-.*linux.*\.tar\.gz$", "colibri-linux"),
    (r"\.(exe|msi|msix|msixbundle|7z|zip|AppImage|deb|rpm|tgz|tar\.gz|tar\.zst|vsix)$", "other"),
]

_lock = threading.Lock()
_settings_lock = threading.RLock()
_state = {"running": False, "at": None, "error": None}
LOG = applog.Log(os.path.join(DATA_DIR, "logs", "installers.log"), keep=200, stamp="%d/%m %H:%M:%S ")
_auto_started = False


def _dir(src):
    """Installers/<App>/<OS> for a source."""
    return os.path.join(root(), src["app"].replace(" ", "_"), src["os"].replace(" ", "_"))


def root():
    # the PC app saves installers to Local_AI_models/installers, so the NAS uses the same folder
    return os.path.join(MODELS_ROOT, "installers")


def migrate_old_root():
    """v5.5 kept its files in Installers/ (capital I), beside the PC app's installers/. Windows can't show
    two folders whose names differ only in case, so move the NAS app's own folders into installers/.
    Nothing is deleted: each item is renamed, an item whose name is taken stays where it is, and the old
    folder is removed only once it is empty."""
    old = os.path.join(MODELS_ROOT, "Installers")
    new = root()
    if not os.path.isdir(old):
        return []
    if os.path.isdir(new) and os.path.samefile(old, new):
        return []           # a case-insensitive file system: it is already the same folder
    os.makedirs(new, exist_ok=True)
    left = []

    def merge(a, b):
        for name in os.listdir(a):
            sa, sb = os.path.join(a, name), os.path.join(b, name)
            if not os.path.lexists(sb):
                os.rename(sa, sb)
            elif os.path.isdir(sa) and os.path.isdir(sb) and not os.path.islink(sa):
                merge(sa, sb)
            else:
                left.append(os.path.relpath(sa, MODELS_ROOT))
        try:
            os.rmdir(a)
        except OSError:
            pass

    with _lock:
        merge(old, new)
    return left


def _settings_path():
    return os.path.join(DATA_DIR, "installers.json")


def settings(strict=False):
    """strict: a settings file that exists but can't be read raises, so it is never replaced by defaults."""
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            s = json.load(f)
        if not isinstance(s, dict):
            raise ValueError("settings file is not an object")
    except FileNotFoundError:
        s = {}
    except (OSError, ValueError):
        if strict:
            raise
        s = {}
    s.setdefault("auto", True)
    s.setdefault("last_auto", 0)
    s.setdefault("off", [])     # source ids not to fetch
    if not isinstance(s.get("keep"), dict):
        s["keep"] = {}          # source id -> its own setting: newest N, or 0 = every version (missing = as for all)
    n = s.get("keep_all")       # the setting for all installers: newest N, or None = every version
    s["keep_all"] = n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else None
    return s


LIMIT_CHOICES = (1, 2, 3, 4, 5, 10, 20)


def _num(n):
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else None


def own_limit(sid, s=None):
    """A source's own setting: "default" (it follows the setting for all), None (every version) or N."""
    keep = (s or settings())["keep"]
    if sid not in keep:
        return "default"
    return _num(keep[sid])


def limit_of(sid, s=None):
    """The newest-N limit in force for a source (its own setting, else the one for all), or None (every version)."""
    s = s or settings()
    own = own_limit(sid, s)
    return s["keep_all"] if own == "default" else own


def update_settings(change):
    """Read, change and save the settings in one locked step (the page and the daily check both write)."""
    with _settings_lock:
        s = settings(strict=True)
        change(s)
        save_settings(s)
        return s


def save_settings(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = _settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, _settings_path())


# ---------- index of what is kept ----------
def _index_path():
    return os.path.join(root(), "installers.json")


def index(strict=False):
    """{source id: [{version, files: [{name, rel, size, sha256}], at, url}]} newest first.
    strict: an index that exists but can't be read raises, so a new version never replaces the history."""
    try:
        with open(_index_path(), encoding="utf-8") as f:
            idx = json.load(f)
        if not isinstance(idx, dict):
            raise ValueError("installers.json is not an object")
        return idx
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _save_index(idx):
    os.makedirs(root(), exist_ok=True)
    tmp = _index_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, indent=1)
    os.replace(tmp, _index_path())


# the page shows one tab per app; these apps share a tab with their other editions
TAB_OF = {"LM Studio Bionic": "Bionic", "Cline Desktop": "Cline", "Cline CLI": "Cline",
          "OpenCode Desktop": "OpenCode", "Hermes Desktop": "Hermes", "Hermes Agent": "Hermes",
          "AI Models NAS Sync (PC app)": "NAS Sync PC app", "Other installers": "Other",
          "nvdriver": "nvdriver (experimental)",
          "Git LFS": "Git", "7-Zip": "Tools", "VC++ runtime": "Tools", "Rufus": "Rufus (USB stick)"}


def listing():
    """For the page: each source with its kept versions (newest first) and totals."""
    idx = index()
    cfg = settings()
    off = set(cfg["off"])
    out = []
    for s in SOURCES:
        vers = []
        for v in idx.get(s["id"], []):          # files disposed of as malware stay in the index only
            files = [f for f in v["files"] if not f.get("disposed")]
            if files:
                vers.append(dict(v, files=files))
        out.append(dict(s, versions=vers, on=s["id"] not in off, tab=TAB_OF.get(s["app"], s["app"]),
                        size=sum(f["size"] for v in vers for f in v["files"]), limit=limit_of(s["id"], cfg),
                        own=own_limit(s["id"], cfg)))
    return out


def totals(items):
    """Everything the installers use on the NAS: {size, versions, files}."""
    return {"size": sum(i["size"] for i in items), "versions": sum(len(i["versions"]) for i in items),
            "files": sum(len(v["files"]) for i in items for v in i["versions"])}


def tabs(items):
    """Group listing() into tabs, in SOURCES order: [{name, slug, items, versions, size}].
    A tab with only installers-folder entries and nothing kept is left out."""
    out = {}
    for it in items:
        t = out.setdefault(it["tab"], {"name": it["tab"], "slug": "tab-" + re.sub(r"[^a-z0-9]+", "-", it["tab"].lower()).strip("-"),
                                       "items": [], "versions": 0, "size": 0})
        t["items"].append(it)
        t["versions"] += len(it["versions"])
        t["size"] += it["size"]
    return [t for t in out.values() if t["versions"] or any(i["kind"] != "local" for i in t["items"])]


def safe_file(rel):
    """Absolute path of a kept installer, or None. Only files in the index are served (never staging files)."""
    kept = {f["rel"] for vers in index().values() for v in vers for f in v.get("files", []) if not f.get("disposed")}
    if rel not in kept:
        return None
    base = os.path.realpath(root())
    fp = os.path.realpath(os.path.join(base, *rel.split("/")))
    if not fp.startswith(base + os.sep) or not os.path.isfile(fp):
        return None
    return fp


# ---------- keep only the newest N versions of an installer ----------
class LimitError(Exception):
    pass


def _gb(n):
    return f"{n / 1024 ** 3:.2f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB"


def _source(sid):
    src = next((x for x in SOURCES if x["id"] == sid), None)
    if not src:
        raise LimitError("No such installer.")
    return src


def _check_limit(n):
    if n is not None and (not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 999):
        raise LimitError("Keep must be a number from 1 to 999, or every version.")


def _real(rel):
    return os.path.realpath(os.path.join(root(), *rel.split("/")))


def _past_limit(idx, sid, n):
    """The versions of sid past the newest n, each as (version, [(file, delete?)]). A file that a version
    staying on the list (of any installer) also lists, by name or by where it really is (a link), is never
    deleted: it only leaves the old entry."""
    vers = idx.get(sid, [])
    if not n or len(vers) <= n:
        return []
    keep_rels, keep_real = set(), set()
    for other, vs in idx.items():
        for v in (vs[:n] if other == sid else vs):
            for f in v.get("files", []):
                keep_rels.add(f["rel"])
                keep_real.add(_real(f["rel"]))
    return [(v, [(f, f["rel"] not in keep_rels and _real(f["rel"]) not in keep_real) for f in v["files"]])
            for v in vers[n:]]


def limit_preview(sid, n):
    """What keeping only the newest n versions of a source would delete: the versions past the newest n
    in the list (newest first). plan names exactly those files, so a delete runs only as previewed."""
    _source(sid)
    _check_limit(n)
    drop = _past_limit(index(), sid, n)
    files = [f for _v, fs in drop for f, rm in fs if rm]
    plan = hashlib.sha256(f"{sid}:{n}:".encode() + "|".join(
        f"{v['version']}:{f['rel']}:{f.get('sha256')}:{int(rm)}" for v, fs in drop for f, rm in fs).encode()).hexdigest()[:16]
    return {"keep": n, "versions": [v["version"] for v, _fs in drop], "files": len(files),
            "bytes": sum(f.get("size") or 0 for f in files), "plan": plan}


def _trim_locked(sid, n):
    """Delete the versions of sid past the newest n (call with _lock held). A version's folder goes with its
    files and .sha256 files; an installer the PC app saved straight into installers is deleted there.
    A file that can't be deleted keeps its version on the list, so the next trim tries again."""
    gone = {"versions": 0, "files": 0, "bytes": 0}
    idx = index(strict=True)
    drop = _past_limit(idx, sid, n)
    if not drop:
        return gone
    base = os.path.realpath(root())
    left_over = []
    for v, fs in drop:
        left = []
        for f, rm in fs:
            if not rm:
                continue        # a kept version lists this file too: it stays, only this entry goes
            parts = f["rel"].split("/")
            fp = os.path.join(root(), *parts)
            parent = os.path.realpath(os.path.dirname(fp))
            if ".." in parts or not (parent == base or parent.startswith(base + os.sep)):
                left.append(f)
                continue
            try:
                if os.path.lexists(fp):
                    os.remove(fp)       # a link is removed, never what it points to
                gone["files"] += 1
                gone["bytes"] += f.get("size") or 0
            except OSError:
                left.append(f)
                continue
            if len(parts) > 1:          # a version folder of this app: its .sha256 and the folder go too
                try:
                    if os.path.isfile(fp + ".sha256") and not os.path.islink(fp + ".sha256"):
                        os.remove(fp + ".sha256")
                    os.rmdir(os.path.dirname(fp))       # only once it is empty
                except OSError:
                    pass
        if left:
            left_over.append(dict(v, files=left, partial=True))
        else:
            gone["versions"] += 1
    idx[sid] = idx[sid][:n] + left_over
    _save_index(idx)
    return gone


def set_limit(sid, n, expect_plan=None, follow=False):
    """Keep only the newest n versions of a source from now on (None = every version), as its own setting;
    follow=True drops its own setting so it goes by the setting for all installers (n is ignored). If that
    deletes anything, it runs only when expect_plan matches what limit_preview showed. Returns what was deleted."""
    src = _source(sid)
    _check_limit(n)
    with _lock:
        if follow:
            n = settings()["keep_all"]
        p = limit_preview(sid, n)
        if p["files"]:
            if expect_plan != p["plan"]:
                raise LimitError("What would be deleted changed since you looked (a check ran). Nothing was deleted; "
                                 "choose the number again to see what goes.")
            if not storage.ok(max_age=0):
                raise LimitError("Nothing was deleted: " + storage.reason())

        def change(s):
            if follow:
                s["keep"].pop(sid, None)
            else:
                s["keep"][sid] = n or 0     # 0 = every version, even when the setting for all is a number
        update_settings(change)
        gone = _trim_locked(sid, n)
    if gone["files"]:
        _log(f"{src['app']} {src['os']}: keeping the newest {n}, deleted {gone['versions']} older version(s), "
             f"{gone['files']} file(s), {_gb(gone['bytes'])}")
    return gone


def _all_targets(n, override, s):
    """The sources the setting for all would apply to: those without their own setting (all with override)."""
    return [src for src in SOURCES if override or own_limit(src["id"], s) == "default"]


def all_preview(n, override=False):
    """What setting "keep the newest n" (None = every version) for all installers would delete, per installer,
    worked out in the same order the delete runs, so a file two installers share is counted as it will go.
    override: installers with their own setting follow it too. plan names exactly those files."""
    _check_limit(n)
    s = settings()
    idx = {k: list(v) for k, v in index().items()}
    each, parts = [], [f"{n}:{int(bool(override))}"]
    changes = 0
    for src in _all_targets(n, override, s):
        if limit_of(src["id"], s) != n:
            changes += 1
        if not n:
            continue
        drop = _past_limit(idx, src["id"], n)
        if not drop:
            continue
        files = [f for _v, fs in drop for f, rm in fs if rm]
        each.append({"id": src["id"], "name": f"{src['app']} {src['os']}", "versions": [v["version"] for v, _fs in drop],
                     "files": len(files), "bytes": sum(f.get("size") or 0 for f in files)})
        parts += [f"{src['id']}:{v['version']}:{f['rel']}:{f.get('sha256')}:{int(rm)}" for v, fs in drop for f, rm in fs]
        idx[src["id"]] = idx[src["id"]][:n]
    own = sum(1 for src in SOURCES if own_limit(src["id"], s) != "default")
    return {"keep": n, "override": bool(override), "installers": each, "changes": changes, "own": own,
            "versions": sum(len(e["versions"]) for e in each), "files": sum(e["files"] for e in each),
            "bytes": sum(e["bytes"] for e in each),
            "plan": hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]}


def set_all(n, override=False, expect_plan=None):
    """Keep only the newest n versions (None = every version) of every installer that has no setting of its
    own (of every installer, with override: their own settings are dropped). If that deletes anything, it runs
    only when expect_plan matches what all_preview showed. Returns what was deleted."""
    _check_limit(n)
    with _lock:
        p = all_preview(n, override)
        if p["files"]:
            if expect_plan != p["plan"]:
                raise LimitError("What would be deleted changed since you looked (a check ran or a setting changed). "
                                 "Nothing was deleted; press Preview again to see what goes.")
            if not storage.ok(max_age=0):
                raise LimitError("Nothing was deleted: " + storage.reason())

        def change(s):
            s["keep_all"] = n
            if override:
                s["keep"] = {}
        update_settings(change)
        gone = {"versions": 0, "files": 0, "bytes": 0, "installers": 0}
        for e in p["installers"]:
            d = _trim_locked(e["id"], n)
            if d["files"]:
                gone["installers"] += 1
                for k in ("versions", "files", "bytes"):
                    gone[k] += d[k]
                _log(f"{e['name']}: keeping the newest {n}, deleted {d['versions']} older version(s), "
                     f"{d['files']} file(s), {_gb(d['bytes'])}")
    _log(f"All installers{'' if override else ' without their own setting'}: "
         + (f"keep the newest {n}" if n else "keep every version")
         + (f"; deleted {gone['versions']} older version(s), {_gb(gone['bytes'])}" if gone["files"] else ""))
    return gone


def apply_limits():
    """After a check: each source with a limit keeps only its newest N versions. Logs what it deleted."""
    cfg = settings()
    for src in SOURCES:
        n = limit_of(src["id"], cfg)
        if not n or len(index().get(src["id"], [])) <= n:
            continue
        if not storage.ok(max_age=0):
            return
        try:
            with _lock:
                gone = _trim_locked(src["id"], n)
            if gone["files"]:
                _log(f"{src['app']} {src['os']}: keeping the newest {n}, deleted {gone['versions']} older version(s), "
                     f"{gone['files']} file(s), {_gb(gone['bytes'])}")
        except Exception as e:
            _log(f"{src['app']} {src['os']}: couldn't delete older versions: {e}")


# ---------- finding the latest ----------
def _session():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    return s


def _clean(name):
    name = re.sub(r"[^\w.+@-]+", "_", name).strip("._")
    return name or "file"


def _same_version(a, b):
    return str(a).lstrip("vV") == str(b).lstrip("vV")


def _pe_version(path):
    """Product version from a Windows .exe's version resource, or None (also for non-PE files)."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
            if head[:2] != b"MZ":
                return None
            pe = struct.unpack_from("<I", head, 0x3C)[0]
            if head[pe:pe + 4] != b"PE\0\0":
                return None
            nsec, optsize = struct.unpack_from("<H", head, pe + 6)[0], struct.unpack_from("<H", head, pe + 20)[0]
            sec = pe + 24 + optsize
            for i in range(nsec):
                name, _vs, _va, rawsize, rawptr = struct.unpack_from("<8sIIII", head, sec + 40 * i)
                if name.rstrip(b"\0") == b".rsrc":
                    f.seek(rawptr)
                    data = f.read(min(rawsize, 64 * 1024 * 1024))
                    at = data.find(b"\xbd\x04\xef\xfe")
                    while at >= 0:
                        sig, struc, fms, fls, pms, pls = struct.unpack_from("<6I", data, at)
                        if struc in (0x10000, 0):
                            ms, ls = (pms, pls) if (pms or pls) else (fms, fls)
                            parts = [ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF]
                            if parts[3] == 0:
                                parts = parts[:3]
                            return ".".join(str(x) for x in parts) if any(parts) else None
                        at = data.find(b"\xbd\x04\xef\xfe", at + 4)
    except (OSError, struct.error):
        pass
    return None


def _version_from_name(name):
    """'LM-Studio-0.3.30-2-x64.exe' -> '0.3.30-2'"""
    m = re.search(r"(\d+\.\d+(?:\.\d+)*(?:-(?:\d+|beta\d*|rc\d*|alpha\d*))?)", name, re.I)
    return m.group(1) if m else None


def _from_release(src, rel):
    """(version, [(name, url)], [sha256 or None]) for one GitHub release of src; raises if a needed file is missing."""
    tag = str(rel.get("tag_name") or "").strip()
    files, shas = [], []
    for i, pat in enumerate(src.get("assets", [])):
        if i < src.get("need", 0) and not any(re.search(pat, a.get("name", "")) for a in rel.get("assets") or []):
            # e.g. only SHA256SUMS.txt is up yet: keep nothing, so the next check tries this tag again
            raise RuntimeError(f"release {rel.get('tag_name') or '?'} has no file matching {pat} yet")
        for a in rel.get("assets") or []:
            if re.search(pat, a.get("name", "")):
                files.append((a["name"], a["browser_download_url"]))
                d = str(a.get("digest") or "")
                shas.append(d[7:].lower() if d.startswith("sha256:") else None)
                break
    if src.get("source_tarball") and rel.get("tarball_url"):
        files.append((f"{src['repo'].split('/')[-1]}-{tag}.tar.gz", rel["tarball_url"]))
        shas.append(None)
    if not tag or not files:
        raise RuntimeError(f"no matching file in {src['repo']} release {tag or '?'}")
    if src.get("keep"):
        tag = re.sub(r"^v(?=\d)", "", tag)        # v2.47.1.windows.2 -> 2.47.1.windows.2 (the .windows.N part matters)
    elif src.get("tag_re"):
        tag = _version_from_name(tag) or tag
    return tag, files, shas


def _vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _recent(src, http):
    """The newest src["keep"] releases, newest first: [(version, files, shas)]."""
    n = src["keep"]
    if src["kind"] == "kernel-git":
        # kernel.org's list of every Git release with its SHA-256 (the .asc file is the signed version of it)
        r = http.get(f"{GIT_KERNEL}/sha256sums.asc", timeout=30)
        r.raise_for_status()
        found = {}
        for m in re.finditer(r"^([0-9a-f]{64})\s+\*?(git-(\d+\.\d+\.\d+)\.tar\.xz)\s*$", r.text, re.M):
            found[m.group(3)] = (m.group(2), m.group(1))
        if not found:
            raise RuntimeError("kernel.org: no Git releases in sha256sums.asc")
        vers = sorted(found, key=_vkey, reverse=True)[:n]
        return [(v, [(found[v][0], f"{GIT_KERNEL}/{found[v][0]}")], [found[v][1]]) for v in vers]
    r = http.get(f"{GITHUB_API}/repos/{src['repo']}/releases?per_page=50", timeout=30,
                 headers={"Accept": "application/vnd.github+json"})
    r.raise_for_status()
    out = []
    for rel in r.json():
        if rel.get("draft") or rel.get("prerelease") or not re.search(src.get("tag_re") or ".", str(rel.get("tag_name") or "")):
            continue
        try:
            out.append(_from_release(src, rel))
        except RuntimeError:
            continue            # files not up yet: skip it this time
        if len(out) == n:
            break
    if not out:
        raise RuntimeError(f"GitHub: no release with the files in {src['repo']}")
    return out


def _latest(src, http):
    """-> (version, [(file name, download url)], [sha256 per file, or None where GitHub doesn't say])"""
    if src["kind"] == "npm":
        r = http.get(f"{NPM_REGISTRY}/{src['package']}/latest", timeout=30)
        r.raise_for_status()
        meta = r.json()
        ver, tgz = str(meta.get("version") or ""), (meta.get("dist") or {}).get("tarball")
        if not ver or not tgz:
            raise RuntimeError(f"npm: no version or file for {src['package']}")
        return ver, [(f"{src['package']}-{ver}.tgz", tgz)], [None]
    if src["kind"] == "github":
        try:
            if src.get("tag_re"):
                # the repo publishes several products: take the newest full release whose tag is this product's
                r = http.get(f"{GITHUB_API}/repos/{src['repo']}/releases?per_page=50", timeout=30,
                             headers={"Accept": "application/vnd.github+json"})
                r.raise_for_status()
                rel = next((x for x in r.json() if not x.get("draft") and not x.get("prerelease")
                            and re.search(src["tag_re"], str(x.get("tag_name") or ""))), None)
                if not rel:
                    raise RuntimeError(f"no release matching {src['tag_re']} in {src['repo']}")
            else:
                r = http.get(f"{GITHUB_API}/repos/{src['repo']}/releases/latest", timeout=30,
                             headers={"Accept": "application/vnd.github+json"})
                r.raise_for_status()
                rel = r.json()
            return _from_release(src, rel)
        except Exception as e:
            if not src.get("fallback"):
                raise RuntimeError(f"GitHub: {e}") from e
            return None, [(None, src["fallback"])], [None]
    if src["kind"] == "nvidia-linux":
        # latest.txt holds one line: "<version> <version>/NVIDIA-Linux-x86_64-<version>.run"
        r = http.get(f"{NVIDIA_LINUX}/latest.txt", timeout=30)
        r.raise_for_status()
        parts = r.text.split()
        if len(parts) < 2 or not re.fullmatch(r"\d+(\.\d+){1,3}", parts[0]) \
                or not re.fullmatch(r"[\d.]+/NVIDIA-Linux-x86_64-[\d.]+\.run", parts[1]):
            raise RuntimeError("NVIDIA: unexpected latest.txt")
        return parts[0], [(None, f"{NVIDIA_LINUX}/{parts[1]}")], [None]
    if src["kind"] == "nvidia-win":
        r = http.get(NVIDIA_WIN_LOOKUP, timeout=30)
        r.raise_for_status()
        try:
            info = (r.json().get("IDS") or [{}])[0].get("downloadInfo") or {}
        except (ValueError, AttributeError, IndexError) as e:
            raise RuntimeError(f"NVIDIA: unexpected answer from the driver lookup ({e})") from e
        ver, url = str(info.get("Version") or "").strip(), unquote(str(info.get("DownloadURL") or "").strip())
        host = urlparse(url).netloc.lower()
        if not re.fullmatch(r"\d+(\.\d+){1,3}", ver) or urlparse(url).scheme not in ("https", urlparse(NVIDIA_WIN_LOOKUP).scheme) \
                or not (host == "nvidia.com" or host.endswith(".nvidia.com") or host == urlparse(NVIDIA_WIN_LOOKUP).netloc) \
                or not url.lower().endswith(".exe"):
            raise RuntimeError("NVIDIA: no driver version or download link in the lookup")
        return ver, [(None, url)], [None]
    if src["kind"] == "claude-code":
        r = http.get(f"{CLAUDE_CODE_RELEASES}/latest", timeout=30)
        r.raise_for_status()
        ver = r.text.strip()
        if not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", ver):
            raise RuntimeError("Claude Code: unexpected latest version")
        m = http.get(f"{CLAUDE_CODE_RELEASES}/{ver}/manifest.json", timeout=30)
        m.raise_for_status()
        sha = str(((m.json().get("platforms") or {}).get(src["platform"]) or {}).get("checksum") or "").lower() or None
        exe = "claude.exe" if src["platform"].startswith("win32") else "claude"
        return ver, [(exe, f"{CLAUDE_CODE_RELEASES}/{ver}/{src['platform']}/{exe}")], [sha]
    if src["kind"] == "appinstaller":
        # an .appinstaller feed: a small XML file naming the current package (MainBundle or MainPackage)
        r = http.get(src["url"], timeout=30)
        r.raise_for_status()
        if len(r.content) > 1024 * 1024:
            raise RuntimeError("appinstaller: feed too large")
        try:
            tree = ElementTree.fromstring(r.content)
        except ElementTree.ParseError as e:
            raise RuntimeError(f"appinstaller: not valid XML ({e})") from e
        main = next((el for el in tree.iter() if el.tag.rsplit("}", 1)[-1] in ("MainBundle", "MainPackage")), None)
        uri = (main.get("Uri") or "").strip() if main is not None else ""
        ver = (main.get("Version") or "").strip() if main is not None else ""
        scheme = urlparse(uri).scheme
        if scheme not in ("https", urlparse(src["url"]).scheme) or not urlparse(uri).netloc or not re.fullmatch(r"\d+(\.\d+){1,3}", ver):
            raise RuntimeError("appinstaller: no package link or version in the feed")
        return ver, [(None, uri)], [None]
    if src["kind"] == "python-org":
        # python.org/ftp/python/<x.y.z>/python-<x.y.z>-amd64.exe; late patch releases of an older series are source
        # only, so take the newest release folder that has a Windows installer
        r = http.get(PYTHON_FTP + "/", timeout=30)
        r.raise_for_status()
        rx = re.compile(r"^" + re.escape(src["series"]) + r"\.\d+$")
        vers = sorted({h.rstrip("/").rsplit("/", 1)[-1] for h in re.findall(r'href="([^"?#]+)"', r.text)
                       if rx.match(h.rstrip("/").rsplit("/", 1)[-1])}, key=_vkey, reverse=True)
        for v in vers[:12]:
            url = f"{PYTHON_FTP}/{v}/python-{v}-amd64.exe"
            h = http.head(url, timeout=30, allow_redirects=True)
            if h.ok:
                return v, [(f"python-{v}-amd64.exe", url)], [None]
        raise RuntimeError(f"python.org: no Windows installer for Python {src['series']}")
    if src["kind"] == "listing":
        # a web server's folder listing: the newest file whose name matches the pattern (version in group 1)
        r = http.get(src["url"], timeout=30)
        r.raise_for_status()
        found = {}
        for href in re.findall(r'href="([^"?#]+)"', r.text):
            n = unquote(href.rsplit("/", 1)[-1])
            m = re.match(src["pattern"], n)
            if m:
                found[m.group(1)] = n
        if not found:
            raise RuntimeError(f"no file matching {src['pattern']} in {src['url']}")
        ver = max(found, key=_vkey)
        return ver, [(found[ver], src["url"].rstrip("/") + "/" + quote(found[ver]))], [None]
    urls = src.get("urls") or [src["url"]]
    return None, [(None, u) for u in urls], [None] * len(urls)


def _remote_name(r):
    """File name from Content-Disposition, else from the last part of the final URL."""
    cd = r.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    return unquote(m.group(1)) if m else unquote(os.path.basename(urlparse(r.url).path))


def _download(http, url, dest_dir, name=None):
    """Download to dest_dir; returns (final name, size, sha256). Name from the URL after redirects."""
    os.makedirs(dest_dir, exist_ok=True)
    with http.get(url, stream=True, timeout=60, allow_redirects=True) as r:
        r.raise_for_status()
        name = _clean(name or _remote_name(r))
        part = os.path.join(dest_dir, name + ".part")
        h, size = hashlib.sha256(), 0
        need = int(r.headers.get("Content-Length") or 0)
        if shutil.disk_usage(dest_dir).free - need < MIN_FREE:
            raise RuntimeError(f"{name}: not enough free space (keeping {MIN_FREE / 1024 ** 3:.0f} GB free for models)")
        try:
            with open(part, "wb") as out:
                for b in r.iter_content(CHUNK):
                    if storage.is_paused():
                        raise RuntimeError(f"{name}: stopped, everything is paused (tried again later)")
                    if b:
                        out.write(b)
                        h.update(b)
                        size += len(b)
                        if size % (16 * CHUNK) < len(b) and shutil.disk_usage(dest_dir).free < MIN_FREE:
                            raise RuntimeError(f"{name}: stopped, free space went below {MIN_FREE / 1024 ** 3:.0f} GB")
            if shutil.disk_usage(dest_dir).free < MIN_FREE:
                raise RuntimeError(f"{name}: not kept, free space went below {MIN_FREE / 1024 ** 3:.0f} GB")
        except BaseException:
            if os.path.exists(part):
                os.remove(part)     # no half installer left in .incoming
            raise
    return name, part, size, h.hexdigest()


def _log(msg):
    LOG.add(msg)


def _publish(src, version, got, tmp_dir, at=None):
    """Move the files in `got` (each with a "part" path in tmp_dir) into a new version folder and index it.
    Returns (version, entry). The version gets -2, -3 ... if that folder already exists."""
    stage = None
    try:
        base = _dir(src)
        vdir, n = os.path.join(base, _clean(version)), 2
        while os.path.exists(vdir):           # never overwrite a kept version
            version2 = f"{version}-{n}"
            vdir, n = os.path.join(base, _clean(version2)), n + 1
        if n > 2:
            version = version2
        # build the version folder in staging, then move it into place in one step:
        # the share never shows a half-written version
        stage = os.path.join(tmp_dir, "publish-" + _clean(version))
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage)
        entry = {"version": version, "at": at or time.time(), "files": []}
        for g in got:
            os.replace(g["part"], os.path.join(stage, g["name"]))
            with open(os.path.join(stage, g["name"] + ".sha256"), "w", encoding="utf-8") as f:
                f.write(f"{g['sha256']}  {g['name']}\n")
            fp = os.path.join(vdir, g["name"])
            entry["files"].append({"name": g["name"], "rel": os.path.relpath(fp, root()).replace(os.sep, "/"),
                                   "size": g["size"], "sha256": g["sha256"], "url": g["url"]})
            if g.get("from"):
                entry["files"][-1]["imported_from"] = g["from"]
        with _lock:
            idx = index(strict=True)
            # forget files deleted by hand (and versions with none left); files still on disk stay listed
            pruned = []
            for v in idx.get(src["id"], []):
                left = [f for f in v["files"] if f.get("disposed") or os.path.isfile(os.path.join(root(), *f["rel"].split("/")))]
                if left:
                    pruned.append(dict(v, files=left, partial=v.get("partial") or len(left) < len(v["files"])))
            idx[src["id"]] = pruned
            os.rename(stage, vdir)
            stage = None
            idx.setdefault(src["id"], []).insert(0, entry)
            idx[src["id"]].sort(key=lambda v: v.get("at") or 0, reverse=True)     # newest first (imports can be older)
            try:
                _save_index(idx)
            except Exception:
                stage = os.path.join(tmp_dir, "publish-" + _clean(version))
                os.rename(vdir, stage)      # not indexed: take it off the share; finally removes it
                raise
        return version, entry
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def check_one(src, http=None):
    """Fetch the latest of one source if it isn't kept yet. Returns a short result line."""
    http = http or _session()
    idx = index(strict=True)
    # a version with files deleted by hand doesn't count; one disposed of as malware (Safety tab) does, so it
    # isn't downloaded again
    kept = [v for v in idx.get(src["id"], [])
            if not v.get("partial") and all(f.get("disposed") or os.path.isfile(os.path.join(root(), *f["rel"].split("/")))
                                            for f in v["files"])]
    if src.get("keep"):
        lines = []
        n = limit_of(src["id"])
        if n and n < src["keep"]:
            src = dict(src, keep=n)     # a limit below "keep": don't fetch releases it would delete again
        # oldest first, so the newest ends up first in the list
        for version, files, known in reversed(_recent(src, http)):
            try:
                lines.append(_fetch(src, http, kept, version, files, known))
            except Exception as e:
                lines.append(f"{src['app']} {src['os']} {version}: failed: {e}")
        return "\n".join(lines)
    version, files, known = _latest(src, http)
    return _fetch(src, http, kept, version, files, known)


def _fetch(src, http, kept, version, files, known):
    """Download one version of src unless it is kept already. Returns a short result line."""
    from_head = False
    if not version and len(files) == 1:
        # a "latest" link: see where it redirects first, so a version we have isn't downloaded again
        try:
            r = http.head(files[0][1], allow_redirects=True, timeout=30)
            r.raise_for_status()
            head_name = _clean(_remote_name(r))
            version = _version_from_name(head_name)
            if version:
                files = [(None, r.url)]     # fetch exactly the file HEAD resolved to
                from_head = True
        except Exception:
            version = None
    # a version found in the installers folder counts only if it has every file the release has
    # (one imported zip of a multi-file release doesn't stand in for the whole release)
    if version and any(_same_version(v["version"], version) and (not v.get("imported") or len(v["files"]) >= len(files))
                       for v in kept):
        return f"{src['app']} {src['os']}: {version} already kept"
    bad = _disposed(known)
    if bad:
        return f"{src['app']} {src['os']}: {version} not downloaded: {bad}"
    if known and all(known):
        # GitHub gives each file's SHA-256: a new tag with the same bytes isn't downloaded again
        same = next((v for v in kept if sorted(f["sha256"] for f in v["files"]) == sorted(known)), None)
        if same:
            return f"{src['app']} {src['os']}: {version} is the same files as {same['version']}, already kept"
    tmp_dir = os.path.join(_dir(src), ".incoming")
    got = []
    try:
        for name, url in files:
            n, part, size, sha = _download(http, url, tmp_dir, name)
            got.append({"name": n, "part": part, "size": size, "sha256": sha, "url": url})
        for g, want in zip(got, known if not from_head else []):
            if want and g["sha256"] != want:
                raise RuntimeError(f"{g['name']}: SHA-256 doesn't match the publisher's checksum, not kept")
        got_version = _version_from_name(got[0]["name"])
        if not version or (from_head and got[0]["name"] != head_name):
            # no tag, or the file changed between HEAD and GET: name it after what was really downloaded
            # (or by date if its name has no version)
            version = got_version
        bad = _disposed([g["sha256"] for g in got])
        if bad:
            return f"{src['app']} {src['os']}: {version or got[0]['name']} not kept: {bad}"
        shas = sorted(g["sha256"] for g in got)
        same = next((v for v in kept if sorted(f["sha256"] for f in v["files"]) == shas), None)
        if same:
            return f"{src['app']} {src['os']}: latest is {same['version']}, already kept"
        if not version or any(v["version"] == version for v in kept):
            version = (version + "-" if version else "") + time.strftime("%Y%m%d")
        version, entry = _publish(src, version, got, tmp_dir)
        return f"{src['app']} {src['os']}: kept new version {version} ({', '.join(f['name'] for f in entry['files'])})"
    finally:
        for g in got:
            if os.path.exists(g["part"]):
                os.remove(g["part"])
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


def _disposed(shas):
    """Why one of these SHA-256s must not be kept (disposed of as malware on the Safety tab), or None."""
    import quarantine
    for sha in shas or []:
        d = quarantine.is_disposed(sha)
        if d:
            return f"the same file ({d['path']}) was disposed of as malware on {time.strftime('%Y-%m-%d', time.localtime(d['at']))}"
    return None


def mark_disposed(rel):
    """rel (inside installers/) was disposed of as malware: keep its index entry, marked, so the check doesn't
    download that version again, but leave it off the page."""
    with _lock:
        idx = index(strict=True)
        hit = False
        for vers in idx.values():
            for v in vers:
                for f in v.get("files", []):
                    if f.get("rel") == rel:
                        f["disposed"] = time.time()
                        hit = True
        if hit:
            _save_index(idx)
    return hit


def _imported_path():
    return os.path.join(DATA_DIR, "installers-imported.json")


def _regroup(rules, by_id):
    """Files that an older version listed under Other installers may now have an app of their own
    (Hermes, this project's PC app): move their list entries there. The files stay where they are."""
    with _lock:
        idx = index(strict=True)
        moved = 0
        for v in list(idx.get("other", [])):
            if not v.get("imported") or len(v["files"]) != 1:
                continue
            f = v["files"][0]
            to = next((t for rx, t in rules if rx.search(f["name"])), None)
            if not to or to == "other" or to not in by_id:
                continue
            fp = os.path.join(root(), *f["rel"].split("/"))
            version = (_version_from_name(f["name"]) or (_pe_version(fp) if os.path.isfile(fp) else None)
                       or time.strftime("%Y-%m-%d", time.localtime(v.get("at") or 0)))
            dest = idx.setdefault(to, [])
            taken, n, v2 = {x["version"] for x in dest}, 2, version
            while v2 in taken:
                v2, n = f"{version}-{n}", n + 1
            idx["other"].remove(v)
            dest.append(dict(v, version=v2))
            dest.sort(key=lambda x: x.get("at") or 0, reverse=True)
            moved += 1
        if moved:
            _save_index(idx)
        return moved


def import_folder():
    """List the installers that sit straight in the installers folder (where the PC app saves them).
    They stay where they are: nothing is copied, moved or deleted, they are only added to the list.
    Returns how many were added."""
    base = root()
    if not os.path.isdir(base):
        return 0
    try:
        with open(_imported_path(), encoding="utf-8") as f:
            seen = json.load(f)
    except (OSError, ValueError):
        seen = {}
    rules = [(re.compile(p, re.I), sid) for p, sid in IMPORT_RULES]
    by_id = {x["id"]: x for x in SOURCES}
    added = 0
    _regroup(rules, by_id)
    def rank(name):          # files of a known app first, so a renamed copy doesn't land in "Other"
        return (next((sid for rx, sid in rules if rx.search(name)), "other") == "other", name)
    for name in sorted(os.listdir(base), key=rank):
        fp = os.path.join(base, name)
        if name.startswith(".") or name.startswith("installers.json") or not os.path.isfile(fp) or os.path.islink(fp):
            continue
        st = os.stat(fp)
        key = [st.st_size, st.st_mtime_ns]
        if seen.get(name) == key:
            continue
        sid = next((sid for rx, sid in rules if rx.search(name)), None)
        if not sid or sid not in by_id:
            seen[name] = key
            continue
        h = hashlib.sha256()
        with open(fp, "rb") as f:
            for b in iter(lambda: f.read(CHUNK), b""):
                h.update(b)
        sha = h.hexdigest()
        with _lock:
            idx = index(strict=True)
            vers = idx.setdefault(sid, [])
            if not any(fl["sha256"] == sha for vs in idx.values() for v in vs for fl in v["files"]):   # listed already
                version = (_version_from_name(name) or _pe_version(fp)
                           or time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)))
                taken, n, v2 = {v["version"] for v in vers}, 2, version
                while v2 in taken:
                    v2, n = f"{version}-{n}", n + 1
                vers.append({"version": v2, "at": st.st_mtime, "imported": True,
                             "files": [{"name": name, "rel": name, "size": st.st_size, "sha256": sha,
                                        "url": None, "imported_from": "installers/" + name}]})
                vers.sort(key=lambda v: v.get("at") or 0, reverse=True)
                _save_index(idx)
                added += 1
        seen[name] = key
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = _imported_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f)
    os.replace(tmp, _imported_path())
    return added


def _run(ids):
    http = _session()
    try:
        try:
            left = migrate_old_root()
            if left:
                _log("Left in Installers (name already taken in installers): " + ", ".join(left))
            n = import_folder()
            if n:
                _log(f"Found {n} installer(s) in the installers folder and added them to the list")
        except Exception as e:
            _log(f"Installers folder: failed: {e}")
        for src in SOURCES:
            if src["kind"] == "local":
                continue
            if src["id"] not in ids:
                continue
            if not storage.ok(max_age=0):
                _log("Stopped: " + storage.reason())
                break
            try:
                for line in check_one(src, http).splitlines():
                    _log(line)
            except Exception as e:
                _log(f"{src['app']} {src['os']}: failed: {e}")
        apply_limits()
    finally:
        _state.update(running=False, at=time.time())


def start(ids=None, auto=False):
    """Check (and fetch) now in the background. ids=None: every source that is on.
    auto: the daily check; it starts only if still turned on and due, and records last_auto when it starts."""
    with _lock:
        if _state["running"]:
            return False
        if auto:
            with _settings_lock:
                cur = settings(strict=True)
                if not cur["auto"] or time.time() - cur["last_auto"] <= AUTO_EVERY:
                    return False
                if not storage.ok():        # looked at only once the check is due; tried again when it is back
                    return False
                cur["last_auto"] = time.time()
                save_settings(cur)
        elif not storage.ok():
            return False
        # bulk check: an unreadable settings file stops it, so sources turned off are never fetched by mistake
        off = set(settings(strict=ids is None)["off"])
        ids = [s["id"] for s in SOURCES if s["kind"] != "local"
               and ((ids is None and s["id"] not in off) or (ids and s["id"] in ids))]
        _state.update(running=True, error=None)
        _log("Checking " + ", ".join(ids) if ids else "Looking in the installers folder")
    threading.Thread(target=_run, args=(ids,), daemon=True).start()
    return True


def status():
    return dict(_state, log=LOG.lines())


def _auto_loop():
    while True:
        try:
            start(auto=True)    # a no-op unless the daily check is on and due and nothing is running
        except Exception:
            pass
        time.sleep(600)


def start_auto():
    global _auto_started
    if os.environ.get("INSTALLERS_AUTO", "1") == "0":
        return
    if not _auto_started:
        _auto_started = True
        threading.Thread(target=_auto_loop, daemon=True).start()
