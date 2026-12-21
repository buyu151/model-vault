"""Which files of a Hugging Face repo to tick by default on the file list (Downloads > Choose files).

Two sets, worked out from the file names and sizes only (nothing is downloaded):

  run      for LM Studio (a GGUF repo): for each server on the Servers page, the biggest quant that fits on
           its GPUs (or, if none does, on GPU + RAM), all parts of a split file; one vision projector
           (mmproj, BF16 > F16 > F32 > the biggest); and the README, licence and imatrix files. Full-precision
           GGUFs (BF16/F16/F32) are only picked when no quant fits as well. Draft / MTP heads are never ticked.
           Servers are taken smallest pick first; a bigger server that runs a size already picked, at the same
           level and at least 85% as big as its own best, shares it, so near-identical sizes aren't ticked twice.
           With no server specs at all: one common middle size (UD-Q4_K_XL, Q4_K_M, Q4_K_S, Q4_0).
  archive  for a Hugging Face copy (the archival copy): every file needed to rebuild and run the model:
           weights, configs, tokenizer, chat template, licence, README... but not copies of the same
           weights in another format (pytorch_model*.bin, original/ consolidated .pth, *.fp16.safetensors
           beside the full one when the safetensors are there), not GGUF/ONNX/MLX/OpenVINO/ExecuTorch/INT4...
           re-packs (left out only when other weights remain: an ONNX-only or int4-only repo keeps them),
           not training state (optimizer, rng_state) and not draft / MTP heads. A GGUF repo's archival
           copy is the run set plus its master copy (BF16, else F16, F32, else the biggest quant) and every
           small file.

Nothing is ever ticked behind the user's back: the page shows these as ticks the user can change, and files
already at the destination on the NAS are left unticked (see main.browse), so a re-listed repo never queues
a changed upstream file over the archived copy without the user ticking it.
"""
import os
import re

import servers

SMALL = 64 * 1024 ** 2          # a "small file": configs, tokenizers, READMEs, imatrix...
FLOAT_Q = ("BF16", "F16", "FP16", "F32", "FP32")
MASTER_ORDER = ("BF16", "F16", "FP16", "F32", "FP32")
DOC_RE = re.compile(r"(?i)^(readme|license|licence|notice|use_policy|copying)(\.[a-z0-9]+)?$")
IMATRIX_RE = re.compile(r"(?i)imatrix")
OLD_SPLIT_RE = re.compile(r"(?i)\.gguf\.part\d+of\d+$")      # TheBloke-era splits: x.gguf.part1of2
# folders that hold the same model re-packed for another runtime, or a reduced copy
VARIANT_DIR_RE = re.compile(r"(?i)^(onnx\w*|openvino\w*|mlx\w*|coreml\w*|executorch\w*|tflite\w*|gguf\w*|"
                            r"int[248]\w*|w[48]a(8|16)\w*|awq\w*|gptq\w*|fp8\w*|nvfp4\w*|mxfp4\w*|bnb\w*|[48]bit\w*|"
                            r"quantized\w*|exl2\w*|optimum\w*|ov(_\w+)?|tensorrt\w*|trt\w*|metal\w*|litert\w*)$")
VARIANT_EXT = (".gguf", ".onnx", ".onnx_data", ".pte", ".tflite", ".mlmodel", ".mlpackage", ".engine", ".plan")
# training state by its usual file names (whole name, so a model called e.g. "optimizer-7b" isn't caught)
TRAINING_RE = re.compile(r"(?i)^(optimizer[\w.-]*\.(pt|pth|bin)|rng_state[\w.-]*\.pth?|training_args\.bin"
                         r"|scheduler\.pt|trainer_state\.json)$")
# a lower-precision copy beside the full one: model.fp16.safetensors, model.fp16-00001-of-00002.safetensors,
# model.safetensors.index.fp16.json (fp32 is the full one, never a duplicate)
PRECISION_DUP_RE = re.compile(r"(?i)\.(fp16|bf16)(?=(-\d{5}-of-\d{5})?\.(safetensors|sft|bin)$|\.json$)")
BIN_RE = re.compile(r"(?i)^(diffusion_pytorch_model|pytorch_model|model)(-\d{5}-of-\d{5})?\.bin(\.index\.json)?$")
OTHER_FW_RE = re.compile(r"(?i)^(tf_model\.h5|flax_model\.msgpack|rust_model\.ot)$")
WEIGHT_EXT = (".safetensors", ".sft", ".bin", ".pth", ".pt", ".ckpt")


def _dir(path):
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _name(path):
    return path.rsplit("/", 1)[-1]


def _is_gguf(path):
    return path.lower().endswith(".gguf") or bool(OLD_SPLIT_RE.search(path))


def _is_imatrix(path):
    """An importance-matrix file (imatrix.dat, model.imatrix, imatrix_unsloth.gguf_file, imatrix.gguf), not a
    quant whose name says it was made with one (Model-imatrix-Q4_K_M.gguf)."""
    low = _name(path).lower()
    return "imatrix" in low and (low.endswith((".dat", ".imatrix")) or not servers._quant(path))


def _is_mmproj(path):
    return _is_gguf(path) and "mmproj" in _name(path).lower()


def _gguf_variants(files):
    """{variant key: {"paths": [...], "size": bytes, "quant": "Q4_K_M", "aux": bool}} for main-model GGUFs."""
    out = {}
    for path, size in files:
        if not _is_gguf(path) or _is_mmproj(path) or _is_imatrix(path):
            continue
        key = servers.SPLIT_RE.sub("", OLD_SPLIT_RE.sub(".gguf", path))
        v = out.setdefault(key, {"paths": [], "size": 0, "quant": servers._quant(key), "aux": False})
        v["paths"].append(path)
        v["size"] += size
    for key, v in out.items():
        v["aux"] = servers._aux(key, v["size"])
    # an MTP / NextN head with no parameter count in its name (e.g. DeepSeek-V3-NextN-Q8_0.gguf): a head when
    # it's far smaller than the biggest file without such a name (F32 counted at half, i.e. as 16-bit). Under 8%
    # of 16-bit is below even a 1-bit quant of the whole model (~10%), so a full "-MTP-IQ1_S" still counts.
    full = [v["size"] / (2 if v["quant"] in ("F32", "FP32") else 1)
            for k, v in out.items() if not servers.HEAD_RE.search(_name(k)) and not v["aux"]]
    for key, v in out.items():
        if not v["aux"] and full and servers.HEAD_RE.search(_name(key)) and v["size"] < 0.08 * max(full):
            v["aux"] = True
    return out


def _runnable(variants):
    """Variants that run on their own. If every one looks like a draft head (a model named e.g. "Eagle2-9B"
    matches the EAGLE pattern), they are the model, so all count."""
    run = {k: v for k, v in variants.items() if not v["aux"]}
    return run or variants


def _label(key, v):
    return v["quant"] or _name(key)[:-5]


def _pick_for(server, variants):
    """(rank, key) of the best variant for one server: highest rank (GPU before GPU + RAM), then a quant
    before full precision, then the biggest. None when nothing runs at least with GPU + RAM, or no specs."""
    top = None
    tagged = any(v["quant"] for v in variants.values())
    for key, v in variants.items():
        r = servers.fit(v["size"], server)
        if r is None:
            return None
        if r < 2:
            continue
        # an untagged GGUF (often F32, e.g. gemma-7b.gguf) ranks like full precision when tagged quants exist
        plain = v["quant"] in FLOAT_Q or (not v["quant"] and tagged)
        # same size (F16 and BF16): BF16 > F16 > F32, as for the master copy and the projector
        k = (r, not plain, v["size"], {"BF16": 3, "F16": 2, "FP16": 2, "F32": 1, "FP32": 1}.get(v["quant"], 0))
        if top is None or k > top[0]:
            top = (k, key)
    return top and (top[0][0], top[1])


def _mmproj(files):
    """The one vision projector to keep for the whole repo: BF16 > F16 > F32 > the biggest."""
    cands = [(p, s) for p, s in files if _is_mmproj(p) and not servers.AUX_RE.search(_name(p))]
    if not cands:
        return []
    def score(ps):
        q = servers._quant(ps[0])
        pref = {"BF16": 4, "F16": 3, "FP16": 3, "F32": 2, "FP32": 2}.get(q, 0)
        return (pref, ps[1])
    return [max(cands, key=score)[0]]


def _docs(files, gguf_imatrix=True):
    """README, licence and imatrix files (an imatrix of any size: it belongs with the quants). An imatrix saved
    as .gguf only for the archive: LM Studio would list it as a model that doesn't load."""
    return [p for p, s in files if (s <= SMALL and DOC_RE.search(_name(p)))
            or (_is_imatrix(p) and (gguf_imatrix or not _is_gguf(p)))]


def run_set(files, srv):
    """For LM Studio: {"paths", "why": {server: (label, level)}, "per_path": {path: [servers]},
    "fallback": bool (no server has specs: a common middle size was picked)}. Empty without GGUFs."""
    variants = _runnable(_gguf_variants(files))
    empty = {"paths": set(), "why": {}, "per_path": {}, "fallback": False}
    if not variants:
        return empty
    specced = [s for s in srv if servers.has_specs(s)]
    picks = []
    for s in specced:
        p = _pick_for(s, variants)
        if p:
            picks.append((variants[p[1]]["size"], p[0], s, p[1]))
    chosen, per_server = [], {}
    # smallest picks first: a bigger server shares a size already ticked when it is nearly as good there
    for size, rank, s, key in sorted(picks, key=lambda x: (x[0], x[2]["name"])):
        float_key = variants[key]["quant"] in FLOAT_Q
        share = [k for k in chosen if k != key and servers.fit(variants[k]["size"], s) == rank
                 and variants[k]["size"] >= 0.85 * size and (variants[k]["quant"] in FLOAT_Q) == float_key]
        if share:
            key = max(share, key=lambda k: variants[k]["size"])
        elif key not in chosen:
            chosen.append(key)
        per_server[s["name"]] = (key, rank)
    fallback = False
    if not chosen and not specced:
        # no server has specs: a common middle size if the repo has one
        for q in ("UD-Q4_K_XL", "Q4_K_M", "Q4_K_S", "Q4_0"):
            hit = sorted(k for k, v in variants.items() if v["quant"] == q)
            if hit:
                chosen, fallback = hit[:1], True
                break
        if not chosen and len(variants) == 1:      # only one size to choose from
            chosen, fallback = list(variants), True
    if not chosen:
        return empty
    per_path, paths = {}, set()
    for k in chosen:
        for p in variants[k]["paths"]:
            paths.add(p)
            per_path[p] = sorted(n for n, (key, _r) in per_server.items() if key == k)
    paths.update(_mmproj(files))
    paths.update(_docs(files, gguf_imatrix=False))
    why = {n: (_label(k, variants[k]), servers.SHORT[r]) for n, (k, r) in per_server.items()}
    return {"paths": paths, "why": why, "per_path": per_path, "fallback": fallback}


def _master(variants):
    """The full-precision GGUF to archive: BF16, else F16, F32, else the biggest quant."""
    for q in MASTER_ORDER:
        hit = [k for k, v in variants.items() if v["quant"] == q]
        if hit:
            return max(hit, key=lambda k: variants[k]["size"])
    return max(variants, key=lambda k: variants[k]["size"]) if variants else None


def _stem(name):
    """(stem, precision) of a weight or index file, shard numbers dropped, so pytorch_model-00001-of-00003.bin
    and model-00001-of-00002.safetensors match, and model.fp16.bin matches only model.fp16.safetensors."""
    low = name.lower()
    m = PRECISION_DUP_RE.search(low)
    prec = m.group(1) if m else ""
    low = PRECISION_DUP_RE.sub("", low)
    low = re.sub(r"\.(safetensors|sft|bin)(\.index)?(\.json)?$|\.index\.json$", "", low)
    low = re.sub(r"\.(safetensors|sft|bin)$", "", low)
    low = re.sub(r"-\d{5}-of-\d{5}$", "", low)
    if low.startswith("pytorch_model"):
        low = low[len("pytorch_"):]
    return (low, prec)


def _same_size(a, b):
    """Two copies of the same weights in the same precision are within ~10% of each other (an fp32 .bin is
    twice an fp16 safetensors, so it isn't a duplicate of it)."""
    return bool(a and b) and 0.9 <= a / b <= 1.1


def _is_weight(path):
    return path.lower().endswith(WEIGHT_EXT) and not _is_gguf(path)


def archive_set(files, srv, run=None):
    """For a Hugging Face copy: {"paths": set, "left_out": [(path, reason)], "master": key or None}."""
    run = run if run is not None else run_set(files, srv)
    variants = _runnable(_gguf_variants(files))
    paths, left = set(), []
    # a GGUF repo unless real (non-projector, non-head) weights outweigh half of its biggest GGUF
    st_size = sum(s for p, s in files if _is_weight(p) and "mmproj" not in _name(p).lower()
                  and not servers.AUX_RE.search(p) and not servers.HEAD_RE.search(p))
    # (F32 GGUFs left out of the comparison: BF16 safetensors are half an F32 GGUF of the same model)
    # an F32 or untagged GGUF (Google ships gemma-7b.gguf in F32) counts at half its size
    ref = [v["size"] / 2 if v["quant"] in ("F32", "FP32", "") else v["size"] for v in variants.values()]
    if variants and st_size < 0.5 * max(ref):
        master = _master(variants)
        paths |= set(run["paths"])
        if master:
            paths.update(variants[master]["paths"])
        paths.update(_mmproj(files))
        paths.update(_docs(files))
        allv = _gguf_variants(files)
        for p, s in files:
            if p in paths:
                continue
            key = servers.SPLIT_RE.sub("", OLD_SPLIT_RE.sub(".gguf", p))
            if _is_mmproj(p):
                left.append((p, "another vision projector"))
            elif key in allv and allv[key]["aux"] and key not in variants:
                left.append((p, "draft / MTP head"))
            elif _is_gguf(p):
                left.append((p, "another size"))
            elif s <= SMALL:
                paths.add(p)
            elif _is_weight(p):
                left.append((p, "weights in another format (the GGUFs are the model here)"))
            else:
                left.append((p, "big file that isn't the model"))
        return {"paths": paths, "left_out": left, "master": master}

    def repack(p):
        parts = [x for x in _dir(p).split("/") if x]
        return any(VARIANT_DIR_RE.match(x) for x in parts) or p.lower().endswith(VARIANT_EXT)

    def head(p):
        parts = [x for x in _dir(p).split("/") if x]
        return any(servers.AUX_RE.search(x) or servers.HEAD_RE.search(x) for x in parts) \
            or bool(servers.AUX_RE.search(_name(p)))

    # weights that stay without the re-packs and heads; when there are none, the re-packs are the model
    main_weights = {p for p, _s in files if _is_weight(p) and not repack(p) and not head(p)
                    and not TRAINING_RE.search(_name(p))}
    drop_repacks = bool(main_weights)
    # full-precision weights that stay, by folder and shard-free stem: a .bin, or an .fp16/.bf16 copy (shards
    # and index together), is the same weights only beside these. An index alone doesn't count.
    full = {}
    for p, s in files:
        if p in main_weights and p.lower().endswith((".safetensors", ".sft")):
            stem, prec = _stem(_name(p))
            if not prec:
                full[(_dir(p), stem)] = full.get((_dir(p), stem), 0) + s
    st_dirs = {d for d, _st in full}
    bins = {}
    for p, s in files:
        if BIN_RE.search(_name(p)) and p.lower().endswith(".bin"):
            k = (_dir(p), _stem(_name(p))[0])
            bins[k] = bins.get(k, 0) + s
    root_full = sum(s for (d, _st), s in full.items() if not d)
    orig_pth = sum(s for p, s in files if p.lower().startswith("original/") and p.lower().endswith((".pth", ".pt")))
    for p, s in files:
        d, n, low = _dir(p), _name(p), p.lower()
        parts = [x for x in d.split("/") if x]
        stem, prec = _stem(n)
        reason = None
        if drop_repacks and repack(p):
            reason = "re-packed copy for another runtime"
        elif TRAINING_RE.search(n):
            reason = "training state"
        elif drop_repacks and head(p):
            reason = "draft / MTP head"
        elif prec and (d, stem) in full and low.endswith((".safetensors", ".sft", ".bin", ".json")):
            reason = "same weights in lower precision"
        elif BIN_RE.search(n) and (d, stem) in full and (_same_size(bins[(d, stem)], full[(d, stem)]) if bins.get((d, stem)) else low.endswith(".json")):
            reason = "same weights as the .safetensors"
        elif d in st_dirs and OTHER_FW_RE.search(n):
            reason = "same weights for TensorFlow / Flax / Rust"
        elif parts and parts[0].lower() == "original" and low.endswith((".pth", ".pt")) and root_full >= 0.5 * orig_pth:
            reason = "same weights as the .safetensors"
        if reason:
            left.append((p, reason))
        else:
            paths.add(p)
    return {"paths": paths, "left_out": left, "master": None}


def for_browse(files, srv):
    """Everything browse.html needs: per-path flags and the summary lines shown above the list."""
    pairs = [(f["path"], f["size"]) for f in files]
    run = run_set(pairs, srv)
    arch = archive_set(pairs, srv, run)
    why = ", ".join(f"{n} {q} ({r})" for n, (q, r) in sorted(run["why"].items()))
    return {
        "run": run["paths"], "archive": arch["paths"], "per_path": run["per_path"], "fallback": run["fallback"],
        # model weights (GGUF sizes, safetensors...), as against configs and extras: the page ticks extras
        # only together with a weight file it can show
        "weights": {p for p, _s in pairs if (_is_gguf(p) and not _is_mmproj(p) and not _is_imatrix(p)) or _is_weight(p)
                    or (p.lower().endswith(VARIANT_EXT) and not _is_gguf(p))},
        "gguf": bool(_gguf_variants(pairs)),
        "run_why": why,
        "left_out": arch["left_out"],
        "master": (servers._quant(arch["master"]) or _name(arch["master"])) if arch["master"] else "",
    }
