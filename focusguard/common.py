"""Shared config/state storage, matching helpers and the client for the root service.

FocusGuard is installed system-wide but only enforces for one Mac user (the
"user" in config.json). Its files live in /Library/Application Support/FocusGuard
and are owned by root: the blocked user can read them but not change them.
Only the root service (rootd) writes state; config changes go through the admin
tool, which needs an administrator password.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import re
import socket
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

APP_DIR = Path(os.environ.get("FOCUSGUARD_DIR", "/Library/Application Support/FocusGuard"))
CONFIG_PATH = APP_DIR / "config.json"
STATE_PATH = APP_DIR / "state.json"
LOCK_PATH = APP_DIR / ".lock"
LOG_PATH = APP_DIR / "activity.log"
KEY_PATH = APP_DIR / "anthropic_key"          # root-only (0600)
GEMINI_KEY_PATH = APP_DIR / "gemini_key"      # root-only (0600)
PARENT_KEY_PATH = APP_DIR / "parent_key"      # root-only (0600): code shared with the parent's Mac
SOCKET_PATH = os.environ.get("FOCUSGUARD_SOCKET", str(APP_DIR / "focusguard.sock"))
REPO_DIR = Path(__file__).resolve().parent.parent
BLOCK_PAGE = REPO_DIR / "assets" / "blocked.html"
VENV_PYTHON = APP_DIR / "venv" / "bin" / "python"
LAUNCH_DIR = REPO_DIR / "launch"
GUI_SCRIPT = LAUNCH_DIR / "gui.py"
ADMIN_SCRIPT = LAUNCH_DIR / "admin.py"
GUI_APP = Path("/Applications/FocusGuard.app")
AGENT_LABEL = "com.focusguard.agent"
ROOT_LABEL = "com.focusguard.root"
AGENT_PLIST = Path("/Library/LaunchAgents") / f"{AGENT_LABEL}.plist"

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
# School holiday: no school time (home rules all day) on days before this date.
HOLIDAY_UNTIL = "2027-01-04"
# On days before this date, activity recording pauses in free time and school time. From
# this date on, it records in every mode.
RECORD_PAUSE_UNTIL = "2027-01-04"
FREE_MINUTES = 20        # free time a day: nothing blocked, switched on and off as he likes
TASK_MAX_MINUTES = 120   # a task period: up to 2 links are never blocked
TASK_MAX_LINKS = 2

DEFAULT_CONFIG = {
    "onboarded": False,
    # The day starts in school time (nothing blocked, AI off) at midnight. Home rules (the
    # normal blocking) start at the day's clock-in time, or earlier if he clocks in.
    # Changing these needs the user's own Mac account password, not an admin's.
    "clock_in": {**{d: "16:00" for d in DAYS[:5]}, "sat": "09:00", "sun": "09:00"},
    "user": "",                  # the one Mac user FocusGuard enforces for
    "uid": 0,
    # Work items: always allowed.
    "allowed_apps": [],          # app display names, e.g. "Safari", "Notion"
    "allowed_sites": [],         # bare domains, e.g. "github.com"
    # Limited items: allowed for a few minutes a day, then blocked until midnight.
    "limited_apps": [],          # [{"target": "Steam", "minutes": 15}]
    "limited_sites": [],         # [{"target": "chess.com", "minutes": 10}]
    # Where each picked app really lives, so a renamed copy (a game called
    # "Notes.app") doesn't count: {"notes": {"path": ..., "bundle_id": ...}}
    "app_ids": {},
    # Everything else is always blocked unless the AI unlocks it.
    "distraction_penalty_minutes": 60,
    "max_grant_minutes": 90,
    "on_task_check_seconds": 60,  # how often unlocked items are re-checked
    # AI provider: "gemini" (free Google key, runs online, nothing to keep running on this
    # Mac; falls back to Ollama if it's installed and Gemini can't answer), "ollama" (free,
    # runs locally, no key) or "anthropic" (Claude API key, paid)
    "provider": "gemini",
    "gemini_model": "auto",   # "auto": the newest Flash-Lite (biggest free daily allowance)
    # Size of the free local model: "auto" picks one that fits this Mac's chip and memory;
    # or "small" / "medium" / "large" (see ai.MODEL_SIZES).
    "ai_model_size": "auto",
    "screen_checks": True,          # the AI also looks at screenshots of work/limited sites
    "ollama_model": "qwen2.5:7b",   # only used if ai_model_size isn't one of the above
    "ollama_url": "http://localhost:11434",
    "claude_model": "claude-opus-5-5",
    # The parent's Mac that activity records are sent to ("": recording is off). Set only by
    # pairing the two Macs, which needs an administrator password (see record.py).
    "parent_host": "",
}
# Keys the admin tool accepts from the setup window.
EDITABLE_KEYS = set(DEFAULT_CONFIG) - {"onboarded", "user", "uid", "parent_host"}

DEFAULT_STATE = {
    "grants": [],         # temporary AI unlocks
    "penalties": [],      # 1-hour distraction blocks
    "recent_blocks": [],  # what was blocked lately (gives the AI context)
    "usage": {"day": "", "seconds": {}},  # time spent today on limited items
    "paused_until": 0,    # blocking is off until this time (needs an admin password)
    "no_permission": {},  # browser -> last time macOS refused to let us read its tabs
    "agent_seen": 0,      # last time the user-session helper checked in
    "clocked_in_day": "",  # date he clocked in early (home rules from then on)
    "task": None,          # {"purpose", "links": [...], "started", "until"}
    "free_day": "",        # date the free-time minutes below belong to
    "free_used": 0,        # seconds of free time used that day (not counting a running one)
    "free_since": 0,       # when the running free time started (0: it's off)
    "free_until": 0,       # when the running free time runs out
    # Per day: how many times he was caught on something distracting, and how long he'd
    # been on it in all: {"2026-12-18": {"times": 3, "seconds": 140}}. Last 60 days kept.
    "distraction_days": {},
    # What he asked the parent to unblock, and the parent's answer: [{"id", "what" (shown to
    # the parent), "all", "links", "apps", "start", "end", "reason",
    # "status": pending / approved / denied / ended / cancelled}]. Gone once "end" passes.
    "requests": [],
}
REQUEST_MAX_OPEN = 3          # unanswered requests at a time
REQUEST_MAX_HOURS = 12
DISTRACTION_DAYS_KEPT = 60


# ---------------------------------------------------------------- storage
@contextlib.contextmanager
def _locked():
    with open(LOCK_PATH, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _read(path: Path, default: dict) -> dict:
    merged = copy.deepcopy(default)
    try:
        merged.update(json.loads(path.read_text()))
    except (FileNotFoundError, PermissionError, json.JSONDecodeError):
        pass
    return merged


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _prune(st: dict) -> dict:
    now = time.time()
    st["grants"] = [g for g in st["grants"] if g["expires_at"] > now]
    st["penalties"] = [p for p in st["penalties"] if p["until"] > now]
    st["recent_blocks"] = st["recent_blocks"][-15:]
    st["no_permission"] = {k: t for k, t in st["no_permission"].items() if now - t < 30}
    st.pop("session", None)   # left over from the old focus-session version
    if st.get("task") and st["task"]["until"] <= now:
        st["task"] = None
    if st["usage"].get("day") != today():
        st["usage"] = {"day": today(), "seconds": {}}
    if st.get("free_until") and st["free_until"] <= now:   # ran out by itself
        st["free_used"] = st.get("free_used", 0) + st["free_until"] - st.get("free_since", 0)
        st["free_since"] = st["free_until"] = 0
    if st.get("free_day") != today() and not st.get("free_until"):
        st.update(free_day=today(), free_used=0)
    st["requests"] = [r for r in st["requests"] if r["end"] > now]
    days = st.get("distraction_days") or {}
    if len(days) > DISTRACTION_DAYS_KEPT:
        st["distraction_days"] = {d: days[d] for d in sorted(days)[-DISTRACTION_DAYS_KEPT:]}
    return st


def distraction_day(st: dict, day: str = None) -> dict:
    """{"times", "seconds"} for one day (today by default)."""
    d = (st.get("distraction_days") or {}).get(day or today()) or {}
    return {"times": d.get("times", 0), "seconds": d.get("seconds", 0)}


def free_left(st: dict, now: float = None) -> float:
    """Seconds of today's free time left (counting down while it's on)."""
    now = now or time.time()
    used = st.get("free_used", 0) if st.get("free_day") == today() else 0
    if st.get("free_until", 0) > now:
        used += now - st.get("free_since", now)
    return max(0.0, FREE_MINUTES * 60 - used)


# Reads need no lock (writes are atomic renames), so the GUI and the user-session
# helper can read the root-owned files without being able to write anything.
def load_config() -> dict:
    return _read(CONFIG_PATH, DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    with _locked():
        _write(CONFIG_PATH, cfg)


def load_state() -> dict:
    return _prune(_read(STATE_PATH, DEFAULT_STATE))


def update_state(fn) -> dict:
    """Read-modify-write the state under a lock (root service only)."""
    with _locked():
        st = _prune(_read(STATE_PATH, DEFAULT_STATE))
        fn(st)
        _write(STATE_PATH, st)
        return st


def paused(st: dict) -> bool:
    return st.get("paused_until", 0) > time.time()


def today() -> str:
    return time.strftime("%Y-%m-%d")


def approved_now(st: dict, now: float = None) -> list:
    """Requests the parent approved whose time frame is running."""
    now = now or time.time()
    return [r for r in st.get("requests", [])
            if r["status"] == "approved" and r["start"] <= now < r["end"]]


def parse_hhmm(text: str):
    """'16:00' / '4:30' -> (16, 0), or None."""
    try:
        h, m = (int(x) for x in str(text).strip().split(":"))
    except ValueError:
        return None
    return (h, m) if 0 <= h <= 23 and 0 <= m <= 59 else None


def clock_in_at(cfg: dict, when: float = None) -> float:
    """Timestamp of the clock-in time on the day of `when`."""
    lt = time.localtime(when or time.time())
    hm = parse_hhmm(cfg.get("clock_in", {}).get(DAYS[lt.tm_wday], "")) or (16, 0)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hm[0], hm[1], 0, 0, 0, -1))


def mode(cfg: dict, st: dict, now: float = None) -> dict:
    """Which rules apply right now:
    paused (admin pause) / school (before clock-in: nothing blocked, AI off; not during the
    holiday) / approved (the parent said yes to unblocking everything for a time frame) /
    free (free time: nothing blocked) / home (the normal blocking, maybe with a task)."""
    now = now or time.time()
    if st.get("paused_until", 0) > now:
        return {"name": "paused", "until": st["paused_until"]}
    start = clock_in_at(cfg, now)
    holiday = time.strftime("%Y-%m-%d", time.localtime(now)) < HOLIDAY_UNTIL
    if not holiday and now < start and st.get("clocked_in_day") != today():
        return {"name": "school", "until": start}
    everything = [r["end"] for r in approved_now(st, now) if r["all"]]
    if everything:
        return {"name": "approved", "until": max(everything)}
    if st.get("free_until", 0) > now:
        return {"name": "free", "until": st["free_until"]}
    task = st.get("task")
    return {"name": "home", "until": 0, "task": task if task and task["until"] > now else None}


def record_paused(mode_name: str, now: float = None) -> bool:
    """Is activity recording (apps, sites and pictures) paused under these rules?"""
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    return mode_name in ("free", "school") and day < RECORD_PAUSE_UNTIL


def task_allows(task, url: str) -> bool:
    """Is this page one of the task period's links? A bare site ("docs.google.com") allows
    the whole site; a full link allows that page and pages under it."""
    if not task:
        return False
    try:
        page = urlparse(url)
    except ValueError:
        return False
    host = (page.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    for link in task.get("links", []):
        lk = urlparse(link if "://" in link else "https://" + link)
        lhost = (lk.hostname or "").lower()
        lhost = lhost[4:] if lhost.startswith("www.") else lhost
        if not lhost or not domain_matches(host, lhost):
            continue
        lpath = lk.path.rstrip("/")
        if lpath and not (page.path == lpath or page.path.startswith(lpath + "/")):
            continue
        # e.g. youtube.com/watch?v=abc: the video id has to match too
        lq = dict(p.split("=", 1) for p in lk.query.split("&") if "=" in p)
        pq = dict(p.split("=", 1) for p in page.query.split("&") if "=" in p)
        if any(pq.get(k) != lq[k] for k in ("v", "id", "list") if k in lq):
            continue
        return True
    return False


def usage_key(kind: str, target: str) -> str:
    return f"{kind}:{target.lower()}"


def limited_items(cfg: dict) -> list:
    """All limited items as [{"kind", "target", "minutes"}]."""
    return ([{"kind": "app", **x} for x in cfg["limited_apps"]] +
            [{"kind": "site", **x} for x in cfg["limited_sites"]])


def seconds_left(item: dict, st: dict) -> float:
    used = st["usage"]["seconds"].get(usage_key(item["kind"], item["target"]), 0)
    return item["minutes"] * 60 - used


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass   # the GUI and helper can't write the root-owned log; that's fine


# ---------------------------------------------------------------- matching
def normalize_domain(text: str) -> str:
    text = text.strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    host = urlparse(text).hostname or ""
    return host[4:] if host.startswith("www.") else host


def host_of(url: str):
    """Hostname of a real web page, or None for internal pages (about:, file:, chrome:)."""
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    h = p.hostname.lower()
    return h[4:] if h.startswith("www.") else h


def domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def site_covers(host: str, domain: str) -> bool:
    """Does a listed domain cover this host? "vercel.app" covers "x.vercel.app"."""
    return bool(domain) and domain_matches(host, domain)


def match_site(host: str, domains: list):
    return next((d for d in domains if site_covers(host, d)), None)


def app_key(name: str) -> str:
    """Compare app names ignoring spaces, capitals and punctuation: the .app file can be
    "BambuStudio" while macOS shows the running app as "Bambu Studio"."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_item(items: list, kind: str, target: str):
    for it in items:
        if it["kind"] != kind:
            continue
        if kind == "site" and site_covers(target, it["target"]):
            return it
        if kind == "app" and app_key(it["target"]) == app_key(target):
            return it
    return None


# ---------------------------------------------------------------- API key (root-only file)
def get_api_key():
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    try:
        return KEY_PATH.read_text().strip() or None
    except OSError:
        return None


def api_key_saved() -> bool:
    return KEY_PATH.exists()


def get_gemini_key():
    if os.environ.get("GEMINI_API_KEY"):
        return os.environ["GEMINI_API_KEY"]
    try:
        return GEMINI_KEY_PATH.read_text().strip() or None
    except OSError:
        return None


def gemini_key_saved() -> bool:
    return GEMINI_KEY_PATH.exists()


# ---------------------------------------------------------------- talking to the root service
class ServiceError(Exception):
    pass


def request(op: str, timeout: float = 5, **payload) -> dict:
    """Send one request to the root service and return its JSON reply."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(SOCKET_PATH)
            s.sendall(json.dumps({"op": op, **payload}).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except (OSError, socket.timeout) as e:
        raise ServiceError("FocusGuard's background service isn't responding. "
                           "Try again in a few seconds.") from e
    try:
        reply = json.loads(buf)
    except json.JSONDecodeError as e:
        raise ServiceError("Got a garbled reply from FocusGuard's service.") from e
    if reply.get("error"):
        raise ServiceError(reply["error"])
    return reply
