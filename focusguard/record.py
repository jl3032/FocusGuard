"""Activity recording for the parent (runs inside the root service).

Off until an administrator pairs this Mac with the parent's Mac ("Parent view…" in the
window). While it's on, FocusGuard's window says so. It records which app and website is in
front and for how long, blocks and unlocks, and a picture of every display every few
minutes, whatever app is in use (not while the screen is locked).
Until RECORD_PAUSE_UNTIL, apps, websites and pictures aren't recorded in free time and
school time; FocusGuard's own events (rule changes, requests) still are. It also carries his requests to unblock something to the parent, and the answers
back. Records wait in a root-only folder until the parent's Mac can be reached, then
they're sent there and deleted here. Nothing goes to any other server.

Both Macs know the pairing code. Each connection is TLS; the parent's Mac proves it knows
the code *and* owns the certificate used on that connection before anything is sent, so
another computer on the network can't pose as it.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import traceback
from urllib.parse import parse_qsl, urlencode, urlparse

from .common import (APP_DIR, PARENT_KEY_PATH, approved_now, host_of, load_config, load_state,
                     log, record_paused, update_state)
from .macos import FrontApp, is_system_process

PORT = 47615                 # the parent's Mac listens here
QUEUE = APP_DIR / "record"   # root-only: what hasn't been sent yet
SHOT_EVERY = 300             # seconds between saved pictures of the displays
SHOT_RETRY = 30              # ... and before asking again if the helper couldn't take one
SEND_EVERY = 60
ASK_EVERY = 10               # ... while a request is unanswered or its time is running
MAX_GAP = 5                  # a longer pause between reports means sleep, not use
MIN_SECONDS = 2              # shorter glances aren't worth a line
KEEP_DAYS = 7                # unsent records older than this are deleted
MAX_QUEUE_BYTES = 500_000_000
KEPT_PARAMS = {"v", "q", "search_query", "list"}   # other URL parameters can hold logins


# ---------------------------------------------------------------- pairing code
def clean_code(text: str) -> str:
    """The code as typed -> its 16 characters, or "" if it can't be one."""
    code = re.sub(r"[^A-Z0-9]", "", str(text).upper()).replace("0", "O").replace("1", "I")
    return code if re.fullmatch(r"[A-Z2-7]{16}", code) else ""


def clean_host(text: str) -> str:
    """"Family-MacBook" -> "Family-MacBook.local"; "" if it isn't a computer name."""
    host = str(text).strip().rstrip(".")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,200}[A-Za-z0-9])?", host):
        return ""
    return host if "." in host else host + ".local"


def proof(code: str, role: str, cert: bytes, nonce: str = "") -> str:
    msg = f"{role}|{nonce}|{hashlib.sha256(cert).hexdigest()}"
    return hmac.new(code.encode(), msg.encode(), hashlib.sha256).hexdigest()


def read_code() -> str:
    try:
        return clean_code(PARENT_KEY_PATH.read_text())
    except OSError:
        return ""


def short_url(url: str) -> str:
    """The address without its fragment and without parameters that may hold logins."""
    try:
        p = urlparse(url)
        query = urlencode([(k, v) for k, v in parse_qsl(p.query) if k in KEPT_PARAMS])
        return (f"{p.scheme}://{p.netloc.rpartition('@')[2]}{p.path}"
                + (f"?{query}" if query else ""))[:300]
    except ValueError:
        return ""


class WrongCode(OSError):
    pass


def explain(e: OSError, host: str) -> str:
    """Why the parent's Mac couldn't be reached, in words that say what to do about it."""
    if isinstance(e, WrongCode):
        return f"{host} answered, but the pairing code doesn't match. Type the code again."
    if isinstance(e, socket.gaierror):
        return (f"No computer called {host} was found on this network. Check the name, and that "
                "both Macs are on the same Wi-Fi.")
    if isinstance(e, ConnectionRefusedError):
        return f"{host} was found, but FocusGuard Parent isn't running on it."
    if isinstance(e, socket.timeout) or "timed out" in str(e) or "No route" in str(e):
        return (f"{host} didn't answer. It may be asleep or on another network, or a VPN or the "
                "Wi-Fi's guest mode is keeping the two Macs apart.")
    return f"The connection to {host} failed ({e})."


# ---------------------------------------------------------------- recorder
class Recorder:
    def __init__(self, answered=lambda request: None):
        self.answered = answered     # told about each answer from the parent
        self.wake = threading.Event()   # set to send right away (a new request)
        self.lock = threading.Lock()
        self.current = None      # what's in front now: one "use" entry still growing
        self.entries = []        # finished entries not written to the queue yet
        self.last_seen = 0.0
        self.shot_at = 0.0       # when the last picture was taken
        self.asked_at = 0.0
        self.denied_day = ""     # day the parent was told pictures aren't allowed
        self.last_sent = 0.0
        self.reachable = None
        self.problem = ""            # why the last try failed
        self.send_lock = threading.Lock()
        self.active = (False, 0.0)

    def on(self) -> bool:
        value, at = self.active
        if time.time() - at > 5:
            value = bool(load_config().get("parent_host") and read_code())
            self.active = (value, time.time())
        return value

    def event(self, kind: str, text: str):
        """Something worth a line: a block, an unlock, a change of rules."""
        if self.on():
            with self.lock:
                self.entries.append({"t": "event", "at": time.time(), "kind": kind,
                                     "text": str(text)[:400]})

    def observe(self, obs: dict, mode_name: str) -> bool:
        """One report from the helper. Returns True to ask for a picture next time."""
        if not self.on():
            with self.lock:
                self.current, self.entries = None, []
            return False
        now = time.time()
        if record_paused(mode_name, now):
            with self.lock:
                self._close()   # what was in front until now still counts
            return False        # a picture asked for just before the pause is dropped
        front = FrontApp(**obs["app"]) if obs.get("app") else None
        with self.lock:
            gap, self.last_seen = now - self.last_seen, now
            if not front or is_system_process(front):   # lock screen, password windows
                self._close()
                return False
            url, title = (obs.get("tab") or ["", ""])[:2]
            site = host_of(url) or ""
            url, title = (short_url(url), title) if site else ("", "")
            cur = self.current
            if cur and (gap > MAX_GAP or (cur["app"], cur["url"], cur["mode"])
                        != (front.name, url, mode_name)):
                self._close()
                cur = None
            if cur:
                cur["end"] = now
                cur["title"] = title[:200] or cur["title"]   # titles arrive after the address
            else:
                self.current = {"t": "use", "start": now, "end": now, "app": front.name[:100],
                                "site": site[:200], "url": url, "title": title[:200],
                                "mode": mode_name}
        if obs.get("record_denied") and self.denied_day != time.strftime("%Y-%m-%d"):
            self.denied_day = time.strftime("%Y-%m-%d")
            self.event("warning", "No screenshots: Screen Recording is turned off for python "
                                  "on this Mac.")
        shots = obs.get("record_shots")
        if shots:
            self.shot_at = now
            for i, shot in enumerate(shots, 1):   # one per display, sent separately
                self._write([{"t": "shot", "at": now, "app": front.name[:100],
                              "site": site[:200], "url": url, "title": title[:200],
                              "screen": i, "screens": len(shots), "jpeg": shot}])
            return False
        if now - self.shot_at >= SHOT_EVERY and now - self.asked_at >= SHOT_RETRY:
            self.asked_at = now
            return True
        return False

    def _close(self):
        cur, self.current = self.current, None
        if cur and cur["end"] - cur["start"] >= MIN_SECONDS:
            self.entries.append(cur)

    # ------------------------------------------------------------ queue on disk
    @staticmethod
    def _write(entries: list):
        QUEUE.mkdir(mode=0o700, exist_ok=True)
        name = f"{int(time.time() * 1000):014d}-{secrets.token_hex(6)}"
        tmp = QUEUE / (name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"id": name, "entries": entries}, f)
        os.replace(tmp, QUEUE / (name + ".json"))

    def flush(self):
        """Move what's been recorded so far to the queue; the current entry starts afresh."""
        with self.lock:
            cur = self.current
            self._close()
            if cur:
                self.current = {**cur, "start": cur["end"]}
            entries, self.entries = self.entries, []
        if entries:
            self._write(entries)

    @staticmethod
    def queued() -> list:
        """Unsent files, oldest first, after dropping what's too old or too much."""
        files, total = [], 0
        for p in sorted(QUEUE.glob("*.json"), reverse=True) if QUEUE.is_dir() else []:
            info = p.stat()
            total += info.st_size
            if time.time() - info.st_mtime > KEEP_DAYS * 86400 or total > MAX_QUEUE_BYTES:
                p.unlink()
            else:
                files.append(p)
        return files[::-1]

    # ------------------------------------------------------------ sending
    def send(self, host: str, code: str, version: str = "", port: int = PORT):
        """Send everything that's waiting. Raises OSError if the parent's Mac can't be
        reached or isn't the one this Mac was paired with."""
        files = self.queued()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False          # self-signed: checked with the pairing code below
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        conn = http.client.HTTPSConnection(host, port, timeout=15, context=ctx)
        try:
            conn.connect()
            conn.auto_open = 0              # never reconnect to something not checked
            cert = conn.sock.getpeercert(binary_form=True)
            nonce = secrets.token_hex(16)
            reply = self._post(conn, "/hello", {"nonce": nonce})
            if not hmac.compare_digest(str(reply.get("proof", "")),
                                       proof(code, "parent", cert, nonce)):
                raise WrongCode("wrong pairing code, or not the parent's Mac")
            auth = {"X-FocusGuard": proof(code, "child", cert)}
            asked = [{k: r[k] for k in ("id", "what", "start", "end", "reason", "status")}
                     for r in load_state()["requests"]]
            reply = self._post(conn, "/status", {"version": version, "waiting": len(files),
                                                 "requests": asked}, auth)
            self.take_answers(reply.get("answers"))
            for p in files:
                self._post(conn, "/upload", p.read_bytes(), auth)
                p.unlink(missing_ok=True)
        except http.client.HTTPException as e:
            raise OSError(f"bad answer: {e!r}") from e
        finally:
            conn.close()

    def take_answers(self, answers):
        """Apply the parent's answers. Only called on a connection where the parent's Mac
        has proved itself, so nobody else can approve a request."""
        if not isinstance(answers, dict):
            return
        changed = []

        def apply(s):
            for r in s["requests"]:
                new = answers.get(r["id"])
                if (new in ("approved", "denied", "ended") and new != r["status"]
                        and r["status"] in ("pending", "approved")):
                    r["status"] = new
                    changed.append(dict(r))
        if any(answers.get(r["id"]) not in (None, r["status"]) for r in load_state()["requests"]):
            update_state(apply)
        for r in changed:
            log(f"request {r['status']} by the parent: {r['what']}")
            self.answered(r)
        if changed:
            self.wake.set()   # confirm it, so the parent's page can say it arrived

    @staticmethod
    def _post(conn, path: str, body, headers: dict = None) -> dict:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.request("POST", path, data, {"Content-Type": "application/json", **(headers or {})})
        r = conn.getresponse()
        answer = r.read(65536)
        if r.status != 200:
            raise OSError(f"the parent's Mac answered {r.status}")
        try:
            answer = json.loads(answer)
        except ValueError as e:
            raise OSError("garbled answer") from e
        return answer if isinstance(answer, dict) else {}

    def sync(self, version: str = "") -> str:
        """Send now. Returns "" or why it didn't work."""
        host, before = load_config()["parent_host"], (self.reachable, self.problem)
        with self.send_lock:
            try:
                self.send(host, read_code(), version)
                self.last_sent, self.reachable, self.problem = time.time(), True, ""
            except OSError as e:
                self.reachable, self.problem = False, explain(e, host)
        if (self.reachable, self.problem) != before:   # not every minute away from home
            log("recording: " + (self.problem or "sending to the parent's Mac"))
        return self.problem

    def loop(self, version=lambda: ""):
        flushed = 0.0
        while True:
            try:
                st = load_state()
                hurry = approved_now(st) or any(r["status"] == "pending" for r in st["requests"])
                self.wake.wait(ASK_EVERY if hurry else SEND_EVERY)
                self.wake.clear()
                if not self.on():
                    continue
                if time.time() - flushed >= SEND_EVERY - 5:
                    self.flush()
                    flushed = time.time()
                self.sync(version())
            except Exception:
                log("recording error:\n" + traceback.format_exc())
                time.sleep(ASK_EVERY)

    def status(self) -> dict:
        return {"recording": self.on(), "record_sent": self.last_sent,
                "record_ok": self.reachable, "record_problem": self.problem}
