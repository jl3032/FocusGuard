"""User-session helper (LaunchAgent). Reports the front app and browser tab to the
root service once a second and carries out what it says (quit an app, redirect a
tab, show a notification). It makes no decisions itself: if it's killed, launchd
and the root service restart it, and meanwhile the root service closes blocked
apps and browsers on its own.
"""
from __future__ import annotations

import getpass
import sys
import time
import traceback
from dataclasses import asdict

from .common import ServiceError, load_config, request
from .macos import (BROWSERS, AutomationDenied, FrontApp, all_tabs, browser_tab,
                    capture_displays, capture_screen, frontmost_app, is_system_process, notify, quit_app,
                    redirect_tab, running_browsers, screen_access, window_title)

POLL_SECONDS = 1.0
ALL_TABS_SECONDS = 3.0   # how often every tab of every open browser is reported
_tabs_at = [0.0]


_asked_screen = [0.0]


RECORD_PX = 1600   # pictures a parent looks at: big enough to read
RECORD_MAX = 6_000_000   # the root service takes 8 MB per report


def screen_allowed() -> bool:
    if screen_access():
        return True
    if time.time() - _asked_screen[0] > 3600:
        _asked_screen[0] = time.time()
        screen_access(ask=True)   # macOS shows its request / lists us in Settings
    return False


def add_record_shots(obs: dict):
    """Activity recording is on: a picture of every display for the parent's Mac."""
    if not screen_allowed():
        obs["record_denied"] = True
        return
    shots = capture_displays(RECORD_PX)
    while sum(map(len, shots)) > RECORD_MAX:
        shots.pop()
    if shots:
        obs["record_shots"] = shots


def add_screen(obs: dict, app_name: str = ""):
    """The root service asked to see the screen (to judge what's on the page)."""
    if not screen_allowed():
        obs["screen_denied"] = True
        return
    shot = capture_screen(app_name)
    if shot:
        obs["screen"] = shot


def observe(want_titles: set) -> tuple:
    front = frontmost_app()
    obs = {"app": asdict(front) if front else None}
    if front and front.name in BROWSERS and not is_system_process(front):
        try:
            tab = browser_tab(front.name)
            obs["tab"] = [tab[0], tab[1]] if tab else None
            obs["tab_ref"] = tab[2] if tab else None
        except AutomationDenied:
            obs["tab_denied"] = True
    if front and front.name in want_titles:
        obs["title"] = window_title(front.name)
    if time.time() - _tabs_at[0] >= ALL_TABS_SECONDS:
        # Tabs that aren't selected (a video playing in another window) are checked too.
        _tabs_at[0] = time.time()
        tabs = []
        for app in running_browsers():   # never launches a browser that isn't open
            try:
                tabs += [[app, *t] for t in all_tabs(app)]
            except AutomationDenied:
                pass
        obs["tabs"] = tabs
    return front, obs


def perform(action: dict):
    kind = action.get("do")
    if kind == "quit":
        quit_app(FrontApp(action["name"], action.get("bundle_id", ""), int(action["pid"])))
    elif kind == "redirect":
        redirect_tab(action["app"], action["url"], action.get("ref"), action.get("host", ""))
    elif kind == "notify":
        notify(action["title"], action["msg"])


def main():
    cfg = load_config()
    if not cfg["onboarded"] or getpass.getuser() != cfg["user"]:
        sys.exit(0)   # not the blocked user (or not set up yet): nothing to do
    want_titles, want_screen, want_record = set(), False, False
    while True:
        started = time.time()
        try:
            front, obs = observe(want_titles)
            if want_screen and obs.get("tab"):
                add_screen(obs, front.name if front else "")
            if want_record and obs.get("tab"):
                add_record_shots(obs)
            reply = request("observe", timeout=10, obs=obs)
            want_titles = set(reply.get("want_titles", []))
            want_screen = bool(reply.get("want_screen"))
            want_record = bool(reply.get("want_record"))
            for action in reply.get("actions", []):
                perform(action)
        except ServiceError:
            pass   # the root service is restarting
        except Exception:
            traceback.print_exc()
        time.sleep(max(0.2, POLL_SECONDS - (time.time() - started)))


if __name__ == "__main__":
    main()
