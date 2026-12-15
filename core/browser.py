"""Non-blocking browser launch for interactive auth flows.

``webbrowser.open()`` is documented as returning immediately, but that is not
true everywhere it matters here:

* **WSL** — it shells out to the Windows browser through ``/init`` interop and
  *waits for that process to exit*. Chrome stays open for the rest of the day,
  so the calling script blocks forever and never reaches its own "paste the
  redirect URL" prompt. The script looks hung mid-OAuth, and the auth code
  expires while the user waits.
* **Headless Linux** — the fallback can be a console browser (lynx/w3m) run in
  the foreground, with the same effect.

Every caller here already prints the URL as a fallback, so launching in a daemon
thread costs nothing and removes the failure mode entirely.
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)


def open_url(url: str, timeout: float = 5.0) -> bool:
    """Try to open `url` in a browser without ever blocking the caller.

    Returns True if the launch appeared to start, False otherwise. Either way
    the caller should print the URL — this is best-effort convenience, never the
    only path to the link.
    """
    result: dict[str, bool] = {}

    def _launch() -> None:
        try:
            import webbrowser
            result["ok"] = webbrowser.open(url)
        except Exception as exc:  # no browser, no DISPLAY, interop disabled...
            log.debug("Browser launch failed: %s", exc)
            result["ok"] = False

    t = threading.Thread(target=_launch, daemon=True)
    t.start()
    # Give it a moment to report back, then move on regardless. The thread is a
    # daemon, so a browser that never exits cannot keep the process alive.
    t.join(timeout=timeout)
    return result.get("ok", False)
