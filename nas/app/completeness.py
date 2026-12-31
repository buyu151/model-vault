"""Does each model on the NAS have every file it needs? If not, which files are missing and
where can they be downloaded from?

Checks (each finding lists the missing files and, where one is found, a fix: the Hugging Face
repo and files to queue, and where each file goes on the NAS):
  * LM Studio and Hugging Face copies: split GGUFs missing parts (-0000N-of-0000M), GGUF models
    whose repo has a vision projector (mmproj) but none was kept, safetensors shards listed in
    model.safetensors.index.json but absent, and config/tokenizer files the repo has but the copy lacks.
  * ComfyUI: diffusion models of known families (Z-Image, Qwen-Image, FLUX.1, FLUX.2, Wan 2.1/2.2)
    without their text encoder or VAE.
  * Ollama: manifests whose blobs are missing (fixed by pulling that PC again, not from Hugging Face).

The repo of a Hugging Face copy is known from its folder. For LM Studio the folder layout
(models/<owner>/<repo>) usually names it; when that repo doesn't exist or doesn't hold the files,
Hugging Face is searched by file name and the match is marked as a guess, to confirm before queueing.
Nothing is ever deleted or changed on the NAS by the check itself."""
import fnmatch
import json
import os
import re
import threading
import time
import traceback

import applog
import hub
import magnitude
import runstate
import servers

MODELS_ROOT = os.environ.get("MODELS_ROOT", "/models")
SPLIT_RE = re.compile(r"^(?P<stem>.+)-(?P<n>\d{5})-of-(?P<m>\d{5})\.gguf$", re.I)
QUANT_RE = re.compile(r"[-_.](?:ud-)?(?:i?q\d[\w]*|f16|bf16|f32|fp16|fp8\w*|mxfp4\w*)$", re.I)
SMALL_NEEDED = {"config.json", "generation_config.json", "tokenizer.json", "tokenizer.model", "tokenizer_config.json",
                "special_tokens_map.json", "vocab.json", "merges.txt", "preprocessor_config.json",
                "processor_config.json", "chat_template.json", "chat_template.jinja", "model.safetensors.index.json",
                "pytorch_model.bin.index.json", "model_index.json", "scheduler_config.json"}
MMPROJ_PREF = ("f16", "bf16", "f32", "q8")
# when a GGUF folder has no main model file, suggest this quant first (QAT repos often only have Q4_0)
MAIN_PREF = ("q4_k_m", "q4_0", "q4_k_s", "q5_k_m", "q6_k", "q8_0")

# ComfyUI families: a diffusion model whose file name matches `match` needs, in each listed folder,
# a file matching one of the patterns. `repo` is where Comfy-Org publishes the missing piece
# (split_files/<folder>/...); `prefer` picks among several matches in that repo.
COMFY_FAMILIES = [
    {"name": "Z-Image", "match": ["z_image*", "z-image*"],
     "needs": {"text_encoders": (["qwen_3_4b*"], "Comfy-Org/z_image_turbo", ["qwen_3_4b.safetensors"]),
               "vae": (["ae.safetensors", "*z_image*vae*", "flux*ae*"], "Comfy-Org/z_image_turbo", ["ae.safetensors"])}},
    {"name": "Qwen-Image", "match": ["qwen_image*", "qwen-image*"],
     "needs": {"text_encoders": (["qwen_2.5_vl_7b*", "qwen2.5*vl*7b*"], "Comfy-Org/Qwen-Image_ComfyUI",
                                 ["qwen_2.5_vl_7b_fp8_scaled.safetensors"]),
               "vae": (["qwen_image_vae*"], "Comfy-Org/Qwen-Image_ComfyUI", ["qwen_image_vae.safetensors"])}},
    {"name": "FLUX.2", "match": ["flux2*", "flux-2*", "flux.2*"],
     "needs": {"text_encoders": (["mistral_3_small_flux2*"], "Comfy-Org/flux2-dev", ["mistral_3_small_flux2_bf16.safetensors"]),
               "vae": (["flux2-vae*", "flux2_vae*"], "Comfy-Org/flux2-dev", ["flux2-vae.safetensors"])}},
    {"name": "FLUX.1", "match": ["flux1*", "flux-1*", "flux_1*", "flux.1*"],
     "needs": {"text_encoders": (["t5xxl*"], "comfyanonymous/flux_text_encoders", ["t5xxl_fp16.safetensors"]),
               "clip_l": (["clip_l*"], "comfyanonymous/flux_text_encoders", ["clip_l.safetensors"]),
               "vae": (["ae.safetensors", "flux*ae*"], "Comfy-Org/z_image_turbo", ["ae.safetensors"])}},
    {"name": "Wan 2.2 5B", "match": ["wan2.2_ti2v_5b*"],
     "needs": {"text_encoders": (["umt5_xxl*"], "Comfy-Org/Wan_2.1_ComfyUI_repackaged", ["umt5_xxl_fp8_e4m3fn_scaled.safetensors"]),
               "vae": (["wan2.2_vae*"], "Comfy-Org/Wan_2.2_ComfyUI_Repackaged", ["wan2.2_vae.safetensors"])}},
    {"name": "Wan 2.2 14B", "match": ["wan2.2_*14b*"],
     "needs": {"text_encoders": (["umt5_xxl*"], "Comfy-Org/Wan_2.1_ComfyUI_repackaged", ["umt5_xxl_fp8_e4m3fn_scaled.safetensors"]),
               "vae": (["wan_2.1_vae*"], "Comfy-Org/Wan_2.1_ComfyUI_repackaged", ["wan_2.1_vae.safetensors"])}},
    {"name": "Wan 2.1", "match": ["wan2.1_*", "wan_2.1_*"],
     "needs": {"text_encoders": (["umt5_xxl*"], "Comfy-Org/Wan_2.1_ComfyUI_repackaged", ["umt5_xxl_fp8_e4m3fn_scaled.safetensors"]),
               "vae": (["wan_2.1_vae*"], "Comfy-Org/Wan_2.1_ComfyUI_repackaged", ["wan_2.1_vae.safetensors"])}},
]
# where ComfyUI looks for each kind of file (newer and older folder names)
COMFY_LOOK = {"text_encoders": ["text_encoders", "clip"], "clip_l": ["text_encoders", "clip"], "vae": ["vae"]}

_lock = threading.Lock()
_state = {"running": False, "done": 0, "todo": 0, "findings": None, "at": None, "error": None, "checked": 0}
_saved = runstate.Restorer("missing-files", ("findings", "at", "error", "checked"))   # last run, kept across restarts
LOG = applog.Log(os.path.join(os.environ.get("DATA_DIR", "/data"), "logs", "missing-files.log"), keep=300)


# ---------- helpers ----------
def _rel(path):
    return os.path.relpath(path, MODELS_ROOT).replace(os.sep, "/")


def _files_under(d):
    out = []
    for dirpath, dirs, names in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for n in names:
            if n.endswith((".part", ".tmp")) or n.startswith("."):
                continue
            out.append(os.path.relpath(os.path.join(dirpath, n), d).replace(os.sep, "/"))
    return out


def _listing(repo, cache, rev="main"):
    """Repo file list, or None if the repo can't be read. Cached for one check run."""
    key = repo if rev == "main" else (repo, rev)
    if key not in cache:
        try:
            cache[key] = hub.list_files(repo, rev)[0]
        except Exception:
            cache[key] = None
    return cache[key]


def _pick_mmproj(names):
    low = sorted(names, key=str.lower)
    for p in MMPROJ_PREF:
        for n in low:
            if p in os.path.basename(n).lower():
                return n
    return low[0] if low else None


def is_main_gguf(path, size=None):
    """A GGUF that holds model weights: not the vision projector, and not a draft / MTP head
    (those only speed up the full model and can't be loaded on their own)."""
    b = os.path.basename(path).lower()
    return b.endswith(".gguf") and "mmproj" not in b and not servers._aux(path, size)


def _pick_main(paths, sizes=None):
    """Main GGUF files to suggest: the preferred quant, with every part if it is split."""
    mains = sorted((p for p in paths if is_main_gguf(p, sizes.get(p) if sizes else None)), key=str.lower)
    if not mains:
        return []
    best = None
    for q in MAIN_PREF:
        best = next((p for p in mains if re.search(rf"[-_.]{q}([-_.]|$)", os.path.basename(p).lower())), None)
        if best:
            break
    best = best or mains[0]
    m = SPLIT_RE.match(os.path.basename(best))
    if m:
        d = os.path.dirname(best)
        return [p for p in mains if os.path.dirname(p) == d and (sm := SPLIT_RE.match(os.path.basename(p)))
                and sm.group("stem") == m.group("stem") and sm.group("m") == m.group("m")]
    return [best]


def _search_repo(filename, cache, searched):
    """Find a Hugging Face repo that holds `filename` by searching for the model's name.
    Returns (repo, listing) or (None, None)."""
    stem = filename[:-5] if filename.lower().endswith(".gguf") else os.path.splitext(filename)[0]
    m = SPLIT_RE.match(filename)
    if m:
        stem = m.group("stem")
    for _ in range(3):
        stem2 = QUANT_RE.sub("", stem)
        if stem2 == stem:
            break
        stem = stem2
    if len(stem) < 3:
        return None, None
    if stem not in searched:
        try:
            searched[stem] = [r["id"] for r in hub.search(stem, limit=8, gguf_only=filename.lower().endswith(".gguf"))]
        except Exception:
            searched[stem] = []
    want = filename.lower()
    for repo in searched[stem][:8]:
        files = _listing(repo, cache)
        if files and any(os.path.basename(f["path"]).lower() == want for f in files):
            return repo, files
    return None, None


def _disposed(sha):
    import quarantine
    return quarantine.is_disposed(sha)


def _fix(repo, files_by_path, picks, guessed):
    """picks: [(repo_path, dest_rel)] -> fix dict with sizes and checksums from the repo."""
    items = []
    for p, dest in picks:
        f = files_by_path.get(p)
        if f and _disposed(f.get("sha256")):
            continue            # disposed of as malware on the Safety tab: not offered again
        if f:
            items.append({"path": p, "dest": dest, "size": f["size"], "sha256": f["sha256"], "git_oid": f.get("git_oid")})
    if not items:
        return None
    return {"repo": repo, "guessed": guessed, "items": items, "bytes": sum(i["size"] for i in items)}


# ---------- per-store checks ----------
def _check_weights_folder(store, name, folder, repo_hint, cache, searched, online):
    """LM Studio or Magnitude model folder, or Hugging Face copy. Returns a finding or None."""
    # a Magnitude folder holds one revision: it is compared with that one, and completed from it
    rev = magnitude.revision(folder) if store == "mag" else "main"
    if not rev:
        online = False
    local = _files_under(folder)
    local_set = {p.lower() for p in local}
    local_base = {os.path.basename(p).lower(): p for p in local}
    missing, notes = [], []

    # 1) split GGUF parts, from the names alone
    groups = {}
    for p in local:
        m = SPLIT_RE.match(os.path.basename(p))
        if m:
            key = (os.path.dirname(p), m.group("stem"), m.group("m"))
            groups.setdefault(key, set()).add(int(m.group("n")))
    split_missing = []   # (dir, basename)
    for (d, stem, total), have in groups.items():
        for i in range(1, int(total) + 1):
            if i not in have:
                split_missing.append((d, f"{stem}-{i:05d}-of-{total}.gguf"))
    missing += [f"{b} (part of a split GGUF)" for _d, b in split_missing]

    # 2) safetensors index
    idx_missing = []
    for p in local:
        if os.path.basename(p).lower() in ("model.safetensors.index.json", "diffusion_pytorch_model.safetensors.index.json"):
            try:
                with open(os.path.join(folder, p), encoding="utf-8") as f:
                    wm = json.load(f).get("weight_map") or {}
                d = os.path.dirname(p)
                for shard in sorted(set(wm.values())):
                    rel = f"{d}/{shard}" if d else shard
                    if rel.lower() not in local_set:
                        idx_missing.append(rel)
            except (OSError, ValueError, AttributeError):
                notes.append(f"{p} can't be read")
    missing += [f"{s} (listed in the index)" for s in idx_missing]

    has_gguf = any(p.lower().endswith(".gguf") for p in local)
    has_weights = any(p.lower().endswith((".safetensors", ".bin", ".pth")) for p in local)
    # a folder with only the vision projector (or no weights at all) can't be loaded
    def _size(p):
        try:
            return os.path.getsize(os.path.join(folder, p))
        except OSError:
            return None
    no_main = store == "lms" and not has_weights and not any(is_main_gguf(p, _size(p)) for p in local)
    if no_main:
        heads = [p for p in local if p.lower().endswith(".gguf") and "mmproj" not in os.path.basename(p).lower()]
        what = ("only a draft or MTP head (" + os.path.basename(heads[0]) + "), which speeds up the full model but "
                "can't run on its own" if heads else "only the vision projector (mmproj)" if has_gguf else "no model weights")
        missing.append("the model file itself (no main weights): this folder has " + what + ", so the app can't load it")

    # 3) compare with the repo (needs internet)
    fix = None
    if online:
        repo, files, guessed = repo_hint, (_listing(repo_hint, cache, rev) if repo_hint else None), False
        sample = next((os.path.basename(p) for p in local if p.lower().endswith((".gguf", ".safetensors"))), None)
        if no_main:
            sample = None   # the folder name is all we have; mmproj names are too generic to match on
        if files is not None and sample and not any(os.path.basename(f["path"]).lower() == sample.lower() for f in files):
            files = None    # the folder name doesn't match a repo holding these files
        if files is None and sample and store == "lms":
            repo, files = _search_repo(sample, cache, searched)
            guessed = True
        if files is not None:
            by_path = {f["path"]: f for f in files}
            by_base = {}
            for f in files:
                by_base.setdefault(os.path.basename(f["path"]).lower(), f["path"])
            picks, extra = [], []
            for d, b in split_missing:
                rp = by_base.get(b.lower())
                if rp:
                    picks.append((rp, f"{d}/{b}" if d else b))
            for s in idx_missing:
                if s in by_path:
                    picks.append((s, s))
            if no_main:
                mains = _pick_main([f["path"] for f in files], {f["path"]: f.get("size") for f in files})
                if mains:
                    total = sum(by_path[p]["size"] for p in mains)
                    extra.append(f"suggested: {os.path.basename(mains[0])}" + (f" and {len(mains) - 1} more part(s)" if len(mains) > 1 else "")
                                 + f" ({hub_size(total)}). Another quant? Pick it in Downloads")
                    picks += [(p, os.path.basename(p)) for p in mains]
            # Magnitude downloads draft models (for speed) from repos of their own: those need no projector
            if has_gguf and (store != "mag" or any(is_main_gguf(p, _size(p)) for p in local)):
                proj = [f["path"] for f in files if "mmproj" in os.path.basename(f["path"]).lower()
                        and f["path"].lower().endswith(".gguf")]
                if proj and not any("mmproj" in b for b in local_base):
                    best = _pick_mmproj(proj)
                    extra.append(f"{os.path.basename(best)} (vision projector: the model can't see images without it)")
                    picks.append((best, os.path.basename(best) if store == "lms" else best))
            if has_weights or store == "hf":
                for f in files:
                    b = os.path.basename(f["path"]).lower()
                    if b in SMALL_NEEDED and f["path"].lower() not in local_set and b not in local_base:
                        if has_gguf and not has_weights:
                            continue    # GGUF repos carry their own tokenizer
                        extra.append(f"{f['path']} (config or tokenizer)")
                        picks.append((f["path"], f["path"]))
            missing += extra
            base = _rel(folder)
            fix = _fix(repo, by_path, [(p, f"{base}/{d}") for p, d in picks], guessed)
            if fix and rev != "main":
                fix["revision"] = rev
    if not missing:
        return None
    return {"store": store, "model": name, "missing": missing, "notes": notes, "fix": fix, "path": _rel(folder)}


def _check_ollama(root):
    out = []
    mbase = os.path.join(root, "Ollama", "models", "manifests")
    bbase = os.path.join(root, "Ollama", "models", "blobs")
    for dirpath, _d, names in os.walk(mbase):
        for n in names:
            fp = os.path.join(dirpath, n)
            try:
                with open(fp, encoding="utf-8") as f:
                    m = json.load(f)
                layers = list(m.get("layers") or []) + ([m["config"]] if isinstance(m.get("config"), dict) else [])
            except (OSError, ValueError, AttributeError, TypeError):
                continue
            gone = []
            for l in layers:
                dg = str((l or {}).get("digest") or "")
                if dg.startswith("sha256:") and not os.path.exists(os.path.join(bbase, dg.replace(":", "-"))):
                    gone.append(f"blob {dg[7:19]}… ({hub_size(l.get('size'))})")
            if gone:
                rel = os.path.relpath(fp, mbase).replace(os.sep, "/").split("/")
                name = f"{rel[2]}:{rel[3]}" if len(rel) >= 4 and rel[1] == "library" else "/".join(rel)
                out.append({"store": "ollama", "model": name, "missing": gone, "fix": None, "path": _rel(fp),
                            "notes": ["Ollama models come from the PCs: press Pull now for the PC that has it."]})
    return out


def hub_size(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u in ("B", "KB") else f"{n:.1f} {u}"
        n /= 1024


def _check_comfy(root, cache, online):
    out = []
    cbase = os.path.join(root, "ComfyUI", "models")
    present = {}
    for folder in ("text_encoders", "clip", "vae"):
        present[folder] = [n.lower() for n in _files_under(os.path.join(cbase, folder))]
    for dm_folder in ("diffusion_models", "unet"):
        for rel in _files_under(os.path.join(cbase, dm_folder)):
            n = os.path.basename(rel).lower()
            fam = next((f for f in COMFY_FAMILIES if any(fnmatch.fnmatch(n, pat) for pat in f["match"])), None)
            if not fam:
                continue
            missing, picks_by_repo = [], {}
            for kind, (pats, repo, prefer) in fam["needs"].items():
                have = any(fnmatch.fnmatch(os.path.basename(x), pat) for folder in COMFY_LOOK[kind]
                           for x in present.get(folder, []) for pat in pats)
                if have:
                    continue
                label = {"text_encoders": "text encoder", "clip_l": "CLIP-L text encoder", "vae": "VAE"}[kind]
                missing.append(f"{label} ({' or '.join(pats)}) from {repo}")
                picks_by_repo.setdefault(repo, []).append((kind, pats, prefer))
            if not missing:
                continue
            fixes = []
            if online:
                for repo, wants in picks_by_repo.items():
                    files = _listing(repo, cache)
                    if not files:
                        continue
                    by_path = {f["path"]: f for f in files}
                    picks = []
                    for kind, pats, prefer in wants:
                        dest_folder = "text_encoders" if kind == "clip_l" else kind
                        cands = [f["path"] for f in files if f["path"].lower().endswith((".safetensors", ".sft"))
                                 and any(fnmatch.fnmatch(os.path.basename(f["path"]).lower(), p) for p in pats)]
                        best = next((c for pf in prefer for c in cands if os.path.basename(c).lower() == pf.lower()), None) \
                            or (sorted(cands, key=lambda c: by_path[c]["size"])[0] if cands else None)
                        if best:
                            picks.append((best, f"ComfyUI/models/{dest_folder}/{os.path.basename(best)}"))
                    fx = _fix(repo, by_path, picks, False)
                    if fx:
                        fixes.append(fx)
            out.append({"store": "comfy", "model": f"{dm_folder}/{rel} ({fam['name']})", "missing": missing, "notes": [],
                        "fix": _merge_fixes(fixes), "path": _rel(os.path.join(cbase, dm_folder, rel))})
    return out


def _merge_fixes(fixes):
    """One fix per finding; several repos are kept as a list in 'parts'."""
    if not fixes:
        return None
    if len(fixes) == 1:
        return fixes[0]
    return {"repo": ", ".join(f["repo"] for f in fixes), "guessed": False, "parts": fixes,
            "items": [i for f in fixes for i in f["items"]], "bytes": sum(f["bytes"] for f in fixes)}


# ---------- run ----------
def _run(online):
    cache, searched, findings = {}, {}, []
    root = MODELS_ROOT
    targets = []
    lbase = os.path.join(root, "LM_Studio", "models")
    for pub in _subdirs(lbase):
        if pub == "nas-converted":      # GGUFs the NAS made itself (Make GGUF): never "missing" anything on HF
            continue
        for mod in _subdirs(os.path.join(lbase, pub)):
            targets.append(("lms", f"{pub}/{mod}", os.path.join(lbase, pub, mod), f"{pub}/{mod}"))
    mbase = os.path.join(root, "Magnitude", "models")
    for owner in _subdirs(mbase):
        for mod in _subdirs(os.path.join(mbase, owner)):
            targets.append(("mag", f"{owner}/{mod}", os.path.join(mbase, owner, mod),
                            magnitude.repo_of(f"{owner}/{mod}", os.path.join(mbase, owner, mod))))
    hbase = os.path.join(root, "HuggingFace")
    for org in _subdirs(hbase):
        for mod in _subdirs(os.path.join(hbase, org)):
            targets.append(("hf", f"{org}/{mod}", os.path.join(hbase, org, mod), f"{org}/{mod}"))
    _state.update(todo=len(targets) + 2, done=0)
    for store, name, folder, hint in targets:
        try:
            f = _check_weights_folder(store, name, folder, hint if hub.REPO_RE.match(hint) else None, cache, searched, online)
            if f:
                findings.append(f)
        except Exception as e:
            traceback.print_exc()
            findings.append({"store": store, "model": name, "missing": [], "notes": [f"Check failed: {e}"], "fix": None})
        _state["done"] += 1
    findings += _check_comfy(root, cache, online)
    _state["done"] += 1
    findings += _check_ollama(root)
    _state["done"] += 1
    for i, f in enumerate(findings):
        f["id"] = i
    return findings, len(targets)


def _worker(online):
    LOG.add("Check started")
    try:
        findings, n = _run(online)
        _state.update(findings=findings, at=time.time(), error=None, checked=n)
        LOG.add(f"Finished: {n} model folder(s) checked, plus ComfyUI and Ollama; "
                + (f"{len(findings)} model(s) missing files: " + ", ".join(f["model"] for f in findings[:20])
                   + (" and more" if len(findings) > 20 else "") if findings else "nothing missing"))
    except Exception as e:
        traceback.print_exc()
        _state.update(error=f"{type(e).__name__}: {e}")
        LOG.add("Stopped: " + _state["error"])
    finally:
        with _lock:
            _state["running"] = False
            _saved.save(_state)


def start(online=True):
    with _lock:
        _saved(_state)
        if _state["running"]:
            return False
        _state.update(running=True, done=0, todo=0, error=None)
    threading.Thread(target=_worker, args=(online,), daemon=True).start()
    return True


def status():
    with _lock:
        _saved(_state)
        s = dict(_state)
    s["log"] = LOG.lines(30)
    return s


def _gone(f, deleted=()):
    """True when the model a finding is about was deleted (its folder or file is no longer on the NAS)."""
    p = f.get("path")
    if not p:
        return False
    if any(d == p or d.startswith(p + "/") for d in deleted):
        return True
    return not os.path.exists(os.path.join(MODELS_ROOT, *p.split("/")))


def forget(paths):
    """Delete for good: drop the findings of deleted models (absolute file paths), so Queue missing
    files can't download them again into a folder that was just deleted."""
    deleted = {_rel(p) for p in paths}
    if not deleted:
        return
    with _lock:
        _saved(_state)
        old = _state.get("findings") or []
        keep = [f for f in old if not _gone(f, deleted)]
        if len(keep) == len(old):
            return
        _state["findings"] = keep
        if not _state["running"]:
            _saved.save(_state)


def current(findings):
    """Findings whose model is still on the NAS (one deleted some other way is left out)."""
    return [f for f in findings or [] if not _gone(f)]


def finding(fid):
    with _lock:
        _saved(_state)
    for f in _state.get("findings") or []:
        if f["id"] == fid:
            return f
    return None


def _subdirs(path):
    try:
        return sorted(e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith("."))
    except OSError:
        return []
