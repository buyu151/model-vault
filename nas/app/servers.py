"""The AI servers and PCs that run models, with the specs that decide which models fit on them.

Kept in DATA_DIR/servers.json and edited on the Servers page. Until something is saved, two example
servers are shown, to be edited to match your own machines.

Fit is a rough estimate from file sizes, not a promise:
  need = weights x 1.1 + 1.5 GB (context cache and buffers at a modest context length)
  GPU         need fits in the largest GPU, or across all GPUs (llama.cpp / LM Studio can split layers)
  GPU + RAM   need fits in all VRAM plus 75% of the RAM: runs with layers or experts in RAM, much slower
  Colibri     the weights fit on the server's SSD space for models and VRAM + RAM is at least 10% of them:
              Colibri streams the rest from the SSD, so it runs, slowly (MoE models suit it best)
"""
import json
import os
import re
import shutil
import threading
import time

DATA_DIR = os.environ.get("DATA_DIR", "/data")
PATH = os.path.join(DATA_DIR, "servers.json")
GIB = 1024 ** 3
LEVELS = {3: "GPU", 2: "GPU + RAM", 1: "Colibri", 0: "Too big"}
SHORT = {3: "GPU", 2: "+RAM", 1: "Colibri", 0: "no"}
_lock = threading.Lock()

# Examples shown until you save your own servers on the Servers page.
SEED = [
    {"name": "GPU-SERVER", "role": "Example: a server with two 24 GB GPUs", "cpu": "AMD Ryzen 9", "ram_gb": 128,
     "gpus": [{"name": "RTX 3090", "vram_gb": 24}, {"name": "RTX 3090", "vram_gb": 24}],
     "ssd_gb": 5000, "os": "Ubuntu 24.04", "backend": "CUDA",
     "notes": "Example: edit it to match your machine, or remove it."},
    {"name": "DESKTOP", "role": "Example: a desktop with one 16 GB GPU", "cpu": "Intel Core i7", "ram_gb": 32,
     "gpus": [{"name": "RTX 5060 Ti", "vram_gb": 16}], "ssd_gb": 1000, "os": "Windows 11", "backend": "CUDA",
     "notes": "Example: edit it to match your machine, or remove it."},
]


# ---------- storage ----------
_error = {"msg": ""}


def load():
    """The saved list, or the example seed when nothing is saved yet. A file that can't be read is kept as
    servers.json.bad-<date> (and the error shown); an entry with a bad value is skipped, the rest kept."""
    with _lock:
        if not os.path.exists(PATH):
            if not os.path.exists(PATH + ".unreadable"):
                _error["msg"] = ""     # else keep showing why, until the next save
            return [_clean(s) for s in SEED]
        try:
            with open(PATH, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                raise ValueError("not a list of servers")
        except (OSError, ValueError) as e:
            bad = f"{PATH}.bad-{time.strftime('%Y%m%d-%H%M%S')}"
            try:
                shutil.copy2(PATH, bad)
                os.replace(PATH, PATH + ".unreadable")
            except OSError:
                pass
            _error["msg"] = (f"servers.json couldn't be read ({e}). It was kept as {os.path.basename(bad)}; "
                             "the example list is shown until you save.")
            return [_clean(s) for s in SEED]
        out, skipped = [], []
        for s in data:
            try:
                if isinstance(s, dict) and s.get("name"):
                    out.append(_clean(s))
            except (ValueError, TypeError):
                skipped.append(str(s.get("name") if isinstance(s, dict) else s)[:40])
        _error["msg"] = (f"Skipped {', '.join(skipped)}: a value in servers.json isn't valid. Fix it there or add it again."
                         if skipped else "")
        return out


def error():
    return _error["msg"]


def _save(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, PATH)
    try:
        os.remove(PATH + ".unreadable")       # its copy stays as servers.json.bad-<date>
    except OSError:
        pass
    _error["msg"] = ""


def _num(v, lo=0, hi=100000):
    try:
        x = float(str(v).strip() or 0)
    except ValueError:
        raise ValueError(f"Not a number: {v}")
    if not lo <= x <= hi:
        raise ValueError(f"Out of range: {v}")
    return int(x) if x == int(x) else x


def _clean(s):
    gpus = []
    for g in s.get("gpus") or []:
        if isinstance(g, dict) and _num(g.get("vram_gb") or 0, 0, 1024) > 0:
            gpus.append({"name": str(g.get("name") or "GPU")[:60], "vram_gb": _num(g.get("vram_gb"), 0, 1024)})
    return {"name": str(s.get("name") or "").strip()[:40], "role": str(s.get("role") or "")[:80],
            "cpu": str(s.get("cpu") or "")[:80], "ram_gb": _num(s.get("ram_gb") or 0, 0, 16384),
            "gpus": gpus, "ssd_gb": _num(s.get("ssd_gb") or 0, 0, 1000000), "os": str(s.get("os") or "")[:80],
            "backend": str(s.get("backend") or "")[:40], "notes": str(s.get("notes") or "")[:300]}


def parse_gpus(text):
    """One GPU per line: "RTX 3090, 24" or "RTX 3090 24 GB" -> [{name, vram_gb}]."""
    out = []
    for line in (text or "").replace(";", "\n").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(.*?)[,:\s]+(\d+(?:\.\d+)?)\s*(?:GB|G|GiB)?$", line, re.I)
        if not m:
            raise ValueError(f'GPU line "{line}": write the name, then the VRAM in GB, e.g. "RTX 3090, 24"')
        out.append({"name": m.group(1).strip(" ,:") or "GPU", "vram_gb": _num(m.group(2), 0.5, 1024)})
    return out


def upsert(old_name, form):
    s = _clean({"name": form.get("name"), "role": form.get("role"), "cpu": form.get("cpu"),
                "ram_gb": form.get("ram_gb"), "gpus": parse_gpus(form.get("gpus")), "ssd_gb": form.get("ssd_gb"),
                "os": form.get("os"), "backend": form.get("backend"), "notes": form.get("notes")})
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", s["name"]):
        raise ValueError("Give the server a name (letters, numbers, spaces, . _ -).")
    items = load()
    with _lock:
        if any(x["name"].lower() == s["name"].lower() and x["name"] != old_name for x in items):
            raise ValueError(f"There is already a server called {s['name']}.")
        i = next((n for n, x in enumerate(items) if x["name"] == old_name), None) if old_name else None
        if i is None:
            items.append(s)
        else:
            items[i] = s
        _save(items)
    return s


def delete(name):
    items = load()
    with _lock:
        _save([x for x in items if x["name"] != name])


# ---------- fit ----------
def fit(size, server):
    """Rank 0-3 (see LEVELS) for weights of `size` bytes on `server`. None when the server has no specs."""
    vram = [float(g["vram_gb"]) for g in server.get("gpus") or []]
    ram = float(server.get("ram_gb") or 0)
    if not vram and not ram:
        return None
    gib = size / GIB
    need = gib * 1.1 + 1.5
    if vram and (need <= max(vram) or need <= sum(vram)):
        return 3
    if need <= sum(vram) + ram * 0.75:
        return 2
    ssd = float(server.get("ssd_gb") or 0) * 1e9 / GIB
    if ssd and gib <= ssd * 0.95 and sum(vram) + ram >= gib * 0.10:
        return 1
    return 0


def label(rank, size, server):
    if rank is None:
        return "No specs"
    if rank == 3:
        vram = [float(g["vram_gb"]) for g in server.get("gpus") or []]
        if size / GIB * 1.1 + 1.5 > max(vram) and len(vram) > 1:
            return f"GPU (split over {len(vram)})"
    return LEVELS[rank]


SPLIT_RE = re.compile(r"-\d{5}-of-\d{5}(?=\.gguf$)", re.I)
WEIGHT_EXT = (".safetensors", ".sft", ".bin", ".pth", ".pt", ".ckpt")


def _key(rel):
    """The variant a model file belongs to, or None (vision projectors, configs, other files)."""
    low = rel.lower()
    name = rel.rsplit("/", 1)[-1]
    if low.endswith(".gguf"):
        if "mmproj" in name.lower():
            return None
        base = SPLIT_RE.sub("", rel)
        return ("gguf-aux" if _aux(base, None) else "gguf", base)
    if low.endswith(WEIGHT_EXT) and "/blobs/" not in "/" + low \
            and not any(p in low for p in ("optimizer", "training_args", "rng_state")):
        # one variant per folder and format: a repo with both .safetensors and pytorch_model*.bin holds two copies
        ext = os.path.splitext(low)[1]
        fmt = {".sft": "safetensors", ".safetensors": "safetensors", ".pt": "pth"}.get(ext, ext.lstrip("."))
        return ("weights:" + fmt, rel.rsplit("/", 1)[0] if "/" in rel else "")
    return None


def _label(key):
    kind, k = key
    if kind.startswith("gguf"):
        name = k.rsplit("/", 1)[-1][:-5]
        return Label(_quant(k) or "?", name, kind == "gguf-aux")
    fmt = kind.split(":", 1)[1]
    return (k + "/" if k else "") + ("weights" if fmt == "safetensors" else f"weights (.{fmt})")


def groups(files):
    """{relative path: (variant label, variant bytes)} for each model file in [(path, bytes)]."""
    sums, keys = {}, {}
    for rel, size in files:
        k = _key(rel)
        if k:
            sums[k] = sums.get(k, 0) + size
            keys[rel] = k
    out = {}
    for rel, k in keys.items():
        lab = _label(k)
        if k[0] == "gguf" and _aux(k[1], sums[k]):    # an MTP / NextN head too small to be the whole model
            lab = Label(lab, lab.full, True)
        out[rel] = (lab, sums[k])
    return out


def variants(files):
    """Ways to run one model folder: [(label, bytes)] from [(relative path, bytes)].
    Each GGUF quant (all parts of a split file together, vision projectors left out) is one variant;
    the safetensors (or .bin) weights in one folder together are another."""
    return sorted(set(groups(files).values()))


class Label(str):
    """A variant's short label (the quant, such as Q4_K_M), with the full file name for tooltips,
    and aux=True for draft / MTP heads that only speed up another model and can't run on their own."""
    def __new__(cls, text, full=None, aux=False):
        o = super().__new__(cls, text)
        o.full, o.aux = full or str(text), aux
        return o


# quant tags as llama.cpp, Unsloth, bartowski and others write them: Q4_K_M, IQ2_XXS, Q4_0_4_8, TQ1_0, UD-Q4_K_XL, F16, MXFP4_MOE...
QUANT_RE = re.compile(r"(?i)(?<![A-Za-z0-9])((?:UD-)?(?:I?Q[1-8](?:_[A-Za-z0-9]+)*|TQ[12]_[0-9]|BF16|FP16|F16|F32|FP32|FP8"
                      r"|MXFP4(?:_MOE)?|NVFP4|[1-8]bit))(?![A-Za-z0-9])")
# speculative-decoding heads that aren't runnable on their own (draft models are, so they aren't listed)
AUX_RE = re.compile(r"(?i)(?<![A-Za-z0-9])(eagle\d*|medusa|dflash|assistant-head)(?![A-Za-z0-9])")
HEAD_RE = re.compile(r"(?i)(?<![A-Za-z0-9])(?:fast)?(mtp|nextn)(?![A-Za-z0-9])")
PARAMS_RE = re.compile(r"(?i)(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)B(?![A-Za-z0-9])")


def _quant(path):
    """The quant tag in a GGUF file name (the last one, as in Model-i1-Q4_K_M), or "" when there's none."""
    name = path.rsplit("/", 1)[-1]
    name = name[:-5] if name.lower().endswith(".gguf") else name
    found = QUANT_RE.findall(name)
    return found[-1].upper() if found else ""


def _aux(path, size):
    """True for a speculative-decoding head that can't load on its own. Named EAGLE, Medusa, DFlash: always.
    (Draft *models*, such as Qwen3-0.6B-Draft, are complete small models, so "draft" alone doesn't count.)
    Named MTP or NextN: only when it's far too small for the model's size in its name
    (some full GGUFs keep their MTP layers and say so in the name)."""
    name = path.rsplit("/", 1)[-1]
    if AUX_RE.search(name):
        return True
    if SPLIT_RE.search(name):       # one part of a split file: its size says nothing about the whole model
        size = None
    if size is None or not HEAD_RE.search(name):
        return False
    m = PARAMS_RE.search(name)
    # even a 1.5-bit quant of the whole model needs ~0.19 bytes per parameter
    return bool(m) and size < float(m.group(1)) * 1e9 * 0.15


def best(vars_, server):
    """(rank, variant label, bytes) of the variant that runs best on server: highest rank, then biggest."""
    top = None
    runnable = [v for v in vars_ if not getattr(v[0], "aux", False)]
    for lab, size in runnable or vars_:
        r = fit(size, server)
        if r is None:
            return None
        k = (r, size if r else -size)
        if top is None or k > top[0]:
            top = (k, r, lab, size)
    return top and (top[1], top[2], top[3])


def summary(vars_, items):
    """Per server: {name: {"rank", "label", "variant", "size"}} for one model."""
    out = {}
    for s in items:
        b = best(vars_, s) if vars_ else None
        if b is None:
            continue
        rank, lab, size = b
        if getattr(lab, "aux", False):      # only draft / MTP heads here: nothing that runs on its own
            out[s["name"]] = {"rank": 0, "label": "Draft or MTP head only", "variant": lab, "size": size,
                              "aux": True, "full": lab.full}
            continue
        out[s["name"]] = {"rank": rank, "label": label(rank, size, s), "variant": lab, "size": size,
                          "full": getattr(lab, "full", str(lab))}
    return out


def find(items, name):
    """The Servers entry for a PC name: case, spaces, dashes and underscores don't matter (GPU-PC = gpu pc)."""
    k = re.sub(r"[\s_-]+", "", name or "").lower()
    return next((s for s in items if re.sub(r"[\s_-]+", "", s["name"]).lower() == k), None)


def has_specs(server):
    return bool(server and (server.get("gpus") or server.get("ram_gb")))


def attr(fits):
    """data-fit attribute: "GPU-SERVER:3 DESKTOP:2"."""
    return " ".join(f"{n.replace(' ', '_')}:{v['rank']}" for n, v in fits.items())
