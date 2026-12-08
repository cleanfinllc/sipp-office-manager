"""SunWest automated login: the Login button must be clicked once it is
ENABLED, through a Playwright locator, never by a raw JS click fired right
after the fill. Probe 2026-10-20 (logs/sunwest-login-probe): the same
credentials reach the dashboard when the click waits for the Angular form's
validators; the immediate JS click hit the disabled button, did nothing, and
the run fell into manual mode every time.
"""
from __future__ import annotations

import re

import pytest


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_login_click")


class _Btn:
    def __init__(self, page, step):
        self.page, self.step = page, step

    @property
    def first(self):
        return self

    def wait_for(self, state=None, timeout=None):
        return None

    def element_handle(self):
        return ("btn", self.step)

    def click(self, timeout=None):
        assert self.page.enabled, "clicked while still disabled"
        self.page.events.append(("click", self.step))
        self.page.step += 1


class _Pwd:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def fill(self, value):
        self.page.events.append(("fill-password", len(value)))
        self.page.enabled = False      # Angular: disabled until validators run


class _LoginPage:
    def __init__(self):
        self.events, self.step, self.enabled = [], 1, True

    def wait_for_selector(self, sel, state=None, timeout=None):
        self.events.append(("wait", sel, state))

    def evaluate(self, js, arg=None):
        if "company_id" in js:
            self.events.append(("fill-step1", arg["company_id"], arg["user_id"]))
            return None
        raise AssertionError("JS click fallback must not be used on the happy path")

    def get_by_role(self, role, name=None):
        assert role == "button" and isinstance(name, re.Pattern) and name.search("Login")
        return _Btn(self, self.step)

    def wait_for_function(self, js, arg=None, timeout=None):
        self.enabled = True            # the validators have run
        return True

    def wait_for_timeout(self, ms):
        return None

    def locator(self, sel):
        assert sel == 'input[type="password"]'
        return _Pwd(self)


def test_login_clicks_through_an_enabled_locator_on_both_steps(ds, monkeypatch):
    page = _LoginPage()
    # Whether the PIN page then MOVED is bank_otp.confirm_password_submitted's
    # job, driven in Chromium by tests/e2e/test_bank_email_otp_browser.py; here
    # it only has to be asked, after the second click.
    monkeypatch.setattr(ds.bank_otp, "confirm_password_submitted",
                        lambda p, logged_in: p.events.append(("confirm",)) or True)
    assert ds._sw_auto_login(page, {"company_id": "C", "user_id": "U", "password": "p" * 16}) is True
    kinds = [e[0] for e in page.events]
    assert kinds == ["wait", "fill-step1", "click", "wait", "fill-password", "click",
                     "confirm"], page.events
    assert ("click", 1) in page.events and ("click", 2) in page.events
    assert page.events[3] == ("wait", 'input[type="password"]', "visible")


def test_login_timeout_leaves_evidence():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
           / "download-statements.py").read_text(encoding="utf-8")
    i = src.index("Auto-login timed out")
    assert '_capture_failure(page, "sunwest-login")' in src[i:i + 300]
