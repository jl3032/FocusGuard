"""Decision engine. Runs inside the root service (rootd).

It never touches the user's session itself: the user-session helper (agent.py)
reports what is on screen, and this returns what to do (quit an app, redirect a
tab, show a notification). Because the decisions and all state live in a root
process, the blocked user can't switch them off or edit them.
"""
from __future__ import annotations

import json
import re
import time
import traceback
import urllib.error
import urllib.request
from urllib.parse import urlparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

from . import ai
from .common import (app_key, approved_now, find_item, today, free_left, host_of, limited_items, load_config,
                     load_state, log, match_site, mode, seconds_left, task_allows, update_state,
                     usage_key)
from .macos import (BROWSERS, UNMONITORABLE_BROWSERS, FrontApp, always_allowed,
                    block_page_url, hardware, is_system_process)

DWELL_SECONDS = 4      # be on a site this long before the AI starts judging its pages
SETTLE_CHECKS = 2      # see the same address + title this many checks in a row before judging
                       # (YouTube changes the address before the title catches up)
STRIKE_WINDOW = 30 * 60   # a 2nd distracting page on a site within this long blocks the whole site
NOTIFY_COOLDOWN = 20
# How often the AI looks at the screen while a page stays open (a page can turn into a game
# without its address or title changing). Looking at a picture is slow on Intel Macs.
SCREEN_EVERY_APPLE, SCREEN_EVERY_INTEL = 90, 180
BLOCK_NOW_SECONDS = 120   # a verdict still blocks the judged tab (if still on that site) this long
MAX_TICK_CREDIT = 5    # seconds counted per tick at most (ignores sleep/wake gaps)
WARN_AT = (300, 60)    # warn when this many seconds of a daily allowance are left
PYTHON_NAMES = {"Python", "python3", "python", "Python Launcher"}
# Folders a standard user can't write to: an app there with the right bundle ID is
# the real thing even if it moved (e.g. after an update).
PROTECTED_APP_DIRS = ("/Applications/", "/System/Applications/")
COUNT_AGAIN_AFTER = 60    # the same distracting page blocked again within this long counts once


class Daemon:
    def __init__(self, trusted_gui=lambda pid: False, event=lambda kind, text: None):
        self.trusted_gui = trusted_gui      # pid -> is it FocusGuard's own window?
        self.event = event                  # tells the activity recording what happened
        self.pool = ThreadPoolExecutor(max_workers=1)   # the local AI answers one at a time
        self.pending = {}                   # key -> (kind, info, future)
        self.distraction_cache = {}         # url -> bool
        self.current_host = None            # site the AI is currently watching
        self.host_since = 0.0
        self.page = ("", "", 0)             # (url, title, checks seen in a row)
        self.strikes = defaultdict(list)    # site -> times a page on it was judged distracting
        self.tab_hits = {}                  # (app, window, tab) -> (host, reason, ts): block that tab
        self.samples = defaultdict(lambda: deque(maxlen=12))  # grant id -> activity
        self.last_check = {}                # grant id -> ts
        self.last_notify = {}
        self.last_tick = time.time()
        self.warned = set()                 # (day, usage key, threshold)
        self.mode = None                    # last rules in force (to announce changes)
        self.task_seen = None               # last task period (to announce its end)
        self.approved_seen = {}             # id -> approved request running (to announce it)
        self.actions = []
        self.want_titles = set()            # apps whose window title we want next time
        self.want_screen = False            # ask the helper for a screenshot next time
        self.screen_seen = {}               # page key -> when the AI last looked at it
        self.obs = {}
        self.screen_base = (SCREEN_EVERY_APPLE if hardware()["apple_silicon"]
                            else SCREEN_EVERY_INTEL)
        self.screen_every = self.screen_base
        self.page_secs = {}                 # page key -> seconds it was the front tab
        self.counted = {}                   # what -> when it was last counted as a distraction
        self.net = ThreadPoolExecutor(max_workers=2)   # Scratch lookups (not the AI's queue)
        self.scratch_authors = {}           # project id -> (creator or None, when looked up)
        self.scratch_lookups = {}           # project id -> future

    # ------------------------------------------------------------ entry point
    def tick(self, obs: dict) -> list:
        """One check. obs = {"app": {...FrontApp fields} | None, "tab": [url, title] | None,
        "tab_denied": bool, "title": str, "no_agent": bool}. Returns actions to carry out."""
        self.actions = []
        self.task = None
        self.open_now = []   # what's never blocked now: the task, and what the parent approved
        self.ref = None      # (app, window id, tab id) of the selected tab being handled
        self.obs, self.want_screen = obs, False
        try:
            self._tick(obs)
        except Exception:
            log("check error:\n" + traceback.format_exc())
        return self.actions

    def _tick(self, obs: dict):
        cfg = load_config()
        if not cfg["onboarded"]:
            return
        now = time.time()
        self.elapsed = min(max(0.0, now - self.last_tick), MAX_TICK_CREDIT)
        self.last_tick = now
        st = load_state()
        m = mode(cfg, st, now)
        self.announce(m)
        items = [r for r in approved_now(st, now) if not r["all"]]
        self.announce_approved(items)
        if m["name"] != "home":
            return   # school / free time / paused: nothing blocked, no AI, limited time not counted
        self.collect_ai_results(cfg)
        self.task = m["task"]
        self.open_now = ([self.task] if self.task else []) + items
        if obs.get("tabs") is not None:
            self.check_other_tabs(obs, cfg, st)

        if not obs.get("app"):
            return
        front = FrontApp(**obs["app"])
        if is_system_process(front) or always_allowed(front):
            return
        name = front.name
        if name in PYTHON_NAMES and self.trusted_gui(front.pid):
            return

        if self.open_app(front):
            return   # one of the task's apps, or one the parent approved: never blocked
        if name in UNMONITORABLE_BROWSERS:
            self.block_app(front, f"{name} can't be monitored; use Safari or Chrome")
            return
        if find_item(st["penalties"], "app", name):
            self.block_app(front, "blocked for distracting use")
            return
        grant = find_item(st["grants"], "app", name)
        allowed = self.picked(front, cfg["allowed_apps"], cfg) is not None
        if not allowed and not grant:
            limited_name = self.picked(front, [x["target"] for x in cfg["limited_apps"]], cfg)
            limited = limited_name and find_item(limited_items(cfg), "app", limited_name)
            if not limited:
                self.block_app(front, "not on your allowed list")
            elif not self.spend(limited, st):
                self.block_app(front, "today's time is used up; it unblocks at midnight")
            return
        if grant:
            self.want_titles.add(name)
            title = obs.get("title") or ""
            self.watch_grant(grant, f"App {name}" + (f" — window: {title}" if title else ""), cfg)
        if name in BROWSERS:
            self.handle_browser(front, obs, cfg, st)

    def announce_approved(self, items: list):
        """Say when an app or site the parent approved opens up, and when its time is over."""
        now = {r["id"]: r for r in items}
        for rid, r in now.items():
            if rid not in self.approved_seen:
                until = time.strftime("%H:%M", time.localtime(r["end"]))
                self.notify("FocusGuard", f"{r['what']} is open until {until}: your parent "
                                          "approved it.")
        for rid, r in self.approved_seen.items():
            if rid not in now:
                self.notify("FocusGuard", f"Your approved time for {r['what']} is over.")
        self.approved_seen = now

    def announce(self, m: dict):
        """Tell the user when the rules change (clock-in time, end of free time, etc.)."""
        task = m.get("task")
        if self.task_seen and (not task or task["started"] != self.task_seen["started"]):
            self.notify("FocusGuard", "Your task period is over. Normal rules are back.")
            log(f"task period ended: {self.task_seen['purpose']}")
        self.task_seen = task
        if m["name"] == self.mode:
            return
        before, self.mode = self.mode, m["name"]
        if m["name"] != "home":
            self.pending.clear()   # verdicts from before don't count during a break
        if before is None:
            return                 # just started: nothing changed
        until = time.strftime("%H:%M", time.localtime(m.get("until") or 0))
        left = round(free_left(load_state()) / 60)
        msg = {"home": {"school": "Clocked in. Home rules are on.",
                        "free": f"Free time is off. Blocking is back on ({left} min of free "
                                "time left today).",
                        "approved": "The time your parent approved is over. Blocking is back on.",
                        "paused": "The pause is over. Blocking is back on."}.get(
                            before, "Home rules are on."),
               "school": f"School time: nothing is blocked until {until}.",
               "free": f"Free time: nothing is blocked until {until}. Pause it in FocusGuard "
                       "to save the rest for later.",
               "approved": f"Your parent approved this: nothing is blocked until {until}.",
               "paused": f"Blocking is paused until {until}."}[m["name"]]
        self.notify("FocusGuard", msg)
        self.event("rules", msg)
        log(f"rules: {before} -> {m['name']}")

    @staticmethod
    def same_app(front: FrontApp, rec: dict) -> bool:
        """Is the running app the one recorded (where it lives / the developer's app ID)?
        A renamed copy of something else doesn't match."""
        if rec.get("path") and front.path == rec["path"]:
            return True
        return bool(rec.get("bundle_id") and front.bundle_id == rec["bundle_id"]
                    and (front.path.startswith(PROTECTED_APP_DIRS)
                         or "/AppTranslocation/" in front.path))

    def picked(self, front: FrontApp, names: list, cfg: dict):
        """Which of these picked app names is the front app? Apps picked from the list are
        recognised by what they really are, whatever name macOS shows for them."""
        ids = {app_key(k): v for k, v in cfg["app_ids"].items()}
        for n in names:
            rec = ids.get(app_key(n))
            if rec:
                if self.same_app(front, rec):
                    return n
            elif app_key(n) == app_key(front.name):
                return n         # typed in by hand: only the name is known
        return None

    def open_app(self, front: FrontApp) -> bool:
        return any(self.same_app(front, a) for o in self.open_now for a in o.get("apps", []))

    def open_url(self, url: str) -> bool:
        """One of the task's links, or one the parent approved: never blocked or judged."""
        return any(task_allows(o, url) for o in self.open_now)

    # ------------------------------------------------------------ browsers
    def handle_browser(self, front: FrontApp, obs: dict, cfg: dict, st: dict):
        app = front.name
        # An allowed browser is never closed just because FocusGuard can't see its tabs
        # (helper restarting, Mac waking up, permission off). It warns instead; only a
        # page it can see and judges blocked is blocked.
        if obs.get("no_agent"):
            if time.time() - self.last_notify.get("noagent:" + app, 0) > 300:
                self.last_notify["noagent:" + app] = time.time()
                log(f"can't see {app}'s tabs: the helper isn't reporting (not closing it)")
            return
        if obs.get("tab_denied"):
            self.no_permission(app)
            return
        if app in st["no_permission"]:
            update_state(lambda s: s["no_permission"].pop(app, None))
        if obs.get("screen_denied") and time.time() - self.last_notify.get("perm:screen", 0) > 600:
            self.last_notify["perm:screen"] = time.time()
            self.notify("FocusGuard can't see the screen",
                        "Turn on Screen Recording for python: System Settings > Privacy & "
                        "Security > Screen Recording.")
            log("screen recording permission missing; judging by page titles only")
        tab = obs.get("tab")
        if not tab:
            return
        url, title = tab
        host = host_of(url)
        if not host or host in ("localhost", "127.0.0.1"):
            return
        ref = obs.get("tab_ref")
        self.ref = (app, str(ref[0]), str(ref[1])) if isinstance(ref, list) and len(ref) == 2 else None

        if self.open_url(url):
            return
        penalty = find_item(st["penalties"], "site", host)
        grant = find_item(st["grants"], "site", host)
        # An unlock the AI gave after the block (an appeal: "that was a TED talk") wins.
        if penalty and not (grant and grant["granted_at"] > penalty.get("at", 0)):
            until = time.strftime("%H:%M", time.localtime(penalty["until"]))
            self.block_site(app, host, f"Distracting use — blocked until {until}. {penalty['reason']} "
                                       "If this was a mistake, explain it to the AI in FocusGuard.")
            return
        if grant:
            self.watch_grant(grant, f"{title} — {url}", cfg)
            return
        allowed_domain = match_site(host, cfg["allowed_sites"])
        if allowed_domain:
            self.check_distraction(app, host, allowed_domain, url, title, cfg)
            return
        limited = find_item(limited_items(cfg), "site", host)
        if limited:
            if seconds_left(limited, st) <= 0:
                self.block_site(app, host, "Today's time on this site is used up. "
                                           "It unblocks at midnight.")
                return
            if self.check_distraction(app, host, limited["target"], url, title, cfg, limited=True):
                return   # judged distracting; the tab was redirected
            self.spend(limited, st)
            return
        self.block_site(app, host, "Not on your allowed list. Open FocusGuard and tell it why you need this.")

    def check_distraction(self, app, host, allowed_domain, url, title, cfg, limited=False) -> bool:
        """Have the AI judge every page on a work or limited site. A distracting page is
        blocked; a second one on the same site soon after blocks the whole site.
        On limited sites the AI judges by what the site is for. Returns True if blocked."""
        # A verdict for a page the user has already scrolled past (Shorts, Reels, TikTok
        # change page every few seconds): block whatever they're on now on that site.
        if self.tab_hit(app, host, self.ref):
            return True
        key = (url[:400], title[:200])
        if len(self.page_secs) > 1000:
            self.page_secs.clear()
        self.page_secs[key] = self.page_secs.get(key, 0) + self.elapsed
        if is_scratch(host):
            return self.check_scratch(app, host, url, key)   # never judged by the AI
        if never_judged(url):
            return False   # their own tools, or their social account's feed/inbox/composer
        if is_navigation_page(url):
            # Home and search pages: the title says little, so don't judge it. But a site's
            # front page can itself be a game, so still look at the screen.
            self.look_at_screen(key, host, allowed_domain, url, title, cfg, limited)
            return False
        cached = self.distraction_cache.get(key)
        if cached is not None:
            if cached:   # a page already judged distracting
                self.count_distraction(key, self.page_secs.pop(key, 0))
                self.block_site(app, host, f'This page looks distracting ("{title[:80]}"). '
                                           "Another distracting page here will block the whole "
                                           "site for a while.")
                return True
            # The title looked fine; now look at what's actually on the screen.
            self.look_at_screen(key, host, allowed_domain, url, title, cfg, limited)
            return False
        now = time.time()
        # The wait is per site, not per page, so fast scrolling (Shorts, Reels)
        # can't dodge the check by changing page every few seconds.
        if host != self.current_host:
            self.current_host, self.host_since = host, now
        seen = self.page[2] + 1 if (url, title) == self.page[:2] else 1
        self.page = (url, title, seen)
        feed = is_feed_page(url)   # Shorts/Reels/TikTok: judge right away, one check only
        if (now - self.host_since < DWELL_SECONDS and not feed) or seen < SETTLE_CHECKS:
            return False   # also wait until the title matches the page
        if ai.chat_active.is_set():
            return False   # the user is waiting for the chat; check this page afterwards
        if any(k == "distraction" and i["host"] == host for k, i, _ in self.pending.values()):
            return False   # one check per site at a time; the next page is judged when it's done
        fut = self.pool.submit(ai.check_distraction, url, title, cfg["allowed_sites"],
                               allowed_domain if limited else "", quick=feed)
        self.pending[("distraction", key)] = ("distraction",
                                              {"domain": allowed_domain, "key": key, "host": host,
                                               "title": title, "app": app, "ref": self.ref},
                                              fut)
        return False

    def look_at_screen(self, key, host, domain, url, title, cfg, limited):
        if not cfg.get("screen_checks", True) or ai.chat_active.is_set():
            return
        if any(k == "screen" for k, _, _ in self.pending.values()):
            return   # one screenshot at a time
        if time.time() - self.screen_seen.get(key, 0) < self.screen_every:
            return
        shot = self.obs.get("screen")
        if not shot:
            self.want_screen = True   # the helper sends one with its next report
            return
        self.screen_seen[key] = time.time()
        if len(self.screen_seen) > 500:
            self.screen_seen = {key: time.time()}
        fut = self.pool.submit(timed, ai.check_screen, shot, url, title, domain if limited else "")
        self.pending[("screen", key)] = ("screen", {"domain": domain, "key": key, "host": host,
                                                    "title": title, "ref": self.ref}, fut)

    def tab_hit(self, app, host, ref) -> bool:
        """A verdict came in for a page this tab showed a moment ago (Shorts and Reels change
        page every few seconds): block what the tab shows now if it's still on that site."""
        hit = self.tab_hits.get(ref) if ref else None
        if not hit:
            return False
        if time.time() - hit[2] >= BLOCK_NOW_SECONDS or hit[0] != host:
            self.tab_hits.pop(ref, None)
            return False
        self.tab_hits.pop(ref, None)
        self.block_site(app, host, f"This looks distracting: {hit[1]} Another distracting "
                                   "page here will block the whole site for a while.", ref)
        return True

    def check_other_tabs(self, obs: dict, cfg: dict, st: dict):
        """Tabs that aren't selected, in every window of every open browser: a video can
        keep playing in one while the user has another selected. Each is checked against
        the same rules, and blocked where it is, not in the tab the user is looking at."""
        front = (obs.get("app") or {}).get("name")
        fref = obs.get("tab_ref")
        selected = (front, str(fref[0]), str(fref[1])) if isinstance(fref, list) and len(fref) == 2 else None
        seen = set()
        for t in obs["tabs"][:300]:
            if not (isinstance(t, list) and len(t) == 5):
                continue
            app, win, tab, url, title = (str(x) for x in t)
            ref = (app, win, tab)
            seen.add(ref)
            if ref == selected or app not in BROWSERS:
                continue   # the selected tab is handled by the usual check
            self.ref = ref
            try:
                self.check_other_tab(app, ref, url, title, cfg, st)
            finally:
                self.ref = None
        self.tab_hits = {r: h for r, h in self.tab_hits.items() if r in seen or r == selected}

    def check_other_tab(self, app, ref, url, title, cfg, st):
        host = host_of(url)
        if not host or host in ("localhost", "127.0.0.1") or self.open_url(url):
            return
        penalty = find_item(st["penalties"], "site", host)
        grant = find_item(st["grants"], "site", host)
        if penalty and not (grant and grant["granted_at"] > penalty.get("at", 0)):
            until = time.strftime("%H:%M", time.localtime(penalty["until"]))
            self.block_site(app, host, f"Distracting use — blocked until {until}. {penalty['reason']}")
            return
        if grant:
            return   # watched while it's the selected tab
        allowed_domain = match_site(host, cfg["allowed_sites"])
        limited = None if allowed_domain else find_item(limited_items(cfg), "site", host)
        if not allowed_domain and not limited:
            self.block_site(app, host, "Not on your allowed list. Open FocusGuard and tell it "
                                       "why you need this.")
            return
        if limited and seconds_left(limited, st) <= 0:
            self.block_site(app, host, "Today's time on this site is used up. It unblocks at midnight.")
            return
        if is_scratch(host):
            self.check_scratch(app, host, url, (url[:400], title[:200]))
            return
        if (self.tab_hit(app, host, ref) or is_navigation_page(url) or never_judged(url)
                or not title):
            return
        key = (url[:400], title[:200])
        cached = self.distraction_cache.get(key)
        if cached:
            self.count_distraction(key)
            self.block_site(app, host, f'This page looks distracting ("{title[:80]}").')
            return
        if cached is not None or self.pending or ai.chat_active.is_set():
            return   # judged fine, or only when the AI has nothing else to do
        domain = allowed_domain or limited["target"]
        fut = self.pool.submit(ai.check_distraction, url, title, cfg["allowed_sites"],
                               domain if limited else "", quick=is_feed_page(url))
        self.pending[("distraction", key)] = ("distraction",
                                              {"domain": domain, "key": key, "host": host,
                                               "title": title, "app": app, "ref": ref}, fut)

    # ------------------------------------------------------------ Scratch
    def check_scratch(self, app, host, url, key) -> bool:
        """Scratch is never judged by the AI (it kept blocking his own coding). Only a
        project made by one of SCRATCH_DISTRACTING_CREATORS counts as distracting, and that
        project is blocked every time it's opened. Returns True if blocked."""
        pid = scratch_project(url)
        if not pid:
            return False
        creator = self.scratch_creator(pid)
        if creator not in SCRATCH_DISTRACTING_CREATORS:
            return False   # someone else's project, or not known yet (still looking it up)
        self.count_distraction(("scratch", pid), self.page_secs.pop(key, 0))
        self.block_site(app, host, f"This Scratch project is by {creator}, whose projects "
                                   "count as distracting. Other Scratch projects are fine.")
        return True

    def scratch_creator(self, pid: str):
        """Who made this Scratch project (lowercase), or None while looking it up or if
        Scratch didn't say (e.g. an unshared project). Looked up in the background."""
        fut = self.scratch_lookups.get(pid)
        if fut and fut.done():
            self.scratch_lookups.pop(pid)
            try:
                creator = fut.result()
            except Exception as e:
                log(f"couldn't look up Scratch project {pid}: {e}")
                creator = None
            if len(self.scratch_authors) > 500:
                self.scratch_authors.clear()
            self.scratch_authors[pid] = (creator, time.time())
        hit = self.scratch_authors.get(pid)
        if hit and (hit[0] or time.time() - hit[1] < 300):
            return hit[0]   # an unknown creator is asked again after 5 minutes
        if pid not in self.scratch_lookups:
            self.scratch_lookups[pid] = self.net.submit(fetch_scratch_creator, pid)
        return None

    # ------------------------------------------------------------ daily distraction count
    def count_distraction(self, what, seconds: float = 0.0):
        """One more time distracted today, and how long he'd been on it."""
        now = time.time()
        if now - self.counted.get(what, 0) < COUNT_AGAIN_AFTER:
            return
        if len(self.counted) > 500:
            self.counted = {k: t for k, t in self.counted.items()
                            if now - t < COUNT_AGAIN_AFTER}
        self.counted[what] = now

        def add(s):
            d = s.setdefault("distraction_days", {}).setdefault(today(), {"times": 0, "seconds": 0})
            d["times"] = d.get("times", 0) + 1
            d["seconds"] = round(d.get("seconds", 0) + seconds, 1)
        st = update_state(add)
        d = st["distraction_days"][today()]
        log(f"distracted today: {d['times']} times, {round(d['seconds'])} s in all "
            f"(+{round(seconds)} s)")
        page = {"grant": "off task on something he unlocked",
                "scratch": f"Scratch project {what[1]}"}.get(what[0], what[1] or what[0])
        self.event("distracted", f"{page} ({round(seconds)} s)")

    def no_permission(self, app: str):
        update_state(lambda s: s["no_permission"].__setitem__(app, time.time()))
        key = "perm:" + app
        if time.time() - self.last_notify.get(key, 0) > 300:
            self.last_notify[key] = time.time()
            self.notify("FocusGuard can't check websites",
                        f"Allow it to control {app}: System Settings > Privacy & Security > "
                        "Automation > python > turn on " + app)
            log(f"automation permission denied for {app}; websites in it can't be checked")

    # ------------------------------------------------------------ limited items
    def spend(self, item: dict, st: dict) -> bool:
        """Count this tick against a limited item's daily allowance.
        Returns False when the allowance is already used up."""
        if seconds_left(item, st) <= 0:
            return False
        key = usage_key(item["kind"], item["target"])
        secs = self.elapsed

        def add(s):
            s["usage"]["seconds"][key] = s["usage"]["seconds"].get(key, 0) + secs
        st = update_state(add)
        left = seconds_left(item, st)
        day = st["usage"]["day"]
        crossed = [(day, key, t) for t in WARN_AT
                   if left <= t and (day, key, t) not in self.warned]
        if crossed:
            self.warned.update(crossed)
            if left > 0:
                self.notify("FocusGuard", f"{item['target']}: {max(1, round(left / 60))} min "
                                          "left for today.")
        if len(self.warned) > 200:
            self.warned = {m for m in self.warned if m[0] == day}
        if left <= 0:
            log(f"daily limit reached for {item['kind']} {item['target']}")
        return True

    # ------------------------------------------------------------ unlocked items
    def watch_grant(self, grant: dict, activity: str, cfg: dict):
        gid = grant["id"]
        dq = self.samples[gid]
        if not dq or dq[-1] != activity:
            dq.append(activity)
        last = self.last_check.get(gid, grant["granted_at"])
        if (time.time() - last < cfg["on_task_check_seconds"] or gid in self.pending
                or ai.chat_active.is_set()):
            return
        self.last_check[gid] = time.time()
        fut = self.pool.submit(ai.check_on_task, grant, list(dq))
        self.pending[gid] = ("grant", {"grant": grant, "since": last}, fut)

    # ------------------------------------------------------------ AI results
    def collect_ai_results(self, cfg: dict):
        for key in [k for k, (_, _, f) in self.pending.items() if f.done()]:
            kind, info, fut = self.pending.pop(key)
            try:
                result = fut.result()
                if kind == "screen":
                    result, took = result
                    # Leave the AI free most of the time: wait 3x as long as a look takes.
                    self.screen_every = min(600, max(self.screen_base, 3 * took))
            except ai.AIError as e:
                log(f"AI check skipped ({kind}): {e}")
                continue
            except Exception:
                log("AI check crashed:\n" + traceback.format_exc())
                continue

            if kind in ("distraction", "screen"):
                if len(self.distraction_cache) > 500:
                    self.distraction_cache.clear()
                if kind == "screen" and not result["distracting"]:
                    continue   # keep the title verdict; look again later
                self.distraction_cache[info["key"]] = result["distracting"]
                if result["distracting"]:
                    self.count_distraction(info["key"], self.page_secs.pop(info["key"], 0))
                    if kind == "screen":
                        result["reason"] = f'On screen: {result["topic"]}. {result["reason"]}' 
                    reason = f'{result["reason"]} (page: "{info["title"][:80]}")'
                    # Strikes and hour-long blocks hit only the exact site, so a game on
                    # one *.vercel.app site doesn't block his homework sites there.
                    domain, now = info["host"], time.time()
                    self.strikes[domain] = [t for t in self.strikes[domain]
                                            if now - t < STRIKE_WINDOW] + [now]
                    if len(self.strikes[domain]) >= 2:
                        self.strikes.pop(domain)
                        self.add_penalty(domain, reason, cfg)
                    else:
                        if info.get("ref"):   # block the tab it was judged in, not another one
                            self.tab_hits[info["ref"]] = (info["host"], reason, now)
                        self.notify("FocusGuard — warning", f"Blocked one page: {reason} "
                                    f"Another distracting page will block {domain} for a while.")
                        log(f"warning on {domain}: {reason}")
                    # The next tick sees the verdict (or penalty) and redirects the tab.

            elif kind == "grant" and not result["on_task"]:
                g = info["grant"]

                def revoke(s, gid=g["id"]):
                    s["grants"] = [x for x in s["grants"] if x["id"] != gid]
                    s["recent_blocks"].append({"kind": g["kind"], "target": g["target"],
                                               "at": time.time(),
                                               "reason": "off task: " + result["reason"]})
                update_state(revoke)
                # Off task some time since the last check said he was on task.
                self.count_distraction(("grant", g["id"]),
                                       time.time() - info.get("since", time.time()))
                self.samples.pop(g["id"], None)
                self.want_titles.discard(g["target"])
                self.event("revoked", f"{g['target']}: {result['reason']}")
                self.notify("FocusGuard — access revoked", f"{g['target']}: {result['reason']}")
                log(f"revoked {g['kind']} {g['target']}: {result['reason']}")
                # The next tick blocks it because the grant is gone.

    # ------------------------------------------------------------ actions
    def notify(self, title: str, msg: str):
        self.actions.append({"do": "notify", "title": title, "msg": msg})

    def add_penalty(self, domain: str, reason: str, cfg: dict):
        minutes = cfg["distraction_penalty_minutes"]

        def add(s):
            if not find_item(s["penalties"], "site", domain):
                s["penalties"].append({"kind": "site", "target": domain, "reason": reason,
                                       "at": time.time(), "until": time.time() + minutes * 60})
        update_state(add)
        self.notify("FocusGuard", f"{domain} blocked for {minutes} min: {reason}")
        log(f"penalty {domain} {minutes}m: {reason}")

    def record_block(self, kind: str, target: str, reason: str):
        new = []

        def add(s):
            last = s["recent_blocks"][-1] if s["recent_blocks"] else None
            if last and last["target"] == target and time.time() - last["at"] < 30:
                return
            s["recent_blocks"].append({"kind": kind, "target": target,
                                       "at": time.time(), "reason": reason})
            new.append(True)
        update_state(add)
        if new:
            self.event("blocked", f"{target}: {reason}")

    def maybe_notify(self, target: str, msg: str):
        if time.time() - self.last_notify.get(target, 0) > NOTIFY_COOLDOWN:
            self.last_notify[target] = time.time()
            self.notify("FocusGuard", msg)

    def block_app(self, front: FrontApp, reason: str):
        self.actions.append({"do": "quit", "name": front.name, "pid": front.pid,
                             "bundle_id": front.bundle_id})
        self.record_block("app", front.name, reason)
        self.maybe_notify(front.name, f"{front.name} is blocked ({reason}). "
                                      "Open FocusGuard if you need it.")
        log(f"blocked app {front.name}: {reason}")

    def block_site(self, app: str, host: str, reason: str, ref=None):
        ref = ref if ref is not None else self.ref
        act = {"do": "redirect", "app": app, "url": block_page_url(host, reason)}
        if ref and ref[0] == app:
            act.update(ref=list(ref[1:]), host=host)   # that exact tab, if it's still there
        self.actions.append(act)
        self.record_block("site", host, reason)
        self.maybe_notify(host, f"{host} is blocked. {reason}")
        log(f"blocked site {host}: {reason}")


SEARCH_SEGMENTS = {"search", "results"}
NAV_PATHS = {"/feed/subscriptions", "/feed/you", "/feed/history", "/feed/library", "/feed/playlists",
             "/home", "/feed", "/explore", "/notifications", "/messages", "/following"}
# Social sites where the user runs their own account. Their feeds, inboxes and the post
# composer are neither judged by title nor looked at on screen: a feed shows whatever the
# site picked, so a meme in it doesn't mean the user went looking for memes.
SOCIAL_HOSTS = ("x.com", "twitter.com", "linkedin.com", "facebook.com", "instagram.com",
                "threads.net", "threads.com", "bsky.app", "reddit.com", "tiktok.com")
SOCIAL_PATHS = ("", "/home", "/feed", "/explore", "/notifications", "/messages", "/following",
                "/compose", "/i/", "/settings", "/search", "/direct", "/submit")


# The user's own tools: what's on them is their own schedule, mail and documents, so a
# calendar event called "basketball game" or a doc titled "Minecraft essay" never blocks.
# (Not sites.google.com: anyone can put a game there.)
TOOL_HOSTS = {"calendar.google.com", "docs.google.com", "drive.google.com", "mail.google.com",
              "classroom.google.com", "meet.google.com", "keep.google.com", "tasks.google.com",
              "outlook.live.com", "outlook.office.com", "outlook.office365.com",
              "teams.microsoft.com", "onedrive.live.com", "www.icloud.com", "icloud.com",
              "www.notion.so", "notion.so", "app.todoist.com", "zoom.us"}


def never_judged(url: str) -> bool:
    """The user's own tools and their own social account's feed, inbox and composer.
    Normal allow/block rules still apply; the AI just doesn't judge what's on them."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host in TOOL_HOSTS:
        return True
    if not any(host == h or host.endswith("." + h) for h in SOCIAL_HOSTS):
        return False
    path = p.path.rstrip("/").lower()
    return path == "" or any(path == s or (s.endswith("/") and path.startswith(s))
                             or path.startswith(s + "/") for s in SOCIAL_PATHS if s)


FEED_PATHS = ("youtube.com/shorts/", "instagram.com/reel/", "instagram.com/reels/",
              "facebook.com/reel/", "tiktok.com/@", "tiktok.com/foryou")


def is_feed_page(url: str) -> bool:
    """A clip in a swipe-to-the-next feed. These are judged without the usual waits,
    because each clip is only on screen for a few seconds."""
    u = url.lower().split("://", 1)[-1]
    u = u[4:] if u.startswith("www.") else u
    u = u[2:] if u.startswith("m.") else u
    return any(u.startswith(p) for p in FEED_PATHS)


def is_navigation_page(url: str) -> bool:
    """A site's home page or search results. Nothing is being watched or read there yet,
    and the AI kept guessing what they "might lead to"."""
    path = urlparse(url).path.rstrip("/").lower()
    return (path == "" or path in NAV_PATHS
            or any(seg in SEARCH_SEGMENTS for seg in path.split("/")))


# Scratch: the AI doesn't judge it at all. Only projects made by these Scratch users are
# distracting (lowercase usernames).
SCRATCH_HOSTS = ("scratch.mit.edu",)
SCRATCH_DISTRACTING_CREATORS = {"sharpbird"}
SCRATCH_PROJECT = re.compile(r"^/projects/(\d+)(?:/|$)")


def is_scratch(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in SCRATCH_HOSTS)


def scratch_project(url: str):
    """The project id of a Scratch project page (playing, editor, embed), or None."""
    m = SCRATCH_PROJECT.match(urlparse(url).path)
    return m.group(1) if m else None


def fetch_scratch_creator(pid: str):
    """Ask Scratch's free public API who made a project. None if it doesn't say."""
    req = urllib.request.Request(f"https://api.scratch.mit.edu/projects/{pid}",
                                 headers={"User-Agent": "FocusGuard"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None   # unshared or deleted: not someone else's published game
        raise
    return ((data.get("author") or {}).get("username") or "").lower() or None


def timed(fn, *args):
    """(fn(*args), seconds it took)"""
    started = time.time()
    return fn(*args), time.time() - started
