"""FocusGuard Parent: runs on the PARENT's Mac (installed by install_parent.sh).

Two small servers in one background process:
- the receiver (port 47615, home network, TLS): takes activity records from the child's Mac,
  which has to know the pairing code (see record.py);
- the viewer (port 47616, this Mac only): the page the parent looks at.

Screenshots are saved as ordinary pictures in ~/Pictures/FocusGuard/<day>/ and deleted after
KEEP_SHOT_DAYS; the timeline is kept for KEEP_DAYS.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer, ThreadingMixIn
from urllib.parse import parse_qs, urlparse

from .record import PORT, clean_code, proof

VIEW_PORT = 47616
DATA = Path(os.environ.get("FOCUSGUARD_PARENT_DIR",
                           Path.home() / "Library/Application Support/FocusGuard Parent"))
SHOTS = Path(os.environ.get("FOCUSGUARD_SHOTS", Path.home() / "Pictures/FocusGuard"))
PAGE = Path(__file__).resolve().parent.parent / "assets" / "parent.html"
KEEP_SHOT_DAYS = 7
KEEP_DAYS = 60
MAX_BODY = 9_000_000
JOIN_GAP = 15      # records of the same page this close together are shown as one


def log(msg: str):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, file=sys.stderr, flush=True)


def private_file(path: Path, make) -> str:
    """The text in path, created with make() (readable only by this user) if missing."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        text = make()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return text


def pairing_code() -> str:
    return clean_code(private_file(DATA / "pairing_code", lambda: base64.b32encode(
        secrets.token_bytes(10)).decode()))


def view_key() -> str:
    return private_file(DATA / "view_key", lambda: secrets.token_urlsafe(32))


def certificate() -> tuple:
    key, cert = DATA / "key.pem", DATA / "cert.pem"
    if not (key.exists() and cert.exists()):
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "3650", "-subj", "/CN=FocusGuard Parent",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True)
        os.chmod(key, 0o600)
    return str(cert), str(key)


def computer_name() -> str:
    r = subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True, text=True)
    return (r.stdout.strip() or socket.gethostname().split(".")[0]) + ".local"


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.tried = (0.0, "")   # last time a Mac connected (not yet: with the right code)
        self.db = sqlite3.connect(str(DATA / "activity.db"), check_same_thread=False)
        self.db.executescript("""
            create table if not exists entries (
                id integer primary key, batch text, pos integer, type text, day text,
                start real, end real, data text, unique (batch, pos));
            create index if not exists by_day on entries (day, start);
            create table if not exists requests (
                id text primary key, what text, reason text, start real, end real,
                status text, asked real, delivered integer default 0);
            create table if not exists info (name text primary key, value text);""")

    def set_info(self, **values):
        with self.lock, self.db:
            self.db.executemany("insert or replace into info values (?, ?)",
                                [(k, json.dumps(v)) for k, v in values.items()])

    def info(self) -> dict:
        with self.lock:
            return {k: json.loads(v) for k, v in self.db.execute("select name, value from info")}

    def add(self, batch: str, entries: list):
        """Save one batch. A batch sent twice (its answer got lost) is stored once."""
        with self.lock, self.db:
            for pos, e in enumerate(entries[:5000]):
                if self.db.execute("select 1 from entries where batch=? and pos=?",
                                   (batch, pos)).fetchone():
                    continue
                e = clean_entry(e)
                if not e:
                    continue
                if e["t"] == "shot":
                    e["file"] = save_shot(
                        e.pop("jpeg"), e["start"],
                        (e["site"] or e["app"]) + (f" screen {e['screen']}" if e["screens"] > 1 else ""))
                day = time.strftime("%Y-%m-%d", time.localtime(e["start"]))
                self.db.execute(
                    "insert into entries (batch, pos, type, day, start, end, data) "
                    "values (?, ?, ?, ?, ?, ?, ?)",
                    (batch, pos, e["t"], day, e["start"], e["end"], json.dumps(e)))

    def sync_requests(self, asked: list) -> tuple:
        """Take in what the child's Mac says he asked for. Returns (answers, new requests).
        Only the parent's page can approve: the child's side can only ask or cancel."""
        answers, new = {}, []
        with self.lock, self.db:
            for r in asked[:50]:
                r = clean_request(r)
                if not r:
                    continue
                row = self.db.execute("select status from requests where id=?", (r["id"],)).fetchone()
                if not row:
                    if r["status"] != "pending":
                        continue
                    self.db.execute("insert into requests (id, what, reason, start, end, status, asked)"
                                    " values (?, ?, ?, ?, ?, 'pending', ?)",
                                    (r["id"], r["what"], r["reason"], r["start"], r["end"], time.time()))
                    new.append(r)
                elif row[0] == "pending" and r["status"] == "cancelled":
                    self.db.execute("update requests set status='cancelled' where id=?", (r["id"],))
                elif row[0] in ("approved", "denied", "ended"):
                    answers[r["id"]] = row[0]
                    if r["status"] == row[0]:   # his Mac has it
                        self.db.execute("update requests set delivered=1 where id=?", (r["id"],))
        return answers, new

    def requests(self) -> list:
        """Open requests first (oldest on top), then the last few that were answered."""
        cols = "id what reason start end status delivered".split()
        now = time.time()
        with self.lock:
            rows = [dict(zip(cols, r)) for r in self.db.execute(
                f"select {', '.join(cols)} from requests where end>? order by asked", (now - 86400,))]
        for r in rows:
            if r["end"] <= now:
                r["status"] = {"pending": "expired", "approved": "over"}.get(r["status"], r["status"])
        live = [r for r in rows if r["status"] in ("pending", "approved")]
        live.sort(key=lambda r: r["status"] != "pending")
        return live + [r for r in rows if r not in live][::-1][:5]

    def answer(self, rid: str, status: str) -> bool:
        before = {"approved": "pending", "denied": "pending", "ended": "approved"}.get(status)
        with self.lock, self.db:
            return self.db.execute(
                "update requests set status=?, delivered=0 where id=? and status=? and end>?",
                (status, rid, before, time.time())).rowcount == 1

    def rows(self, where: str, args: tuple) -> list:
        with self.lock:
            return self.db.execute(f"select id, data from entries where {where}", args).fetchall()

    def day(self, day: str) -> dict:
        uses, events, shots = [], [], []
        for rid, data in self.rows("day=? order by start, id", (day,)):
            e = json.loads(data)
            if e["t"] == "use":
                last = uses[-1] if uses else None
                if (last and all(last[k] == e[k] for k in ("app", "url", "mode"))
                        and 0 <= e["start"] - last["end"] < JOIN_GAP):
                    last["seconds"] += e["end"] - e["start"]
                    last["end"], last["title"] = e["end"], e["title"] or last["title"]
                else:
                    uses.append({**e, "seconds": e["end"] - e["start"]})
            elif e["t"] == "event":
                events.append(e)
            else:
                shots.append({**e, "id": rid})
        totals = {}
        for u in uses:
            name = u["site"] or u["app"]
            totals[name] = totals.get(name, 0) + u["seconds"]
        return {"day": day, "uses": uses, "events": events, "shots": shots,
                "totals": sorted(totals.items(), key=lambda kv: -kv[1]),
                "seconds": sum(totals.values())}

    def shot_file(self, rid: int):
        rows = self.rows("id=? and type='shot'", (rid,))
        path = (SHOTS / json.loads(rows[0][1])["file"]).resolve() if rows else None
        return path if path and SHOTS.resolve() in path.parents and path.is_file() else None

    def clean_up(self):
        """Delete old screenshots (only files this program saved) and old records."""
        now = time.time()
        for rid, data in self.rows("type='shot' and start<?", (now - KEEP_SHOT_DAYS * 86400,)):
            path = self.shot_file(rid)
            if path:
                path.unlink()
                try:
                    path.parent.rmdir()   # only works once the day's folder is empty
                except OSError:
                    pass
            with self.lock, self.db:
                self.db.execute("delete from entries where id=?", (rid,))
        with self.lock, self.db:
            self.db.execute("delete from entries where start<?", (now - KEEP_DAYS * 86400,))
            self.db.execute("delete from requests where end<?", (now - KEEP_DAYS * 86400,))


def clean_entry(e):
    """Keep only what's expected: what arrives comes from another computer."""
    if not isinstance(e, dict) or e.get("t") not in ("use", "event", "shot"):
        return None

    def when(key):
        v = e.get(key)
        ok = isinstance(v, (int, float)) and math.isfinite(v)
        return float(v) if ok and 0 < v < time.time() + 86400 else None

    def text(key, limit=400):
        return str(e.get(key) or "")[:limit]
    if e["t"] == "event":
        at = when("at")
        return at and {"t": "event", "start": at, "end": at, "kind": text("kind", 30),
                       "text": text("text")}
    out = {"t": e["t"], "app": text("app"), "site": text("site"), "url": text("url"),
           "title": text("title")}
    if e["t"] == "use":
        start, end = when("start"), when("end")
        return start and end and end >= start and {**out, "start": start, "end": end,
                                                   "mode": text("mode", 20)} or None
    at = when("at")
    try:
        jpeg = base64.b64decode(text("jpeg", MAX_BODY), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not at or not jpeg.startswith(b"\xff\xd8\xff"):
        return None
    screen, screens = (v if type(v) is int and 1 <= v <= 20 else 1
                       for v in (e.get("screen"), e.get("screens")))
    return {**out, "start": at, "end": at, "jpeg": jpeg, "screen": screen, "screens": screens}


def clean_request(r):
    if not isinstance(r, dict) or not re.fullmatch(r"[0-9a-f]{10}", str(r.get("id"))):
        return None
    start, end = r.get("start"), r.get("end")
    if not all(isinstance(t, (int, float)) and math.isfinite(t) and 0 < t < time.time() + 7 * 86400
               for t in (start, end)) or end <= time.time():
        return None
    return {"id": r["id"], "start": float(start), "end": float(end),
            "status": str(r.get("status")), "what": str(r.get("what") or "")[:320],
            "reason": str(r.get("reason") or "")[:300]}


def tell_parent(r: dict):
    """A notification on this Mac. The text is passed as an argument, never as script."""
    if os.environ.get("FOCUSGUARD_TEST") == "1":
        return
    clock = [time.strftime("%H:%M", time.localtime(r[k])) for k in ("start", "end")]
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                    "display notification (item 1 of argv) with title (item 2 of argv)",
                    "-e", "end run",
                    f"{r['what']}, {clock[0]} to {clock[1]}: {r['reason']}. Open FocusGuard "
                    "Parent to answer.", "Request to unblock"], capture_output=True, timeout=10)


def save_shot(jpeg: bytes, at: float, name: str) -> str:
    """Save a picture as <day>/<time> <name>.jpg. Returns its path inside SHOTS."""
    lt = time.localtime(at)
    folder = SHOTS / time.strftime("%Y-%m-%d", lt)
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9. -]", "_", name).strip(". ")[-80:] or "screen"
    base = f"{time.strftime('%H.%M.%S', lt)} {name}"
    path, n = folder / f"{base}.jpg", 1
    while path.exists():
        n += 1
        path = folder / f"{base} ({n}).jpg"
    path.write_bytes(jpeg)
    os.chmod(path, 0o600)
    return str(path.relative_to(SHOTS))


# ---------------------------------------------------------------- servers
class Server(ThreadingMixIn, TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):   # dropped connections are normal
            log("request error:\n" + traceback.format_exc())


class Receiver(Server):
    def __init__(self, address, store: Store, code: str):
        cert, key = certificate()
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(cert, key)
        self.cert = ssl.PEM_cert_to_DER_cert(Path(cert).read_text())
        self.store, self.code = store, code
        super().__init__(address, ReceiveHandler)

    def finish_request(self, request, client_address):
        # Runs in the connection's own thread, so a slow handshake can't hold up others.
        request.settimeout(30)
        with self.tls.wrap_socket(request, server_side=True) as tls:
            self.RequestHandlerClass(tls, client_address, self)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "FocusGuard", ""

    def log_message(self, *args):
        pass

    def answer(self, status: int, body: bytes, kind: str = "application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def answer_json(self, data, status: int = 200):
        self.answer(status, json.dumps(data).encode())

    def refuse(self, status: int):
        self.close_connection = True   # the request's body wasn't read
        self.answer_json({"error": "Refused."}, status)


class ReceiveHandler(Handler):
    def do_POST(self):
        srv = self.server
        hello = self.path == "/hello"
        if not hello and not hmac.compare_digest(
                self.headers.get("X-FocusGuard", "").encode(),
                proof(srv.code, "child", srv.cert).encode()):
            return self.refuse(403)
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.refuse(411)
        if not 0 <= size <= (1000 if hello else MAX_BODY):
            return self.refuse(413)
        try:
            data = json.loads(self.rfile.read(size))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return self.refuse(400)
        if hello:
            nonce = str(data.get("nonce", ""))[:64]
            srv.store.tried = (time.time(), self.client_address[0])
            return self.answer_json({"proof": proof(srv.code, "parent", srv.cert, nonce)})
        if self.path == "/status":
            srv.store.set_info(seen=time.time(), version=str(data.get("version", ""))[:40])
            asked = data.get("requests")
            answers, new = srv.store.sync_requests(asked if isinstance(asked, list) else [])
            for r in new:
                threading.Thread(target=tell_parent, args=(r,), daemon=True).start()
            return self.answer_json({"ok": True, "answers": answers})
        elif self.path == "/upload":
            entries = data.get("entries")
            srv.store.add(str(data.get("id", ""))[:80], entries if isinstance(entries, list) else [])
        else:
            return self.refuse(404)
        self.answer_json({"ok": True})


class ViewHandler(Handler):
    """The parent's page. Only answers on this Mac, and only with the key from DATA (kept in
    a cookie), so other users of this Mac and websites open in the browser can't read it."""

    def allowed(self) -> bool:
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_address[1]}":
            return False
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("focusguard")
        except CookieError:
            return False
        return bool(cookie) and hmac.compare_digest(cookie.value.encode(), self.server.key.encode())

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        store = self.server.store
        if url.path == "/open" and hmac.compare_digest(query.get("key", "").encode(),
                                                       self.server.key.encode()):
            return self.answer(303, b"", Location="/", Set_Cookie=(
                f"focusguard={self.server.key}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"))
        if not self.allowed():
            return self.answer(403, b"Open this page with the FocusGuard Parent app.", "text/plain")
        if url.path == "/":
            return self.answer(200, PAGE.read_bytes(), "text/html; charset=utf-8",
                               Referrer_Policy="no-referrer", Content_Security_Policy=(
                                   "default-src 'none'; img-src 'self'; connect-src 'self'; "
                                   "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"))
        if url.path == "/api/status":
            info = store.info()
            at, address = store.tried
            # With the right code, a connection is followed by its status within a moment.
            refused = address if 5 < time.time() - at < 900 and info.get("seen", 0) < at else ""
            return self.answer_json({"seen": info.get("seen", 0), "refused": refused, "version": info.get("version", ""),
                                     "requests": store.requests(), "name": computer_name(), "folder": str(SHOTS),
                                     "keep_shot_days": KEEP_SHOT_DAYS, "keep_days": KEEP_DAYS,
                                     "code": "-".join(re.findall("....", self.server.code)),
                                     "today": time.strftime("%Y-%m-%d")})
        if url.path == "/api/day" and re.fullmatch(r"\d{4}-\d\d-\d\d", query.get("d", "")):
            return self.answer_json(store.day(query["d"]))
        shot = re.fullmatch(r"/shot/(\d{1,15})", url.path)
        path = store.shot_file(int(shot.group(1))) if shot else None
        if path:
            return self.answer(200, path.read_bytes(), "image/jpeg")
        self.answer_json({"error": "Not found."}, 404)

    def do_POST(self):
        origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        if not self.allowed() or self.headers.get("Origin") != origin:
            return self.refuse(403)
        if self.path == "/api/open-folder":
            SHOTS.mkdir(parents=True, exist_ok=True)
            subprocess.run(["/usr/bin/open", str(SHOTS)])
            return self.answer_json({"ok": True})
        if self.path == "/api/answer":
            try:
                size = int(self.headers.get("Content-Length", ""))
                data = json.loads(self.rfile.read(size)) if 0 < size < 1000 else None
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return self.refuse(400)
            ok = self.server.store.answer(str(data.get("id")), str(data.get("status")))
            return self.answer_json({"ok": ok}, 200 if ok else 409)
        self.refuse(404)


def start(port: int = PORT, view_port: int = VIEW_PORT):
    """Start both servers in the background. Returns (store, receiver, viewer)."""
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    SHOTS.mkdir(parents=True, exist_ok=True)
    os.chmod(SHOTS, 0o700)
    store, code = Store(), pairing_code()
    receiver = Receiver(("0.0.0.0", port), store, code)
    viewer = Server(("127.0.0.1", view_port), ViewHandler)
    viewer.store, viewer.key, viewer.code = store, view_key(), code
    for srv in (receiver, viewer):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return store, receiver, viewer


def main(argv: list) -> int:
    if argv[1:] == ["open"]:
        subprocess.run(["/usr/bin/open", f"http://127.0.0.1:{VIEW_PORT}/open?key={view_key()}"])
        return 0
    store, _, _ = start()
    log("receiver and viewer started")
    while True:
        try:
            store.clean_up()
        except Exception:
            log("clean-up error:\n" + traceback.format_exc())
        time.sleep(3600)
