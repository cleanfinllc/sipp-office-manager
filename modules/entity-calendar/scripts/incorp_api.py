"""InCorp EMS backend API client — no browser required.

The entity-calendar agent used to drive Playwright: open incorp.com, click
``.topbar-login``, fill the form, click the "Calendar" rail nav, and intercept
the XHR the React app fired. Every one of those steps was a selector that the
vendor could rename, and three of them did break — run #892 succeeded, then
#959 and #1004 died on the nav click, and by 2026-08-04 the marketing homepage
had been rebuilt in Tailwind with no ``.topbar-login`` at all, so the very first
click timed out.

None of it was necessary. EMS is a plain JSON API behind a cookie session:

    POST /ems/auth            {"username": ..., "password": ...}
                              -> sets the .AspNetCore.Cookies session cookie
    GET  /ems/profile         -> {"accountId": ..., ...}
    POST /api/calendar/page   {...filters...} -> {"total": N, "calendarItems": [...]}

Two non-obvious details, both load-bearing:

1. **``ems-account-id`` header.** Endpoints under ``/api/`` (unlike ``/ems/``)
   reject a request that carries only the session cookie — HTTP 500 with
   ``{"message": "Access restricted."}``, which reads like a server fault rather
   than a missing header. The value is ``accountId`` from ``/ems/profile``.

2. **Responses are double-encoded JSON.** ``/ems/profile`` and
   ``/api/calendar/page`` return a JSON *string* containing JSON, so
   ``resp.json()`` yields ``str``. ``_unwrap`` decodes until it stops being one.

There is no CSRF or anti-forgery token on these endpoints, which is what makes
the browser unnecessary.
"""

from __future__ import annotations

import json
from typing import Any

import requests

BASE = "https://ems.incorp.com"
AUTH_COOKIE = ".AspNetCore.Cookies"

# One call returns everything: 98 items (including completed) come back well
# under this. `pageNumber` does work, but the server's sort is not stable across
# pages — paging by 8 returned an item on the boundary of both page 0 and page 1
# — so a paging loop can silently duplicate and drop rows. A single large call
# has no boundaries. Paging stays only as a fallback if the server ever caps
# pageSize, and it de-duplicates by item id.
MAX_PAGE_SIZE = 2000

DEFAULT_TIMEOUT = 60


class IncorpError(RuntimeError):
    """EMS rejected a request, or answered with something we can't trust."""


def _unwrap(resp: requests.Response) -> Any:
    """Decode a possibly double-encoded JSON body."""
    try:
        data = resp.json()
    except ValueError as exc:
        raise IncorpError(
            f"{resp.request.method} {resp.url} returned non-JSON "
            f"(HTTP {resp.status_code}): {resp.text[:200]}"
        ) from exc
    # Guard against a pathological chain rather than looping forever.
    for _ in range(4):
        if not isinstance(data, str):
            return data
        try:
            data = json.loads(data)
        except ValueError:
            return data
    return data


class IncorpClient:
    """Authenticated session against the EMS backend."""

    def __init__(self, timeout: int = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self.account_id: int | None = None
        self._s = requests.Session()
        self._s.headers.update({
            # EMS serves a different (JS-only) response to an unrecognised agent.
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": f"{BASE}/",
        })

    # ── auth ────────────────────────────────────────────────────────────────

    def login(self, username: str, password: str) -> None:
        """Authenticate and prime the account-id header.

        Verifies the session two ways — the auth cookie must be set *and*
        ``/ems/profile`` must return an ``accountId``. A wrong password must
        raise here; if it were allowed through, the calendar call would come
        back empty and the agent would report "0 events" as a clean run.
        """
        resp = self._s.post(
            f"{BASE}/ems/auth",
            json={"username": username, "password": password},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise IncorpError(
                f"login failed: HTTP {resp.status_code} {resp.text[:200]}"
            )
        if AUTH_COOKIE not in self._s.cookies.get_dict():
            raise IncorpError(
                f"login returned HTTP 200 but set no {AUTH_COOKIE} cookie — "
                "credentials are probably wrong."
            )

        profile = self.profile()
        account_id = profile.get("accountId")
        if not account_id:
            raise IncorpError(f"/ems/profile carried no accountId: {profile}")

        self.account_id = int(account_id)
        # Required by every /api/ endpoint — see the module docstring.
        self._s.headers["ems-account-id"] = str(self.account_id)

    def profile(self) -> dict:
        resp = self._s.get(f"{BASE}/ems/profile", timeout=self.timeout)
        data = _unwrap(resp)
        if not isinstance(data, dict):
            raise IncorpError(f"/ems/profile returned {type(data).__name__}: {data!r:.200}")
        return data

    # ── calendar ────────────────────────────────────────────────────────────

    def _calendar_page(self, *, include_completed: bool, page_number: int,
                       page_size: int) -> dict:
        body = {
            "entityName": "",
            "entityId": 0,
            "accountId": 0,
            "startDueMonth": "",
            "endDueMonth": "",
            "includeCompleted": include_completed,
            "pageNumber": page_number,
            "pageSize": page_size,
            "jurisdictionId": 0,
        }
        resp = self._s.post(f"{BASE}/api/calendar/page", json=body,
                            timeout=self.timeout)
        data = _unwrap(resp)
        if resp.status_code != 200 or not isinstance(data, dict):
            hint = ""
            if isinstance(data, dict) and "restricted" in str(data.get("message", "")).lower():
                hint = "  (missing or stale ems-account-id header — call login() first)"
            raise IncorpError(
                f"/api/calendar/page HTTP {resp.status_code}: {str(data)[:200]}{hint}"
            )
        return data

    def calendar_items(self, include_completed: bool = False) -> list[dict]:
        """Every calendar item, or raise.

        The count is checked against the server's own ``total``. The previous
        scraper took whatever single page the React app happened to request and
        called the shortfall "by design" — that quietly dropped 8 of 33 events,
        including four annual-report deadlines. A short read is an error here,
        never a silent truncation.
        """
        data = self._calendar_page(include_completed=include_completed,
                                   page_number=0, page_size=MAX_PAGE_SIZE)
        # A missing total used to pass as 0 of 0 — "an empty calendar" — and
        # skipped reconciliation entirely. The server always sends it.
        if data.get("total") is None:
            raise IncorpError(
                "calendar response carries no 'total' — cannot reconcile the "
                f"item count (keys: {sorted(data)}); refusing to treat it as empty."
            )
        total = int(data["total"])
        items = list(data.get("calendarItems") or [])

        # Fallback: only if the server ever starts capping pageSize.
        if len(items) < total:
            by_id = {it.get("id"): it for it in items if isinstance(it, dict)}
            page_size = max(len(items), 1)
            for page_number in range(1, (total // page_size) + 3):
                page = self._calendar_page(include_completed=include_completed,
                                           page_number=page_number,
                                           page_size=page_size)
                fresh = [it for it in (page.get("calendarItems") or [])
                         if isinstance(it, dict)]
                if not fresh:
                    break
                by_id.update({it.get("id"): it for it in fresh})
                if len(by_id) >= total:
                    break
            items = list(by_id.values())

        if len(items) < total:
            raise IncorpError(
                f"calendar returned {len(items)} of {total} items — refusing to "
                "report a partial calendar as a complete one."
            )
        return items
