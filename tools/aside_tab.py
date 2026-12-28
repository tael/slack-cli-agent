"""Shows a page in the owner's Aside window and proves it is on screen, before a message asks the owner to use it.

    tools/aside_tab.py URL [--shot PNG]           # open the page, or bring its open tab to the front, then check
    tools/aside_tab.py URL --check [--shot PNG]   # only check

A tab that `aside repl` opens closes when that command ends, so this adds the tab through the
application itself. The check reads the windows again in a separate process. Success prints
`TAB_SHOWN {json}` with the address without its query, and exits 0. Anything else prints
`TAB_NOT_SHOWN <reason>` and exits 1: then the message gives the direct link instead.
tools/turn_conduct.py takes the TAB_SHOWN line as the evidence for such a message.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SHOWN = "TAB_SHOWN"
NOT_SHOWN = "TAB_NOT_SHOWN"
WAIT_SEC = 15
_SIGN_IN = re.compile(r"log-?in|sign-?in", re.IGNORECASE)

#: The window with the most tabs is the main one: a link opened from outside gets a small preview window.
_OPEN = """
const page = url => url.split(/[?#]/)[0].replace(/\\/$/, '');
function run([url]) {
  const app = Application('Aside');
  const windows = app.windows().filter(w => w.visible() && w.tabs().length);
  if (!windows.length) return 'no-window';
  for (const w of windows) {
    const at = w.tabs().findIndex(t => page(t.url()) === page(url));
    if (at >= 0) { w.activeTabIndex = at + 1; w.index = 1; app.activate(); return 'reused'; }
  }
  const main = windows.reduce((a, b) => b.tabs().length > a.tabs().length ? b : a);
  main.tabs.push(new app.Tab({url}));
  main.activeTabIndex = main.tabs().length;
  main.index = 1;
  app.activate();
  return 'opened';
}
"""
_STATE = """
function run() {
  const front = Application('System Events').processes.whose({frontmost: true})[0].name();
  if (!Application('Aside').running()) return JSON.stringify({front, window: null});
  const w = Application('Aside').windows().filter(w => w.visible() && w.tabs().length)
    .sort((a, b) => a.index() - b.index())[0];
  if (!w) return JSON.stringify({front, window: null});
  const tab = w.activeTab();
  const seen = {bounds: w.bounds(), url: tab.url(), title: tab.title(), loading: tab.loading()};
  return JSON.stringify({front, window: seen});
}
"""


def _run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=20, check=True).stdout.strip()


def _script(source: str, *args: str) -> str:
    return _run("osascript", "-l", "JavaScript", "-e", source, *args)


def state() -> dict[str, Any]:
    """What is on the screen now."""
    found: dict[str, Any] = json.loads(_script(_STATE))
    found["locked"] = "<key>CGSSessionScreenIsLocked</key>" in _run("ioreg", "-n", "Root", "-d1", "-a")
    return found


def problem(url: str, seen: Mapping[str, Any]) -> str:
    """Why the page is not in front of the owner; empty when it is."""
    if seen["locked"]:
        return "screen locked"
    if not seen["window"]:
        return "no Aside window"
    if seen["front"] != "Aside":
        return f"in front: {seen['front']}"
    if seen["window"]["loading"]:
        return "still loading"
    asked, front = urlsplit(url), urlsplit(seen["window"]["url"])
    if front.hostname != asked.hostname:
        return "another site is in front"
    #: A sign-in page the site sent the visitor to counts; the printed address tells it apart.
    if front.path.rstrip("/") != asked.path.rstrip("/") and not _SIGN_IN.search(front.path):
        return f"another page is in front: {front.path}"
    return ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--shot", type=Path)
    args = parser.parse_args(argv)
    if urlsplit(args.url).scheme not in ("http", "https"):
        parser.error("URL must start with http:// or https://")
    try:
        if not args.check and _script(_OPEN, args.url) == "no-window":
            _run("open", "-a", "Aside", args.url)
        deadline = time.monotonic() + (0 if args.check else WAIT_SEC)
        while (reason := problem(args.url, seen := state())) and time.monotonic() < deadline:
            time.sleep(1)
        if not reason and args.shot:
            box = seen["window"]["bounds"]
            area = ",".join(str(round(box[side])) for side in ("x", "y", "width", "height"))
            _run("screencapture", "-x", "-R", area, str(args.shot))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        reason = type(exc).__name__
    if reason:
        print(f"{NOT_SHOWN} {reason}")
        return 1
    page = urlsplit(seen["window"]["url"])
    print(SHOWN, json.dumps({
        "url": f"{page.scheme}://{page.netloc}{page.path}", "title": seen["window"]["title"],
        "shot": str(args.shot or "")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
