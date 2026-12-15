"""Playwright browser integration for the orchestrator (Phase 2).

Uses ``playwright.sync_api`` (already a runtime dep, used by
``tests/capabilities.py::autonomous_regressions_reason()``) so the
orchestrator can drive the dashboard GUI directly.

The prompt specifies: "Only the Python API gives Phase 2 what it needs:
``page.on(\"pageerror\")`` for uncaught promise rejections, ``page.on(\"response\")``
for 5xx."
"""

from __future__ import annotations

import structlog
from typing import Any, Optional

logger = structlog.get_logger(__name__)


class OrchestratorBrowser:
    """Managed Playwright browser session for the orchestrator.

    Provides:
    - Page lifecycle monitoring (page errors, console errors, 5xx responses)
    - Tab/menu navigation
    - Screenshot capture for evidence
    """

    def __init__(self, headless: bool = True, splash_ms: int = 5000):
        self._headless = headless
        self._splash_ms = splash_ms
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._page_errors: list[str] = []
        self._console_errors: list[str] = []
        self._failed_responses: list[dict] = []
        self._api_responses: list[dict] = []
        self._dashboard_url = ""

    def start(self, token: str, dashboard_url: str) -> None:
        """Launch a browser, authenticate via IAP, and navigate to the dashboard."""
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().__enter__()
        self._browser = self._playwright.chromium.launch(headless=self._headless)
        self._context = self._browser.new_context(
            extra_http_headers={"Authorization": f"Bearer {token}"},
            viewport={"width": 1280, "height": 900},
        )
        self._page = self._context.new_page()
        self._dashboard_url = dashboard_url

        # Wire event listeners
        self._page.on("pageerror", self._on_page_error)
        self._page.on("console", self._on_console)
        self._page.on("response", self._on_response)

        # Navigate to dashboard
        self._goto_dashboard()

    def _goto_dashboard(self) -> None:
        """Load the dashboard and wait for its UI, not for network silence.

        ``wait_until="networkidle"`` requires 500ms with zero connections —
        against a dashboard that background-polls its own APIs that is a race,
        and it lost one on 2026-08-19 (30s goto timeout on a page that was
        fine). DOM-ready plus an explicit wait for the app's own chrome (the
        nav bar, or the login card when the session is unauthenticated) is
        the condition the harness actually depends on. One retry: a Cloud Run
        cold start can legitimately eat the first attempt.
        """
        last_error: Exception | None = None
        for attempt in (1, 2):
            try:
                self._page.goto(self._dashboard_url,
                                wait_until="domcontentloaded", timeout=60000)
                self._page.locator(
                    '.nav-item, button:has-text("Sign in with API Key")'
                ).first.wait_for(state="visible", timeout=30000)
                return
            except Exception as exc:
                last_error = exc
                logger.warning("Dashboard load attempt failed",
                               attempt=attempt, error=str(exc)[:200])
        raise RuntimeError(f"dashboard did not render its UI after 2 loads: "
                           f"{last_error}")

    def refresh_token(self, token: str) -> None:
        """Swap the bearer token on the LIVE context and reload the dashboard.

        The context's extra headers are static: the token minted at start()
        expires after ~1 hour, and on 2026-08-19 a 3.5-hour session spent its
        last 2.6 hours photographing the login page because nothing ever
        replaced the header. Reload after swapping so the SPA re-authenticates
        immediately rather than on whatever call happens to fire next.
        """
        if not self._context or not self._page:
            raise RuntimeError("Browser not started")
        self._context.set_extra_http_headers(
            {"Authorization": f"Bearer {token}"})
        self._goto_dashboard()

    def is_login_page(self) -> bool:
        """Whether the page is showing the login form instead of the dashboard.

        The SPA bounces to the login card when its session dies; every
        screenshot after that moment is 29KB of login form while the verdict
        engine reports "no telemetry correlation". Detecting the state by the
        login card's own controls lets the loop treat auth loss as auth loss.
        """
        if not self._page:
            return False
        try:
            return self._page.locator(
                'button:has-text("Sign in with API Key")'
            ).is_visible(timeout=1000)
        except Exception:
            return False

    def _on_page_error(self, error: Any) -> None:
        msg = str(error)
        self._page_errors.append(msg)
        logger.warning("Browser page error", error=msg)

    def _on_console(self, msg: Any) -> None:
        if msg.type == "error":
            text = msg.text
            self._console_errors.append(text)

    def _on_response(self, response: Any) -> None:
        if response.status >= 500:
            self._failed_responses.append({
                "url": response.url,
                "status": response.status,
                "request_method": response.request.method,
            })
        # Ground truth for telemetry correlation: which API calls did the page
        # ACTUALLY make during this attempt window? A no_correlation finding
        # splits into "the click never fired the request" (a scenario defect)
        # vs "the request happened but Cloud Logging missed it" (a correlator
        # defect) — indistinguishable without this record.
        if "/api/" in response.url:
            self._api_responses.append({
                "url": response.url,
                "status": response.status,
                "request_method": response.request.method,
            })

    def dismiss_splash(self) -> None:
        """Dismiss the splash screen after waiting for splash duration."""
        import time
        time.sleep(self._splash_ms / 1000.0)
        if self._page:
            try:
                dismiss_btn = self._page.locator(".splash-dismiss, .modal-close, button:has-text('Dismiss')")
                if dismiss_btn.is_visible(timeout=2000):
                    dismiss_btn.click()
                    self._page.wait_for_timeout(500)
            except Exception:
                pass  # No splash to dismiss

    def navigate_to_tab(self, data_tab: str) -> bool:
        """Click a nav item by its ``data-tab`` attribute. Returns whether it clicked.

        The dashboard's own JS selects nav items this way
        (``document.querySelector('[data-tab="'+tab+'"]')`` — dashboard.html)
        because they are ``<button class="nav-item" data-tab="...">``, not
        anchor tags — the previous text-based selector
        (``nav a:has-text(...)``) could never match a `<button>` at all, so
        this call silently did nothing on every invocation. Even when it ran,
        no caller passed it a real tab name (see evidence.py), so the browser
        sat on the landing page for all 21 scenarios in a pass — this is the
        fix for both halves of that.
        """
        if not self._page:
            raise RuntimeError("Browser not started")
        try:
            btn = self._page.locator(f'[data-tab="{data_tab}"]')
            if btn.is_visible(timeout=5000):
                btn.click()
                self._page.wait_for_timeout(1000)
                return True
            logger.warning("Tab not visible (RBAC-hidden or unknown data-tab)",
                           data_tab=data_tab)
        except Exception as exc:
            logger.warning("Tab navigation failed", data_tab=data_tab, error=str(exc))
        return False

    def reload_dashboard(self) -> None:
        """Fresh page load + splash dismissal — one attempt's clean slate.

        Reloading per attempt does two load-bearing things: load-time
        telemetry paths (/api/stats, /api/auth/me, / itself) fire AFTER the
        attempt's marker so they can correlate at all, and one scenario's
        sub-tab clicks cannot leak page state into the next scenario.
        """
        self._goto_dashboard()
        self.dismiss_splash()

    def perform_actions(self, actions: list[dict]) -> list[dict]:
        """Execute a scenario's declared interaction steps, in order.

        Verbs (one key per action dict):
          click:        selector to click
          fill:         {selector, value} — type into an input
          select_first: selector of a <select>; choose its first real option
          wait:         selector to wait visible
          wait_ms:      milliseconds to pause (SPA render settle)

        A failed step is RECORDED and stops the remaining steps (they assume
        its state), but never raises: the scenario's verdict should show
        "step 3 failed", not the harness crashing out of the attempt. The
        result list is evidence, same standing as the screenshot.
        """
        results: list[dict] = []
        if not self._page:
            return [{"action": "start", "ok": False, "error": "browser not started"}]
        for action in actions or []:
            desc = {k: v for k, v in action.items()}
            try:
                if "click" in action:
                    self._page.locator(action["click"]).first.click(timeout=10000)
                    self._page.wait_for_timeout(700)
                elif "fill" in action:
                    spec = action["fill"]
                    self._page.locator(spec["selector"]).first.fill(
                        str(spec.get("value", "")), timeout=10000)
                elif "select_first" in action:
                    sel = self._page.locator(action["select_first"]).first
                    # Options arrive asynchronously (the sizing panel fills
                    # #bess-site from its own fetch) — a one-shot read raced
                    # that fetch and lost on all 3 attempts in run 4. Poll.
                    values: list = []
                    for _ in range(20):
                        values = sel.evaluate(
                            "el => Array.from(el.options)"
                            ".map(o => o.value).filter(v => v)")
                        if values:
                            break
                        self._page.wait_for_timeout(500)
                    if not values:
                        raise RuntimeError("select has no options after 10s")
                    sel.select_option(values[0])
                elif "wait" in action:
                    self._page.locator(action["wait"]).first.wait_for(
                        state="visible", timeout=15000)
                elif "wait_ms" in action:
                    self._page.wait_for_timeout(int(action["wait_ms"]))
                else:
                    raise ValueError(f"unknown action verb: {sorted(action)}")
                results.append({"action": desc, "ok": True})
            except Exception as exc:
                results.append({"action": desc, "ok": False,
                                "error": str(exc)[:200]})
                logger.warning("Scenario action failed", action=desc,
                               error=str(exc)[:200])
                break
        return results

    def screenshot(self, path: str) -> Optional[str]:
        """Take a screenshot to the given path. Returns the path or None."""
        if not self._page:
            return None
        try:
            self._page.screenshot(path=path, full_page=True)
            return path
        except Exception as exc:
            logger.warning("Screenshot failed", error=str(exc))
            return None

    @property
    def page_errors(self) -> list[str]:
        return list(self._page_errors)

    @property
    def console_errors(self) -> list[str]:
        return list(self._console_errors)

    @property
    def failed_responses(self) -> list[dict]:
        return list(self._failed_responses)

    @property
    def api_responses(self) -> list[dict]:
        return list(self._api_responses)

    def clear_errors(self) -> None:
        self._page_errors.clear()
        self._console_errors.clear()
        self._failed_responses.clear()
        self._api_responses.clear()

    def close(self) -> None:
        """Close the browser and release resources."""
        try:
            if self._page:
                self._page.close()
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
            if self._playwright:
                # sync_playwright().__enter__() hands back a Playwright object,
                # which has stop(), not __exit__ — calling __exit__ raised on
                # every session close (measured 2026-08-19).
                self._playwright.stop()
        except Exception as exc:
            logger.warning("Browser close error", error=str(exc))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()