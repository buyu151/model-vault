"""Magnitude's model store, as the archive keeps it.

On a PC, Magnitude keeps models like the Hugging Face cache: models--<owner>--<name>/snapshots/<commit>/<file>, each
entry a link to the same file in blobs/ (a hard link on Windows, so a share lists the bytes twice). Only finished
downloads get a snapshot, under the full commit id; a half-made one has a temporary name.

In the archive each model is plain files in Magnitude/models/<owner>/<model>, and one folder only ever holds files of
one commit: dates on a PC say when a file was downloaded, not which revision is newer, so revisions are never mixed and
never replace each other. The first one kept has the plain name; any other goes to <model>-rev-<first 12 of its commit>.
NOTE, a small file in each folder, records the commit."""
import json
import os
import re

# anchored at the share (hub, or the folder it is in): a repo can hold any path, also one that looks like another model
SNAPSHOT_RE = re.compile(r"^(?:hub/)?models--([^/]+)/snapshots/([0-9a-f]{40,64})/(.+)$")
REV_RE = re.compile(r"-rev-[0-9a-f]{12}$")
SET_ASIDE_RE = re.compile(r"\.invalid-(\d+-\d+|partial_[0-9a-f]{32})$")      # damaged files Magnitude renamed and kept
SENT = "-from-magnitude"
NOTE = ".magnitude.json"
NO_OWNER = "_no-owner"        # old Hugging Face repos without an owner (models--gpt2)


def revision(folder):
    """The commit a kept model folder holds, or "" when it isn't recorded."""
    try:
        with open(os.path.join(folder, NOTE), encoding="utf-8") as f:
            rev = json.load(f).get("revision")
    except (OSError, ValueError, AttributeError):
        return ""
    return rev if isinstance(rev, str) and re.fullmatch(r"[0-9a-f]{40,64}", rev) else ""


def note(folder, commit):
    """Record the commit of a model folder, before its first file is copied."""
    p = os.path.join(folder, NOTE)
    if os.path.exists(p):
        return
    os.makedirs(folder, exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"revision": commit}, f)
    os.replace(p + ".tmp", p)


def tidy(folder):
    """After a copy that failed: don't leave a model folder that holds nothing but the note."""
    if any(n != NOTE for _d, _s, names in os.walk(folder) for n in names):
        return
    try:
        os.remove(os.path.join(folder, NOTE))
        for d, _s, _n in os.walk(folder, topdown=False):
            os.rmdir(d)
    except OSError:
        pass


def _has_rev(name, folder):
    """Did the app add the revision to this name? (A repo's own name could end the same way.)"""
    rev = revision(folder) if folder else ""
    return name.endswith(f"-rev-{rev[:12]}") if rev else bool(REV_RE.search(name))


def repo_of(name, folder=""):
    """The Hugging Face repo of a kept model (<owner>/<model>), or "" for one without an owner."""
    if name.startswith(NO_OWNER + "/"):
        return ""
    return REV_RE.sub("", name) if _has_rev(name, folder) else name


def send_name(name, folder):
    """The folder a model gets in a PC's LM Studio models: always one that names its revision, so it can never land on
    (and replace) files LM Studio downloaded itself from the same repo."""
    if _has_rev(name, folder):
        return name
    rev = revision(folder)
    return name + (f"-rev-{rev[:12]}" if rev else SENT)


def without_sent(files, root):
    """A PC's LM Studio files [(rel, size, mtime)] without the ones Send to PC put there from Magnitude/models (root):
    copying those back would keep them twice. Only a file the archive still has, at the same size, is left out."""
    folders, out = {}, []
    for f in files:
        parts = f[0].replace("\\", "/").split("/")
        name = "/".join(parts[:2])
        if len(parts) > 2 and (REV_RE.search(name) or name.endswith(SENT)):
            if name not in folders:
                plain = name[:-len(SENT)] if name.endswith(SENT) else REV_RE.sub("", name)
                folders[name] = next((d for n in (name, plain) for d in [os.path.join(root, *n.split("/"))]
                                      if os.path.isdir(d) and send_name(n, d) == name), "")
            try:
                if folders[name] and os.path.getsize(os.path.join(folders[name], *parts[2:])) == f[1]:
                    continue
            except OSError:
                pass
        out.append(f)
    return out


def plan(files, dest_root):
    """[(path on the PC, size, mtime)] -> ([(rel, size, mtime)], {rel: path on the PC}, {model folder: commit}), with
    rel = <owner>/<model>/<file> in the archive. Blobs, unfinished downloads and Magnitude's own records are left out."""
    snaps = {}
    for path, size, mtime in files:
        m = SNAPSHOT_RE.match(path)
        if not m:
            continue
        if SET_ASIDE_RE.search(m.group(3)):
            continue
        owner, sep, name = m.group(1).partition("--")
        if not sep:
            owner, name = NO_OWNER, owner
        if not owner or not name or owner.startswith(".") or name.startswith("."):
            continue
        snaps.setdefault((owner, name, m.group(2)), []).append((m.group(3), size, mtime, path))
    out, on_pc, commits, plain = [], {}, {}, {}
    # on the first pull the latest download gets the plain name
    for (owner, name, commit), entries in sorted(snaps.items(), key=lambda s: (-max(e[2] for e in s[1]), s[0])):
        model = f"{owner}/{name}"
        base = os.path.join(dest_root, owner, name)
        other = f"{model}-rev-{commit[:12]}"
        if not os.path.isdir(os.path.join(dest_root, *other.split("/"))):
            taken = plain.get(model.lower()) or (revision(base) or "unknown" if os.path.isdir(base) else commit)
            if taken == commit:
                plain[model.lower()] = commit
                other = model
        commits[other] = commit
        for sub, size, mtime, path in entries:
            rel = f"{other}/{sub}"
            out.append((rel, size, mtime))
            on_pc[rel] = path
    return sorted(out), on_pc, commits
