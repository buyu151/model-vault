#!/usr/bin/env python3
"""Fails if a committed file looks like it holds a secret: an API token, a private key or a filled-in .env.

    python3 tools/check_secrets.py          # scans the files Git tracks; exit 1 on any hit

Runs in CI on every push and pull request. Keep real values in nas/.env only (Git ignores it).
"""
import re
import subprocess
import sys

PATTERNS = {
    "Hugging Face token": r"\bhf_[A-Za-z0-9]{30,}",
    "GitHub token": r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}",
    "OpenAI / Anthropic key": r"\bsk-(ant-)?[A-Za-z0-9_-]{30,}",
    "AWS key": r"\bAKIA[0-9A-Z]{16}\b",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "filled-in secret": r"^\s*(APP_PASSWORD|SMB_PASSWORD|HF_TOKEN|PULL_TOKEN)\s*=\s*\S+",
}
SKIP = ("tools/check_secrets.py",)


def main():
    files = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True).stdout.decode().split("\0")
    rx = {name: re.compile(p, re.M) for name, p in PATTERNS.items()}
    hits = []
    for f in filter(None, files):
        if f in SKIP:
            continue
        if f.endswith("/.env") or f == ".env":
            hits.append(f"{f}: a .env file is committed")
        with open(f, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")   # binary files are scanned too
        for n, line in enumerate(text.splitlines(), 1):
            for name, r in rx.items():
                if name == "filled-in secret" and not re.search(r"(\.env|\.ya?ml|\.md|\.txt|\.conf)[^/]*$", f):
                    continue          # code reads these names from the environment
                if r.search(line):
                    hits.append(f"{f}:{n}: looks like a {name}")
    if hits:
        print("\n".join(hits))
        print(f"{len(hits)} possible secret(s) found. Remove them (and rotate any real one) before pushing.")
        return 1
    print(f"No secrets found in {len([f for f in files if f])} files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
