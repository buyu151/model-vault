"""Pull-only Docker proxy for the Offline kit (compose service docker-pull).

The app asks it to pull a public image that the NAS doesn't have yet; the read-only docker-proxy then lets the app
save it like any other image. This proxy holds the Docker socket, so it lets through exactly two requests and
nothing else:

- GET  /_ping                                   (is it up)
- POST /images/create?fromImage=<name>&tag=<tag> (docker pull <name>:<tag>, public images only)

and only from a known public registry (Docker Hub, ghcr.io, lscr.io, quay.io, gcr.io, registry.k8s.io,
mcr.microsoft.com, nvcr.io; PULL_REGISTRIES overrides the list): Docker pulls from the NAS's own network, so a
registry address must never point at the NAS itself or the LAN. No IP addresses, localhost, ports or one-word hosts,

and refuses a pull when <name>:<tag> is already on the NAS, so it can never change the image behind a tag another
project already uses. Everything else is refused: no import from a file (fromSrc), no registry login
(X-Registry-Auth is dropped), no delete, tag, push, load, build, and nothing about containers. One pull at a time.

Run as: python dockerpull.py (env DOCKER_SOCKET, default /var/run/docker.sock; PULL_PROXY_PORT, default 2375).
Standard library only.
"""
import http.client
import http.server
import json
import os
import re
import socket
import sys
import threading
from urllib.parse import parse_qsl, quote, urlsplit

SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")
PORT = int(os.environ.get("PULL_PROXY_PORT", "2375"))
VER = r"(?:/v1\.[0-9]{1,3})?"
PING = re.compile(rf"{VER}/_ping", re.ASCII)
CREATE = re.compile(rf"{VER}/images/create", re.ASCII)
# <name> as Docker writes it: [registry/]path/components, lower case, no tag, digest or port in it (fullmatch only)
COMP = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
NAME_RE = re.compile(rf"(?:[a-z0-9.-]+/)?{COMP}(?:/{COMP})*", re.ASCII)
TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", re.ASCII)
DEFAULT_REGISTRIES = ("docker.io,index.docker.io,ghcr.io,lscr.io,quay.io,gcr.io,registry.k8s.io,mcr.microsoft.com,"
                      "nvcr.io")
HOSTNAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+",
                         re.ASCII)


def _public_host(h):
    """A registry host that can be on the list: a dotted name, no port, not an IP address, not localhost."""
    return (bool(HOSTNAME_RE.fullmatch(h)) and not h.rsplit(".", 1)[-1].isdigit()
            and h != "localhost" and not h.endswith((".localhost", ".local", ".lan", ".home", ".internal")))


# the app and this proxy both read PULL_REGISTRIES from nas/.env (empty or unset: the list above); entries that
# could point at the NAS or the LAN are dropped
REGISTRIES = sorted({r for r in (x.strip().lower() for x in (os.environ.get("PULL_REGISTRIES") or DEFAULT_REGISTRIES)
                                 .split(",")) if r and _public_host(r)})
_one = threading.Lock()
_slots = threading.BoundedSemaphore(8)    # at most 8 requests at once (the container may run 32 processes)


def registry(name):
    """The registry host a name points at ("" = Docker Hub), the way Docker reads it: the first part is a host
    when it has a dot or a colon or is "localhost"."""
    first, _, rest = name.partition("/")
    return first if rest and ("." in first or ":" in first or first == "localhost") else ""


def valid_name(name, any_registry=False):
    """A name this proxy may pull: well formed and from Docker Hub or a registry on the list."""
    if len(name) > 255 or not NAME_RE.fullmatch(name):
        return False
    host = registry(name)
    return host == "" or host in REGISTRIES or any_registry


class _Unix(http.client.HTTPConnection):
    def __init__(self, timeout=None):
        super().__init__("localhost", timeout=timeout)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            s.settimeout(self.timeout)
        s.connect(SOCKET)
        self.sock = s


def valid_pull(query):
    """(name, tag) for an allowed pull, else None. Only fromImage and tag, each once, both valid."""
    pairs = parse_qsl(query, keep_blank_values=True)
    keys = [k for k, _ in pairs]
    if sorted(keys) != ["fromImage", "tag"]:
        return None
    q = dict(pairs)
    name, tag = q["fromImage"], q["tag"]
    if not valid_name(name) or not TAG_RE.fullmatch(tag):
        return None
    return name, tag


def _exists(name, tag):
    c = _Unix(timeout=30)
    try:
        c.request("GET", f"/images/{quote(name + ':' + tag, safe='')}/json")
        r = c.getresponse()
        body = r.read(65536)
        if r.status == 404 and b"no such image" in body.lower():
            return False
        if r.status == 200:
            return True
        raise OSError(f"Docker answered {r.status} when asked about {name}:{tag}")
    finally:
        c.close()


def _line(wfile, msg):
    """A last progress line saying why a pull stopped, so the app never takes a cut-off stream for a finished pull."""
    try:
        wfile.write(b"\n" + json.dumps({"error": msg}).encode() + b"\n")
        wfile.flush()
    except OSError:
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"      # close-delimited answers: the pull's progress streams straight through
    server_version = "dockerpull"
    timeout = 60                       # a client that sends nothing (or stops reading) is dropped, freeing its thread

    def log_message(self, fmt, *args):
        sys.stdout.write("%s %r\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()

    def _say(self, code, msg):
        b = json.dumps({"message": msg}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def handle(self):
        if not _slots.acquire(blocking=False):
            try:        # raw: no request has been read, so the usual reply (which logs the request line) can't be used
                b = json.dumps({"message": "Too many requests at once"}).encode()
                self.wfile.write(b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: " + str(len(b)).encode() + b"\r\n\r\n" + b)
            except Exception:
                pass
            return
        # the request line and headers must arrive within 30 s in all (a client trickling them in can't hold a slot)
        deadline = threading.Timer(30, self._cut)
        deadline.daemon = True
        self._deadline = deadline
        deadline.start()
        try:
            super().handle()
        finally:
            deadline.cancel()
            _slots.release()

    def _cut(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self):
        ok = super().parse_request()
        self._deadline.cancel()         # headers are in: a pull may now stream for as long as it takes
        return ok

    def _no(self):
        self._say(403, "Not allowed: this proxy only pulls images the NAS doesn't have yet, from Docker Hub or a registry on its list")

    def do_GET(self):
        if not PING.fullmatch(urlsplit(self.path).path):
            return self._no()
        c = _Unix(timeout=10)
        try:
            c.request("GET", "/_ping")
            r = c.getresponse()
            b = r.read(64)
            self.send_response(r.status)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b)
        except OSError as e:
            self._say(502, f"Docker isn't answering: {e}")
        finally:
            c.close()

    def do_POST(self):
        u = urlsplit(self.path)
        ref = valid_pull(u.query) if CREATE.fullmatch(u.path) else None
        lengths = self.headers.get_all("Content-Length") or []
        if ref is None or self.headers.get("Transfer-Encoding") or lengths not in ([], ["0"]):
            return self._no()
        name, tag = ref
        if not _one.acquire(blocking=False):
            return self._say(429, "Another pull is running (or one just stopped and Docker hasn't noticed yet, which "
                                  "can take up to 10 minutes); try again when it has finished")
        try:
            try:
                if _exists(name, tag):
                    return self._say(409, f"{name}:{tag} is already on the NAS, so it isn't pulled again (a pull "
                                          "could change the image another project runs)")
            except OSError as e:
                return self._say(502, f"Docker isn't answering: {e}")
            # a big pull can take hours, but Docker sends progress all the time: 10 minutes of silence means stuck.
            # The app closing its side cancels the pull.
            c = _Unix(timeout=600)
            try:
                try:
                    c.request("POST", f"/images/create?fromImage={quote(name, safe='')}&tag={quote(tag, safe='')}",
                              headers={"Content-Length": "0"})
                    r = c.getresponse()
                except OSError as e:
                    return self._say(502, f"Docker isn't answering: {e}")
                self.send_response(r.status)
                self.send_header("Content-Type", r.getheader("Content-Type") or "application/json")
                self.end_headers()
                while True:
                    try:
                        b = r.read1(65536)
                    except (OSError, http.client.HTTPException) as e:
                        _line(self.wfile, f"Docker stopped answering during the pull: {e}")
                        break
                    if not b:
                        break
                    self.wfile.write(b)
                    self.wfile.flush()
            except OSError:
                pass                    # the app stopped (Stop, Pause everything): closing Docker's side ends the pull
            finally:
                c.close()
        finally:
            _one.release()

    def _refuse(self):
        self._no()

    do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _refuse


def main():
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"Pull-only Docker proxy on port {PORT} (socket {SOCKET})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
