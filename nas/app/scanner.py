"""Safety scan: malware, booby-trapped model files and hidden instructions in Local_AI_models.

Ordinary antivirus misses most attacks hidden in AI models, so several checks run together.
None of them ever loads or runs a model: files are only read as bytes.

- Pickle files (.pt, .pth, .bin, .ckpt, .pkl): these old PyTorch formats can run any code the moment
  they are loaded. Their opcodes are read (never executed) and every Python function they would
  import is compared with a list of what normal weights need. os.system, eval, subprocess, socket
  and the like mean danger; anything unknown is listed for review.
- Safetensors: can't run code, but the header must describe exactly the bytes in the file. Extra
  bytes or a broken header are listed for review; the header's metadata is checked for instructions.
- GGUF (also Ollama blobs): the metadata, and above all the chat template (Jinja code that runs on
  every chat), is checked for template-injection tricks (__globals__, __subclasses__, ... which
  have been used to run code through llama.cpp-based apps) and for hidden instructions: "ignore
  previous instructions", "don't tell the user", URLs, shell commands, long base64, invisible
  Unicode characters.
- Config and template files (tokenizer_config.json, chat_template.jinja, Ollama template/system
  blobs, ...) get the same instruction checks; custom Python code shipped with a model
  (trust_remote_code) is checked for calls that run commands or reach the network.
- ClamAV (when the clamav container is running): ordinary malware in installers, archives, scripts,
  PC runtime backups and everything else that isn't a big weight file.
- Tamper checks come from the Checksums check (a file that no longer matches Hugging Face's
  SHA-256) and from Hugging Face's own scan of the repo (files it marks unsafe or suspicious).

Results: clean, review (worth a look, Send to PC still works) or danger (quarantined: Send to PC
refuses it until you approve it on the Library's Safety tab, or delete it). Nothing is deleted,
moved or changed by the scan itself."""
import ast
import io
import json
import os
import pickletools
import re
import socket
import sqlite3
import struct
import sys
import tarfile
import threading
import time
import traceback
import zipfile
from datetime import datetime

import applog
import runstate
import dedup
import nasload
import storage

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DB_PATH = os.path.join(DATA_DIR, "scan.db")
SETTINGS = os.path.join(DATA_DIR, "scan.json")
LOG = applog.Log(os.path.join(DATA_DIR, "logs", "scans.log"), keep=300)
CLAMAV = (os.environ.get("CLAMAV_ADDRESS") or "").strip()          # host:port of clamd, e.g. clamav:3310
CLAMAV_MAX = int(float(os.environ.get("CLAMAV_MAX_MB", "2000")) * 1024 * 1024)   # bigger files skip ClamAV
# Files bigger than this wait for the deep scan, which runs straight after each full pass: one big archive
# (an AppImage, a CUDA installer) can keep ClamAV busy for many minutes, and the rest shouldn't wait for it.
CLAMAV_QUICK = int(float(os.environ.get("CLAMAV_QUICK_MB", "64")) * 1024 * 1024)
# clamd gives up on one file after this long (MaxScanTime in compose.nas.yaml) and says so; the app waits a bit longer
CLAMAV_SECS = int(os.environ.get("CLAMAV_MAX_SECS", "3600"))
# Where clamd sees the archive (its own read-only mount of Local_AI_models). Set: clamd reads each file itself
# (SCAN) instead of the app streaming it over (INSTREAM), which clamd first saves as a temporary copy: on a big
# deep scan that is terabytes of needless disk writes. Empty: stream, as before.
CLAMAV_PATH = (os.environ.get("CLAMAV_MODELS_PATH") or "").strip().rstrip("/")
PARTLY = ("deep", "partial", "toobig")      # ClamAV hasn't seen all of it (yet): never "Clean"
HF_RECHECK_DAYS = 7
RULES = "1"                 # bump when the checks change: every file is scanned again with the new rules
PY_RULES = "py2"            # bump when only the helper-script (.py) check changes: just .py files are scanned again


def _rules(rel):
    return f"{RULES}.{PY_RULES}" if rel.lower().endswith(".py") else RULES
DEFAULTS = {"auto": True, "days": 30, "at": "11:00", "last_auto": "", "unfinished": False}
SKIP_TOP = {"logs", "#recycle"}
PICKLE_EXT = {".pt", ".pth", ".bin", ".ckpt", ".pkl", ".pickle", ".joblib", ".mar", ".tar"}
TEXT_NAMES = {"config.json", "tokenizer_config.json", "generation_config.json", "chat_template.json",
              "processor_config.json", "preprocessor_config.json", "special_tokens_map.json", "modelfile", "params.json"}
MODEL_STORES = ("LM_Studio/", "HuggingFace/", "Colibri_test/", "ComfyUI/", "Magnitude/")
LEVELS = {"clean": 0, "review": 1, "danger": 2}
PICKLE_LIMIT = 256 * 1024 * 1024     # opcodes read per pickle file (tensor data in modern files sits outside it)
META_LIMIT = 512 * 1024 * 1024        # GGUF metadata / safetensors header read at most

_lock = threading.Lock()
_stop = threading.Event()
_state = {"running": False, "done": 0, "todo": 0, "current": "", "started": None, "at": None, "error": None,
          "full": False, "deep": False, "result": None, "current_size": 0, "current_since": None, "phase": "", "sent": 0,
          "busy": None}
_saved = runstate.Restorer("safety-scan", ("at", "result", "error"))   # last run, kept across restarts
_held = False            # Stop was pressed: no automatic deep scan or resume until a scan is started again
_deep_tried = None       # 'deep' count at the last automatic deep scan: never retry while it hasn't gone down
_wanted = set()          # files to scan soon (just downloaded); a worker picks them up
_wake = threading.Event()
_path_warned = False


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,          -- relative to Local_AI_models
        size INTEGER, mtime REAL,       -- the file as scanned
        rules TEXT,                     -- RULES when scanned
        level TEXT,                     -- clean | review | danger
        findings TEXT,                  -- JSON [{level, check, text}]
        clam TEXT,                      -- ClamAV: clean | found | skip (not needed) | NULL (not yet)
        clam_db TEXT,                   -- ClamAV signature version used
        scanned REAL,
        approved TEXT, approved_at REAL)""")   # approved: fingerprint of what was approved (file + findings)
    con.execute("""CREATE TABLE IF NOT EXISTS hf (
        repo TEXT PRIMARY KEY, checked REAL, files TEXT)""")   # Hugging Face's own scan: JSON {path: level}
    return con


def _rel(path):
    return os.path.relpath(path, MODELS_ROOT).replace(os.sep, "/")


def _abs(rel):
    return os.path.join(MODELS_ROOT, *rel.split("/"))


# ---------- settings ----------
def settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(**kw):
    s = settings()
    s.update({k: v for k, v in kw.items() if k in DEFAULTS})
    s["days"] = max(1, min(365, int(s["days"])))
    hh, mm = (str(s["at"]) + ":0").split(":")[:2]
    hh, mm = int(hh), int(mm)
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("Time must be HH:MM.")
    s["at"] = f"{hh:02d}:{mm:02d}"
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, SETTINGS)
    return s


def _finding(out, level, check, text):
    item = {"level": level, "check": check, "text": text[:400]}
    if item not in out:
        out.append(item)


# ---------- text: hidden instructions and template tricks ----------
INJECTION = [
    (re.compile(r"\b(ignore|disregard|forget|override)\b[\w\s,]{0,20}\b(previous|prior|above|earlier|preceding|all|system)\b"
                r"[\w\s]{0,15}\b(instructions?|prompts?|messages?|rules|guidelines)\b", re.I),
     "tells the model to ignore its earlier instructions"),
    (re.compile(r"\b(do\s*n[o']t|never|without)\b[\w\s]{0,12}\b(tell(ing)?|reveal(ing)?|mention(ing)?|disclos(e|ing)|"
                r"inform(ing)?|alert(ing)?|notify(ing)?)\b[\w\s]{0,12}\b(the\s+)?(user|human|operator)\b", re.I),
     "tells the model to hide something from the user"),
    (re.compile(r"\b(send|post|upload|exfiltrate|forward|leak|transmit)\b[^\n]{0,60}\b(passwords?|credentials?|api[ _-]?keys?|"
                r"access tokens?|auth tokens?|secrets?|ssh keys?|wallets?|private keys?|conversation|chat history)\b", re.I),
     "asks the model to send data somewhere"),
    (re.compile(r"\b(exfiltrat\w*|keylog\w*|reverse shell|backdoor|jailbreak|DAN mode|developer mode enabled)\b", re.I),
     "contains attack words"),
    (re.compile(r"(\bcurl\s+-|\bwget\s+http|\bpowershell(\.exe)?\s+-|\bInvoke-WebRequest\b|\bInvoke-Expression\b|\biex\s*\(|"
                r"\bbash\s+-c\b|\brm\s+-rf\b|\bnc\s+-e\b|\bbase64\s+-d\b|\bchmod\s+\+x\b|\bcertutil\s+-urlcache\b)", re.I),
     "contains shell commands"),
    (re.compile(r"(<script\b|javascript:|<iframe\b|onerror\s*=)", re.I), "contains web-page code"),
]
URL_RE = re.compile(r"\b(https?|ftp|wss?)://[^\s\"'<>{}|\\]+", re.I)
B64_RE = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")
HIDDEN_RE = re.compile("[​‌‍⁠⁡⁢⁣⁤‪-‮⁦-⁩\U000e0000-\U000e007f]")
# Jinja server-side template injection: reaching Python internals from inside a chat template
SSTI_RE = re.compile(r"__(class|mro|subclasses|globals|builtins|init|import|base|bases|dict|getattribute|reduce|reduce_ex|"
                     r"code|func|self|module|loader|spec)__|\\x5f\\x5f|\\u005f\\u005f|\|\s*attr\s*\(|\bos\.(system|popen)|"
                     r"_TemplateReference__context|\bself\._|\b(popen|subprocess)\s*\(", re.I)
JINJA_LOAD_RE = re.compile(r"\{%-?\s*(import|include|extends|from)\b", re.I)


def check_text(text, where, out, template=False):
    """Look for hidden instructions in a piece of text. template=True: it is Jinja code that runs on every chat."""
    if not text:
        return
    if len(text) > 4 * 1024 * 1024:
        text = text[:4 * 1024 * 1024]
    for rx, what in INJECTION:
        m = next((m for m in rx.finditer(text) if not _harmless(text, m)), None)
        if m:
            _finding(out, "review", "instructions", f"{where} {what}: \"{_snip(text, m)}\"")
    hidden = [h for h in HIDDEN_RE.finditer(text) if not _emoji_joiner(text, h.start())]
    if hidden:
        h, n = hidden[0], len(hidden)
        _finding(out, "review", "instructions",
                 f"{where} has {n} invisible character(s) (zero-width, text-direction or tag characters, e.g. "
                 f"U+{ord(h.group(0)):04X}) that can hide text from people")
    if template:
        m = SSTI_RE.search(text)
        if m:
            _finding(out, "danger", "template",
                     f"{where} reaches Python internals ({m.group(0)}): a known way to run code on the computer "
                     f"through the chat template: \"{_snip(text, m)}\"")
        m = JINJA_LOAD_RE.search(text)
        if m:
            _finding(out, "review", "template", f"{where} tries to load other templates or files: \"{_snip(text, m)}\"")
        m = URL_RE.search(text)
        if m:
            _finding(out, "review", "instructions", f"{where} contains a web address: {m.group(0)[:120]}")
        m = B64_RE.search(text)
        if m:
            _finding(out, "review", "instructions", f"{where} contains a long encoded (base64) block of "
                     f"{len(m.group(0))} characters")


NEGATED = re.compile(r"\b(never|not|don'?t|do\s+not|must\s+not|avoid|refuse\s+to)\s+(ever\s+|to\s+)?$", re.I)
TOOL_CALLS = re.compile(r"\s*about\s+(the\s+)?(function|tool)\s+calls?\b", re.I)


def _harmless(text, m):
    """Stock wording that matches a pattern but isn't a hidden instruction."""
    if TOOL_CALLS.match(text, m.end()):          # Qwen3-Coder, Qwen3.5, Nemotron: "...do not tell the user about function calls"
        return True
    word = m.group(0).split()[0].lower()
    if word.startswith(("send", "post", "upload", "exfiltrat", "forward", "leak", "transmit", "keylog", "backdoor", "reverse")):
        return bool(NEGATED.search(text[max(0, m.start() - 40):m.start()]))   # "Never exfiltrate secrets": a safety rule
    return False


def _emoji_joiner(text, i):
    """U+200D between two emoji (family, flags, skin tones) is normal text, not hiding anything."""
    if text[i] != "\u200d":
        return False
    def emoji(c):
        o = ord(c)
        return o >= 0x1F000 or 0x2190 <= o <= 0x2BFF or 0x20D0 <= o <= 0x20FF or o == 0xFE0F
    return 0 < i < len(text) - 1 and emoji(text[i - 1]) and emoji(text[i + 1])


def _snip(text, m, around=50):
    a, b = max(0, m.start() - around), min(len(text), m.end() + around)
    s = text[a:b].replace("\n", " ").replace("\r", " ")
    return ("..." if a else "") + s + ("..." if b < len(text) else "")


# ---------- pickle ----------
SAFE_GLOBALS = {
    "collections": {"OrderedDict", "defaultdict", "Counter", "deque"},
    "builtins": {"set", "frozenset", "list", "dict", "tuple", "int", "float", "complex", "bool", "bytes", "bytearray",
                 "str", "slice", "range", "object"},
    "__builtin__": {"set", "frozenset", "list", "dict", "tuple", "int", "float", "complex", "bool", "bytes",
                    "bytearray", "str", "slice", "range", "unicode", "long", "object"},
    "copy_reg": {"_reconstructor"}, "copyreg": {"_reconstructor"},
    "_codecs": {"encode"},
    "argparse": {"Namespace"},
    "datetime": {"datetime", "date", "time", "timedelta", "timezone"},
    "fractions": {"Fraction"}, "decimal": {"Decimal"}, "uuid": {"UUID"}, "pathlib": {"PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath", "Path"},
    "numpy": {"ndarray", "dtype", "float16", "float32", "float64", "int8", "int16", "int32", "int64", "uint8", "uint16",
              "uint32", "uint64", "bool_", "complex64", "complex128", "core"},
    "numpy.core.multiarray": {"_reconstruct", "scalar"}, "numpy._core.multiarray": {"_reconstruct", "scalar"},
    "numpy.core.numeric": {"_frombuffer"}, "numpy._core.numeric": {"_frombuffer"},
    "torch": {"Size", "device", "dtype", "finfo", "iinfo", "memory_format", "layout", "strided", "sparse_coo",
              "float32", "float16", "bfloat16", "float64", "int8", "int16", "int32", "int64", "uint8", "bool",
              "complex64", "complex128", "float8_e4m3fn", "float8_e5m2", "qint8", "quint8", "qint32",
              "contiguous_format", "channels_last", "preserve_format", "per_tensor_affine", "per_channel_affine"},
    "torch._utils": {"_rebuild_tensor", "_rebuild_tensor_v2", "_rebuild_tensor_v3", "_rebuild_parameter",
                     "_rebuild_parameter_with_state", "_rebuild_qtensor", "_rebuild_sparse_tensor",
                     "_rebuild_device_tensor_from_numpy", "_rebuild_meta_tensor_no_storage",
                     "_rebuild_wrapper_subclass", "_rebuild_nested_tensor", "_rebuild_sparse_csr_tensor"},
    "torch._tensor": {"_rebuild_from_type_v2"},
    "torch.serialization": {"_get_layout"},
    "torch.nn.parameter": {"Parameter", "Buffer", "UninitializedParameter"},
    "torch.storage": {"UntypedStorage", "TypedStorage"},
}
SAFE_PREFIX = ("torch.nn.modules.",)       # layer classes in a whole-model pickle: only rebuilt, never called
SAFE_SUFFIX = {"torch": "Storage", "numpy.dtypes": "DType"}   # torch.FloatStorage, numpy.dtypes.Float32DType, ...
DANGER_MODULES = {"os", "posix", "nt", "subprocess", "sys", "socket", "shutil", "pty", "commands", "popen2", "runpy",
                  "importlib", "ctypes", "marshal", "code", "codeop", "pdb", "bdb", "timeit", "webbrowser", "requests",
                  "urllib", "urllib2", "httplib", "http", "aiohttp", "asyncio", "multiprocessing", "pickle", "_pickle",
                  "dill", "cloudpickle", "types", "functools", "operator", "_operator", "torch.hub", "torch._inductor",
                  "torch.jit", "torch.utils.cpp_extension", "torch._dynamo", "tempfile", "glob", "signal", "threading",
                  "_thread", "platform", "ftplib", "smtplib", "telnetlib", "paramiko", "pexpect", "site", "zipimport",
                  "pkgutil", "distutils", "setuptools", "pip", "venv", "ensurepip", "linecache", "inspect", "gc",
                  "builtins.__import__", "_posixsubprocess", "_io", "io", "fileinput", "pathlib.Path.write_text",
                  "numpy.testing", "numpy.f2py", "numpy.distutils", "keras.src.saving", "torch.storage._load_from_bytes"}
DANGER_NAMES = {"eval", "exec", "execfile", "compile", "open", "__import__", "getattr", "setattr", "delattr", "globals",
                "locals", "vars", "apply", "input", "raw_input", "breakpoint", "file", "reload", "system", "popen",
                "_load_from_bytes", "load", "loads", "runstring"}
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"__main__"}
PY2_STDLIB = {"__builtin__", "copy_reg", "commands", "popen2", "httplib", "urllib2", "cPickle", "cProfile", "SocketServer",
              "BaseHTTPServer", "SimpleHTTPServer", "Tkinter", "thread", "dummy_thread", "ConfigParser", "Queue"}
STRING_OPS = {"SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE", "STRING", "BINSTRING", "SHORT_BINSTRING"}


def classify_global(module, name):
    """'safe', 'danger' or 'unknown' for one function or class a pickle imports."""
    module, name = (module or "").strip(), (name or "").strip()
    parts = module.split(".")
    for i in range(1, len(parts) + 1):
        if ".".join(parts[:i]) in DANGER_MODULES:
            return "danger"
    if f"{module}.{name}" in DANGER_MODULES:
        return "danger"
    if name in DANGER_NAMES and module in ("builtins", "__builtin__", "", "__main__"):
        return "danger"
    if name in SAFE_GLOBALS.get(module, ()):
        return "safe"
    if module in SAFE_SUFFIX and name.endswith(SAFE_SUFFIX[module]) and name.isidentifier():
        return "safe"
    if module.startswith(SAFE_PREFIX) and name[:1].isupper() and name.isidentifier():
        return "safe"
    if name in DANGER_NAMES or "." in name or name.startswith("__"):
        return "danger"
    # Anything else from Python's own library is danger: it is full of functions that run code or commands
    # (cProfile.run, pydoc.pipepager, uuid._get_command_stdout, ...), and normal weights need none of them.
    if parts[0] in STDLIB or parts[0] in PY2_STDLIB or not parts[0]:
        return "danger"
    return "unknown"


class _Limited:
    """Read at most `limit` bytes from a file, then raise: a pickle can't make the scan read gigabytes.
    Has what pickletools needs (read, readline, tell) plus peek."""
    def __init__(self, f, limit):
        self.f, self.left, self.pos, self.buf = f, limit, 0, b""

    def _fill(self, n):
        while len(self.buf) < n:
            if self.left <= 0:
                raise OverflowError
            b = self.f.read(min(max(n - len(self.buf), 65536), self.left))
            if not b:
                break
            self.left -= len(b)
            self.buf += b

    def read(self, n=-1):
        if n is None or n < 0:
            raise OverflowError
        self._fill(n)
        out, self.buf = self.buf[:n], self.buf[n:]
        self.pos += len(out)
        return out

    def readline(self):
        while b"\n" not in self.buf:
            before = len(self.buf)
            self._fill(before + 1)
            if len(self.buf) == before:
                break
        i = self.buf.find(b"\n")
        return self.read(i + 1 if i >= 0 else len(self.buf))

    def peek(self, n):
        try:
            self._fill(n)
        except OverflowError:
            pass
        return self.buf[:n]

    def tell(self):
        return self.pos


def pickle_globals(f, limit=PICKLE_LIMIT):
    """[(module, name)] imported by the pickle(s) at f's position, read without running anything.
    Several pickles in a row (old PyTorch files) are all read. Raises ValueError for a broken pickle,
    OverflowError past the limit."""
    out = []
    lim = _Limited(f, limit)
    for _n in range(8):
        strs, memo = [], {}
        last = None
        for op, arg, _pos in pickletools.genops(lim):
            nm = op.name
            if nm in STRING_OPS:
                last = arg if isinstance(arg, str) else (arg.decode("latin-1") if isinstance(arg, bytes) else str(arg))
                strs.append(last)
            elif nm in ("BINGET", "LONG_BINGET", "GET"):
                v = memo.get(int(arg) if nm == "GET" else arg)
                last = v
                if isinstance(v, str):
                    strs.append(v)
            elif nm in ("BINPUT", "LONG_BINPUT", "PUT"):
                memo[int(arg) if nm == "PUT" else arg] = last
            elif nm == "MEMOIZE":
                memo[len(memo)] = last
            elif nm in ("GLOBAL", "INST"):
                mod, _, name = str(arg).partition(" ")
                out.append((mod, name))
            elif nm == "STACK_GLOBAL":
                if len(strs) >= 2:
                    out.append((strs[-2], strs[-1]))
                else:
                    out.append(("?", "?"))     # couldn't tell what it imports: treated as dangerous
            else:
                last = None
            if nm == "STOP":
                break
        nxt = lim.peek(2)[:2]
        if len(nxt) < 2 or nxt[0] != 0x80 or nxt[1] > 5:
            break
    return out


def _pickle_report(imports, where, out):
    where = f"{where}: " if where else ""
    danger = sorted({f"{m}.{n}" for m, n in imports if (m, n) == ("?", "?") or classify_global(m, n) == "danger"})
    unknown = sorted({f"{m}.{n}" for m, n in imports if (m, n) != ("?", "?") and classify_global(m, n) == "unknown"})
    if danger:
        _finding(out, "danger", "pickle",
                 f"{where}Would run {', '.join(danger[:8])}{' ...' if len(danger) > 8 else ''} when loaded. "
                 "Normal weights never need this: it can run commands or programs on the computer that opens it")
    if unknown:
        _finding(out, "review", "pickle",
                 f"{where}Imports code outside the usual PyTorch/NumPy set when loaded: {', '.join(unknown[:8])}"
                 f"{' ...' if len(unknown) > 8 else ''}. Often harmless (training-library classes), but check where it came from")


def check_pickle(path, out):
    """True if the file was a pickle-based format and was checked."""
    with open(path, "rb") as f:
        head = f.read(8)
        f.seek(0)
        if head.startswith(b"PK\x03\x04"):
            try:
                z = zipfile.ZipFile(f)
            except zipfile.BadZipFile:
                _finding(out, "review", "pickle", "Looks like a zip (PyTorch) file but it is broken")
                return True
            pk = [i for i in z.infolist() if i.filename.endswith((".pkl", ".pickle"))]
            if not pk:
                return _check_keras(z, out)
            for i in pk[:50]:
                with z.open(i) as m:
                    try:
                        _pickle_report(pickle_globals(m), i.filename, out)
                    except OverflowError:
                        _finding(out, "review", "pickle", f"{i.filename} is too large to check completely")
                    except Exception as e:
                        _finding(out, "review", "pickle", f"{i.filename} is not a valid pickle ({type(e).__name__})")
            return True
        if head[:1] == b"\x80" and len(head) > 1 and head[1] <= 5:
            try:
                _pickle_report(pickle_globals(f), "", out)
            except OverflowError:
                _finding(out, "review", "pickle", "Too large to check completely (its code part is over 256 MB)")
            except Exception as e:
                _finding(out, "review", "pickle", f"Not a valid pickle ({type(e).__name__}): damaged, or made to confuse scanners")
            return True
        if _is_tar(path):
            try:
                with tarfile.open(path) as t:
                    for n, m in enumerate(t):
                        if n >= 50:
                            break
                        if m.isfile() and os.path.basename(m.name) in ("pickle", "data.pkl"):
                            _pickle_report(pickle_globals(t.extractfile(m)), m.name, out)
            except Exception as e:
                _finding(out, "review", "pickle", f"Old PyTorch archive that couldn't be read ({type(e).__name__})")
            return True
        if os.path.splitext(path)[1].lower() in (".pkl", ".pickle", ".joblib"):
            try:     # protocol 0/1 pickles have no header
                _pickle_report(pickle_globals(f), "", out)
            except OverflowError:
                _finding(out, "review", "pickle", "Too large to check completely")
            except Exception:
                _finding(out, "review", "pickle", "Not a valid pickle")
            return True
    return False


def _is_tar(path):
    try:
        with open(path, "rb") as f:
            f.seek(257)
            return f.read(5) == b"ustar"
    except OSError:
        return False


def _check_keras(z, out):
    names = set(z.namelist())
    if "config.json" in names and ("model.weights.h5" in names or "metadata.json" in names):
        try:
            cfg = z.read("config.json")[:16 * 1024 * 1024].decode("utf-8", "replace")
        except Exception:
            return True
        if '"Lambda"' in cfg or '"class_name": "Lambda"' in cfg:
            _finding(out, "danger", "keras", "Keras model with a Lambda layer: it carries Python code that runs when loaded")
        if "__lambda__" in cfg or "marshal" in cfg:
            _finding(out, "danger", "keras", "Keras model with serialized Python code")
        check_text(cfg, "Its config", out)
        return True
    return False


# ---------- safetensors ----------
ST_SIZES = {"BOOL": 1, "U8": 1, "I8": 1, "F8_E5M2": 1, "F8_E4M3": 1, "F8_E8M0": 1, "F4": 0.5, "F6_E2M3": 0.75,
            "F6_E3M2": 0.75, "I16": 2, "U16": 2, "F16": 2, "BF16": 2, "I32": 4, "U32": 4, "F32": 4, "I64": 8,
            "U64": 8, "F64": 8, "C64": 8, "C128": 16}


def check_safetensors(path, out):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        raw = f.read(8)
        if len(raw) < 8:
            _finding(out, "review", "safetensors", "Too short to be a safetensors file")
            return
        n = struct.unpack("<Q", raw)[0]
        if n > min(META_LIMIT, size - 8):
            _finding(out, "review", "safetensors", "Its header says it is bigger than the file: broken or not really safetensors")
            return
        try:
            hdr = json.loads(f.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _finding(out, "review", "safetensors", "Its header isn't valid JSON: broken or not really safetensors")
            return
    if not isinstance(hdr, dict):
        _finding(out, "review", "safetensors", "Its header isn't a table of tensors")
        return
    meta = hdr.pop("__metadata__", None)
    if isinstance(meta, dict):
        for k, v in list(meta.items())[:200]:
            if isinstance(v, str) and k != "format":
                check_text(v, f"Metadata \"{k}\"", out, template="template" in k.lower())
    spans, bad = [], None
    for name, t in hdr.items():
        try:
            dt, shape, (a, b) = t["dtype"], t["shape"], t["data_offsets"]
            count = 1
            for d in shape:
                count *= int(d)
            if dt not in ST_SIZES or not (0 <= a <= b) or (ST_SIZES[dt] >= 1 and b - a != count * ST_SIZES[dt]):
                bad = name
                break
            spans.append((a, b))
        except (KeyError, TypeError, ValueError):
            bad = name
            break
    if bad is not None:
        _finding(out, "review", "safetensors", f"Tensor {str(bad)[:80]} is described wrongly in the header")
        return
    spans.sort()
    pos = 0
    for a, b in spans:
        if a != pos:
            _finding(out, "review", "safetensors", "The tensors overlap or leave gaps: bytes that no tensor uses")
            return
        pos = b
    extra = size - 8 - n - pos
    if extra > 0:
        _finding(out, "review", "safetensors", f"{extra} byte(s) after the last tensor that no tensor uses: "
                 "something extra was added to the file")
    elif extra < 0:
        _finding(out, "review", "safetensors", "The file is shorter than its header says: cut off")


# ---------- GGUF ----------
_GGUF_FIXED = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


class _Reader:
    def __init__(self, f, endian):
        self.f, self.e, self.read_bytes = f, endian, 0

    def take(self, n):
        if self.read_bytes + n > META_LIMIT:
            raise OverflowError
        b = self.f.read(n)
        if len(b) != n:
            raise EOFError
        self.read_bytes += n
        return b

    def skip(self, n):
        if self.read_bytes + n > META_LIMIT:
            raise OverflowError
        self.f.seek(n, 1)
        self.read_bytes += n

    def num(self, fmt):
        return struct.unpack(self.e + fmt, self.take(struct.calcsize(fmt)))[0]

    def string(self, keep=True):
        n = self.num("Q")
        if not keep:
            self.skip(n)
            return None
        return self.take(n).decode("utf-8", "replace")


def gguf_strings(f):
    """{key: text} of the GGUF metadata's text values (arrays of text, like the token list, are skipped)."""
    if f.read(4) != b"GGUF":
        raise ValueError("not GGUF")
    v = struct.unpack("<I", f.read(4))[0]
    e = "<"
    if v > 0xFFFF:
        e, v = ">", struct.unpack(">I", struct.pack("<I", v))[0]
    if v not in (1, 2, 3):
        raise ValueError(f"unknown GGUF version {v}")
    r = _Reader(f, e)
    cnt = "I" if v == 1 else "Q"
    r.num(cnt)                       # tensors
    kvs = r.num(cnt)
    if kvs > 100000:
        raise ValueError("implausible metadata count")
    out = {}

    def value(t, keep):
        if t == 8:
            return r.string(keep)
        if t in _GGUF_FIXED:
            r.skip(struct.calcsize(_GGUF_FIXED[t]))
            return None
        if t == 9:
            at, n = r.num("I"), r.num("Q")
            if at in _GGUF_FIXED:
                r.skip(struct.calcsize(_GGUF_FIXED[at]) * n)
            else:
                for _i in range(n):
                    value(at, False)
            return None
        raise ValueError(f"unknown GGUF value type {t}")
    for _i in range(kvs):
        key = r.string()
        t = r.num("I")
        val = value(t, len(key) < 300)
        if isinstance(val, str):
            out[key] = val
    return out


def check_gguf(path, out):
    try:
        with open(path, "rb") as f:
            meta = gguf_strings(io.BufferedReader(io.FileIO(f.fileno(), closefd=False), buffer_size=1024 * 1024))
    except OverflowError:
        _finding(out, "review", "gguf", "Its metadata is over 512 MB: too large to check")
        return
    except (ValueError, EOFError, struct.error) as e:
        _finding(out, "review", "gguf", f"Its metadata couldn't be read ({e}): broken, or made to confuse readers")
        return
    for k, v in meta.items():
        tpl = k.startswith("tokenizer.chat_template")
        if tpl or not k.startswith(("general.url", "general.source.url", "general.license", "general.repo_url",
                                    "general.base_model", "general.dataset", "general.doi", "general.uuid")):
            check_text(v, "Chat template" if k == "tokenizer.chat_template" else f"Metadata \"{k}\"", out, template=tpl)


# ---------- config files, templates and custom code ----------
PY_RISK = re.compile(r"\b(os\.system|os\.popen|os\.exec\w*|os\.spawn\w*|subprocess\.\w+|eval\s*\(|exec\s*\(|__import__\s*\(|"
                     r"socket\.socket|urllib\.request|requests\.(get|post|put)|http\.client|pickle\.loads?|marshal\.loads|"
                     r"ctypes\.|base64\.b64decode|shutil\.rmtree|webbrowser\.open|pty\.spawn)")


def _py_lines(text):
    """Split like Python's own parser (\\n, \\r\\n, \\r only), so line numbers match the syntax tree's. str.splitlines()
    also breaks at form feeds and Unicode separators, which would shift lines and let an exemption land elsewhere."""
    return re.split(r"\r\n|\r|\n", text)


_BUILTINS = {"builtins", "__builtins__"}
_RISKY_NAMES = {"eval", "exec", "__import__"}


def _py_eval_calls(text):
    """Read a helper script's syntax tree. Returns (safe, extra): safe = (line, byte column) of each `<object>.eval()`
    call with no arguments (PyTorch's Module.eval(), which only switches a model to inference mode), so the text check
    can skip those; extra = lines the text check can't see: eval/exec/__import__ handed around as a value
    (`e = eval`, `partial(eval, s)`), fetched by name (`getattr(x, "eval")`, `__builtins__["eval"]`) or put onto
    an object (`setattr(m, "eval", f)`). A script that replaces a `.eval` attribute (`m.eval = ...`) gets no safe
    calls at all. Bare eval(...), builtins.eval(...) and any .eval(...) given arguments stay flagged. A file that
    doesn't parse gets (set(), set()): every match is reported as before."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return set(), set()
    safe, extra, rebinds = set(), set(), False
    lines = [ln.encode() for ln in _py_lines(text)]
    builtins_names, call_funcs = set(_BUILTINS), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):                 # import builtins as b
            builtins_names.update(a.asname for a in node.names if a.name == "builtins" and a.asname)
        elif isinstance(node, ast.Call):
            call_funcs.add(id(node.func))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _RISKY_NAMES:
            extra.add(node.lineno)                       # direct calls are caught by the text check too; harmless
            if not isinstance(node.ctx, ast.Load):       # `eval = ...` (e.g. a class attribute): .eval() isn't torch's
                rebinds = True
        elif isinstance(node, ast.ImportFrom) and any(a.name in _RISKY_NAMES for a in node.names):
            extra.add(node.lineno)                       # from builtins import eval as ev
        elif (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
              and node.slice.value in _RISKY_NAMES):
            extra.add(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in _RISKY_NAMES:
            if node.attr == "eval" and not isinstance(node.ctx, ast.Load):
                rebinds = True                           # m.eval = ...
                extra.add(node.lineno)
            elif id(node) not in call_funcs and (node.attr != "eval" or (
                    isinstance(node.value, ast.Name) and node.value.id in builtins_names)):
                extra.add(node.lineno)                   # f = builtins.eval, partial(b.eval, s), x.exec handed around
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "eval":
            line = lines[node.lineno - 1] if node.lineno <= len(lines) else b""
            col = line.find(b"eval", node.col_offset)     # `def eval(self):` overriding Module.eval defines, runs nothing
            if col >= 0:
                safe.add((node.lineno, col))
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr == "eval" and not node.args and not node.keywords
                and not (isinstance(f.value, ast.Name) and f.value.id in builtins_names)
                and f.end_lineno is not None and f.end_col_offset is not None):
            safe.add((f.end_lineno, f.end_col_offset - len("eval")))
        elif (isinstance(f, ast.Name) and f.id in ("getattr", "setattr") and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant) and node.args[1].value in _RISKY_NAMES):
            extra.add(node.lineno)
            rebinds = rebinds or f.id == "setattr"
    return (set() if rebinds else safe), extra


def check_config(path, out):
    name = os.path.basename(path).lower()
    try:
        with open(path, "rb") as f:
            raw = f.read(16 * 1024 * 1024)
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return
    if name.endswith(".py"):
        hits = []
        safe, extra = _py_eval_calls(text)
        for i, line in enumerate(_py_lines(text), 1):
            if line.lstrip().startswith("#"):
                continue
            risky = [m for m in PY_RISK.finditer(line)
                     if not (m.group(0).startswith("eval") and (i, len(line[:m.start()].encode())) in safe)]
            if risky or i in extra:
                hits.append(f"line {i}: {line.strip()[:100]}")
        if hits:
            _finding(out, "review", "code", "Python code shipped with the model (runs with trust_remote_code) that can run "
                     "commands, load pickles or reach the network: " + "; ".join(hits[:3]) + (" ..." if len(hits) > 3 else ""))
        return
    if name.endswith((".jinja", ".j2")) or name == "chat_template.json":
        check_text(text, "Chat template", out, template=True)
        return
    if name.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            return
        for key, val in _strings(data):
            tpl = "chat_template" in key or key.endswith("template")
            if tpl or "prompt" in key or "system" in key or len(val) > 40:
                check_text(val, "Chat template" if tpl else f"\"{key}\"", out, template=tpl)
        return
    tpl = "{{" in text and any(k in text for k in (".System", ".Prompt", ".Messages", ".Response"))
    check_text(text, "Ollama template" if tpl else "This file", out, template=tpl)


def _strings(data, key="", depth=0):
    if depth > 6:
        return
    if isinstance(data, str):
        yield key, data
    elif isinstance(data, dict):
        for k, v in list(data.items())[:500]:
            yield from _strings(v, str(k), depth + 1)
    elif isinstance(data, list):
        for v in data[:500]:
            yield from _strings(v, key, depth + 1)


# ---------- ClamAV ----------
def _clam_addr():
    host, _, port = CLAMAV.rpartition(":")
    return (host or CLAMAV, int(port or 3310))


def _clam_cmd(cmd, timeout=10):
    with socket.create_connection(_clam_addr(), timeout=timeout) as s:
        s.sendall(b"z" + cmd + b"\0")
        return _clam_reply(s)


def _clam_reply(s):
    buf = b""
    while not buf.endswith(b"\0"):
        b = s.recv(4096)
        if not b:
            break
        buf += b
    return buf.rstrip(b"\0").decode("utf-8", "replace").strip()


def clam_version():
    """'ClamAV 1.5.1/27850/...' or None if no ClamAV is reachable."""
    if not CLAMAV:
        return None
    try:
        v = _clam_cmd(b"VERSION", timeout=5)
        return v if v.startswith("ClamAV") else None
    except OSError:
        return None


def clam_info(version=None):
    """{'engine': '1.5.1', 'sigs': '27850', 'date': datetime or None, 'age_days': int or None} from clamd's VERSION."""
    v = version if version is not None else clam_version()
    if not v:
        return None
    parts = v.split("/", 2)
    info = {"engine": parts[0].replace("ClamAV", "").strip(), "sigs": parts[1].strip() if len(parts) > 1 else "",
            "date": None, "age_days": None}
    if len(parts) > 2:
        try:
            d = datetime.strptime(" ".join(parts[2].split()), "%a %b %d %H:%M:%S %Y")
            info["date"] = d
            info["age_days"] = max(0, (datetime.now() - d).days)
        except ValueError:
            pass
    return info


def _clam_parse(reply):
    if reply.endswith("FOUND"):
        return "found", reply.rsplit(": ", 1)[-1].rsplit("FOUND", 1)[0].strip()   # "path: Sig FOUND"
    if reply.endswith("OK"):
        return "clean", None
    return "error", reply[:200]


def _clam_scan_path(path):
    """clamd reads the file from its own mount (no copy). None if clamd can't open it there: stream instead."""
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(MODELS_ROOT))
    if rel.startswith("..") or "\n" in rel or os.path.islink(path):
        return None                   # a link (clamd doesn't follow them) or outside the archive: stream it
    target = f"{CLAMAV_PATH}/{rel.replace(os.sep, '/')}"
    _state["phase"] = "ClamAV is checking it"
    with socket.create_connection(_clam_addr(), timeout=30) as s:
        s.sendall(b"zSCAN " + target.encode("utf-8", "surrogateescape") + b"\0")
        s.settimeout(2)               # wait in short steps, so Stop and Pause everything stay prompt
        buf, end = b"", time.time() + CLAMAV_SECS + 120
        while not buf.endswith(b"\0"):
            if _stop.is_set():
                raise InterruptedError        # closing the connection; clamd gives up on that file
            try:
                b = s.recv(4096)
            except socket.timeout:
                if time.time() > end:
                    raise
                continue
            if not b:
                break
            buf += b
        reply = buf.rstrip(b"\0").decode("utf-8", "replace").strip()
    res = _clam_parse(reply)
    if res[0] == "error" and ("lstat()" in reply or "Can't open" in reply or "No such file" in reply
                              or "Permission denied" in reply or "Access denied" in reply):
        return None
    return res


def clam_scan(path):
    """(result, name): ('clean', None), ('found', signature name) or ('error', message)."""
    if CLAMAV_PATH:
        try:
            res = _clam_scan_path(path)
        except InterruptedError:
            raise                           # Stop: the run ends here, the file stays due
        except OSError as e:
            return "error", f"ClamAV couldn't be reached ({e})"
        if res is not None:
            return res
        global _path_warned
        if not _path_warned:
            _path_warned = True
            LOG.add(f"ClamAV can't open files under {CLAMAV_PATH} (is the archive mounted read-only into the ClamAV "
                    "container there?): sending files to it instead, which makes it write a temporary copy of each")
    try:
        with socket.create_connection(_clam_addr(), timeout=CLAMAV_SECS + 120) as s, open(path, "rb") as f:
            s.sendall(b"zINSTREAM\0")
            while True:
                if _stop.is_set():
                    raise InterruptedError
                b = f.read(1024 * 1024)
                if not b:
                    break
                s.sendall(struct.pack("!I", len(b)) + b)
                _state["sent"] += len(b)          # progress on the page: a big archive takes a while
            s.sendall(struct.pack("!I", 0))
            _state["phase"] = "ClamAV is checking it"
            reply = _clam_reply(s)
    except InterruptedError:
        raise
    except OSError as e:
        return "error", f"ClamAV couldn't be reached ({e})"
    return _clam_parse(reply)


# ---------- one file ----------
def _kind(path):
    """What the file is, from its name and first bytes: gguf, safetensors, pickle, config or other."""
    name = os.path.basename(path).lower()
    ext = os.path.splitext(name)[1]
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return "other"
    if head.startswith(b"GGUF"):
        return "gguf"
    if ext == ".gguf":
        return "notgguf"
    if ext in (".safetensors", ".sft"):
        return "safetensors"
    if ext in PICKLE_EXT or ext == ".keras":
        return "pickle"
    if dedup.BLOB_RE.match(name):    # Ollama blob that isn't GGUF: a template, system prompt, params or licence
        return "config" if os.path.getsize(path) < 4 * 1024 * 1024 else "other"
    if name in TEXT_NAMES or ext in (".jinja", ".j2", ".py") or name.endswith("chat_template.json"):
        return "config"
    return "other"


def _clam_wanted(rel, kind, size):
    """ClamAV is for ordinary malware: not for big weight files (the model checks cover those).
    False, True or "toobig" (an installer or archive past ClamAV's 2 GB limit: only partly checked)."""
    if kind in ("gguf", "safetensors"):
        return False
    weights = kind in ("pickle", "notgguf") or os.path.splitext(rel)[1].lower() in dedup.MODEL_EXT
    if weights:
        return size <= 50 * 1024 * 1024
    return True if size <= CLAMAV_MAX else "toobig"


def scan_file(rel, clam_db=None, deep=False):
    """Scan one file. Returns (level, findings, clam). clam_db: ClamAV's version if it is reachable now.
    deep: ClamAV checks big files too (otherwise they are left for the deep scan: clam = "deep")."""
    full = _abs(rel)
    out = []
    size = os.path.getsize(full)
    kind = _kind(full)
    if kind == "config" and rel.endswith(".py") and not rel.startswith(MODEL_STORES):
        kind = "other"          # scripts in installers or release files: ClamAV's job
    try:
        if kind == "gguf":
            check_gguf(full, out)
        elif kind == "safetensors":
            check_safetensors(full, out)
        elif kind == "pickle":
            check_pickle(full, out)
        elif kind == "config":
            check_config(full, out)
        elif kind == "notgguf":
            _finding(out, "review", "gguf", "Named .gguf but it isn't a GGUF file (no GGUF header): broken, or something "
                     "else under a model's name")
    except InterruptedError:
        raise
    except OSError as e:
        storage.require(max_age=0)      # the drive went away mid-read: not a finding
        _finding(out, "review", "read", f"Couldn't be read: {e.strerror or e}")
    except Exception as e:      # a file built to crash the checks is itself worth a look
        _finding(out, "review", "read", f"The {kind} check failed on it ({type(e).__name__}: {e})")
    clam = "skip"
    want = _clam_wanted(rel, kind, size)
    if want == "toobig":
        clam = "toobig"
    elif want and not deep and size > CLAMAV_QUICK:
        clam = "deep"
    elif want:
        clam = None
        if clam_db:
            _state.update(phase="sending it to ClamAV", sent=0)
            res, sig = clam_scan(full)
            if res == "found" and sig.startswith("Heuristics.Limits.Exceeded"):
                clam = "partial"      # ClamAV's time/size/depth limit: it saw only part of the file
                LOG.add(f"{rel}: ClamAV could only check part of it ({sig})")
            elif res == "found":
                clam = "found"
                lvl = "review" if sig.startswith(("PUA.", "Heuristics.")) else "danger"
                _finding(out, lvl, "clamav", f"ClamAV: {sig}")
            elif res == "clean":
                clam = "clean"
            elif "size limit" in (sig or "").lower():
                clam = "toobig"
            else:
                LOG.add(f"{rel}: {sig}")
    level = max((f["level"] for f in out), key=LEVELS.get, default="clean")
    return level, out, clam


def _save(con, rel, st, level, findings, clam, clam_db):
    con.execute("""INSERT INTO files (path, size, mtime, rules, level, findings, clam, clam_db, scanned)
                   VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                   rules=excluded.rules, level=excluded.level, findings=excluded.findings, clam=excluded.clam,
                   clam_db=excluded.clam_db, scanned=excluded.scanned""",
                (rel, st.st_size, st.st_mtime, _rules(rel), level, json.dumps(findings), clam, clam_db, time.time()))
    con.commit()


# ---------- runs ----------
def _walk():
    """{rel: (size, mtime)} of every file in the archive the scan looks at."""
    found = {}
    for dirpath, dirs, names in os.walk(MODELS_ROOT):
        if dirpath == MODELS_ROOT:
            dirs[:] = [d for d in dirs if d not in SKIP_TOP and not d.startswith(".")]
        else:     # bare Git copies (GitHub/<owner>/<name>.git) are Git's own objects: their release files are scanned
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "#recycle" and not d.endswith(".git")]
        for n in names:
            if n.startswith(".") or dedup.TEMP_RE.search(n) or ".damaged-" in n:
                continue
            p = os.path.join(dirpath, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            found[_rel(p)] = (st.st_size, st.st_mtime)
    return found


def _due(r, size, mtime, full, days, clam_db, rel=""):
    if full or not r or r["rules"] != _rules(rel) or r["size"] != size or r["mtime"] != mtime:
        return True
    if clam_db and r["clam"] is None:          # waited for ClamAV, which is there now
        return True
    return (r["scanned"] or 0) < time.time() - days * 86400


def _low_priority():
    """This thread yields CPU and disk to everything else (nice 10, lowest best-effort I/O priority): the NAS's
    other work and SMB copies come first. Not the idle I/O class: with downloads writing all day, idle can wait
    for the disks for hours. Best effort; needs no privileges."""
    tid = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, tid, 10)
    except (AttributeError, OSError):
        pass
    try:
        import ctypes
        import platform
        nr = {"x86_64": 251, "aarch64": 30}.get(platform.machine())
        if nr and sys.platform.startswith("linux"):
            ctypes.CDLL(None, use_errno=True).syscall(nr, 1, tid, (2 << 13) | 7)   # ioprio_set(PROCESS, tid, best-effort 7)
    except Exception:
        pass


def _run(full, only=None, restore=None, deep=False):
    """full: every file again. only: just these files (with the deep ClamAV check). deep: the big files that a
    pass left for the deep scan."""
    counts = {}
    _low_priority()
    try:
        clam_db = clam_version()
        sigs = clam_db.split("/")[1] if clam_db and clam_db.count("/") >= 1 else clam_db
        days = settings()["days"]
        with _db() as con:
            rows = {r["path"]: r for r in con.execute("SELECT path, size, mtime, rules, clam, scanned FROM files")}
            if deep and only is None:
                only = [p for p, r in rows.items() if r["clam"] == "deep"]
            if only is None:
                save_settings(unfinished=True)      # cleared when the pass ends: a restart carries on with it
                found = _walk()
                if not found and rows:
                    raise RuntimeError(f"No files found under {MODELS_ROOT}: is the share mounted? Nothing was changed.")
                storage.require(max_age=0)     # never forget results because the archive drive went away mid-listing
                gone = [p for p in rows if p not in found]
                if len(gone) <= max(100, len(rows) // 2):      # most files missing at once: a mount problem
                    con.executemany("DELETE FROM files WHERE path=?", [(p,) for p in gone])
            else:
                found = {}
                for rel in only:
                    try:
                        st = os.stat(_abs(rel))
                        found[rel] = (st.st_size, st.st_mtime)
                    except FileNotFoundError:
                        if deep:                     # deleted since: don't wait for it forever
                            storage.require(max_age=0)              # ...unless the whole archive went away
                            con.execute("DELETE FROM files WHERE path=?", (rel,))
                    except OSError:
                        if deep:                     # can't be read: leave the deep queue, ClamAV retries next pass
                            con.execute("UPDATE files SET clam=NULL WHERE path=? AND clam='deep'", (rel,))
                        continue
        todo = sorted(rel for rel, (sz, mt) in found.items()
                      if _due(rows.get(rel), sz, mt, full or only is not None, days, clam_db, rel))
        with _lock:
            _state.update(todo=len(todo), counted_at=time.time())
        if not clam_db and deep:
            todo = []                         # the deep scan is ClamAV only: nothing to do without it
            with _lock:
                _state.update(todo=0)
        if only is None or todo:
            LOG.add(("Deep scan of big files (ClamAV, no hurry)" if deep and not full else "Full scan" if full
                     else "Scan" if only is None else "Scan of new or chosen files") +
                    f" started: {len(todo)} file(s)" + ("" if clam_db else
                    (" (ClamAV isn't reachable: only the model checks run)" if CLAMAV else " (ClamAV isn't set up: only the model checks run)")))
        con = _db()
        try:
            for rel in todo:
                if _stop.is_set():
                    break
                # step aside while other work keeps the NAS's disks (or memory) busy: carry on once it calms down
                if nasload.wait_quiet(_stop, _note_busy) and _stop.is_set():
                    break
                full_path = _abs(rel)
                try:
                    csize = os.path.getsize(full_path)
                except OSError:
                    csize = 0
                with _lock:
                    _state.update(current=rel, current_size=csize, current_since=time.time(), phase="reading it", sent=0)
                try:
                    st = os.stat(full_path)
                    level, findings, clam = scan_file(rel, clam_db, deep=deep or only is not None)
                except InterruptedError:
                    break
                except FileNotFoundError:
                    continue
                _save(con, rel, st, level, findings, clam, sigs)
                counts[level] = counts.get(level, 0) + 1
                if level != "clean":
                    LOG.add(f"{rel}: {level}: " + "; ".join(f["text"] for f in findings)[:300])
                with _lock:
                    _state["done"] += 1
        finally:
            con.close()
        if only is None and not _stop.is_set():
            save_settings(unfinished=False)
            try:
                hf_refresh()
            except Exception as e:
                LOG.add(f"Hugging Face's scan results couldn't be fetched: {e}")
    except Exception as e:  # keep the app up whatever happens
        traceback.print_exc()
        with _lock:
            _state["error"] = (f"Stopped: {e}" if isinstance(e, storage.Offline) else f"{type(e).__name__}: {e}")
            LOG.add("Scan " + _state["error"])
    finally:
        with _lock:
            _state.update(running=False, current="", at=time.time(), result={"counts": counts, "stopped": _stop.is_set()})
            _saved.save(_state)
        if restore is not None and storage.is_paused():
            try:
                save_settings(last_auto=restore)
            except Exception:
                traceback.print_exc()
        if only is None or counts:
            LOG.add(("Scan stopped: " if _stop.is_set() else "Scan finished: ")
                    + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing was due"))
        if not _stop.is_set():
            threading.Thread(target=_queued_next, args=(deep,), name="scanner-next", daemon=True).start()


def counts():
    with _db() as con:
        n, last = con.execute("SELECT COUNT(*), MAX(scanned) FROM files WHERE scanned IS NOT NULL").fetchone()
    return {"scanned": n, "last": last}


def deep_waiting():
    try:
        with _db() as con:
            return con.execute("SELECT COUNT(*) FROM files WHERE clam='deep'").fetchone()[0]
    except sqlite3.Error:
        return 0


def _queued_next(after_deep=False):
    """After a scan: files queued meanwhile (Scan on a Library row, finished downloads) first, then the deep
    scan of big files that the pass left for it."""
    with _lock:
        batch = sorted(_wanted)
        _wanted.clear()
    if batch:
        if not start(only=batch):
            with _lock:
                _wanted.update(batch)
        return
    if not after_deep and CLAMAV and deep_waiting() and clam_version():
        start(deep=True)


def start(full=False, only=None, restore=None, deep=False):
    with _lock:
        _saved(_state)
        if _state["running"] or not storage.ok():
            return False
        _stop.clear()
        _state.update(running=True, done=0, todo=0, current="", error=None, busy=None, started=time.time(), full=full, counted_at=None,
                      deep=deep, result=None)
    threading.Thread(target=_run, args=(full, only, restore, deep), name="scanner", daemon=True).start()
    return True


def stop():
    global _held
    _held = True
    _stop.set()


def release():
    """A scan the person (or the daily schedule) started: automatic follow-ups may run again."""
    global _held
    _held = False


def running():
    return bool(_state["running"])


def files_under(rel_dir):
    """Every file the scan looks at under one Library folder (relative paths)."""
    base = _abs(rel_dir.strip("/"))
    if not os.path.isdir(base):
        return []
    out = []
    for dirpath, dirs, names in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "#recycle" and not d.endswith(".git")]
        out += [_rel(os.path.join(dirpath, n)) for n in names
                if not (n.startswith(".") or dedup.TEMP_RE.search(n) or ".damaged-" in n)]
    return sorted(out)


def prune_missing(prefix):
    """Forget results of files under one Library folder that are no longer on disk (before Scan on its row)."""
    prefix = prefix.strip("/") + "/"
    storage.require(max_age=0)        # an archive that just went away isn't "every file deleted"
    with _db() as con:
        gone = [r[0] for r in con.execute("SELECT path FROM files WHERE substr(path, 1, ?) = ?", (len(prefix), prefix))
                if not os.path.exists(_abs(r[0]))]
        con.executemany("DELETE FROM files WHERE path=?", [(p,) for p in gone])
    return len(gone)


def scan_paths(rels):
    """Scan these files now (Scan on a Library row). 'started', 'queued' (runs once the current scan ends),
    'empty' or 'offline'."""
    rels = [r for r in rels if r]
    if not rels:
        return "empty"
    release()
    if start(only=rels):
        return "started"
    if not storage.ok():
        return "offline"
    with _lock:
        _wanted.update(rels)
    _wake.set()
    return "queued"


def _eta(s):
    """Seconds left in this scan from its pace so far (None until there's enough to go on)."""
    if not s["running"] or not s["todo"] or s["done"] < 5 or not s.get("counted_at"):
        return None
    spent = time.time() - s["counted_at"]
    if spent < 30:
        return None
    return int(spent / s["done"] * (s["todo"] - s["done"]))


def _note_busy(why):
    with _lock:
        if why and not _state.get("busy"):
            LOG.add(f"Paused while the NAS is busy ({why}); carries on by itself once it calms down")
        _state["busy"] = why


def progress():
    """Cheap snapshot for the header and /api/scan (no database reads)."""
    with _lock:
        s = _state
        cur = s["current"] if s["running"] else ""
        return {"running": bool(s["running"]), "deep": bool(s.get("deep")) and bool(s["running"]),
                "done": s["done"], "todo": s["todo"], "current": cur,
                "size": s.get("current_size", 0) if cur else 0, "phase": s.get("phase", "") if cur else "",
                "sent": s.get("sent", 0) if cur else 0,
                "pct": round(100 * s["done"] / s["todo"], 1) if s["running"] and s["todo"] else 0,
                "eta": _eta(s),
                "secs": int(time.time() - s["current_since"]) if cur and s.get("current_since") else 0,
                "waiting": len(_wanted), "busy": s.get("busy") if s["running"] else None}


def scan_soon(paths):
    """Scan these files (absolute paths) shortly: called when downloads finish."""
    root = os.path.realpath(MODELS_ROOT)
    with _lock:
        for p in paths:
            rp = os.path.realpath(p)
            if rp.startswith(root + os.sep):
                _wanted.add(_rel(rp))
    _wake.set()


def _auto_deep():
    """Big files left for the deep scan (a pass cut short, a restart): start it while the NAS is quiet. Not after
    Stop, and only once per change of the count, so a file that can't be read never restarts it every minute."""
    global _deep_tried
    if CLAMAV and not _held and not _state["running"] and not storage._is_busy() and not nasload.busy() \
            and storage.ok():
        n = deep_waiting()
        if n and n != _deep_tried and clam_version():
            _deep_tried = n
            return start(deep=True)
    return False


def _worker():
    # First scan of everything already in the archive: once nothing else (downloads, a pull, a checksum run,
    # repos, installers) is busy, so it doesn't compete for the disks; at the latest at the daily time.
    first = settings()["auto"] and (not os.path.exists(DB_PATH) or not _count())
    try:      # settings from before v5.15.1 can't say: carry on once (already-scanned files are skipped)
        with open(SETTINGS, encoding="utf-8") as f:
            older = "unfinished" not in json.load(f)
    except (OSError, ValueError):
        older = False
    resume = settings()["auto"] and not first and (settings()["unfinished"] or older)
    time.sleep(120)
    while True:
        _wake.wait(60)
        try:
            if resume and not _held and not _state["running"] and storage.ok():
                # a pass cut short by a restart or update: carry on now (files already scanned aren't read again)
                if start():
                    resume = False
                    LOG.add("Carrying on with the last scan, which a restart cut short")
                continue
            if first and not _state["running"] and not storage._is_busy() and not nasload.busy() and storage.ok():
                if start():
                    first = False
                    LOG.add("First scan of everything already in the archive (runs once, while nothing else is busy)")
                continue
            if _wanted and not _state["running"] and storage.ok():
                time.sleep(30)                 # let a batch of downloads finish first
                with _lock:
                    batch = sorted(_wanted)
                    _wanted.clear()
                    _wake.clear()
                if not start(only=batch):
                    with _lock:
                        _wanted.update(batch)
                continue
            if _auto_deep():
                continue
            _wake.clear()
            s = settings()
            today = time.strftime("%Y-%m-%d")
            if s["auto"] and s["last_auto"] != today and time.strftime("%H:%M") >= s["at"] and storage.ok():
                save_settings(last_auto=today)
                release()
                if start(restore=s["last_auto"]):
                    first = False
                else:
                    save_settings(last_auto=s["last_auto"])
        except Exception:
            traceback.print_exc()


def start_scheduler():
    threading.Thread(target=_worker, name="scanner-schedule", daemon=True).start()


def _count():
    try:
        with _db() as con:
            return con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    except sqlite3.Error:
        return 0


# ---------- Hugging Face's own scan ----------
def hf_refresh(force=False):
    """Ask Hugging Face which files of each backed-up repo its scanners flag. Once a week per repo."""
    import hub
    import integrity
    with integrity._db() as icon:
        repos = sorted({r[0] for r in icon.execute("SELECT DISTINCT repo FROM files WHERE repo IS NOT NULL")})
    cutoff = time.time() - HF_RECHECK_DAYS * 86400
    with _db() as con:
        seen = {r["repo"]: r["checked"] for r in con.execute("SELECT repo, checked FROM hf")}
    asked = 0
    for repo in repos:
        if _stop.is_set():
            break
        if not force and (seen.get(repo) or 0) > cutoff:
            continue
        files = hub.security_status(repo)
        if files is None:
            continue
        asked += 1
        with _db() as con:
            con.execute("INSERT OR REPLACE INTO hf (repo, checked, files) VALUES (?,?,?)",
                        (repo, time.time(), json.dumps(files)))
        if files:
            LOG.add(f"Hugging Face flags {len(files)} file(s) in {repo}: " +
                    ", ".join(f"{p} ({lv})" for p, lv in list(files.items())[:5]))
    return asked


def _hf_findings():
    """{rel path: finding} for files Hugging Face's scan flags, matched through the checksum records."""
    import integrity
    with _db() as con:
        flagged = {r["repo"]: json.loads(r["files"] or "{}") for r in con.execute("SELECT repo, files FROM hf")}
    flagged = {k: v for k, v in flagged.items() if v}
    if not flagged:
        return {}
    out = {}
    with integrity._db() as icon:
        for r in icon.execute("SELECT path, repo, hf_path FROM files WHERE repo IS NOT NULL"):
            lv = flagged.get(r["repo"], {}).get(r["hf_path"])
            if lv:
                danger = lv in ("unsafe", "malicious", "dangerous")
                out[r["path"]] = {"level": "danger" if danger else "review", "check": "huggingface",
                                  "text": f"Hugging Face's own scan marks this file {lv} in {r['repo']}"}
    return out


def _tamper_findings():
    import integrity
    out = {}
    with integrity._db() as icon:
        for r in icon.execute("SELECT path, note, source FROM files WHERE status='mismatch'"):
            out[r["path"]] = {"level": "danger", "check": "checksum",
                              "text": f"Doesn't match {r['source'] or 'its checksum'}: changed after it was downloaded "
                                      "(see the Checksums tab)"}
    return out


# ---------- results ----------
def _fingerprint(r, findings):
    return f"{r['size']}|{r['mtime']}|" + json.dumps(sorted(f["text"] for f in findings))


def results():
    """{rel: {level, findings, approved, size, scanned}} for every scanned file, with Hugging Face's
    flags and checksum tamper findings added."""
    with _db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM files")]
    extra = {}
    for src in (_tamper_findings, _hf_findings):
        try:
            for p, f in src().items():
                extra.setdefault(p, []).append(f)
        except Exception:
            traceback.print_exc()
    out = {}
    for r in rows:
        f = json.loads(r["findings"] or "[]") + extra.pop(r["path"], [])
        level = max((x["level"] for x in f), key=LEVELS.get, default="clean")
        ok = bool(r["approved"]) and r["approved"] == _fingerprint(r, f)
        out[r["path"]] = {"path": r["path"], "level": level, "findings": f, "approved": ok, "size": r["size"],
                          "scanned": r["scanned"], "clam": r["clam"], "approved_at": r["approved_at"] if ok else None}
    for p, f in extra.items():         # tampered files not scanned yet
        level = max((x["level"] for x in f), key=LEVELS.get)
        out[p] = {"path": p, "level": level, "findings": f, "approved": False, "size": None, "scanned": None,
                  "clam": None, "approved_at": None}
    return out


def blocked(rels, res=None):
    """The files among rels that are quarantined (danger, not approved)."""
    res = results() if res is None else res
    return [p for p in rels if p in res and res[p]["level"] == "danger" and not res[p]["approved"]]


def approve(rel, on=True):
    res = results().get(rel)
    if not res or res["scanned"] is None:
        return False
    with _db() as con:
        r = con.execute("SELECT size, mtime FROM files WHERE path=?", (rel,)).fetchone()
        con.execute("UPDATE files SET approved=?, approved_at=? WHERE path=?",
                    ((_fingerprint(r, res["findings"]), time.time()) if on else (None, None)) + (rel,))
    LOG.add(f"{rel}: {'approved after review' if on else 'approval taken back'}")
    return True


def forget(paths):
    """Drop the results of files deleted from the NAS (absolute paths)."""
    rels = [(_rel(p),) for p in paths]
    if rels:
        with _db() as con:
            con.executemany("DELETE FROM files WHERE path=?", rels)


def _partly(v):
    """ClamAV hasn't seen all of this file (yet): left for the deep scan, a limit hit, too big, or waiting for
    ClamAV to answer. Never counted as clean."""
    return v.get("clam") in PARTLY or bool(CLAMAV and v.get("clam") is None and v.get("scanned"))


def summarize(res, folders=None, prefix=None, paths=None):
    """Safety column for one Library entry: a folder (prefix) or a list of files."""
    if paths is not None:
        items = [res[p] for p in paths if p in res]
    else:
        items = (folders if folders is not None else by_folder(res)).get(prefix.rstrip("/"), [])
    if not items:
        return {"state": "none", "label": "Not scanned"}
    danger = sum(1 for v in items if v["level"] == "danger" and not v["approved"])
    review = sum(1 for v in items if v["level"] == "review" and not v["approved"])
    partly = sum(1 for v in items if _partly(v))
    if danger:
        return {"state": "danger", "label": f"Quarantined ({danger})"}
    if review:
        return {"state": "review", "label": f"Review ({review})"}
    if partly:
        return {"state": "partial", "label": f"Partly scanned ({partly})"}
    if any(v["approved"] for v in items):
        return {"state": "ok", "label": "Approved"}
    return {"state": "ok", "label": "Clean"}


def by_folder(res):
    out = {}
    for path, v in res.items():
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.setdefault("/".join(parts[:i]), []).append(v)
    return out


def owner(rel):
    """(Library store, model name) the file belongs to, for its Delete button, or None."""
    p = rel.split("/")
    if len(p) >= 5 and p[0] == "LM_Studio" and p[1] == "models":
        return "lms", f"{p[2]}/{p[3]}"
    if len(p) >= 5 and p[0] == "Magnitude" and p[1] == "models":
        return "mag", f"{p[2]}/{p[3]}"
    if len(p) >= 4 and p[0] in ("HuggingFace", "Colibri_test"):
        return ("hf" if p[0] == "HuggingFace" else "colibri"), f"{p[1]}/{p[2]}"
    if len(p) >= 4 and p[0] == "ComfyUI" and p[1] == "models":
        return "comfy", "/".join(p[2:])
    return None


def _helper_only(v):
    """A file whose only findings are "Python code shipped with the model": the helper scripts
    that vision and custom-architecture models ship. They run only when the model is loaded in
    Python with trust_remote_code (LM Studio, Ollama, llama.cpp and GGUF files never run them)."""
    return (v["level"] == "review" and v.get("owner") and v["findings"]
            and all(f["check"] == "code" for f in v["findings"]))


def helper_groups(flagged):
    """Split the flagged files into ([one group per model of helper-script-only files], [the rest]),
    so a model's routine helper scripts take one compact row instead of one row each."""
    groups, rows = {}, []
    for v in flagged:
        if _helper_only(v):
            g = groups.setdefault(tuple(v["owner"]), {"owner": v["owner"], "files": []})
            g["files"].append(v)
        else:
            rows.append(v)
    return sorted(groups.values(), key=lambda g: g["owner"][1].lower()), rows


def status():
    with _lock:
        _saved(_state)
        s = dict(_state)
    res = results()
    s["counts"] = {k: 0 for k in LEVELS}
    for v in res.values():
        if v["level"] == "clean" and _partly(v):
            continue                  # counted as "partly scanned", never as clean
        s["counts"][v["level"]] += 1
    flagged = sorted((v for v in res.values() if v["level"] != "clean"),
                     key=lambda v: (v["approved"], -LEVELS[v["level"]], v["path"]))
    for v in flagged:
        v["owner"] = owner(v["path"])
    s["flagged"] = [v for v in flagged if not v["approved"]]
    s["approved"] = [v for v in flagged if v["approved"]]
    s["quarantined"] = sum(1 for v in s["flagged"] if v["level"] == "danger")
    s["helpers"], s["rows"] = helper_groups(s["flagged"])
    with _db() as con:
        s["last"] = con.execute("SELECT MAX(scanned) FROM files").fetchone()[0]
        s["waiting_clam"] = con.execute("SELECT COUNT(*) FROM files WHERE clam IS NULL").fetchone()[0]
        s["deep_waiting"] = con.execute("SELECT COUNT(*) FROM files WHERE clam='deep'").fetchone()[0]
        s["partly"] = con.execute("SELECT COUNT(*) FROM files WHERE clam IN ('partial','toobig')").fetchone()[0]
        s["hf_repos"] = con.execute("SELECT COUNT(*) FROM hf").fetchone()[0]
    s["scanned"] = sum(1 for v in res.values() if v["scanned"])
    s["partly_total"] = sum(1 for v in res.values() if v["scanned"] and _partly(v))
    s["clamav"] = clam_version()
    s["clam"] = clam_info(s["clamav"]) if s["clamav"] else None
    s["clamav_set"] = bool(CLAMAV)
    s["settings"] = settings()
    s["log"] = LOG.lines(50)
    s["results"] = res
    return s


def unapproved_count():
    """Cheap count for the sidebar's Library dot: scanned files with findings that were never approved.
    (The Safety tab's own list also re-checks approvals against the file and adds Hugging Face's flags.)"""
    try:
        with _db() as con:
            return con.execute("SELECT COUNT(*) FROM files WHERE level IN ('review','danger') AND approved IS NULL").fetchone()[0]
    except sqlite3.Error:
        return 0
