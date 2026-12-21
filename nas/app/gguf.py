"""Make GGUF, the app's side (v5.23): look at a Hugging Face copy, say what each size would need and which
machines could run it, and queue the work for the gguf-worker container (gguf_worker.py), which does the
converting. The two talk through files in DATA_DIR/gguf: see gguf_worker.py for the layout.

Everything here reads only small files: safetensors headers (the first few KB of each file), config.json, and
the worker's state files. Nothing here reads model weights.
"""
import errno
import json
import os
import random
import re
import shutil
import stat
import string
import struct
import tempfile
import threading
import time

import servers

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DIR = os.path.join(DATA_DIR, "gguf")


def _env_gb(name, default):
    """A number of GB from .env; a value that isn't a number (e.g. "50GB") falls back to the default."""
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except ValueError:
        return float(default)


MIN_FREE_GB = _env_gb("GGUF_MIN_FREE_GB", 50)
OUT_REL = "LM_Studio/models/nas-converted"
WORK_REL = OUT_REL + "/.gguf-work"      # the worker may write only inside nas-converted
GIB = 1024 ** 3
ALIVE_SECS = 60          # the worker writes worker.json every 10 s
IMAGE = os.environ.get("GGUF_IMAGE") or "ghcr.io/ggml-org/llama.cpp:full-b13499"
# Where things are on the NAS itself, for the fix-it commands on the page
# (compose passes MODELS_DIR as HOST_MODELS_DIR; HOST_APP_DIR is the folder the app was cloned into, from .env)
HOST_APP_DIR = (os.environ.get("HOST_APP_DIR") or "~/model-vault").rstrip("/")
HOST_MODELS_DIR = (os.environ.get("HOST_MODELS_DIR") or os.environ.get("MODELS_DIR") or "/path/to/models").rstrip("/")

# The sizes on offer: bits per weight as llama.cpp writes them (K-quants mix types, so these are averages)
QUANTS = [("Q8_0", 8.5, "Almost the same as the original. Twice the size of Q4."),
          ("Q6_K", 6.56, "Very close to the original."),
          ("Q5_K_M", 5.7, "Close to the original, a bit smaller."),
          ("Q4_K_M", 4.89, "The usual choice: good quality at about a quarter of the original size."),
          ("Q3_K_M", 3.91, "Smaller still; noticeably weaker. For a big model on a small GPU.")]
BPW = dict((q, b) for q, b, _ in QUANTS)
BPW["BF16"] = 16.0
DEFAULT_QUANTS = ["Q4_K_M"]
CONTEXTS = (8192, 32768)          # shown side by side: context is a setting when loading the model in LM Studio
DEFAULT_RATES = {"convert_s_per_gb": 30.0, "quant_s_per_gb": 40.0}   # until this NAS has done a few

_lock = threading.RLock()

# The worker runs code that can come with a model, so everything it writes is untrusted. data/gguf is split by
# direction: in/ is written by the app only (the worker mounts it read-only), out/ by the worker only (the app
# reads it without following links, with a size cap, and checks every value), app/ is the app's own record.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRFLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
_SAFE_FS = hasattr(os, "O_DIRECTORY") and os.open in getattr(os, "supports_dir_fd", set())
STATUSES = ("queued", "running", "ready", "done", "failed", "cancelled")


def _p(*a):
    return os.path.join(DIR, *a)


def _in(*a):
    """Requests for the worker (app writes; the worker can only read)."""
    return _p("in", *a)


def _app(*a):
    """The app's own record of finished jobs (the worker can't see it)."""
    return _p("app", *a)


def _read(path, default=None, cap=32 * 1024 * 1024):
    """A JSON file, or default when it's missing, broken or bigger than cap (a model's config is never that big)."""
    try:
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
        if len(raw) > cap:
            return default
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return default


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)          # a full disk leaves no half-written temp file behind
        except OSError:
            pass
        raise


# ---------- reading what the worker wrote (untrusted) ----------
def _out_fd(parts, directory=False):
    """An fd for out/<parts...>, never following a link at any step; a file must be a plain file."""
    if not _SAFE_FS:
        raise OSError("not supported here")
    fd = os.open(_p("out"), _DIRFLAGS)
    try:
        for d in (parts if directory else parts[:-1]):
            nfd = os.open(d, _DIRFLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        if directory:
            out, fd = fd, None
            return out
        f = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
    finally:
        if fd is not None:
            os.close(fd)
    if not stat.S_ISREG(os.fstat(f).st_mode):
        os.close(f)
        raise OSError("not a plain file")
    return f


def _out_bytes(parts, cap, tail=False):
    try:
        f = _out_fd(parts)
    except OSError:
        return None
    try:
        size = os.fstat(f).st_size
        if size > cap and not tail:
            return None
        if tail and size > cap:
            os.lseek(f, size - cap, os.SEEK_SET)
        out = b""
        while len(out) < cap:
            chunk = os.read(f, cap - len(out))
            if not chunk:
                break
            out += chunk
        return out
    finally:
        os.close(f)


def _out_json(parts, cap=64 * 1024):
    raw = _out_bytes(parts, cap)
    try:
        d = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return d if isinstance(d, dict) else None


def _out_list(parts):
    try:
        fd = _out_fd(parts, directory=True)
    except OSError:
        return []
    try:
        return os.listdir(fd)
    except OSError:
        return []
    finally:
        os.close(fd)


def _num(v, default=None):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12 \
        else default


def _txt(v, n=500):
    return v[:n] if isinstance(v, str) else ""


def _strs(v, n=2000):
    return [x[:200] for x in v[:n] if isinstance(x, str)] if isinstance(v, list) else []


def _clean_state(d):
    """Only the values the page uses, each of the right type."""
    if not isinstance(d, dict):
        return {}
    st = {"status": d.get("status") if d.get("status") in STATUSES else "queued",
          "step_label": _txt(d.get("step_label"), 200), "message": _txt(d.get("message")),
          "warning": _txt(d.get("warning")), "frozen": _txt(d.get("frozen"), 40) or None,
          "pct": int(min(100, max(0, _num(d.get("pct"), 0)))), "step_n": int(min(99, max(0, _num(d.get("step_n"), 0)))),
          "steps": _strs(d.get("steps"), 20), "files": _strs(d.get("files"), 20),
          "started": _num(d.get("started")), "finished": _num(d.get("finished"))}
    r = d.get("rates") if isinstance(d.get("rates"), dict) else {}
    st["rates"] = {k: _num(r.get(k)) for k in DEFAULT_RATES if _num(r.get(k)) and _num(r.get(k)) > 0}
    return st


def _worker_state(jid):
    return _clean_state(_out_json(("state", jid + ".json")))


def ensure_dirs():
    for d in (_in("jobs"), _in("cancel"), _app(), _p("out")):
        os.makedirs(d, exist_ok=True)


def ensure_out_dir():
    """LM_Studio/models/nas-converted and its .gguf-work, made by the app (its own user). The update commands'
    prepare-dirs.sh does the same before the first `compose up`, which would otherwise make them as root."""
    try:
        os.makedirs(os.path.join(MODELS_ROOT, WORK_REL), exist_ok=True)
    except OSError:
        pass


# ---------- the worker ----------
def worker():
    """{"ok": bool, "why": str, build, supported, ...}. It writes worker.json only while it has work (so disks can
    sleep): an old one is fine while no job is waiting, and means it stopped when one has waited a minute."""
    w = _out_json(("worker.json",), cap=1024 * 1024)
    at = _num((w or {}).get("at"))
    if not w or not at:
        return {"ok": False, "why": "missing", "supported": [], "mmproj": []}
    out = {"at": at, "age": time.time() - at, "build": _txt(w.get("build"), 80), "supported": _strs(w.get("supported")),
           "mmproj": _strs(w.get("mmproj")), "busy": _txt(w.get("busy"), 40) or None, "paused": w.get("paused") is True,
           "threads": int(_num(w.get("threads"), 0) or 0)}
    waiting = [j for j in listing() if j["status"] in ("queued", "running") and time.time() - j.get("created", 0) > ALIVE_SECS]
    # while paused it doesn't write either (disks can sleep), so an old beat is fine then too
    out["ok"] = out["age"] < ALIVE_SECS or not waiting or bool((_read(_in("pause.json")) or {}).get("on"))
    out["why"] = "" if out["ok"] else "stopped"
    return out


def writable():
    """'' if the jobs folder can be written, else why not (Docker made data/gguf as root before the app did)."""
    try:
        ensure_dirs()
        for d in (_in("jobs"), _p("out")):        # the app writes jobs; the worker writes out/ as the same user
            fd, t = tempfile.mkstemp(dir=d, prefix=".write-test-")
            os.close(fd)
            os.remove(t)
        return ""
    except OSError as e:
        return str(e)


# ---------- looking at a model ----------
DTYPE_BYTES = {"F64": 8, "F32": 4, "F16": 2, "BF16": 2, "F8_E4M3": 1, "F8_E5M2": 1, "F8_E8M0": 1, "I64": 8,
               "I32": 4, "I16": 2, "I8": 1, "U8": 1, "BOOL": 1, "F4": 0.5, "U4": 0.5, "I4": 0.5}
EXPERT_RE = re.compile(r"\.experts?\.|block_sparse_moe\.(?:experts|w[123])|\.moe\.(?:experts|w[123])|"
                       r"feed_forward\.experts|\.mlp\.experts")
VISION_RE = re.compile(r"^(?:model\.)?(?:vision_tower|vision_model|visual|vision_encoder|multi_modal_projector|"
                       r"mm_projector|vision_embed|patch_merger|audio_tower|embed_vision|vision)\b|^model\.visual\.")


def read_header(path):
    """The safetensors header ({tensor: {dtype, shape}}) without reading any weights."""
    with open(path, "rb") as f:
        raw = f.read(8)
        if len(raw) != 8:
            raise ValueError("too short to be a safetensors file")
        n = struct.unpack("<Q", raw)[0]
        if n <= 0 or n > 32 * 1024 * 1024:
            raise ValueError("not a safetensors file")
        try:
            h = json.loads(f.read(n).decode("utf-8"))
        except RecursionError:
            raise ValueError("not a safetensors header (nested too deep)") from None
    if not isinstance(h, dict):
        raise ValueError("not a safetensors header")
    h.pop("__metadata__", None)
    return {k: v for k, v in h.items() if isinstance(v, dict)}


def _config(folder):
    """(config dict for the text model, whole config, mistral_format)."""
    cfg = _read(os.path.join(folder, "config.json"))
    if isinstance(cfg, dict):
        text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
        if isinstance(cfg.get("llm_config"), dict):
            text = cfg["llm_config"]
        return text, cfg, False
    params = _read(os.path.join(folder, "params.json"))
    if isinstance(params, dict):           # Mistral's own format (consolidated.safetensors + params.json)
        text = {"num_hidden_layers": params.get("n_layers"), "num_attention_heads": params.get("n_heads"),
                "num_key_value_heads": params.get("n_kv_heads"), "head_dim": params.get("head_dim"),
                "hidden_size": params.get("dim"), "architectures": ["Mistral (own format)"]}
        if params.get("vision_encoder"):
            params["vision_config"] = params["vision_encoder"]
        return text, params, True
    return {}, {}, False


def _int(v, default=0):
    """A whole number from a model's config, or default (Infinity, 1e400, negative or absurdly big numbers)."""
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return n if 0 <= n <= 2 ** 31 else default


def kv_bytes_per_token(text):
    """Bytes of KV cache each token of context takes (F16 cache), and how many layers have a sliding window
    (those stop growing at the window). Rough on purpose: it is a guide, not a promise."""
    layers = _int(text.get("num_hidden_layers") or text.get("n_layer") or text.get("num_layers"))
    heads = _int(text.get("num_attention_heads") or text.get("n_head"), 1) or 1
    kv_heads = _int(text.get("num_key_value_heads") or text.get("multi_query_group_num"), heads) or heads
    head_dim = _int(text.get("head_dim")) or (_int(text.get("hidden_size")) // heads if heads else 0)
    if not layers:
        return 0, 0, 0, 0
    if text.get("kv_lora_rank"):            # MLA (DeepSeek, Kimi, GLM-5...): a compressed cache
        per_layer = (_int(text.get("kv_lora_rank")) + _int(text.get("qk_rope_head_dim"), 64)) * 2
    else:
        per_layer = 2 * kv_heads * head_dim * 2
    full, sliding = layers, 0
    window = _int(text.get("sliding_window") or text.get("attention_window_size"))
    types = text.get("layer_types")
    pattern = text.get("hybrid_override_pattern")
    if isinstance(types, list) and types:
        full = sum(1 for t in types if t in ("full_attention", "attention", "global"))
        sliding = sum(1 for t in types if "sliding" in str(t) or t == "local")
    elif isinstance(pattern, str) and pattern:      # Nemotron-H style: '*' = attention, M = Mamba, - = MLP
        full = pattern.count("*")
    elif _int(text.get("sliding_window_pattern")) > 1 and window:
        n = _int(text.get("sliding_window_pattern"))
        full = layers // n
        sliding = layers - full
    elif str(text.get("model_type", "")).startswith("gemma2") and window:
        full, sliding = layers - layers // 2, layers // 2
    if text.get("attn_layer_period"):                # Jamba-style: one attention layer every N
        full = max(1, layers // max(1, _int(text.get("attn_layer_period"), 1)))
    if not window:
        full, sliding = full + sliding, 0
    return per_layer * full, per_layer * sliding, window, layers


def inspect(name):
    """What Make GGUF needs to know about one Hugging Face copy (name = 'org/model')."""
    org, _, mod = name.partition("/")
    rel = f"HuggingFace/{org}/{mod}"
    folder = os.path.join(MODELS_ROOT, rel)
    info = {"name": name, "rel": rel, "mod": mod, "ok": False, "blockers": [], "notes": []}
    if not org or not mod or "/" in mod or org.startswith(".") or mod.startswith(".") or not os.path.isdir(folder):
        info["blockers"].append("This model isn't in the archive's Hugging Face folder.")
        return info
    files = []
    for dirpath, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in names:
            files.append(os.path.relpath(os.path.join(dirpath, n), folder).replace(os.sep, "/"))
    st = sorted(f for f in files if f.endswith(".safetensors") and "/" not in f.strip("/")
                and not f.split("/")[-1].startswith(("optimizer", "training_args")))
    bins = [f for f in files if re.search(r"(?:pytorch_model|model)[-0-9of]*\.bin$", f)]
    text, cfg, mistral = _config(folder)
    # Mistral repos often carry the weights twice: Hugging Face shards and their own consolidated.safetensors.
    # Count only the set the converter reads: the index's files if there is one, else one of the two layouts.
    index = _read(os.path.join(folder, "model.safetensors.index.json"))
    listed = {v for v in (index or {}).get("weight_map", {}).values() if isinstance(v, str)} \
        if isinstance(index, dict) and isinstance(index.get("weight_map"), dict) else set()
    if mistral:
        st = [f for f in st if f.startswith("consolidated")] or st
    elif listed and listed <= set(st):
        st = sorted(listed)
    else:
        st = [f for f in st if not f.startswith("consolidated")] or st
    info["mistral_format"] = mistral
    archs = cfg.get("architectures") or text.get("architectures") if (cfg or text) else None
    arch = archs[0] if isinstance(archs, list) and archs and isinstance(archs[0], str) else ""
    info["arch"] = arch
    if not cfg:
        info["blockers"].append("No config.json: this doesn't look like a model in Hugging Face's format "
                                "(a GGUF repo, a LoRA or a dataset can't be converted).")
    if not st:
        if bins:
            info["blockers"].append("Only .bin weights (Python pickle files, which can run code). Make GGUF only "
                                    "converts .safetensors: look for a safetensors copy of this model.")
        elif cfg:
            info["blockers"].append("No .safetensors weights in the main folder.")
        return info
    params = experts = vision = 0
    src_bytes = 0
    dtypes = {}
    try:
        for f in st:
            fp = os.path.join(folder, f)
            src_bytes += os.path.getsize(fp)
            for tname, t in read_header(fp).items():
                n = 1
                for d in t.get("shape") if isinstance(t.get("shape"), list) else []:
                    if not isinstance(d, int) or d < 0 or d > 2 ** 40:
                        raise ValueError("a tensor shape that isn't sensible whole numbers")
                    n *= d
                if n > 2 ** 50:
                    raise ValueError("a tensor far bigger than any model")
                if VISION_RE.search(tname):
                    vision += n
                    continue
                params += n
                dtypes[t.get("dtype")] = dtypes.get(t.get("dtype"), 0) + n
                if EXPERT_RE.search(tname):
                    experts += n
    except (OSError, ValueError, KeyError, TypeError) as e:
        info["blockers"].append(f"A weights file couldn't be read ({e}). Is the download complete?")
        return info
    info.update(params=params, experts=experts, vision_params=vision, src_bytes=src_bytes,
                dtype=max(dtypes, key=dtypes.get) if dtypes else "")
    info["moe"] = experts > params * 0.3
    qc = cfg.get("quantization_config") if isinstance(cfg.get("quantization_config"), dict) else {}
    method = str(qc.get("quant_method") or "").lower()
    if method in ("gptq", "awq", "bitsandbytes", "aqlm", "hqq", "eetq", "exl2", "marlin", "quanto", "autoround",
                  "compressed-tensors", "torchao", "higgs", "vptq", "spqr"):
        info["blockers"].append(f"This is an already-quantized copy ({method}): its weights are packed, so neither "
                                "the sizes here nor llama.cpp's converter can read it properly. Convert the original "
                                "(unquantized) model instead.")
        return info
    has_vision = bool(vision) or isinstance(cfg.get("vision_config"), dict)
    info["vision"] = has_vision
    kv_full, kv_slide, window, layers = kv_bytes_per_token(text)
    info.update(kv_full=kv_full, kv_slide=kv_slide, window=window, layers=layers)
    if not kv_full and not kv_slide:
        info["notes"].append("The layer count isn't in config.json, so the memory figures leave out the context.")
    if info["dtype"] in ("F8_E4M3", "F8_E5M2", "F4", "U8", "I8", "U4", "I4"):
        info["notes"].append(f"The weights are stored as {info['dtype']}: the converter widens them to BF16 first, "
                             "which takes more room than the download did.")
    info["ok"] = True
    return info


def bf16_bytes(info):
    return int(info.get("params", 0) * 2)


def file_bytes(info, q):
    return int(info.get("params", 0) * BPW[q] / 8)


def mmproj_bytes(info):
    return int(info.get("vision_params", 0) * 2) if info.get("vision") else 0


def kv_gb(info, ctx):
    slide = min(ctx, info.get("window") or ctx)
    return (info.get("kv_full", 0) * ctx + info.get("kv_slide", 0) * slide) / GIB


def need(info, q, ctx, gpus=1):
    """(total GiB the model needs at this context, of which experts GiB)."""
    w = file_bytes(info, q) / GIB
    e = info.get("experts", 0) * BPW[q] / 8 / GIB if info.get("moe") else 0.0
    return w + kv_gb(info, ctx) + mmproj_bytes(info) / GIB + 1.0 + 0.5 * max(1, gpus), e


def verdict(info, q, ctx, server):
    """(rank, label) for this size on this machine: 3 GPU, 2 GPU + experts in RAM / GPU + RAM, 0 too big."""
    vram = servers.usable_vram(server)
    ram = float(server.get("ram_gb") or 0)
    if not vram and not ram:
        return None, "No specs"
    total, e = need(info, q, ctx, len(vram) or 1)
    if vram and total <= max(vram):
        return 3, "GPU"
    if len(vram) > 1 and total <= sum(vram):
        return 3, f"GPU (split over {len(vram)})"
    if e and vram and total - e <= sum(vram) and e <= ram * 0.75:
        return 2, "GPU + experts in RAM"
    if total <= sum(vram) + ram * 0.75:
        return 2, "GPU + RAM" if vram else "CPU only (RAM)"
    return 0, "Too big"


def table(info, items=None):
    """Rows for the page: one per size, with its file size, memory at each context, and each machine's verdict."""
    items = [s for s in (servers.load() if items is None else items) if servers.has_specs(s)]
    rows = []
    for q, bpw, note in QUANTS + [("BF16", 16.0, "Full precision, as converted. Mostly for making other sizes later.")]:
        r = {"q": q, "bpw": bpw, "note": note, "size": file_bytes(info, q), "need": {}, "fits": []}
        for ctx in CONTEXTS:
            r["need"][ctx] = round(need(info, q, ctx)[0], 1)
        for s in items:
            r["fits"].append({"server": s["name"],
                              "by_ctx": [dict(zip(("rank", "label"), verdict(info, q, ctx, s))) for ctx in CONTEXTS]})
        rows.append(r)
    return rows, [s["name"] for s in items]


# ---------- checks before queueing ----------
def blockers(info, supported=None, safety=None, pending=0, quants=(), keep_bf16=False):
    """Why this can't be queued now (empty = fine). safety = the Library's safety summary for the folder."""
    out = list(info.get("blockers") or [])
    if not info.get("ok"):
        return out
    if supported and info.get("arch") and not info.get("mistral_format") and info["arch"] not in supported:
        out.append(f"This llama.cpp doesn't know the model type {info['arch']} yet. A newer llama.cpp may "
                   "(GGUF_IMAGE in .env), or wait for someone to publish a GGUF of it.")
    if safety is not None and safety.get("state") != "ok":
        out.append({"none": "Not safety-scanned yet: scan it first (Scan on its Library row). The converter can run "
                            "Python that comes with a model, so it only works on models the scan passed.",
                    "partial": "Only partly safety-scanned: scan it fully first.",
                    "review": "The safety scan found something to review: look at Library > Safety first.",
                    "danger": "Quarantined by the safety scan: it won't be converted."}.get(
            safety.get("state"), "Not safety-checked yet."))
    if pending:
        out.append(f"{pending} file(s) of this model are still downloading or queued: convert it once they finish.")
    if not quants and not keep_bf16:
        out.append("Tick at least one size.")
    return out


def space_needed(info, quants, keep_bf16=False, mmproj=False):
    """Bytes the work needs on the disk at its peak: the BF16 plus every size, before the BF16 is removed."""
    only_q8 = list(quants) == ["Q8_0"] and not keep_bf16
    b = 0 if only_q8 else bf16_bytes(info)
    b += sum(file_bytes(info, q) for q in quants)
    if keep_bf16 and not _reflinks():
        b += bf16_bytes(info)       # no reflink here: the kept BF16 is copied in while its work copy still exists
    return b + (mmproj_bytes(info) if mmproj else 0)


def _reflinks():
    """Can this disk share data between files (Btrfs, XFS)? Then bringing the files in takes no extra room."""
    try:
        import dedup
        return bool(dedup.reflink_supported())
    except Exception:
        return False


def free_bytes():
    try:
        d = next((x for x in (os.path.join(MODELS_ROOT, OUT_REL), os.path.join(MODELS_ROOT, "LM_Studio"))
                  if os.path.isdir(x)), MODELS_ROOT)
        return shutil.disk_usage(d).free
    except OSError:
        return None


def rates():
    """Seconds per GB for converting and for making one size, from this NAS's last finished jobs."""
    got = {"convert_s_per_gb": [], "quant_s_per_gb": []}
    for st in states().values():
        for k in got:
            v = (st.get("rates") or {}).get(k)
            if st.get("status") == "done" and isinstance(v, (int, float)) and v > 0:
                got[k].append((st.get("finished") or 0, float(v)))
    out = dict(DEFAULT_RATES)
    for k, vals in got.items():
        if vals:
            last = sorted(v for _, v in sorted(vals)[-5:])
            out[k] = last[len(last) // 2]
    return out


def estimate_secs(info, quants, keep_bf16=False):
    r = rates()
    only_q8 = list(quants) == ["Q8_0"] and not keep_bf16
    t = info.get("src_bytes", 0) / 1e9 * r["convert_s_per_gb"]
    if not only_q8:
        t += bf16_bytes(info) / 1e9 * r["quant_s_per_gb"] * len(list(quants))
    if info.get("vision"):
        t += mmproj_bytes(info) / 1e9 * r["convert_s_per_gb"]
    return int(t) + 60


def _taken_by(name, jobs=None):
    """The sources already using nas-converted/<name>-GGUF: its gguf-source.json, and jobs not finished yet."""
    out = set()
    src = _read(os.path.join(MODELS_ROOT, OUT_REL, name + "-GGUF", "gguf-source.json"))
    if isinstance(src, dict) and isinstance(src.get("source"), str) and src["source"]:
        out.add(src["source"])
    for j in (listing() if jobs is None else jobs):
        if j.get("name") == name and j["status"] in ("queued", "running", "finishing", "cancelling") and j.get("src"):
            out.add(j["src"])
    return out


def out_name(info):
    """The folder name under nas-converted/: <model>-GGUF, or <org>-<model>-GGUF (then -2, -3...) when another
    model of the same name has the folder or is queued for it. One model's GGUFs never land in another's folder."""
    org = info["name"].split("/")[0]
    plain = re.sub(r"[^A-Za-z0-9._-]+", "-", info["mod"])[:100].strip("-.")    # cut, then trimmed, as the job's
    with_org = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{org}-{info['mod']}")[:116].strip("-.")   # folder is (_job_folder)
    names = [plain, with_org] + [f"{with_org}-{i}" for i in range(2, 50)]
    taken, jobs = {}, listing()     # the job list once, not once per name
    for name in names:          # a folder this model already has (or is queued for) comes first
        taken[name] = _taken_by(name, jobs)
        if info["rel"] in taken[name] and not (taken[name] - {info["rel"]}):
            return name
    for name in names:
        if not (taken[name] - {info["rel"]}):
            return name
    tail = "-" + _new_id()
    return with_org[:120 - len(tail)].strip("-.") + tail       # still within the 120 a job's folder is cut to


def existing(info):
    """Sizes of this model already made (file names in its nas-converted folder)."""
    d = os.path.join(MODELS_ROOT, OUT_REL, out_name(info) + "-GGUF")
    try:
        names = os.listdir(d)
    except OSError:
        return []
    return [q for q in BPW if any(n.endswith(f"-{q}.gguf") for n in names)]


# ---------- the queue ----------
def _new_id():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + "".join(random.choice(string.ascii_lowercase + string.digits)
                                                         for _ in range(4))


def again(info, quants, keep_bf16=False):
    """The ticked sizes that are already made (or queued) for this model: made again only when asked to."""
    have = set(existing(info))
    name = out_name(info)
    for j in listing():
        if j.get("name") == name and j["status"] in ("queued", "running", "finishing", "cancelling"):
            have.update(j.get("quants") or [])
            if j.get("keep_bf16"):
                have.add("BF16")
    return [q for q in list(quants) + (["BF16"] if keep_bf16 else []) if q in have]


def has_mmproj(info):
    """This model's vision projector is already in its nas-converted folder."""
    name = out_name(info)
    return os.path.isfile(os.path.join(MODELS_ROOT, OUT_REL, name + "-GGUF", f"mmproj-{name}-F16.gguf"))


def submit(info, quants, keep_bf16=False, mmproj=True, threads=None, replace=False):
    quants = [q for q, _, _ in QUANTS if q in quants]
    jid = _new_id()
    mmproj = bool(mmproj and info.get("vision"))
    with _lock:
        name = out_name(info)       # under the lock: two jobs queued together never get the same folder by mistake
        job = {"id": jid, "src": info["rel"], "name": name, "model": info["name"], "quants": quants,
               "keep_bf16": bool(keep_bf16), "mmproj": mmproj,
               "mistral_format": bool(info.get("mistral_format")), "threads": threads,
               "src_gb": round(info.get("src_bytes", 0) / 1e9, 2),
               "need_gb": round(space_needed(info, quants, keep_bf16, mmproj) / GIB, 1),
               "estimate_secs": estimate_secs(info, quants, keep_bf16), "replace": bool(replace),
               "created": time.time()}
        ensure_dirs()
        _write(_in("jobs", jid + ".json"), job)
    return job


def _jobs():
    """{id: job} as the app wrote them (in/jobs: only the app can write there)."""
    out = {}
    try:
        names = os.listdir(_in("jobs"))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json") and _valid_id(n[:-5]):
            j = _read(_in("jobs", n))
            if isinstance(j, dict):
                out[n[:-5]] = j
    return out


def _records():
    r = _read(_app("finished.json"), {})
    return r if isinstance(r, dict) else {}


def _record(jid, **kw):
    with _lock:
        r = _records()
        r[jid] = dict(kw, finished=time.time())
        _write(_app("finished.json"), r)
        return dict(r[jid])


def states():
    """{id: state}: the app's own record for finished jobs, else what the worker says (checked)."""
    rec = _records()
    out = {}
    for jid in _jobs():
        out[jid] = dict(rec[jid]) if isinstance(rec.get(jid), dict) else _worker_state(jid)
    return out


def listing():
    """Every job, newest first, with where it is."""
    sts = states()
    out = []
    for jid, job in sorted(_jobs().items(), reverse=True):
        st = sts.get(jid, {})
        status = st.get("status") or "queued"
        row = dict(job, id=jid, status="finishing" if status == "ready" else status,
                   step_label=st.get("step_label") or "", step_n=st.get("step_n") or 0, steps=len(st.get("steps") or []),
                   pct=st.get("pct") or 0, message=st.get("message") or "", warning=st.get("warning") or "",
                   frozen=st.get("frozen"), outputs=st.get("outputs") or [], out_dir=st.get("out_dir") or "",
                   started=st.get("started"), finished=st.get("finished"))
        row["created"] = _num(job.get("created"), 0)
        if row["status"] == "finishing":
            hold = _progress(jid).get("hold")
            row["message"] = _txt(hold, 300) if hold else "Copying into the LM Studio folder"
        if os.path.exists(_in("cancel", jid)) and row["status"] in ("queued", "running", "finishing"):
            row["status"] = "cancelling"
        if row["status"] == "running" and row["started"]:
            row["left"] = max(0, int((_num(job.get("estimate_secs"), 0)) - (time.time() - row["started"])))
        out.append(row)
    return out


def active_count():
    return sum(1 for j in listing() if j["status"] in ("queued", "running", "finishing", "cancelling"))


def _valid_id(jid):
    return bool(re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9]{4}", str(jid or "")))


def cancel(jid):
    if not _valid_id(jid) or jid not in _jobs():
        return False
    if states().get(jid, {}).get("status") in ("done", "failed", "cancelled"):
        return False
    ensure_dirs()
    try:        # in/ is the app's own folder; still never follow a link or overwrite
        os.close(os.open(_in("cancel", jid), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o640))
    except FileExistsError:
        pass
    return True


def _unlink_out(parts):
    """Remove a worker file: unlink never follows a link, and the folder is opened without following one."""
    try:
        fd = _out_fd(parts[:-1], directory=True) if len(parts) > 1 else os.open(_p("out"), _DIRFLAGS)
    except OSError:
        return
    try:
        os.unlink(parts[-1], dir_fd=fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def clear_finished():
    """Remove finished, failed and cancelled jobs from the list (their GGUFs stay, of course)."""
    n = 0
    with _lock:
        rec = _records()
        for jid, st in states().items():
            if st.get("status") in ("done", "failed", "cancelled") and _valid_id(jid):
                for p in (_in("jobs", jid + ".json"), _in("cancel", jid)):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                if _SAFE_FS:
                    _unlink_out(("state", jid + ".json"))
                    _unlink_out(("logs", jid + ".log"))
                rec.pop(jid, None)
                n += 1
        _write(_app("finished.json"), rec)
    return n


def log_text(jid, max_bytes=200_000):
    if not _valid_id(jid):
        return None
    raw = _out_bytes(("logs", jid + ".log"), max_bytes, tail=True)
    return raw.decode("utf-8", "replace") if raw else ""


# ---------- a job the worker has made: the app checks the files and copies them in (the worker can't) ----------
def _rm_work(jid):
    """Remove a job's work folder. Never raises: a folder that can't go (or is too deep to walk) stays behind,
    out of sight in .gguf-work, and the job is recorded before this is called."""
    work = os.path.join(MODELS_ROOT, WORK_REL, jid)
    try:
        if os.path.islink(work):
            os.unlink(work)
        elif os.path.isdir(work):
            shutil.rmtree(work)          # never follows links inside (fd-based on Linux)
    except Exception:
        pass


def _plain(path):
    """A plain file with one link (not a symlink, device, folder or hard link to something else)."""
    try:
        s = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(s.st_mode) and s.st_nlink == 1


def _lstat_at(fn, dfd):
    try:
        return os.stat(fn, dir_fd=dfd, follow_symlinks=False)
    except OSError:
        return None


def _plain_at(fn, dfd):
    """A plain file with one link (not a symlink, folder, device or hard link to something else), in dfd."""
    s = _lstat_at(fn, dfd)
    return bool(s) and stat.S_ISREG(s.st_mode) and s.st_nlink == 1


def _free_name_at(base, dfd):
    for i in range(1, 1000):
        n = base if i == 1 else f"{base}-{i}"
        if _lstat_at(n, dfd) is None:
            return n
    raise OSError("no free name for the old file")


try:
    import fcntl
except ImportError:             # Windows (PC/laptop mode has no Make GGUF)
    fcntl = None
FICLONE = 0x40049409            # Linux: the new file shares the data (Btrfs, XFS), no extra space, no reading


class _Hold(Exception):
    """Bringing the files in has to wait (paused, cancelled, not enough room, a disk error): the job stays ready,
    nothing the converter made is lost, and the app tries again later."""


_ficlone_failed = [False]


def _room(ofd, size, fn):
    """Raise _Hold when copying size bytes would eat into the space kept free for downloads."""
    try:
        v = os.fstatvfs(ofd)
        free = v.f_bavail * v.f_frsize
    except OSError:
        return
    if free - size < MIN_FREE_GB * GIB:
        raise _Hold(f"Waiting for room to copy {fn} in: it needs {size / GIB:.1f} GB more and "
                    f"{MIN_FREE_GB:.0f} GB is kept free for downloads ({free / GIB:.0f} GB free now).")


def _copy_in(fn, wfd, ofd, tmp, limit=None, stop=None):
    """Copy the worker's file fn into a NEW file tmp in the output folder, from an open handle: the result is a
    file the worker never held (it can't keep writing to it, as it could to a file that was only renamed).
    Opened without following a link and checked on the open file: anything but a plain single-link file is
    refused. Reflinked where the disk can (instant), else copied: exactly the size checked first, with the free
    space checked before anything is created and again every 256 MB. A file that changed meanwhile is refused."""
    try:
        os.unlink(tmp, dir_fd=ofd)          # a leftover from a copy cut short (the app's own name)
    except OSError:
        pass
    try:
        src = os.open(fn, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=wfd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
            # a link, a folder, a socket or a file the app may not read: the job fails (waiting won't fix it)
            raise ValueError(f"{fn} in the converter's work folder isn't a plain file") from None
        raise
    try:
        s = os.fstat(src)
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
            raise ValueError(f"{fn} in the converter's work folder isn't a plain file")
        if limit and s.st_size > limit:
            raise ValueError(f"{fn} is far bigger than this model's GGUFs can be ({s.st_size / GIB:.1f} GB)")
        reflink = fcntl is not None and hasattr(fcntl, "ioctl") and _reflinks() and not _ficlone_failed[0]
        if not reflink:
            _room(ofd, s.st_size, fn)       # before anything is written: a job waiting for room touches no disk
        dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o664, dir_fd=ofd)
        try:
            done = False
            if reflink:
                try:
                    fcntl.ioctl(dst, FICLONE, src)
                    done = True
                except OSError as e:
                    if e.errno in (errno.EOPNOTSUPP, errno.EXDEV, errno.EINVAL, errno.ENOTTY):
                        _ficlone_failed[0] = True   # no reflinks here: from now on room is checked before creating
                    _room(ofd, s.st_size, fn)
            if not done:            # no reflink on this disk: a real copy of exactly the size checked above
                left, pos, n = s.st_size, 0, 0
                while left > 0:
                    buf = os.pread(src, min(4 * 1024 * 1024, left), pos)
                    if not buf:
                        raise ValueError(f"{fn} shrank while it was being copied")
                    view = memoryview(buf)
                    while view:
                        view = view[os.write(dst, view):]
                    pos += len(buf)
                    left -= len(buf)
                    n += 1
                    if n % 64 == 0:                 # every 256 MB: Pause everything, Cancel, and the room left
                        why = stop() if stop else None
                        if why:
                            raise _Hold(why)
                        _room(ofd, left, fn)
                os.fsync(dst)
            os.fchmod(dst, 0o664)
            after = os.fstat(src)
            if os.fstat(dst).st_size != s.st_size or after.st_size != s.st_size or after.st_mtime_ns != s.st_mtime_ns:
                raise ValueError(f"{fn} changed while it was being copied")
        except BaseException:
            os.close(dst)
            try:
                os.unlink(tmp, dir_fd=ofd)
            except OSError:
                pass
            raise
        os.close(dst)
    finally:
        os.close(src)


def _progress(jid):
    """The app's own note on a job it is bringing in: {"moved": [names], "hold": why it waits, "retry": time}."""
    d = _read(_app("finishing-" + jid + ".json"), {})
    if isinstance(d, list):
        d = {"moved": d}
    d = d if isinstance(d, dict) else {}
    d["moved"] = [x for x in (d.get("moved") or []) if isinstance(x, str)]
    return d


def _clean_incoming(jid, ofd=None, folder=None):
    """Remove this job's half-copied .incoming- files (names the app picked, in a folder only the app writes)."""
    own = None
    try:
        if ofd is None:
            if not folder:
                return
            cfd = os.open(os.path.join(MODELS_ROOT, OUT_REL), _DIRFLAGS)
            try:
                ofd = own = os.open(folder, _DIRFLAGS, dir_fd=cfd)
            finally:
                os.close(cfd)
        for n in os.listdir(ofd):
            if n.startswith(f".incoming-{jid}-"):
                try:
                    os.unlink(n, dir_fd=ofd)
                except OSError:
                    pass
    except OSError:
        pass
    finally:
        if own is not None:
            os.close(own)


def _drop_claim(src, ofd=None, folder=None):
    """A folder this job claimed but put no GGUF in: its gguf-source.json (only if it names this model, lists no
    files and is the only thing there) goes, then the folder. Nothing else is touched."""
    own = None
    try:
        if ofd is None:
            if not folder:
                return
            cfd = os.open(os.path.join(MODELS_ROOT, OUT_REL), _DIRFLAGS)
            try:
                ofd = own = os.open(folder, _DIRFLAGS, dir_fd=cfd)
            finally:
                os.close(cfd)
        if _plain_at("gguf-source.json", ofd):
            fd = os.open("gguf-source.json", os.O_RDONLY | _NOFOLLOW, dir_fd=ofd)
            with os.fdopen(fd, "rb") as f:
                d = json.loads(f.read(1024 * 1024).decode("utf-8"))
            if isinstance(d, dict) and d.get("source") == src and not d.get("files") \
                    and os.listdir(ofd) == ["gguf-source.json"]:     # nothing else there: else the claim stays
                os.unlink("gguf-source.json", dir_fd=ofd)
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if own is not None:
            os.close(own)
    if folder:
        try:
            os.rmdir(os.path.join(MODELS_ROOT, OUT_REL, folder))     # only if empty
        except OSError:
            pass


def _job_folder(job):
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(job.get("name") or ""))[:120].strip("-.")   # as out_name: cut, trim
    return name, name + "-GGUF"


def finalize(jid, job, st, stop=None):
    """Bring a ready job's files from .gguf-work/<id>/ into nas-converted/<name>-GGUF/. The worker can write
    .gguf-work, so nothing there is trusted: the folders are opened once without following links, every step goes
    through those folder handles, only the names this job should have made are taken, each as a NEW file copied
    (reflinked) from a plain file (so the worker never holds the final file), nothing is overwritten (an existing
    file is kept as .old-<date>, only once the new one is in place), and the folder must not hold another model's
    GGUFs. The worker can't write the output folder at all. If it has to wait (Pause everything, Cancel, no room,
    a disk error) the job stays ready with nothing lost and None is returned. Otherwise returns the app's record."""
    name, folder = _job_folder(job)
    progress = _app("finishing-" + jid + ".json")   # the app's own note: files already brought in, why it waits
    if os.path.exists(_in("cancel", jid)):
        _clean_incoming(jid, folder=folder if name else None)
        kept = _progress(jid)["moved"] if name else []
        if name and not kept:
            _drop_claim(str(job.get("src") or ""), folder=folder)
        # files already brought in stay (the folder's gguf-source.json lists them): recorded so they are scanned
        rec = _record(jid, status="cancelled", message="Cancelled" + (f": {len(kept)} file(s) already in place were kept"
                                                                   if kept else ""),
                outputs=[f"{OUT_REL}/{folder}/{fn}" for fn in kept], out_dir=f"{OUT_REL}/{folder}" if kept else "")
        _rm_work(jid)
        _rm_quiet(progress)
        _holds.pop(jid, None)
        return rec
    src = str(job.get("src") or "")
    fds, done_before = [], []

    def fail(msg, moved=()):
        _clean_incoming(jid, ofd=fds[3] if len(fds) > 3 else None, folder=None if len(fds) > 3 else
                        (folder if name else None))
        rec = _record(jid, status="failed", message=msg, rates=st.get("rates") or {},
                      outputs=[f"{OUT_REL}/{folder}/{fn}" for fn in moved])
        if len(fds) > 3 and not moved and not done_before:
            _drop_claim(src, ofd=fds[3])            # its own empty claim; then the folder, only if empty
            try:
                os.rmdir(folder, dir_fd=fds[0])
            except OSError:
                pass
        _holds.pop(jid, None)
        _rm_work(jid)
        _rm_quiet(progress)
        return rec
    def hold(why):
        """A disk or permission error before anything moved: the job stays ready, the work files stay."""
        _holds[jid] = time.time() + 600
        note = _progress(jid)
        if note.get("hold") != why:
            try:
                _write(progress, {"moved": note["moved"], "hold": why})
            except OSError:
                pass
        return None
    if not name or not src.startswith("HuggingFace/"):
        return fail("The request was not valid.")
    want = [f"{name}-{q}.gguf" for q, _, _ in QUANTS if q in (job.get("quants") or [])]
    if job.get("keep_bf16"):
        want.append(f"{name}-BF16.gguf")
    mm = f"mmproj-{name}-F16.gguf" if job.get("mmproj") else None
    # no single output can be bigger than everything the job was sized for (plus room for an estimate's error)
    limit = int(max(1.0, _num(job.get("need_gb"), 0) or 0) * GIB * 1.5 + 2 * GIB) if "need_gb" in job else None
    build = worker().get("build") or ""            # before anything moves: nothing below may fail halfway on it
    note = _progress(jid)
    done_before = note["moved"]
    try:
        try:
            cfd = os.open(os.path.join(MODELS_ROOT, OUT_REL), _DIRFLAGS)
            fds.append(cfd)
            gfd = os.open(".gguf-work", _DIRFLAGS, dir_fd=cfd)
            fds.append(gfd)
            wfd = os.open(jid, _DIRFLAGS, dir_fd=gfd)      # a link instead of the job's folder: refused here
            fds.append(wfd)
            try:
                os.mkdir(folder, 0o775, dir_fd=cfd)
            except FileExistsError:
                pass
            ofd = os.open(folder, _DIRFLAGS, dir_fd=cfd)
            fds.append(ofd)
        except OSError as e:
            # /models is a mount point, so it always "exists": only the app's archive check says it is really there
            gone = e.errno == errno.ENOENT and _archive_connected()
            if e.errno in (errno.ELOOP, errno.ENOTDIR) or gone:      # the work folder is gone (archive mounted)
                return fail("The converter's work folder or nas-converted/" + folder + " isn't a plain folder "
                            "(or the job's work folder is gone): nothing was moved.")
            return hold(f"Can't open nas-converted/{folder} ({e}); if it says permission denied, run "
                        "prepare-dirs.sh (see the commands on this page). Trying again in 10 minutes.")
        owner = None
        if _plain_at("gguf-source.json", ofd):
            try:
                fd = os.open("gguf-source.json", os.O_RDONLY | _NOFOLLOW, dir_fd=ofd)
                with os.fdopen(fd, "rb") as f:
                    owner = json.loads(f.read(1024 * 1024).decode("utf-8"))
            except (OSError, ValueError, RecursionError):
                owner = None
        owner = owner if isinstance(owner, dict) else None
        if owner and owner.get("source") and owner["source"] != src:
            return fail(f"nas-converted/{folder}/ holds GGUFs of another model ({owner['source']}): nothing was put "
                        "there. Clear this job and make it again (it then gets its own folder).")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        moved, warning, err = [], st.get("warning") or "", None
        before = [x for x in ((owner or {}).get("files") or []) if isinstance(x, str) and _plain_at(x, ofd)]

        written = [owner]

        def claim():
            """gguf-source.json names this model and every file in place: written before the first file comes in
            and after each one, so the folder is never left looking free (also after a cancel or a crash)."""
            files = sorted(set(before) | {x for x in done_before if _plain_at(x, ofd)} | set(moved))
            have = written[0] or {}
            made_with = build or have.get("llama_cpp") or ""      # an unknown build never blanks a known one
            if have.get("source") == src and have.get("llama_cpp") == made_with and have.get("files") == files:
                return                  # unchanged: not rewritten (a job waiting for room writes nothing)
            data = {"made_by": "AI Models NAS Sync, Make GGUF", "source": src, "llama_cpp": made_with,
                    "files": files, "made": time.strftime("%Y-%m-%d %H:%M:%S")}
            _write_at(ofd, "gguf-source.json", data)
            written[0] = data
        try:
            claim()
        except OSError as e:
            return hold(f"Writing gguf-source.json in nas-converted/{folder}/ failed ({e}): "
                        "trying again in 10 minutes.")
        for fn in want + ([mm] if mm else []):
            if fn in done_before and _plain_at(fn, ofd):
                moved.append(fn)                         # brought in before a restart (the app's own record)
                continue
            if _lstat_at(fn, wfd) is None:
                if fn == mm and fn not in (st.get("files") or []):
                    continue                             # the projector failed: the worker's warning says so
                err = f"{fn} is missing from the converter's work folder."
                break
            tmp = f".incoming-{jid}-{fn}"
            try:
                _copy_in(fn, wfd, ofd, tmp, limit=limit, stop=stop)
                if _lstat_at(fn, ofd) is not None:       # never overwrite: the old file is kept aside for you to delete
                    os.rename(fn, _free_name_at(f"{fn}.old-{stamp}", ofd), src_dir_fd=ofd, dst_dir_fd=ofd)
                os.rename(tmp, fn, src_dir_fd=ofd, dst_dir_fd=ofd)
            except ValueError as e:                      # the converter's file itself is wrong: the job fails
                err = str(e)
                break
            except (_Hold, OSError) as e:                # wait and try again: nothing the converter made is lost
                _clean_incoming(jid, ofd=ofd)
                why = str(e) if isinstance(e, _Hold) else f"Copying {fn} in failed ({e}): trying again in 10 minutes."
                wait = not isinstance(e, _Hold) or why.startswith("Waiting for room")
                _holds[jid] = time.time() + 600 if wait else 0      # in memory: a job that waits writes nothing
                note = _progress(jid)
                if note.get("hold") != why or sorted(note["moved"]) != sorted(set(moved) | set(done_before)):
                    try:
                        _write(progress, {"moved": sorted(set(moved) | set(done_before)), "hold": why})
                    except OSError:
                        pass            # the app's data volume full or read-only: still only a wait
                return None
            moved.append(fn)
            try:
                claim()                 # gguf-source.json (next to the files) is the record that counts
            except OSError:
                pass
            try:
                _write(progress, {"moved": moved})
            except OSError:
                pass
            try:
                os.unlink(fn, dir_fd=wfd)
            except OSError:
                pass
        # the record of what is in the folder (already written as each file came in), then the licence
        try:
            claim()
        except OSError as e:
            err = err or f"Writing gguf-source.json failed: {e}"
        if moved:
            _licences(src, ofd)             # the licence travels with GGUFs, never into a folder left without any
        if err:
            return fail(err, moved)
        _clean_incoming(jid, ofd=ofd)
        outputs = [f"{OUT_REL}/{folder}/{fn}" for fn in moved]
        rec = _record(jid, status="done", message="Done", warning=warning, outputs=outputs,
                      out_dir=f"{OUT_REL}/{folder}", rates=st.get("rates") or {}, started=st.get("started"), pct=100)
    finally:
        for fd in fds:
            os.close(fd)
    _rm_quiet(progress)
    _holds.pop(jid, None)
    _rm_work(jid)
    return rec


_connected = [None]     # the app's storage.connected (set by start_watcher); None = no such check (tests)


def _archive_connected():
    try:
        return bool(_connected[0]()) if _connected[0] else os.path.isdir(MODELS_ROOT)
    except Exception:
        return False


_out_made = [False]     # nas-converted/.gguf-work made this run (lazily, once the archive is there)
_hold_said = {}         # job id -> the last disk error printed (said once, not every 10 minutes)
_holds = {}     # job id -> when to try again (no room, a disk error): kept in memory, so a waiting job writes nothing


def _rm_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _licences(src, ofd):
    """The licence and model card travel with the GGUFs; a file already there is left alone. Never raises: a
    copy that fails is removed, and the GGUFs are recorded whatever happens here."""
    src_abs = os.path.join(MODELS_ROOT, src)
    try:
        names = sorted(os.listdir(src_abs))
    except OSError:
        return
    for n in names:
        p = os.path.join(src_abs, n)
        try:
            if not ((n.upper().startswith(("LICENSE", "LICENCE", "NOTICE", "USE_POLICY")) or n == "README.md")
                    and _plain(p) and os.path.getsize(p) < 2 * 1024 ** 2):
                continue
            fd = os.open(n, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o664, dir_fd=ofd)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "wb") as out, open(p, "rb") as f:
                shutil.copyfileobj(f, out)
        except OSError:
            try:
                os.unlink(n, dir_fd=ofd)        # no half licence left behind
            except OSError:
                pass


def _write_at(dfd, name, data):
    tmp = f".{name}.{os.getpid()}-{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o664, dir_fd=dfd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)  # never left next to the GGUFs (it would also keep a claim from looking empty)
        except OSError:
            pass
        raise


_finish_lock = threading.Lock()      # one pass at a time; the job list lock is NOT held while files are copied


def finish_ready(on_done=None, paused=None):
    """Every job the worker has made and the app hasn't brought in yet; also closes a cancelled job the converter
    can't close itself (not started, or the converter isn't running). While Pause everything is on (paused()
    returns something) nothing is copied; a copy already going stops at the next 256 MB and carries on later."""
    if not _finish_lock.acquire(blocking=False):
        return []
    try:
        done, todo = [], []
        with _lock:                     # only to read the lists: quick
            rec = _records()
            jobs = [(jid, job) for jid, job in _jobs().items() if jid not in rec]
        alive = None
        for jid, job in jobs:
            try:
                st = _worker_state(jid)
                if os.path.exists(_in("cancel", jid)):
                    if alive is None:
                        alive = bool(worker().get("ok"))
                    if st.get("status") in (None, "queued") or (st.get("status") == "running" and not alive):
                        _record(jid, status="cancelled", message="Cancelled")
                        _rm_work(jid)
                        continue
                if st.get("status") == "ready":
                    todo.append((jid, job, st))
            except Exception:
                continue

        def stop_why(jid):
            def f():
                if os.path.exists(_in("cancel", jid)):
                    return "Cancelling"
                if paused and paused():
                    return "Paused (Pause everything): carries on when it is lifted."
                return None
            return f
        here = None                     # the archive is asked only when a job is about to be brought in
        for jid, job, st in todo:
            if not os.path.exists(_in("cancel", jid)):
                if paused and paused():
                    continue
                if _holds.get(jid, 0) > time.time():
                    continue
            if here is None:
                here = _archive_connected()
                if here and not _out_made[0]:
                    ensure_out_dir()            # once, and never into an empty mount point
                    _out_made[0] = True
            if not here:
                break                           # the archive is away: the job stays ready, nothing is lost
            try:
                r = finalize(jid, job, st, stop=stop_why(jid))
            except OSError as e:        # a disk error (the app's data volume full...): wait, never fail the job
                _holds[jid] = time.time() + 600
                if _hold_said.get(jid) != str(e):
                    _hold_said[jid] = str(e)
                    print(f"Make GGUF: bringing in {jid} waits ({e}); trying again every 10 minutes", flush=True)
                continue
            except Exception as e:      # one bad job never blocks the others; files already in place are kept
                _, fold = _job_folder(job)
                kept = _progress(jid)["moved"]
                try:
                    _record(jid, status="failed", message=f"Bringing the files in failed: {e}",
                            outputs=[f"{OUT_REL}/{fold}/{fn}" for fn in kept])
                except OSError:         # the record can't be written: hold, the other jobs still get their turn
                    _holds[jid] = time.time() + 600
                    continue
                _rm_quiet(_app("finishing-" + jid + ".json"))
                _rm_work(jid)
                r = _records().get(jid)
            if r is not None:
                done.append((jid, r))
    finally:
        _finish_lock.release()
    for jid, r in done:
        if on_done and r.get("outputs"):
            on_done(jid, r)
    return done


_pause_sent = ["?"]     # what in/pause.json was last set to ("?" = not known yet: read it once)


def sync_pause(p):
    """Copy the app's "Pause everything" (storage.paused(): None or {"since", "until"}) into in/pause.json,
    the only place the worker can see it. Writes only when it changed; what it holds is kept in memory."""
    want = {"on": True, "since": p.get("since"), "until": p.get("until")} if p else None
    path = _in("pause.json")
    if _pause_sent[0] == "?":
        have = _read(path)
        _pause_sent[0] = have if isinstance(have, dict) and have.get("on") else None
    if want == _pause_sent[0]:
        return
    _pause_sent[0] = "?"        # if the write fails, read the file again next time
    if want:
        _write(path, want)
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    _pause_sent[0] = want


def start_watcher(on_done, paused=None, every=5, connected=None):
    """Every 5 s: copy the pause state for the worker (from memory: a write only when it changes) and move the
    files of jobs the worker has made. With no jobs open it looks only once a minute (reads only). While the
    archive isn't connected (connected() false) nothing is brought in, so a ready job keeps its files."""
    _connected[0] = connected       # asked only when a job is about to be brought in: an idle app never reads
                                    # the archive (its disks can sleep)

    def loop():
        last, open_jobs = 0.0, False
        while True:
            try:
                if paused:
                    sync_pause(paused())
            except Exception:       # in/ not writable: the files still come in
                pass
            try:
                if open_jobs or time.time() - last >= 60:
                    last = time.time()
                    finish_ready(on_done, paused=paused)
                    open_jobs = bool(active_count())
            except Exception:       # never let the watcher die
                pass
            time.sleep(every)
    threading.Thread(target=loop, daemon=True, name="gguf-watch").start()


def _sh(path):
    """A path ready to paste into a shell: quoted when it needs it (spaces...), a leading ~/ left to the shell."""
    import shlex
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def fix_commands(why, standalone=False):
    """Step-by-step commands for the page when the converter isn't running."""
    if standalone:
        return None
    online = [f"cd {_sh(HOST_APP_DIR + '/nas')}",
              "sudo sh prepare-dirs.sh      # the folders the converter writes to, owned by the app's user",
              "sudo docker compose -f compose.nas.yaml pull gguf-worker",
              "sudo docker compose -f compose.nas.yaml up -d gguf-worker",
              "sudo docker logs --tail 20 ai-models-nas-sync-gguf     # should say: Make GGUF worker ready"]
    tag = IMAGE.rsplit("/", 1)[-1]
    from offline import _image_stem      # the name the Offline kit saves it under
    saved = _image_stem(IMAGE)
    imgs = _sh(HOST_MODELS_DIR + "/offline/docker-images")      # quoted; the * stays outside the quotes
    offline = [f"ls -t {imgs}/{saved}__*.tar.gz      # the copies the Offline kit saved, newest first",
               f"gunzip -c \"$(ls -t {imgs}/{saved}__*.tar.gz | head -n 1)\" | sudo docker load",
               f"cd {_sh(HOST_APP_DIR + '/nas')} && sudo sh prepare-dirs.sh",
               "sudo docker compose -f compose.nas.yaml up -d --pull never gguf-worker"]
    return {"online": online, "offline": offline, "image": IMAGE, "tag": tag}
