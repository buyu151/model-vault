"""Small Hugging Face Hub client: list a repo's files and download one file
with resume and checksum verification. Only `requests` is needed."""
import hashlib
import os
import re
import time
from urllib.parse import quote

import requests

import dedup
from locks import dest_lock

ENDPOINT = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
CHUNK = 8 * 1024 * 1024
UA = "ai-models-nas-sync/1.0"

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$")


class HubError(Exception):
    pass


class Mismatch(HubError):
    """The downloaded file isn't the size or checksum it was queued with (often: it changed on Hugging Face)."""


class Cancelled(Exception):
    pass


def token():
    return (os.environ.get("HF_TOKEN") or "").strip() or None


def _headers(extra=None):
    h = {"User-Agent": UA}
    t = token()
    if t:
        h["Authorization"] = f"Bearer {t}"
    if extra:
        h.update(extra)
    return h


def parse_repo(text):
    """Accept 'org/name' or a huggingface.co URL; return 'org/name'."""
    t = (text or "").strip()
    m = re.match(r"^https?://(?:www\.)?huggingface\.co/(.+)$", t)
    if m:
        t = m.group(1)
    t = t.split("?")[0].split("#")[0].strip("/")
    parts = t.split("/")
    if len(parts) >= 2:
        t = parts[0] + "/" + parts[1]
    if not REPO_RE.match(t) or ".." in t:
        raise HubError("Enter a model as owner/name, for example Qwen/Qwen3-8B-GGUF, or paste its Hugging Face link.")
    return t


def safe_rel(path):
    """Reject absolute paths and '..' so a repo can't write outside its folder."""
    p = (path or "").replace("\\", "/")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or p.startswith("/") or any(x == ".." for x in parts) or ":" in parts[0]:
        raise HubError(f"Unsafe file path in repository: {path!r}")
    return "/".join(parts)


def list_files(repo, revision="main"):
    """Return (files, raw_tree). files: [{path, size, sha256 or None, git_oid or None}]."""
    url = f"{ENDPOINT}/api/models/{repo}/tree/{quote(revision, safe='')}?recursive=true"
    raw = []
    while url:
        r = requests.get(url, headers=_headers(), timeout=30)
        if r.status_code == 401:
            raise HubError("Hugging Face refused access (401). The model may be gated or private: "
                           "accept its licence on huggingface.co and set HF_TOKEN in the app's .env.")
        if r.status_code == 404:
            raise HubError(f"Model {repo} (revision {revision}) was not found on Hugging Face.")
        r.raise_for_status()
        raw.extend(r.json())
        url = r.links.get("next", {}).get("url")
    return _files(raw), raw


def _files(raw):
    files = []
    for e in raw:
        if e.get("type") != "file":
            continue
        lfs = e.get("lfs") or {}
        files.append({
            "path": safe_rel(e["path"]),
            "size": int(lfs.get("size") or e.get("size") or 0),
            "sha256": lfs.get("oid") or None,     # LFS files carry a SHA-256
            # small (non-LFS) files carry their git blob id, which pins them to this revision
            "git_oid": None if lfs else (e.get("oid") if re.fullmatch(r"[0-9a-f]{40}", e.get("oid") or "") else None),
        })
    files.sort(key=lambda f: f["path"].lower())
    return files


def file_info(repo, revision, path):
    """The file as it is on Hugging Face now: {path, size, sha256, git_oid}, or None when it is gone.
    Lists only the file's own folder. Raises HubError (or a requests error) when Hugging Face can't be asked."""
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    url = f"{ENDPOINT}/api/models/{repo}/tree/{quote(revision, safe='')}" + (f"/{quote(folder)}" if folder else "")
    raw = []
    first = True
    while url:
        r = requests.get(url, headers=_headers(), timeout=30)
        if r.status_code == 404 and first:
            return None          # the folder (or the repo / revision) is gone
        first = False
        if r.status_code == 401:
            raise HubError("Hugging Face refused access (401)")
        r.raise_for_status()
        raw.extend(r.json())
        url = r.links.get("next", {}).get("url")
    for f in _files(raw):
        if f["path"] == path:
            return f
    return None


def security_status(repo):
    """{file path: level} of the files Hugging Face's own scanners (malware, pickle imports) flag in a repo,
    {} when it flags none, None when Hugging Face couldn't be asked (offline, gated, removed)."""
    try:
        r = requests.get(f"{ENDPOINT}/api/models/{repo}", params={"securityStatus": "true"}, headers=_headers(),
                         timeout=30)
        if r.status_code != 200:
            return None
        st = (r.json() or {}).get("securityRepoStatus") or {}
    except (requests.RequestException, ValueError, AttributeError):
        return None
    out = {}
    for f in st.get("filesWithIssues") or [] if isinstance(st, dict) else []:
        if isinstance(f, dict) and f.get("path"):
            level = str(f.get("level") or "suspicious").lower()
            if level not in ("safe", "ok", "clean"):
                out[str(f["path"])] = level
    return out


SEARCH_FIELDS = ("downloads", "likes", "lastModified", "tags", "gated", "pipeline_tag")


def search(query, limit=20, gguf_only=False):
    """Models whose name contains `query`, most downloaded first:
    [{id, downloads, likes, updated, gguf, gated, task}]."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    params = [("search", q), ("limit", str(max(1, min(int(limit), 50)))), ("sort", "downloads"), ("direction", "-1")]
    if gguf_only:
        params.append(("filter", "gguf"))
    url = f"{ENDPOINT}/api/models"
    r = requests.get(url, params=params + [("expand[]", f) for f in SEARCH_FIELDS], headers=_headers(), timeout=20)
    if r.status_code == 400:   # older or proxied endpoints may not accept expand[]
        r = requests.get(url, params=params + [("full", "true")], headers=_headers(), timeout=20)
    r.raise_for_status()
    out = []
    for m in r.json():
        mid = m.get("id") or m.get("modelId")
        if not mid or not REPO_RE.match(mid):
            continue
        tags = [t.lower() for t in (m.get("tags") or []) if isinstance(t, str)]
        out.append({"id": mid, "downloads": int(m.get("downloads") or 0), "likes": int(m.get("likes") or 0),
                    "updated": (m.get("lastModified") or m.get("createdAt") or "")[:10],
                    "gguf": "gguf" in tags or mid.lower().endswith("gguf"),
                    "gated": bool(m.get("gated")), "task": m.get("pipeline_tag") or ""})
    return out


def fetch_readme(repo, revision="main"):
    r = requests.get(f"{ENDPOINT}/{repo}/raw/{quote(revision, safe='')}/README.md", headers=_headers(), timeout=30)
    return r.text if r.status_code == 200 else None


def download(repo, revision, path, dest, size, sha256, progress=None, should_stop=None, retries=6, git_oid=None,
             fresh=False):
    """Download one file to dest. Resumes from dest + '.part'.
    progress(done_bytes) is called now and then; should_stop() -> True cancels.
    Every file is checked against the revision's own id: SHA-256 for LFS files, the git blob id
    for small files. A file with neither is always fetched again in full, never skipped or resumed.
    Returns 'skipped' if dest already matches, else 'downloaded'."""
    with dest_lock(dest):
        return _download(repo, revision, path, dest, size, sha256, progress, should_stop, retries, git_oid, fresh)


def _matches(fp, size, sha256, git_oid, should_stop):
    if os.path.getsize(fp) != size:
        return False
    if sha256:
        return _sha256_file(fp, should_stop) == sha256
    if git_oid:
        return _git_blob_id(fp) == git_oid
    return False


def _download(repo, revision, path, dest, size, sha256, progress, should_stop, retries, git_oid, fresh=False):
    if os.path.exists(dest) and _matches(dest, size, sha256, git_oid, should_stop):
        return "skipped"
    # fresh: "Download again" after damage. A copy on the NAS may share the same damaged data, so don't reuse one.
    if sha256 and not fresh and dedup.clone_existing(sha256, size, dest):
        return "linked"          # same bytes already on the NAS: shared, nothing downloaded
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    if not sha256 and os.path.exists(part):
        os.remove(part)          # small file: never resume, it may be from another revision
    url = f"{ENDPOINT}/{repo}/resolve/{quote(revision, safe='')}/{quote(path)}"
    attempt = 0
    while True:
        try:
            _fetch(url, part, size, progress, should_stop)
            break
        except Cancelled:
            raise
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as e:
            attempt += 1
            if attempt > retries:
                raise HubError(f"Network error after {retries} retries: {e}")
            time.sleep(min(60, 2 ** attempt))
    got = os.path.getsize(part)
    if size and got != size:
        os.remove(part)
        raise Mismatch(f"Size mismatch for {path}: expected {size}, got {got}. Partial file removed.")
    if (sha256 or git_oid) and not _matches(part, got, sha256, git_oid, should_stop):
        os.remove(part)
        raise Mismatch(f"Checksum mismatch for {path}. Partial file removed.")
    os.replace(part, dest)
    return "downloaded"


def _fetch(url, part, size, progress, should_stop):
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if size and have > size:
        os.remove(part)
        have = 0
    if size and have == size:
        return
    extra = {"Range": f"bytes={have}-"} if have else {}
    with requests.get(url, headers=_headers(extra), stream=True, timeout=(30, 120), allow_redirects=True) as r:
        if r.status_code == 401:
            raise HubError("Hugging Face refused the download (401): gated or private model; check HF_TOKEN.")
        if r.status_code == 416:
            return  # already complete
        if r.status_code not in (200, 206):
            raise HubError(f"Download failed: HTTP {r.status_code}")
        mode = "ab"
        if have and r.status_code == 200:   # server ignored the range: start again
            mode, have = "wb", 0
        done, last = have, 0.0
        with open(part, mode) as f:
            for chunk in r.iter_content(CHUNK):
                if should_stop and should_stop():
                    raise Cancelled()
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if progress and now - last > 1.5:
                    progress(done)
                    last = now
        if progress:
            progress(done)


def _sha256_file(path, should_stop=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if should_stop and should_stop():
                raise Cancelled()
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _git_blob_id(path):
    h = hashlib.sha1()
    h.update(f"blob {os.path.getsize(path)}\0".encode())
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()
