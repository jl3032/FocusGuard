"""Thin wrappers around macOS command-line tools (lsappinfo, osascript)."""
from __future__ import annotations

import base64
import ctypes
import os
import plistlib
import shutil
import tempfile
import re
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from .common import ADMIN_SCRIPT, BLOCK_PAGE, GUI_APP, VENV_PYTHON, host_of, log

SAFARI_LIKE = {"Safari", "Safari Technology Preview"}
CHROME_LIKE = {"Google Chrome", "Google Chrome Canary", "Brave Browser",
               "Microsoft Edge", "Arc", "Vivaldi", "Chromium"}
BROWSERS = SAFARI_LIKE | CHROME_LIKE
# Browsers that don't expose the current URL to AppleScript, so websites
# can't be checked in them. FocusGuard always blocks these.
UNMONITORABLE_BROWSERS = {"Firefox", "Firefox Developer Edition", "Opera",
                          "Zen", "Zen Browser", "Orion", "LibreWolf", "Tor Browser"}

# System UI is never blocked, but only the real thing: these names count only for
# apps inside /System, so a game renamed "Finder.app" is still blocked.
ALWAYS_ALLOWED = {
    "Finder", "loginwindow",
    "Dock", "SystemUIServer", "Control Center", "Notification Center", "Spotlight",
    "System Settings", "System Preferences", "ScreenSaverEngine", "SecurityAgent",
    "UserNotificationCenter", "CoreServicesUIAgent", "WindowManager",
    "universalAccessAuthWarn", "Software Update", "Installer", "Screenshot",
    "Keychain Access", "Wallpaper", "AirPlayUIAgent",
}


class OSAError(Exception):
    pass


class AutomationDenied(Exception):
    """macOS refused to let FocusGuard control this app (Automation permission)."""


def _q(s: str) -> str:
    """Quote a Python string as an AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def osa(script: str, timeout: float = 5) -> str:
    started = time.time()
    try:
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        log(f"AppleScript gave up after {timeout}s: {script[:70]}")
        raise OSAError("osascript timed out") from e
    took = time.time() - started
    if took > 1:
        log(f"slow AppleScript ({took:.1f}s): {script[:70]}")
    if r.returncode != 0:
        raise OSAError(r.stderr.strip())
    return r.stdout.rstrip("\n")


@dataclass
class FrontApp:
    name: str
    bundle_id: str
    pid: int
    path: str = ""     # the .app bundle it was launched from
    kind: str = ""     # "Foreground" for normal apps; "UIElement"/"BackgroundOnly" for agents


def frontmost_app(prefix: tuple = ()):
    """Frontmost app of the GUI session. `prefix` lets the root service run this inside
    the user's session (launchctl asuser ...)."""
    try:
        asn = subprocess.run([*prefix, "lsappinfo", "front"], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        if not asn:
            return None
        info = subprocess.run([*prefix, "lsappinfo", "info", asn], capture_output=True,
                              text=True, timeout=3).stdout
    except subprocess.TimeoutExpired:
        return None
    name = re.search(r'^"(.+?)" ASN', info, re.M)
    bundle = re.search(r'bundleID="([^"]*)"', info)
    pid = re.search(r"pid = (\d+)", info)
    path = re.search(r'bundle path="([^"]*)"', info)
    kind = re.search(r'type="([^"]*)"', info)
    if not name:
        return None
    return FrontApp(name.group(1), bundle.group(1) if bundle else "",
                    int(pid.group(1)) if pid else 0,
                    path.group(1) if path else "", kind.group(1) if kind else "")


SYSTEM_PREFIXES = ("/System/Library/", "/usr/", "/Library/Apple/")


def is_system_process(app: FrontApp) -> bool:
    """macOS's own helpers: password prompts, permission dialogs, the Dock, etc.
    Never block these; doing so made the admin password window vanish."""
    if app.path:
        return app.path.startswith(SYSTEM_PREFIXES)
    return bool(app.kind) and app.kind != "Foreground"   # unknown location: only agents


def always_allowed(app: FrontApp) -> bool:
    if app.path == str(GUI_APP):
        return True   # FocusGuard's own launcher (root-owned, in /Applications)
    return app.name in ALWAYS_ALLOWED and app.path.startswith("/System/")


def window_title(app_name: str) -> str:
    """Title of the app's front window. Needs Accessibility permission; '' if unavailable."""
    try:
        return osa('tell application "System Events" to tell process '
                   f'{_q(app_name)} to if (count of windows) > 0 then '
                   'return name of front window', timeout=3)
    except OSAError:
        return ""


FIELD, RECORD = chr(31), chr(30)   # separators that can't appear in a URL or a tab title


def _automation_denied(e: OSAError) -> bool:
    # Only macOS's own "not permitted to control this app" errors count; other
    # AppleScript errors (Chrome busy or starting up) just mean "no tab this time".
    msg = str(e)
    return "-1743" in msg or "Not authorized to send Apple events" in msg


def browser_tab(app_name: str):
    """(url, title, ref) of the active tab, or None. ref = [window id, tab id] identifies
    that tab later, so a block lands on it even if the user has switched tabs since."""
    if app_name in SAFARI_LIKE:
        script = (f"tell application {_q(app_name)} to if (count of windows) > 0 then "
                  "return (URL of current tab of front window) & linefeed & "
                  "(name of current tab of front window) & linefeed & "
                  "(id of front window) & linefeed & (index of current tab of front window)")
    elif app_name in CHROME_LIKE:
        script = (f"tell application {_q(app_name)} to if (count of windows) > 0 then "
                  "return (URL of active tab of front window) & linefeed & "
                  "(title of active tab of front window) & linefeed & "
                  "(id of front window) & linefeed & (id of active tab of front window)")
    else:
        return None
    try:
        out = osa(script, timeout=3)
    except OSAError as e:
        if _automation_denied(e):
            raise AutomationDenied(app_name) from e
        return None
    if not out:
        return None
    parts = out.split("\n")
    if len(parts) < 2:
        return None
    url, title = parts[0].strip(), parts[1].strip()
    ref = [parts[2].strip(), parts[3].strip()] if len(parts) >= 4 else None
    return url, title, ref


def running_browsers() -> list:
    """Supported browsers that are open right now (checking doesn't launch them)."""
    names = sorted(BROWSERS)
    script = "set r to \"\"\n" + "\n".join(
        f"if application {_q(n)} is running then set r to r & {_q(n)} & linefeed"
        for n in names) + "\nreturn r"
    try:
        return [n for n in osa(script, timeout=3).splitlines() if n in BROWSERS]
    except OSAError:
        return []


def all_tabs(app_name: str) -> list:
    """Every tab in every window: [[window id, tab id, url, title], ...]. Safari tabs
    have no id, so their position in the window stands in for it."""
    if app_name in SAFARI_LIKE:
        loop = ("repeat with i from 1 to count of tabs of w\n"
                "try\nset t to tab i of w\n"
                "set out to out & wid & US & i & US & (URL of t) & US & (name of t) & RS\n"
                "end try\nend repeat")
    elif app_name in CHROME_LIKE:
        loop = ("repeat with t in tabs of w\n"
                "try\nset out to out & wid & US & (id of t) & US & (URL of t) & US & "
                "(title of t) & RS\nend try\nend repeat")
    else:
        return []
    script = (f"set RS to (ASCII character 30)\nset US to (ASCII character 31)\n"
              f"set out to \"\"\ntell application {_q(app_name)}\n"
              f"repeat with w in windows\ntry\nset wid to id of w\n{loop}\nend try\n"
              f"end repeat\nend tell\nreturn out")
    try:
        out = osa(script, timeout=4)
    except OSAError as e:
        if _automation_denied(e):
            raise AutomationDenied(app_name) from e
        return []
    tabs = []
    for rec in out.split(RECORD):
        f = rec.strip("\n").split(FIELD)
        if len(f) == 4 and f[2]:
            tabs.append([f[0], f[1], f[2], f[3]])
    return tabs


def block_page_url(target: str, reason: str) -> str:
    return BLOCK_PAGE.as_uri() + "?" + urlencode({"site": target, "reason": reason})


def _tab_spec(app_name: str, ref) -> str:
    win, tab = int(ref[0]), int(ref[1])   # numbers only: nothing to inject into the script
    if app_name in SAFARI_LIKE:
        return f"tab {tab} of window id {win}"
    return f"tab id {tab} of window id {win}"


def redirect_tab(app_name: str, url: str, ref=None, host: str = "") -> None:
    """Send a tab to the block page. With ref, that exact tab (wherever it is, selected or
    not), and only if it's still on `host`; without, the selected tab of the front window."""
    if ref:
        try:
            spec = _tab_spec(app_name, ref)
        except (TypeError, ValueError, IndexError):
            return
        if host:
            try:
                now_url = osa(f"tell application {_q(app_name)} to get URL of {spec}", timeout=3)
            except OSAError:
                return   # the tab is gone
            if host_of(now_url) != host:
                return   # it has moved on to another site since
    else:
        spec = ("current tab" if app_name in SAFARI_LIKE else "active tab") + " of front window"
    try:
        osa(f"tell application {_q(app_name)} to set URL of {spec} to {_q(url)}")
    except OSAError:
        # Fall back to closing the tab if navigation is refused.
        try:
            osa(f"tell application {_q(app_name)} to close {spec}")
        except OSAError:
            pass


def quit_app(app: FrontApp) -> None:
    """Ask the app to quit (it may still prompt to save work); force it if that fails.
    Targets the app by bundle ID, so a renamed copy can't make us quit the real one."""
    target = f"application id {_q(app.bundle_id)}" if app.bundle_id else f"application {_q(app.name)}"
    try:
        osa(f"tell {target} to quit", timeout=4)
    except OSAError:
        kill_pid(app.pid)


def run_admin(args: list, reason: str):
    """Run FocusGuard's admin tool as root, behind macOS's own administrator password
    dialog (FocusGuard never sees the password). Returns (ok, message)."""
    cmd = " ".join(shlex.quote(str(a)) for a in [VENV_PYTHON, "-I", ADMIN_SCRIPT, *args])
    script = f"do shell script {_q(cmd)} with prompt {_q(reason)} with administrator privileges"
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True,
                           timeout=600)
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for the administrator password."
    if r.returncode == 0:
        return True, r.stdout.strip()
    if "-128" in r.stderr:
        return False, "Cancelled."
    return False, (r.stderr.strip() or "The administrator action failed.")[-300:]


def notify(title: str, message: str, prefix: tuple = ()) -> None:
    script = f"display notification {_q(message)} with title {_q(title)}"
    try:
        if prefix:
            subprocess.run([*prefix, "osascript", "-e", script], capture_output=True, timeout=5)
        else:
            osa(script, timeout=3)
    except (OSAError, subprocess.TimeoutExpired):
        pass


def user_prefix(cfg: dict) -> tuple:
    """Command prefix the root service uses to run something as the blocked user,
    inside their login session."""
    return ("launchctl", "asuser", str(cfg["uid"]), "sudo", "-u", cfg["user"])


def hardware() -> dict:
    """{"chip": "Apple M2", "apple_silicon": True, "memory_gb": 16}"""
    def sysctl(name):
        try:
            return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True,
                                  timeout=3).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    try:
        mem = round(int(sysctl("hw.memsize")) / 2**30)
    except ValueError:
        mem = 0
    # hw.optional.arm64 is 1 on Apple Silicon even when running under Rosetta.
    return {"chip": sysctl("machdep.cpu.brand_string") or "unknown chip",
            "apple_silicon": sysctl("hw.optional.arm64") == "1", "memory_gb": mem}


def screen_access(ask: bool = False) -> bool:
    """Has macOS allowed this process to record the screen? ask=True shows the request
    (and adds FocusGuard's helper to System Settings > Screen Recording)."""
    try:
        cg = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        fn = cg.CGRequestScreenCaptureAccess if ask else cg.CGPreflightScreenCaptureAccess
        fn.restype = ctypes.c_bool
        return bool(fn())
    except (OSError, AttributeError):
        return False


SCREENSHOT_PX = 768    # longest side: enough to tell a game from a document; bigger
                       # pictures take the local AI much longer to look at


HIDDEN = "hidden"


def window_rect(app_name: str):
    """(x, y, w, h) of the app's front window in screen points, HIDDEN if that window
    is minimized or hidden (a screenshot would only show the desktop), or None if
    it can't be told."""
    try:
        if osa(f"tell application {_q(app_name)} to get visible of front window",
               timeout=3) == "false":
            return HIDDEN
    except (OSAError, AutomationDenied):
        pass
    try:
        out = osa(f"tell application {_q(app_name)} to get bounds of front window", timeout=3)
        left, top, right, bottom = (int(float(v)) for v in out.split(","))
    except (OSAError, AutomationDenied, ValueError):
        return None
    if right - left < 100 or bottom - top < 100:
        return None
    return left, top, right - left, bottom - top


def capture_screen(app_name: str = ""):
    """Screenshot as base64 JPEG, or None. Nothing is kept on disk. With app_name, only
    that app's front window is captured, so the wallpaper and other windows can't be
    mistaken for what the user is doing; otherwise (or if that fails) the main display."""
    d = tempfile.mkdtemp(prefix="fg-")
    try:
        raw, small = os.path.join(d, "s.jpg"), os.path.join(d, "t.jpg")
        rect = window_rect(app_name) if app_name else None
        if rect == HIDDEN:
            return None
        r = None
        if rect:
            r = subprocess.run(["screencapture", "-x", "-t", "jpg",
                                "-R" + ",".join(map(str, rect)), raw],
                               capture_output=True, timeout=10)
        if not r or r.returncode != 0 or not os.path.exists(raw):
            r = subprocess.run(["screencapture", "-x", "-m", "-t", "jpg", raw],
                               capture_output=True, timeout=10)
        if r.returncode != 0 or not os.path.exists(raw):
            return None
        subprocess.run(["sips", "-Z", str(SCREENSHOT_PX), "-s", "formatOptions", "60", raw,
                        "--out", small], capture_output=True, timeout=10)
        with open(small if os.path.exists(small) else raw, "rb") as f:
            return base64.b64encode(f.read()).decode()
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


MAX_DISPLAYS = 6


def capture_displays(px: int) -> list:
    """One base64 JPEG per connected display, the main one first; [] if that fails.
    macOS fills one file per display and leaves the other names unused."""
    d = tempfile.mkdtemp(prefix="fg-")
    try:
        files = [os.path.join(d, f"{i}.jpg") for i in range(MAX_DISPLAYS)]
        r = subprocess.run(["screencapture", "-x", "-t", "jpg", *files],
                           capture_output=True, timeout=15)
        shots = []
        for path in files if r.returncode == 0 else []:
            if not os.path.exists(path):
                break
            small = path[:-4] + "-small.jpg"
            subprocess.run(["sips", "-Z", str(px), "-s", "formatOptions", "60", path,
                            "--out", small], capture_output=True, timeout=10)
            with open(small if os.path.exists(small) else path, "rb") as f:
                shots.append(base64.b64encode(f.read()).decode())
        return shots
    except (OSError, subprocess.TimeoutExpired):
        return []
    finally:
        shutil.rmtree(d, ignore_errors=True)


def kill_pid(pid: int) -> None:
    if pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def installed_apps(home: Path = None) -> dict:
    """{app name: {"path", "bundle_id"}} for apps in the usual folders."""
    home = home or Path.home()
    dirs = [Path("/Applications"), Path("/Applications/Utilities"),
            Path("/System/Applications"), Path("/System/Applications/Utilities"),
            home / "Applications"]
    apps = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if p.suffix != ".app" or p.stem in ALWAYS_ALLOWED or p.stem in apps:
                continue
            bundle_id = ""
            try:
                with open(p / "Contents" / "Info.plist", "rb") as f:
                    bundle_id = plistlib.load(f).get("CFBundleIdentifier", "")
            except (OSError, plistlib.InvalidFileException, ValueError):
                pass
            apps[p.stem] = {"path": str(p), "bundle_id": bundle_id}
    return dict(sorted(apps.items(), key=lambda kv: kv[0].lower()))


def list_installed_apps() -> list:
    return list(installed_apps())
