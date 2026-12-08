"""The daily email's Agent block: pending and escalations lead; shadow is a count."""
from __future__ import annotations

from core.om_agent.digest import (
    agent_digest_html,
    agent_digest_lines,
    collect_agent_digest,
)


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=()):
        norm = " ".join(sql.split())
        self.calls.append(norm)
        if "action = 'escalate_to_human'" in norm:
            self.escalation_sql = norm
            return _Cur([{"incident_id": 7, "ae_site_name": "Synthetic",
                          "rationale": "vendor unreachable for 5 days",
                          "status": "shadow"}])
        if "NOT EXISTS" in norm:
            return _Cur([(5,)])
        if "status = 'pending'" in norm:
            return _Cur([(3,)])
        if "status = 'shadow'" in norm:
            return _Cur([(12,)])
        if "status = 'executed'" in norm:
            return _Cur([(2,)])
        raise AssertionError(f"unexpected SQL: {norm}")


def test_digest_counts_and_escalations():
    digest = collect_agent_digest(FakeConn())
    assert digest["pending"] == 3
    assert digest["shadow_24h"] == 12
    assert digest["executed_24h"] == 2
    assert digest["escalations"][0]["incident_id"] == 7

    lines = agent_digest_lines(digest)
    assert "3 pending" in lines[0]
    assert any("ESCALATED (shadow) #7" in line for line in lines)
    assert digest["shadow_unactioned_24h"] == 5
    assert "5 with no human action since" in lines[0]


def test_digest_html_is_escaped_and_names_the_draft_rule():
    html = agent_digest_html({"pending": 1, "executed_24h": 0, "shadow_24h": 4,
                              "escalations": [{"incident_id": 7, "site": "<script>x</script>",
                                               "reason": "a & b"}]})
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "a &amp; b" in html
    assert "never sends vendor email" in html


def test_no_connection_returns_zeroes():
    digest = collect_agent_digest(None)
    assert digest == {"pending": 0, "escalations": [], "shadow_24h": 0,
                      "executed_24h": 0, "shadow_unactioned_24h": 0}


def test_a_shadow_escalation_leads_the_email_in_the_default_configuration():
    """Every action ships in shadow, so an escalation that only counted when
    'pending' or 'executed' left the lead section empty for as long as the agent
    stayed in shadow."""
    conn = FakeConn()
    digest = collect_agent_digest(conn)
    assert "p.status = 'shadow'" in conn.escalation_sql
    assert "i.status <> 'CLOSED'" in conn.escalation_sql
    html = agent_digest_html(digest)
    assert "Needs a human first" in html and "(shadow)" in html
