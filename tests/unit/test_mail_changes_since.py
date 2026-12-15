"""``changes_since`` for both providers, with responses shaped like the APIs.

Gmail: ``users.history.list`` pages carrying ``messagesAdded`` and a
``historyId``; a 404 on an expired ``startHistoryId``.
Graph: folder ``delta`` pages chained by ``@odata.nextLink`` and ending in an
``@odata.deltaLink``; 410 on an expired token.

The property under test in every case is the same: an expired cursor is
``reset=True``, NEVER a successful empty result — a stalled mailbox must not
read as a quiet one.
"""
from __future__ import annotations

import json

from core.providers.mail.base import MailChanges


class _Exec:
    def __init__(self, value=None, error=None):
        self._value = value
        self._error = error

    def execute(self):
        if self._error:
            raise self._error
        return self._value


class _History:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            return _Exec(error=page)
        return _Exec(page)


class _Users:
    def __init__(self, profile, history):
        self._profile = profile
        self._history = history

    def getProfile(self, userId="me"):
        return _Exec(self._profile)

    def history(self):
        return self._history


class _GmailService:
    def __init__(self, profile, pages):
        self.history = _History(pages)
        self.users_obj = _Users(profile, self.history)

    def users(self):
        return self.users_obj


class _Http404(Exception):
    def __init__(self):
        super().__init__("404 startHistoryId no longer valid")
        self.resp = type("R", (), {"status": 404})()


def _gmail(pages, history_id="900"):
    from core.providers.mail.gmail_provider import GmailProvider

    svc = _GmailService({"historyId": history_id}, pages)
    return GmailProvider(service=svc), svc


def test_gmail_initialise_returns_no_messages():
    provider, svc = _gmail([])
    changes = provider.changes_since(None)
    assert changes == MailChanges([], "900", reset=False)
    assert svc.history.calls == [], "initialise must not read history"


def test_gmail_pages_to_exhaustion_and_keeps_sent():
    pages = [
        {"history": [{"messagesAdded": [{"message": {"id": "m1"}}]}],
         "historyId": "950", "nextPageToken": "p2"},
        {"history": [{"messagesAdded": [{"message": {"id": "m2"}},
                                        {"message": {"id": "m3"}}]}],
         "historyId": "975"},
    ]
    provider, _ = _gmail(pages)
    changes = provider.changes_since("900")
    assert changes.message_ids == ["m1", "m2", "m3"]
    assert changes.next_cursor == "975"
    assert changes.reset is False


def test_gmail_expired_cursor_is_reset_not_empty():
    provider, _ = _gmail([_Http404()], history_id="1234")
    changes = provider.changes_since("1")
    assert changes.reset is True
    assert changes.message_ids == []
    assert changes.next_cursor == "1234", "reset must carry the CURRENT historyId"


# ── Graph ───────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Http:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        return self.responses[url]


def _graph(responses):
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    http = _Http(responses)
    return MicrosoftProvider(user_id="ops@example.com", access_token="tok",
                             http=http), http


INBOX_START = ("https://graph.microsoft.com/v1.0/users/ops%40example.com"
               "/mailFolders/inbox/messages/delta")
SENT_START = ("https://graph.microsoft.com/v1.0/users/ops%40example.com"
              "/mailFolders/sentitems/messages/delta")
INBOX_DELTA = "https://graph.example/inbox/delta?token=1"
SENT_DELTA = "https://graph.example/sent/delta?token=2"


def test_graph_initialise_walks_once_and_returns_no_messages():
    responses = {
        INBOX_START: _Resp(200, {"value": [{"id": "old-1"}],
                                 "@odata.deltaLink": INBOX_DELTA}),
        SENT_START: _Resp(200, {"value": [{"id": "old-2"}],
                                "@odata.deltaLink": SENT_DELTA}),
    }
    provider, http = _graph(responses)
    changes = provider.changes_since(None)

    assert changes.message_ids == [], "initialise must not replay the whole box"
    assert changes.reset is False
    state = json.loads(changes.next_cursor)
    assert state == {"inbox": INBOX_DELTA, "sentitems": SENT_DELTA}
    assert http.calls == [INBOX_START, SENT_START]


def test_graph_delta_pages_are_followed():
    page2 = "https://graph.example/inbox/page2"
    responses = {
        INBOX_DELTA: _Resp(200, {"value": [{"id": "m1"}],
                                 "@odata.nextLink": page2}),
        page2: _Resp(200, {"value": [{"id": "m2"}],
                           "@odata.deltaLink": INBOX_DELTA}),
        SENT_DELTA: _Resp(200, {"value": [{"id": "sent-1"}],
                                "@odata.deltaLink": SENT_DELTA}),
    }
    provider, _ = _graph(responses)
    changes = provider.changes_since(json.dumps(
        {"inbox": INBOX_DELTA, "sentitems": SENT_DELTA}))

    assert changes.message_ids == ["m1", "m2", "sent-1"]
    assert changes.reset is False


def test_graph_expired_delta_token_is_reset_not_empty():
    responses = {
        INBOX_DELTA: _Resp(410, {}),
        INBOX_START: _Resp(200, {"value": [{"id": "now-1"}],
                                 "@odata.deltaLink": INBOX_DELTA}),
        SENT_DELTA: _Resp(200, {"value": [{"id": "sent-1"}],
                                "@odata.deltaLink": SENT_DELTA}),
    }
    provider, _ = _graph(responses)
    changes = provider.changes_since(json.dumps(
        {"inbox": INBOX_DELTA, "sentitems": SENT_DELTA}))

    assert changes.reset is True, "410 must not read as 'nothing new'"
    # The expired folder is re-baselined (no backlog replay); the OTHER
    # folder's incremental ids are still returned — dropping them would lose
    # mail, and the caller's rescan is idempotent anyway.
    assert "now-1" not in changes.message_ids, "a re-baseline is not a backlog"
    assert changes.message_ids == ["sent-1"]


def test_graph_without_a_mailbox_raises_loudly():
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    provider = MicrosoftProvider(access_token="tok")
    try:
        provider.changes_since(None)
    except RuntimeError as exc:
        assert "resolved mailbox" in str(exc)
    else:
        raise AssertionError("changes_since must refuse /me for an app-only token")



class _Http500WithDigits(Exception):
    def __init__(self):
        super().__init__("backend error while reading startHistoryId 4041234")
        self.resp = type("R", (), {"status": 500})()


def test_gmail_a_500_whose_text_contains_404_is_not_a_reset():
    import pytest
    provider, _ = _gmail([_Http500WithDigits()], history_id="1234")
    with pytest.raises(_Http500WithDigits):
        provider.changes_since("4041234")
