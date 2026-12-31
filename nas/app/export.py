"""Download CSV: one spreadsheet row per model, GitHub repo and kept installer version, for keeping a record
of the archive outside the app. Built only from what the app already knows: the Library's cached lists (the
same walk the Library page uses, never an extra one), the checksum and safety-scan databases, repos.json and
the installers index. Nothing on the disks is read for it."""
import csv
import io
import os
import sqlite3
import time
from datetime import datetime

import installers
import integrity
import library
import repos
import scanner

STORE_TYPES = [("lms", "LM Studio", "LM_Studio/models/"), ("ollama", "Ollama", "Ollama/models/manifests/"),
               ("comfy", "ComfyUI", "ComfyUI/models/"),
               ("mag", "Magnitude", "Magnitude/models/"), ("hf", "Hugging Face copy", "HuggingFace/"),
               ("colibri", "Colibri test", "Colibri_test/")]
COLUMNS = ["Type", "Name", "Source", "On PCs (last pull)", "Revision / version", "Folder in the archive", "Size (bytes)", "Size (GB)",
           "Files", "Last changed", "Checksum", "Safety", "Notes"]


def _date(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def _cell(v):
    """Text a spreadsheet won't run as a formula (a name starting with = + - @ is shown as typed)."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _sources():
    """{folder (relative to the archive): (repo, {revisions})} from the checksum database, where downloads
    record the Hugging Face repo and revision they came from. One quick read of a small database."""
    out = {}
    if not os.path.exists(integrity.DB_PATH):
        return out
    try:
        con = sqlite3.connect(f"file:{integrity.DB_PATH}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute("SELECT path, repo, revision FROM files WHERE repo IS NOT NULL AND repo != ''").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return out
    for path, repo, rev in rows:
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            e = out.setdefault("/".join(parts[:i]), {})
            e.setdefault(repo, set()).add(rev or "")
    return out


def _source_of(srcs, folder):
    hit = srcs.get(folder.rstrip("/"))
    if not hit:
        return "", ""
    repo = max(hit, key=lambda r: len(hit[r]))           # one folder is normally one repo
    revs = sorted(r for r in hit[repo] if r)
    rev = revs[0] if len(revs) == 1 else (f"{len(revs)} revisions" if revs else "")
    extra = sorted(set(hit) - {repo})
    return "https://huggingface.co/" + repo + (" (also " + ", ".join(extra) + ")" if extra else ""), rev


def rows(models, safe=None):
    """The export's rows (lists of cells, header first). models = the Library lists with Checksum and Safety
    summaries already added (main._with_checks)."""
    srcs = _sources()
    out = [COLUMNS]
    for key, label, base in STORE_TYPES:
        for m in models.get(key, []):
            o = m.get("origin")
            pcs = ("Copied from " + ", ".join(o["came"])) if o and o["came"] else "Copied from a PC"
            if key == "ollama":
                folder = m.get("manifest") or ""
                source, rev = "Ollama (" + pcs[0].lower() + pcs[1:] + ")", ""
                files = len(set(m.get("blobs") or [])) + 1
            elif key == "comfy":
                folder = base + m["name"]
                source, rev = _source_of(srcs, folder)
                source = source or pcs
                files = 1
            else:
                folder = base + m["name"]
                source, rev = _source_of(srcs, folder)
                if not source and key in ("lms", "mag"):
                    source = pcs
                if key == "mag":
                    rev = m.get("revision") or rev
                files = m.get("files", "")
            on_pcs = ""
            if o:
                on_pcs = ", ".join(o["still"]) or ("none" if not (o["unknown"] or o["unlisted"]) else "")
                if o["unknown"]:
                    on_pcs += ("; " if on_pcs else "") + "not known yet: " + ", ".join(o["unknown"])
                if o["unlisted"]:
                    on_pcs += ("; " if on_pcs else "") + "not checked (not on the PCs page): " + ", ".join(o["unlisted"])
            notes = []
            if m.get("status"):
                notes.append("PC app status: " + m["status"])
            out.append([label, m["name"], source, on_pcs, rev, folder, m["size"], f"{m['size'] / 1024 ** 3:.2f}", files,
                        _date(m.get("modified")), (m.get("verify") or {}).get("label", ""),
                        (m.get("safety") or {}).get("label", ""), "; ".join(notes)])
    safe = scanner.results() if safe is None else safe
    sfolders = scanner.by_folder(safe)
    for r in repos.listing()["repos"]:
        slug = r["slug"]
        size = ((r.get("size") or 0) if r.get("present") else 0) + (r.get("release_size") or 0)
        notes = []
        if r.get("present"):
            notes.append(f"{r.get('branches') or 0} branches, {r.get('tags') or 0} tags")
        else:
            notes.append("not copied yet")
        if r.get("release_size"):
            notes.append(f"{r.get('releases_count') or 0} releases kept")
        if r.get("upstream_archived"):
            notes.append("archived upstream")
        if r.get("checked"):
            notes.append("last checked " + _date(r["checked"]))
        rel = f"{repos.FOLDER}/{slug}.releases"
        safety = scanner.summarize(safe, sfolders, prefix=rel)["label"] if r.get("release_size") else ""
        out.append(["GitHub repo", slug, "https://github.com/" + slug, "", (r.get("head") or "")[:12],
                    f"{repos.FOLDER}/{slug}.git", size, f"{size / 1024 ** 3:.2f}", "",
                    _date(r.get("changed") or r.get("head_date")), "", safety, "; ".join(notes)])
    for it in installers.listing():
        for v in it["versions"]:
            fs = v.get("files") or []
            size = sum(f.get("size") or 0 for f in fs)
            paths = ["installers/" + f["rel"] for f in fs if f.get("rel")]
            folder = os.path.dirname(paths[0]) if len(paths) > 1 else (paths[0] if paths else "")
            safety = scanner.summarize(safe, paths=paths)["label"] if paths else ""
            shas = [f["sha256"] for f in fs if f.get("sha256")]
            out.append(["Installer", f"{it['app']} ({it['os']})", v.get("url") or it.get("url") or "", "",
                        v.get("version") or "", folder, size, f"{size / 1024 ** 3:.2f}", len(fs), _date(v.get("at")),
                        ("SHA-256 " + shas[0]) if len(shas) == 1 else (f"SHA-256 of {len(shas)} files kept" if shas else ""),
                        safety, ""])
    return out


def csv_bytes(models, safe=None):
    """The CSV file: UTF-8 with a byte-order mark so Excel shows names correctly, Windows line endings."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    for r in rows(models, safe):
        w.writerow([_cell(c) if isinstance(c, str) else c for c in r])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def filename():
    return time.strftime("ai-models-backup-%Y-%m-%d.csv")
