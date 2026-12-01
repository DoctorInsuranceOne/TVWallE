#!/usr/bin/env python3
"""TVWallE web controller.

A small web page, served by the kiosk on port 8080, to refresh the TV's page,
open another page, go back to the default page, restart the browser, choose
where the sound goes and how loud, and see the browser's network traffic.

How it works:
- It drives Firefox through WebDriver BiDi, Firefox's remote-control protocol.
  The kiosk starts Firefox with --remote-debugging-port, which listens on
  127.0.0.1:9222 only. The controller keeps one session open: it records the
  page's requests (the Network page) and carries the buttons.
- Sound runs in the kiosk user's session, which this service can't reach. Each
  sound action starts tvwalle-sound@<action>.service (polkit allows exactly
  those), which runs kiosk-sound as the kiosk user and leaves its answer in
  /run/tvwalle-sound/status.json.
- A page opened from here is remembered in /var/lib/tvwalle/url, so a restart
  or reboot comes back to it. "Back to the default page" forgets it.
- "Restart browser" runs `systemctl restart tvwalle-kiosk.service`, and
  "Update now" `systemctl start tvwalle-update.service`; a polkit rule lets
  this service's user do exactly those, the sound actions, and nothing else.
- "Check for updates" asks GitHub, through the updater (tvwalle-update
  --check), whether a newer signed release is out (docs/UPDATES.md).
- It asks for the password set with `sudo tvwalle-passwd`. Requests from the
  kiosk itself (127.0.0.1, e.g. through an SSH tunnel) skip it: whoever can SSH
  in already has root.
- POSTs must be JSON and come from this page's own origin, so no other web page
  (including one shown on the TV) can press its buttons.

Python standard library only. Installed by TVWallE provision/install.sh.

Maintenance:
  controller.py --set-password       set the password (what tvwalle-passwd runs)
  controller.py --hash-password      read a password on standard input and print
                                     its hash, as the password file holds it
                                     (tools/build-installer.sh)
  controller.py --run-script 'JS'    run JavaScript in the kiosk page, print the
                                     result (diagnostics; e.g. 'return document.title');
                                     asks the running controller, on the kiosk only
  controller.py --watchdog           one watchdog check (tvwalle-watchdog.timer,
                                     every minute): three missed checks in a row
                                     restart the browser
"""

import argparse
import base64
import http.client
import grp
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

LISTEN = ("0.0.0.0", 8080)
# Firefox's WebDriver BiDi server (kiosk-session starts it on 127.0.0.1 only).
REMOTE_AGENT = ("127.0.0.1", 9222)
LINK_RETRY_SECONDS = 2
STUCK_RESTART_SECONDS = 600
# When the controller last restarted a browser held by a lost session (kept in a
# file, so a controller that keeps crashing can't restart the browser each time).
STUCK_RESTART_FILE = "/var/lib/tvwalle/stuck-session-restart"
# The Network page: how many requests are kept, and the events recorded.
NET_LOG_SIZE = 1000
NET_MAX_URL = 2000
# A request still "waiting" after this long is checked against the page's own
# record of finished downloads: Firefox doesn't report the end of some (the
# page's preloaded scripts), and those would otherwise wait for ever.
PAGE_CHECK_AFTER_MS = 5000
PAGE_CHECK_SECONDS = 5
NET_EVENTS = ["network.beforeRequestSent", "network.responseStarted",
              "network.responseCompleted", "network.fetchError"]
KIOSK_CONF = "/etc/tvwalle/kiosk.conf"
SAVED_URL = "/var/lib/tvwalle/url"
PASSWORD_FILE = "/etc/tvwalle/controller-password"
CONTROLLER_GROUP = "tvwalle-ctl"
STATIC_DIR = "/usr/local/share/tvwalle/controller"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/network": ("network.html", "text/html; charset=utf-8"),
    "/network.js": ("network.js", "text/javascript; charset=utf-8"),
}
FALLBACK_URL = "https://crm.az.diofl.net/#/tv"
KIOSK_UNIT = "tvwalle-kiosk.service"

# Updates (docs/UPDATES.md)
UPDATE_UNIT = "tvwalle-update.service"
UPDATER = "/usr/local/lib/tvwalle/tvwalle-update"
VERSION_FILE = "/opt/tvwalle/VERSION"
UPDATE_STATUS = "/var/lib/tvwalle/update-status.json"
DEPLOYED_BY_HAND = "/var/lib/tvwalle/deployed-by-hand"
CHECK_TIMEOUT = 90

# Sound (docs/SOUND.md): actions run as tvwalle-sound@<action>.service.
SOUND_UNIT = "tvwalle-sound@{}.service"
SOUND_STATUS = "/run/tvwalle-sound/status.json"
SOUND_TIMEOUT = 40

SESSION_SECONDS = 12 * 3600
MAX_URL_LENGTH = 2048
MAX_BODY = 8 * 1024
# Five wrong passwords from one address within ten minutes locks it out for ten.
LOGIN_FAILS_ALLOWED = 5
LOGIN_WINDOW_SECONDS = 600

# Watchdog: a browser that misses this many checks in a row (one a minute) is
# restarted. A kiosk started less than WATCHDOG_GRACE_SECONDS ago isn't checked.
WATCHDOG_STATE = "/var/lib/tvwalle/watchdog-misses"
WATCHDOG_MISSES = 3
WATCHDOG_GRACE_SECONDS = 120

# scrypt: 16 MiB of memory per check, a fraction of a second on the kiosk.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LENGTH = 8


# --- The browser (WebDriver BiDi) ---------------------------------------------
#
# Firefox runs with --remote-debugging-port, which serves WebDriver BiDi on
# 127.0.0.1 only. The controller keeps ONE session open for as long as both
# run: it records the page's network traffic (the Network page) and carries the
# buttons (refresh, open a page). One session, because Firefox allows only one:
# a second is refused ("Maximum number of active sessions"), and a classic
# Marionette session ends the BiDi one (measured on Firefox ESR 153).
#
# A session only ends on "session.end": a dropped connection (the controller
# killed) leaves it open until Firefox restarts. So a stop ends it first
# (SIGTERM), and a controller that finds the browser still held by a session it
# can't reach restarts the browser, at most once every STUCK_RESTART_SECONDS.


class BrowserError(Exception):
    pass


class WebSocket:
    """A small WebSocket client (RFC 6455): text frames of JSON, no extensions."""

    def __init__(self, address, path, timeout=10):
        self.sock = socket.create_connection(address, timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f"GET {path} HTTP/1.1\r\nHost: {address[0]}:{address[1]}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk or len(head) > 8192:
                raise OSError("the browser closed the connection while connecting")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("the browser refused the connection: " + head.split(b"\r\n", 1)[0].decode("latin-1"))
        self._send_lock = threading.Lock()

    def _frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += n.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += n.to_bytes(8, "big")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(bytes(header) + mask + masked)

    def send_json(self, obj):
        self._frame(0x1, json.dumps(obj).encode())

    def _exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise OSError("the browser closed the connection")
            data += chunk
        return data

    def recv_json(self):
        message = b""
        while True:
            first, second = self._exact(2)
            opcode, n = first & 0x0F, second & 0x7F
            if n == 126:
                n = int.from_bytes(self._exact(2), "big")
            elif n == 127:
                n = int.from_bytes(self._exact(8), "big")
            if second & 0x80:
                mask = self._exact(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._exact(n)))
            else:
                payload = self._exact(n)
            if opcode == 0x9:  # ping
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:
                raise OSError("the browser closed the connection")
            message += payload
            if first & 0x80:
                return json.loads(message)

    def close(self):
        try:
            self._frame(0x8, (1000).to_bytes(2, "big"))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# Query or fragment parameters whose values are never shown on the Network page.
SECRET_PARAM = re.compile(r"token|key|code|sig|secret|password|passwd|auth|session|jwt|^sid$", re.I)


def redact_params(text):
    if "=" not in text:
        return text
    parts = []
    for item in text.split("&"):
        name, sep, value = item.partition("=")
        parts.append(f"{name}=…" if sep and value and SECRET_PARAM.search(unquote(name)) else item)
    return "&".join(parts)


def redact_url(url):
    """A request's address as the Network page shows it: no user name or
    password, token-like parameter values replaced by "…", data: addresses
    shortened, and never longer than NET_MAX_URL characters."""
    if not isinstance(url, str):
        return ""
    if url.startswith("data:"):
        return f"data:{url[5:40].split(',', 1)[0]}… ({len(url)} characters)"
    try:
        parts = urlsplit(url)
    except ValueError:
        return url[:NET_MAX_URL]
    netloc = parts.netloc.rpartition("@")[2]
    clean = urlunsplit((parts.scheme, netloc, parts.path, redact_params(parts.query), redact_params(parts.fragment)))
    return clean if len(clean) <= NET_MAX_URL else clean[:NET_MAX_URL] + "…"


def ms(value):
    """A BiDi time (milliseconds, possibly a float) as an int, or None."""
    return int(value) if isinstance(value, (int, float)) and value >= 0 else None


class NetLog:
    """The last NET_LOG_SIZE requests the kiosk's Firefox made, from WebDriver
    BiDi network events. Kept in memory only: a controller restart starts a new
    log. Each change bumps a counter, so the page asks only for what changed."""

    def __init__(self, size=None):
        self.size = size or NET_LOG_SIZE
        self._lock = threading.Lock()
        self._entries = {}  # key -> entry (dicts keep insertion order: oldest first)
        self._seq = 0
        self._reset_seq = 0
        self.recording_since = None  # ms; a request started before this may never report its end
        self._raw = {}  # key -> the unredacted address, kept here only to ask the page about it

    def _touch(self, entry):
        self._seq += 1
        entry["seq"] = self._seq

    def on_event(self, method, params):
        request = params.get("request") or {}
        rid = request.get("request")
        if not rid:
            return
        key = f"{rid}:{params.get('redirectCount') or 0}"
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                # Usually beforeRequestSent; a later event for a request seen
                # before the log started (or was cleared) records what it knows.
                entry = {"key": key, "started": ms(params.get("timestamp")), "state": "waiting",
                         "method": request.get("method") or "", "url": redact_url(request.get("url")),
                         "type": request.get("destination") or request.get("initiatorType") or "",
                         "document": bool(params.get("navigation"))}
                # In flight when recording began: Firefox may never report its end.
                if self.recording_since and entry["started"] and entry["started"] < self.recording_since:
                    entry["early"] = True
                self._entries[key] = entry
                if isinstance(request.get("url"), str):
                    self._raw[key] = request["url"]
            if method == "network.beforeRequestSent":
                entry["started"] = ms(params.get("timestamp")) or entry.get("started")
            response = params.get("response") or {}
            if response:
                entry["status"] = response.get("status")
                entry["status_text"] = response.get("statusText") or ""
                entry["mime"] = (response.get("mimeType") or "").split(";")[0]
                entry["from_cache"] = bool(response.get("fromCache"))
                # bytesReceived is 0 for some answers (read as a blob, say);
                # the body or content size is the next best.
                sizes = [response.get("bytesReceived"), response.get("bodySize"),
                         (response.get("content") or {}).get("size")]
                sizes = [n for n in sizes if isinstance(n, int) and n >= 0]
                if sizes:
                    entry["size"] = max(sizes)
            if method == "network.responseCompleted":
                entry["state"] = "done"
                entry["ended"] = ms(params.get("timestamp"))
                timings = request.get("timings") or {}
                entry["timings"] = {k: ms(v) for k, v in timings.items() if ms(v) is not None}
            elif method == "network.fetchError":
                entry["state"] = "failed"
                entry["ended"] = ms(params.get("timestamp"))
                entry["error"] = params.get("errorText") or "failed"
            elif method == "network.responseStarted" and entry["state"] == "waiting":
                entry["state"] = "receiving"
            self._entries.pop(key)
            self._entries[key] = entry  # most recently changed last
            self._touch(entry)
            while len(self._entries) > self.size:
                self._raw.pop(self._entries.pop(next(iter(self._entries)))["key"], None)
            if entry["state"] in ("done", "failed"):
                self._raw.pop(key, None)

    def recording(self, since_ms):
        with self._lock:
            self.recording_since = since_ms

    def connection_lost(self):
        """The browser connection ended: what was still in flight will never
        report its end (the browser restarted, usually)."""
        with self._lock:
            for entry in self._entries.values():
                if entry["state"] in ("waiting", "receiving"):
                    entry["state"] = "lost"
                    self._touch(entry)

    def unconfirmed(self, now_ms, older_ms=PAGE_CHECK_AFTER_MS):
        """Requests still waiting after `older_ms`: key -> address, to ask the page."""
        with self._lock:
            return {k: self._raw[k] for k, e in self._entries.items()
                    if e["state"] in ("waiting", "receiving") and not e.get("early") and k in self._raw
                    and e.get("started") and now_ms - e["started"] > older_ms}

    def confirm(self, key, status, size, ended_ms):
        """The page's own record says this request finished (Firefox didn't report it)."""
        with self._lock:
            entry = self._entries.get(key)
            if not entry or entry["state"] not in ("waiting", "receiving"):
                return
            entry["state"] = "done"
            entry["by_page"] = True
            if isinstance(status, int) and status > 0:
                entry["status"] = status
            if isinstance(size, int) and size >= 0:
                entry["size"] = size
            if ended_ms:
                entry["ended"] = ended_ms
            self._raw.pop(key, None)
            self._touch(entry)

    def clear(self):
        with self._lock:
            self._raw.clear()
            self._entries.clear()
            self._seq += 1
            self._reset_seq = self._seq

    def since(self, seq):
        """What changed after `seq`, and whether the page must start over."""
        with self._lock:
            reset = seq < self._reset_seq or seq > self._seq
            start = 0 if reset else seq
            changed = [dict(e) for e in self._entries.values() if e["seq"] > start]
            return {"seq": self._seq, "reset": reset, "entries": changed, "size": self.size}


def remote_value(value):
    """A WebDriver BiDi RemoteValue as plain JSON-able data."""
    if not isinstance(value, dict):
        return value
    kind, inner = value.get("type"), value.get("value")
    if kind in ("undefined", "null"):
        return None
    if kind in ("string", "boolean"):
        return inner
    if kind == "number":
        return inner if isinstance(inner, (int, float)) else str(inner)
    if kind == "bigint":
        return str(inner)
    if kind in ("array", "set"):
        return [remote_value(v) for v in inner or []]
    if kind in ("object", "map"):
        out = {}
        for pair in inner or []:
            k, v = pair if isinstance(pair, list) and len(pair) == 2 else (None, None)
            out[str(remote_value(k) if isinstance(k, dict) else k)] = remote_value(v)
        return out
    if kind == "date":
        return inner
    return f"[{kind}]"


class BrowserLink:
    """The controller's one WebDriver BiDi session with the kiosk's Firefox."""

    def __init__(self, netlog):
        self.netlog = netlog
        self._ws = None
        self._lock = threading.Lock()
        self._waiters = {}  # command id -> [threading.Event, response]
        self._next_id = 0
        self.connected_at = None
        self.last_error = "Connecting to the browser…"
        self._stopping = False

    # Commands

    def call(self, method, params=None, timeout=10):
        with self._lock:
            ws = self._ws if self.connected_at else None
            if ws is None:
                raise BrowserError(self.last_error or "The browser isn't connected yet.")
            self._next_id += 1
            cid = self._next_id
            waiter = [threading.Event(), None]
            self._waiters[cid] = waiter
        try:
            ws.send_json({"id": cid, "method": method, "params": params or {}})
        except OSError as err:
            self._waiters.pop(cid, None)
            raise BrowserError(f"The browser stopped answering ({err}).")
        if not waiter[0].wait(timeout):
            self._waiters.pop(cid, None)
            raise BrowserError("The browser didn't answer in time.")
        response = waiter[1]
        if response is None:
            raise BrowserError("The browser closed the connection.")
        if response.get("type") == "error":
            raise BrowserError(f"{method} failed: {response.get('error')}: {response.get('message')}")
        return response.get("result") or {}

    def top_context(self):
        contexts = self.call("browsingContext.getTree", {"maxDepth": 0}).get("contexts") or []
        if not contexts:
            raise BrowserError("The browser has no page open.")
        return contexts[0]

    # The session

    def start(self):
        threading.Thread(target=self._run, name="browser-link", daemon=True).start()
        threading.Thread(target=self._check_with_page, name="page-check", daemon=True).start()

    def _check_with_page(self):
        """Every few seconds, ask the page about requests Firefox left waiting."""
        # The page itself (a navigation entry) and what it downloaded (resource
        # entries); compared without the "#..." part, which the page's record drops.
        script = """(wanted) => {
            const bare = (u) => u.split("#")[0];
            const want = new Set(wanted.map(bare));
            const out = [];
            const seen = [...performance.getEntriesByType("navigation"), ...performance.getEntriesByType("resource")];
            for (const e of seen) {
                if (e.responseEnd > 0 && want.has(bare(e.name))) {
                    out.push([bare(e.name), e.responseStatus || 0, e.transferSize || e.encodedBodySize || 0,
                              Math.round(performance.timeOrigin + e.responseEnd)]);
                }
            }
            return out;
        }"""
        while not self._stopping:
            time.sleep(PAGE_CHECK_SECONDS)
            if not self.connected_at:
                continue
            waiting = self.netlog.unconfirmed(int(time.time() * 1000))
            if not waiting:
                continue
            try:
                answer = self.call("script.callFunction", {
                    "functionDeclaration": script,
                    "arguments": [{"type": "array", "value": [{"type": "string", "value": u}
                                                              for u in sorted(set(waiting.values()))]}],
                    "target": {"context": self.top_context()["context"]}, "awaitPromise": False,
                    "resultOwnership": "none"}, timeout=5)
            except BrowserError:
                continue
            finished = {}
            for row in remote_value(answer.get("result")) or []:
                if isinstance(row, list) and len(row) == 4:
                    finished[row[0]] = row
            for key, url in waiting.items():
                row = finished.get(url.split("#")[0])
                if row:
                    self.netlog.confirm(key, row[1], row[2], row[3])

    def stop(self):
        """End the session (a dropped connection would leave it open)."""
        self._stopping = True
        if self.connected_at:
            try:
                self.call("session.end", {}, timeout=3)
            except BrowserError:
                pass
        ws, self._ws = self._ws, None
        if ws:
            ws.close()

    def _handshake(self, ws, cid, method, params):
        ws.send_json({"id": cid, "method": method, "params": params})
        while True:
            message = ws.recv_json()
            if message.get("id") == cid:
                return message

    def _run(self):
        while not self._stopping:
            running = kiosk_running_seconds()
            if running is None:
                self.last_error = "The browser isn't running."
                time.sleep(LINK_RETRY_SECONDS)
                continue
            try:
                ws = WebSocket(REMOTE_AGENT, "/session")
            except OSError as err:
                self.last_error = "The browser isn't answering yet." if running < 60 else f"Can't reach the browser ({err})."
                time.sleep(LINK_RETRY_SECONDS)
                continue
            try:
                answer = self._handshake(ws, 1, "session.new", {"capabilities": {}})
                if answer.get("type") == "error":
                    ws.close()
                    self._session_refused(answer, running)
                    continue
                answer = self._handshake(ws, 2, "session.subscribe", {"events": NET_EVENTS})
                if answer.get("type") == "error":
                    raise OSError(f"subscribe failed: {answer.get('message')}")
            except (OSError, ValueError) as err:
                ws.close()
                self.last_error = f"Can't reach the browser ({err})."
                time.sleep(LINK_RETRY_SECONDS)
                continue
            ws.sock.settimeout(None)
            with self._lock:
                self._ws, self._next_id = ws, 100
                self.connected_at = time.time()
                self.last_error = None
            self.netlog.recording(int(self.connected_at * 1000))
            print("Connected to the browser (WebDriver BiDi).", flush=True)
            self._read(ws)
            self.netlog.connection_lost()
            with self._lock:
                self.connected_at = None
                self._ws = None
                waiters, self._waiters = self._waiters, {}
            for waiter in waiters.values():
                waiter[0].set()
            if not self._stopping:
                self.last_error = "The browser closed the connection; reconnecting…"
                print("Lost the browser connection; reconnecting.", flush=True)
                time.sleep(LINK_RETRY_SECONDS)

    def _read(self, ws):
        while True:
            try:
                message = ws.recv_json()
            except (OSError, ValueError):
                return
            if message.get("type") == "event":
                method = message.get("method") or ""
                if method.startswith("network."):
                    self.netlog.on_event(method, message.get("params") or {})
                continue
            waiter = self._waiters.pop(message.get("id"), None)
            if waiter:
                waiter[1] = message
                waiter[0].set()

    def _session_refused(self, answer, running):
        message = f"{answer.get('error')}: {answer.get('message')}"
        if "Maximum number of active sessions" not in message:
            self.last_error = f"The browser refused the connection ({message})."
            time.sleep(10)
            return
        # Held by a session nobody can reach (the controller was killed).
        # Only a browser restart frees it.
        now = time.time()
        try:
            last = float(read_text(STUCK_RESTART_FILE) or 0)
        except ValueError:
            last = 0.0
        if running >= 30 and not 0 <= now - last < STUCK_RESTART_SECONDS:
            try:
                with open(STUCK_RESTART_FILE, "w", encoding="utf-8") as f:
                    f.write(f"{now}\n")
            except OSError as err:
                print(f"Can't record the restart time: {err}", flush=True)
            self.last_error = "The browser was held by an old connection; restarting it."
            print("The browser is held by an old session; restarting it.", flush=True)
            try:
                restart_browser()
            except Exception as err:  # noqa: BLE001
                print(f"Restarting the browser failed: {err}", flush=True)
            time.sleep(5)
        else:
            self.last_error = ("The browser is held by an old connection. Press Restart browser to free it "
                               "(the controller does it by itself within 10 minutes).")
            time.sleep(10)


NETLOG = NetLog()
LINK = BrowserLink(NETLOG)


# --- URLs ---------------------------------------------------------------------

def default_url():
    """KIOSK_URL from /etc/tvwalle/kiosk.conf (the page the setup put there)."""
    url = ""
    try:
        with open(KIOSK_CONF, encoding="utf-8") as f:
            for line in f:
                if line.startswith("KIOSK_URL="):
                    url = line[len("KIOSK_URL="):].strip()
    except OSError:
        pass
    return url or FALLBACK_URL


def saved_url():
    try:
        with open(SAVED_URL, encoding="utf-8") as f:
            return f.readline().strip() or None
    except OSError:
        return None


def save_url(url):
    directory = os.path.dirname(SAVED_URL)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".url-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(url + "\n")
        os.chmod(tmp, 0o644)  # kiosk-session (another user) reads it
        os.replace(tmp, SAVED_URL)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def forget_saved_url():
    try:
        os.unlink(SAVED_URL)
    except FileNotFoundError:
        pass


def url_problem(url):
    """A sentence saying what's wrong with the URL, or None."""
    if not url:
        return "Type the address of a page."
    if len(url) > MAX_URL_LENGTH:
        return f"That address is too long (over {MAX_URL_LENGTH} characters)."
    if any(c.isspace() for c in url):
        return "Addresses can't contain spaces."
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return "Use a full web address starting with https:// (or http://)."
    return None


# --- Password -----------------------------------------------------------------

def password_is_set():
    try:
        return os.path.getsize(PASSWORD_FILE) > 0
    except OSError:
        return False


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            maxmem=SCRYPT_MAXMEM, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def check_password(password):
    try:
        with open(PASSWORD_FILE, encoding="utf-8") as f:
            stored = f.readline().strip()
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                                p=int(p), maxmem=SCRYPT_MAXMEM, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (OSError, ValueError):
        return False


def set_password():
    """What `sudo tvwalle-passwd` runs. Reads the password from the keyboard,
    or one line from standard input when that is not a terminal."""
    if os.geteuid() != 0:
        sys.exit("Run it as root: sudo tvwalle-passwd")
    if sys.stdin.isatty():
        import getpass
        password = getpass.getpass("New controller password: ")
        if getpass.getpass("Type it again: ") != password:
            sys.exit("The two passwords differ. Nothing changed.")
    else:
        password = sys.stdin.readline().rstrip("\n")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Use at least {MIN_PASSWORD_LENGTH} characters. Nothing changed.")

    gid = grp.getgrnam(CONTROLLER_GROUP).gr_gid
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PASSWORD_FILE), prefix=".controller-password-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(hash_password(password) + "\n")
        os.chown(tmp, 0, gid)
        os.chmod(tmp, 0o640)
        os.replace(tmp, PASSWORD_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print("Password set. Anyone signed in to the controller stays signed in until they sign out.")


def print_password_hash():
    """For tools/build-installer.sh: one line on standard input in, its hash out,
    so the installer USB carries the hash and never the password."""
    password = sys.stdin.readline().rstrip("\n")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    print(hash_password(password))


# --- Sessions and sign-in limits ----------------------------------------------

_state_lock = threading.Lock()
_sessions = {}  # token -> expiry (monotonic seconds)
_login_fails = {}  # client address -> [failure times]


def new_session():
    token = secrets.token_urlsafe(32)
    with _state_lock:
        _sessions[token] = time.monotonic() + SESSION_SECONDS
    return token


def session_valid(token):
    if not token:
        return False
    with _state_lock:
        expiry = _sessions.get(token)
        if expiry is None:
            return False
        if expiry < time.monotonic():
            del _sessions[token]
            return False
        return True


def end_session(token):
    with _state_lock:
        _sessions.pop(token, None)


def login_locked(addr):
    now = time.monotonic()
    with _state_lock:
        fails = [t for t in _login_fails.get(addr, []) if now - t < LOGIN_WINDOW_SECONDS]
        _login_fails[addr] = fails
        return len(fails) >= LOGIN_FAILS_ALLOWED


def note_login_failure(addr):
    with _state_lock:
        _login_fails.setdefault(addr, []).append(time.monotonic())


# --- Browser actions ----------------------------------------------------------

def browser_state():
    try:
        context = LINK.top_context()
        title = LINK.call("script.evaluate", {
            "expression": "document.title", "target": {"context": context["context"]},
            "awaitPromise": False, "resultOwnership": "none"}, timeout=5)
        return {"answering": True, "url": context.get("url"), "title": remote_value(title.get("result"))}
    except BrowserError as err:
        return {"answering": False, "error": str(err)}


def reload_page():
    LINK.call("browsingContext.reload", {"context": LINK.top_context()["context"], "wait": "none"})


def navigate(url):
    LINK.call("browsingContext.navigate", {"context": LINK.top_context()["context"], "url": url, "wait": "none"})


def page_script(script):
    """Run a function body in the kiosk page (diagnostics); its result as JSON."""
    answer = LINK.call("script.callFunction", {
        "functionDeclaration": "async function () {\n" + script + "\n}",
        "target": {"context": LINK.top_context()["context"]}, "awaitPromise": True,
        "resultOwnership": "none", "serializationOptions": {"maxObjectDepth": 4}}, timeout=30)
    if answer.get("type") == "exception":
        details = answer.get("exceptionDetails") or {}
        raise BrowserError(f"The script failed: {details.get('text') or 'an exception'}")
    return remote_value(answer.get("result"))


def restart_browser():
    result = subprocess.run(["systemctl", "restart", KIOSK_UNIT], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"The kiosk could not restart the browser. {detail}".strip())


# --- Updates ------------------------------------------------------------------

# The last "Check for updates" answer, shown until the next one (or a restart).
_last_check = {}


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def software_state():
    try:
        with open(UPDATE_STATUS, encoding="utf-8") as f:
            last_update = json.load(f)
    except (OSError, ValueError):
        last_update = None
    running = subprocess.run(["systemctl", "is-active", UPDATE_UNIT],
                             capture_output=True, text=True, timeout=10).stdout.strip() in ("activating", "active")
    return {
        "version": read_text(VERSION_FILE),
        "deployed_by_hand": read_text(DEPLOYED_BY_HAND) or None,
        "last_update": last_update,
        "updating": running,
        "last_check": _last_check or None,
    }


def check_for_update():
    try:
        out = subprocess.run(["/usr/bin/python3", UPDATER, "--check", "--json"],
                             capture_output=True, text=True, timeout=CHECK_TIMEOUT)
        result = json.loads(out.stdout)
    except subprocess.TimeoutExpired:
        result = {"ok": False, "error": "GitHub didn't answer in time. Try again later."}
    except (OSError, ValueError):
        result = {"ok": False, "error": "The updater isn't working on this kiosk."}
    result["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _last_check.clear()
    _last_check.update(result)
    return result


def start_update():
    result = subprocess.run(["systemctl", "start", "--no-block", UPDATE_UNIT],
                            capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"The kiosk could not start the update. {detail}".strip())


# --- Sound --------------------------------------------------------------------

class SoundRefused(RuntimeError):
    """The kiosk's sound said no (nothing to play through, say): not a fault."""


SOUND_ACTION = re.compile(r"^(status|tone|mute-on|mute-off|output-screen|output-pc|volume-(100|[1-9]?[0-9]))$")


def sound(action):
    """Run one kiosk-sound action as the kiosk user; its answer (the sound status)."""
    if not SOUND_ACTION.match(action):
        raise ValueError(f"Unknown sound action: {action}")
    try:
        result = subprocess.run(["systemctl", "start", SOUND_UNIT.format(action)],
                                capture_output=True, text=True, timeout=SOUND_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError("The kiosk's sound didn't answer in time.")
    try:
        with open(SOUND_STATUS, encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        status = None
    if result.returncode != 0:
        if status and status.get("error"):
            raise SoundRefused(status["error"])
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or "The kiosk's sound action failed.")
    if not status:
        raise RuntimeError("The kiosk's sound left no answer.")
    if status.get("error"):
        raise SoundRefused(status["error"])
    return status


# --- Watchdog -----------------------------------------------------------------

def firefox_answers(timeout=10):
    """Does Firefox's WebDriver BiDi server answer a plain HTTP request? It runs
    on Firefox's main thread, so a hung browser doesn't answer. Any answer (it
    is a 404) counts. No session is opened, so the controller's stays intact."""
    try:
        conn = http.client.HTTPConnection(*REMOTE_AGENT, timeout=timeout)
        try:
            conn.request("GET", "/")
            conn.getresponse().read(1024)
            return True
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return False


def kiosk_running_seconds():
    """How long tvwalle-kiosk.service has been active, or None when it isn't."""
    out = subprocess.run(
        ["systemctl", "show", KIOSK_UNIT, "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic"],
        capture_output=True, text=True, timeout=10).stdout
    fields = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if fields.get("ActiveState") != "active":
        return None
    # systemd's monotonic clock is the same CLOCK_MONOTONIC as time.monotonic().
    return time.monotonic() - int(fields.get("ActiveEnterTimestampMonotonic") or 0) / 1_000_000


def read_misses():
    try:
        with open(WATCHDOG_STATE, encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def write_misses(count):
    with open(WATCHDOG_STATE, "w", encoding="utf-8") as f:
        f.write(f"{count}\n")


def watchdog():
    running = kiosk_running_seconds()
    if running is None or running < WATCHDOG_GRACE_SECONDS:
        # Not running (systemd restarts a crash itself) or just started.
        write_misses(0)
        return
    if firefox_answers():
        write_misses(0)
        return
    misses = read_misses() + 1
    if misses < WATCHDOG_MISSES:
        write_misses(misses)
        print(f"Firefox didn't answer ({misses} of {WATCHDOG_MISSES}).", flush=True)
        return
    write_misses(0)
    print(f"Firefox didn't answer {WATCHDOG_MISSES} checks in a row; restarting the browser.", flush=True)
    restart_browser()


# --- HTTP ---------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "TVWallE"
    sys_version = ""

    def log_message(self, fmt, *args):
        # The request line only; bodies (passwords) are never logged.
        print(f"{self.client_address[0]} {fmt % args}", flush=True)

    # Who is asking

    def is_local(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "tvwalle_session":
                return value
        return None

    def authenticated(self):
        return self.is_local() or session_valid(self.cookie_token())

    # Responses

    def send_json(self, status, data, extra_headers=()):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def fail(self, status, message):
        self.send_json(status, {"ok": False, "error": message})

    def done(self, message, extra_headers=()):
        self.send_json(200, {"ok": True, "message": message}, extra_headers)

    def send_static(self, name, content_type):
        try:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                body = f.read()
        except OSError:
            self.fail(404, "Not found.")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    # GET

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in STATIC_FILES:
            self.send_static(*STATIC_FILES[path])
        elif path == "/api/status":
            self.status()
        elif path == "/api/network":
            self.network()
        elif path == "/api/sound":
            self.sound_status()
        else:
            self.fail(404, "Not found.")

    def network(self):
        if not self.authenticated():
            self.fail(401, "Sign in first.")
            return
        try:
            since = int(parse_qs(urlsplit(self.path).query).get("since", ["0"])[0])
        except ValueError:
            since = 0
        data = NETLOG.since(since)
        data.update({"now": int(time.time() * 1000), "connected": bool(LINK.connected_at),
                     "connected_at": int(LINK.connected_at * 1000) if LINK.connected_at else None,
                     "error": LINK.last_error})
        self.send_json(200, data)

    def sound_status(self):
        if not self.authenticated():
            self.fail(401, "Sign in first.")
            return
        try:
            self.send_json(200, {"ok": True, "sound": sound("status")})
        except SoundRefused as err:
            self.fail(409, str(err))
        except RuntimeError as err:
            self.fail(502, str(err))

    def status(self):
        data = {
            "authenticated": self.authenticated(),
            "local": self.is_local(),
            "password_set": password_is_set(),
            "hostname": socket.gethostname(),
        }
        if data["authenticated"]:
            data["browser"] = browser_state()
            data["saved_url"] = saved_url()
            data["default_url"] = default_url()
            data["software"] = software_state()
        self.send_json(200, data)

    # POST

    def do_POST(self):
        path = urlsplit(self.path).path
        actions = {
            "/api/login": self.login,
            "/api/logout": self.logout,
            "/api/refresh": self.refresh,
            "/api/open": self.open_url,
            "/api/reset": self.reset,
            "/api/restart": self.restart,
            "/api/update/check": self.update_check,
            "/api/update/start": self.update_start,
            "/api/network/clear": self.network_clear,
            "/api/sound/output": self.sound_output,
            "/api/sound/volume": self.sound_volume,
            "/api/sound/mute": self.sound_mute,
            "/api/sound/tone": self.sound_tone,
            "/api/script": self.script,
        }
        action = actions.get(path)
        if action is None:
            self.fail(404, "Not found.")
            return

        # Only this page may press the buttons: a JSON body (other sites can't
        # send one without the kiosk's permission) from this page's own origin.
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            self.fail(415, "Send JSON.")
            return
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            self.fail(403, "Requests from other sites are refused.")
            return

        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if size < 0 or size > MAX_BODY:
            self.fail(413, "The request is too large.")
            return
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.fail(400, "The request isn't valid JSON.")
            return

        if path != "/api/login" and not self.authenticated():
            self.fail(401, "Sign in first.")
            return

        try:
            action(body)
        except BrowserError as err:
            self.fail(502, f"{err} Try Restart browser.")
        except SoundRefused as err:
            self.fail(409, str(err))
        except Exception as err:  # keep serving; say what happened
            print(f"error in {path}: {err!r}", flush=True)
            self.fail(500, str(err) or "Something went wrong on the kiosk.")

    def login(self, body):
        addr = self.client_address[0]
        if self.is_local():
            self.done("Signed in.")
            return
        if not password_is_set():
            self.fail(403, "No password is set yet. On the kiosk, run: sudo tvwalle-passwd")
            return
        if login_locked(addr):
            self.fail(429, "Too many wrong passwords. Wait ten minutes and try again.")
            return
        password = body.get("password")
        if not isinstance(password, str) or not check_password(password):
            note_login_failure(addr)
            time.sleep(1)
            self.fail(401, "Wrong password.")
            return
        cookie = (f"tvwalle_session={new_session()}; Path=/; Max-Age={SESSION_SECONDS}; "
                  f"HttpOnly; SameSite=Strict")
        self.done("Signed in.", [("Set-Cookie", cookie)])

    def logout(self, body):
        end_session(self.cookie_token())
        self.done("Signed out.", [("Set-Cookie", "tvwalle_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")])

    def refresh(self, body):
        reload_page()
        self.done("Page refreshed.")

    def open_url(self, body):
        url = body.get("url")
        url = url.strip() if isinstance(url, str) else ""
        problem = url_problem(url)
        if problem:
            self.fail(400, problem)
            return
        # Saved first: if the browser doesn't answer, a restart opens it anyway.
        save_url(url)
        navigate(url)
        self.done("Page opened. The kiosk will come back to it after a restart.")

    def reset(self, body):
        forget_saved_url()
        navigate(default_url())
        self.done("Back on the default page.")

    def restart(self, body):
        restart_browser()
        self.done("Browser restarting. The screen comes back in a few seconds.")

    def update_check(self, body):
        result = check_for_update()
        if not result.get("ok"):
            self.fail(502, result.get("error") or "The check didn't work.")
        elif result.get("newer"):
            self.done(f"TVWallE {result['latest']} is out. Press Update now to install it.")
        else:
            self.done(f"Up to date: {result['latest']} is the latest release.")

    def update_start(self, body):
        if software_state()["updating"]:
            self.fail(409, "An update is already running.")
            return
        start_update()
        self.done("Updating. The kiosk downloads the release, checks its signature and installs it; "
                  "the screen and this page come back by themselves in a few minutes.")

    def network_clear(self, body):
        NETLOG.clear()
        self.done("Cleared.")

    def sound_answer(self, action, message):
        status = sound(action)
        self.send_json(200, {"ok": True, "message": message, "sound": status})

    def sound_output(self, body):
        output = body.get("output")
        if output not in ("screen", "pc"):
            self.fail(400, "Choose the screen or the PC's audio jack.")
            return
        self.sound_answer(f"output-{output}", "Sound now goes to the screen." if output == "screen"
                          else "Sound now goes to this PC's audio jack.")

    def sound_volume(self, body):
        volume = body.get("volume")
        if not isinstance(volume, int) or isinstance(volume, bool) or not 0 <= volume <= 100:
            self.fail(400, "The volume is a whole number from 0 to 100.")
            return
        self.sound_answer(f"volume-{volume}", f"Volume set to {volume}%.")

    def sound_mute(self, body):
        muted = body.get("muted")
        if not isinstance(muted, bool):
            self.fail(400, "Say whether to mute (true or false).")
            return
        self.sound_answer("mute-on" if muted else "mute-off", "Muted." if muted else "Sound on.")

    def sound_tone(self, body):
        self.sound_answer("tone", "Played a 2-second tone.")

    def script(self, body):
        # Diagnostics, from the kiosk itself only (controller.py --run-script).
        if not self.is_local():
            self.fail(403, "Only from the kiosk itself.")
            return
        script = body.get("script")
        if not isinstance(script, str) or not script.strip():
            self.fail(400, "Send a script.")
            return
        self.send_json(200, {"ok": True, "value": page_script(script)})


# --- Main ---------------------------------------------------------------------

def run_script(script):
    """Ask the running controller (it holds the browser session) to run it."""
    conn = http.client.HTTPConnection("127.0.0.1", LISTEN[1], timeout=60)
    conn.request("POST", "/api/script", json.dumps({"script": script}),
                 {"Content-Type": "application/json"})
    answer = json.loads(conn.getresponse().read() or b"{}")
    if not answer.get("ok"):
        sys.exit(answer.get("error") or "The controller didn't run it.")
    print(json.dumps(answer.get("value"), indent=2))


def main():
    parser = argparse.ArgumentParser(description="TVWallE web controller")
    parser.add_argument("--set-password", action="store_true", help="set the controller password (root)")
    parser.add_argument("--hash-password", action="store_true",
                        help="print the hash of a password read on standard input")
    parser.add_argument("--run-script", metavar="JS", help="run JavaScript in the kiosk page and print the result")
    parser.add_argument("--watchdog", action="store_true", help="one watchdog check (tvwalle-watchdog.timer)")
    args = parser.parse_args()

    if args.set_password:
        set_password()
        return
    if args.hash_password:
        print_password_hash()
        return
    if args.watchdog:
        watchdog()
        return
    if args.run_script:
        run_script(args.run_script)
        return

    # A stop (systemctl, the update) ends the browser session first: one left
    # open would hold the browser until it restarts.
    def stop(signum, frame):
        LINK.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    LINK.start()
    server = ThreadingHTTPServer(LISTEN, Handler)
    server.daemon_threads = True
    print(f"TVWallE controller listening on http://{LISTEN[0]}:{LISTEN[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
