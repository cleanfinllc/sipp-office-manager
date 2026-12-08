"""The daily O&M email's Agent section — one short block.

Pending proposals and ``escalate_to_human`` items LEAD: those are the things a
person must act on. An escalation counts in SHADOW mode too (the shipped
default): "this needs a human" is advice, and holding it back until someone
raises autonomy would leave the lead section empty for as long as the agent is
in shadow. Other shadow proposals are counted, not listed; the console's
"Shadow log" tab lists them next to what actually happened.
"""
from __future__ import annotations

import html


def collect_agent_digest(conn) -> dict:
    """Counts and the leading items, in one read."""
    if conn is None:
        return {"pending": 0, "escalations": [], "shadow_24h": 0,
                "executed_24h": 0, "shadow_unactioned_24h": 0}

    def _one(sql, params=()):
        row = conn.execute(sql, params).fetchone()
        return (row[0] if row else 0) or 0

    escalations = [
        {"incident_id": r["incident_id"], "site": r["ae_site_name"],
         "reason": (r["rationale"] or "")[:200], "status": r["status"]}
        for r in conn.execute(
            "SELECT p.incident_id, i.ae_site_name, p.rationale, p.status "
            "  FROM agent_proposals p JOIN incident_tracker i "
            "    ON i.incident_id = p.incident_id "
            " WHERE p.action = 'escalate_to_human' "
            "   AND i.status <> 'CLOSED' "
            "   AND (p.status IN ('pending', 'executed') "
            "        OR (p.status = 'shadow' "
            "            AND p.created_at >= NOW() - INTERVAL '24 hours')) "
            " ORDER BY p.created_at DESC LIMIT 10").fetchall()
    ]
    return {
        "pending": _one("SELECT count(*) FROM agent_proposals WHERE status = 'pending'"),
        "escalations": escalations,
        "shadow_24h": _one(
            "SELECT count(*) FROM agent_proposals WHERE status = 'shadow' "
            "AND created_at >= NOW() - INTERVAL '24 hours'"),
        "executed_24h": _one(
            "SELECT count(*) FROM agent_proposals WHERE status = 'executed' "
            "AND executed_at >= NOW() - INTERVAL '24 hours'"),
        # Shadow-vs-actual: the agent would have acted and nobody did. The one
        # number that says whether raising autonomy would have changed anything.
        "shadow_unactioned_24h": _one(
            "SELECT count(*) FROM agent_proposals p "
            " WHERE p.status = 'shadow' AND p.action <> 'no_action' "
            "   AND p.created_at >= NOW() - INTERVAL '24 hours' "
            "   AND NOT EXISTS (SELECT 1 FROM dispatch_log d "
            "                    WHERE d.incident_id = p.incident_id "
            "                      AND d.sent_at >= p.created_at)"),
    }


def agent_digest_lines(digest: dict) -> list[str]:
    lines = [
        f"Agent: {digest.get('pending', 0)} pending proposal(s), "
        f"{digest.get('executed_24h', 0)} executed in 24h, "
        f"{digest.get('shadow_24h', 0)} shadow proposal(s) in 24h "
        f"({digest.get('shadow_unactioned_24h', 0)} with no human action since)."
    ]
    for item in digest.get("escalations") or []:
        tag = " (shadow)" if item.get("status") == "shadow" else ""
        lines.append(f"  ESCALATED{tag} #{item['incident_id']} {item['site']}: "
                     f"{item['reason']}")
    return lines


def agent_digest_html(digest: dict) -> str:
    if not digest:
        return ""
    esc = digest.get("escalations") or []
    rows = "".join(
        f"<li><strong>#{html.escape(str(e['incident_id']))} "
        f"{html.escape(str(e['site'] or ''))}</strong> — "
        f"{html.escape(str(e['reason'] or ''))}"
        f"{' <em>(shadow)</em>' if e.get('status') == 'shadow' else ''}</li>"
        for e in esc
    )
    return (
        "<h3 style='margin-top:18px'>Agent</h3>"
        f"<p>{digest.get('pending', 0)} pending proposal(s) · "
        f"{digest.get('executed_24h', 0)} executed in the last 24h · "
        f"{digest.get('shadow_24h', 0)} shadow proposal(s) in the last 24h, "
        f"{digest.get('shadow_unactioned_24h', 0)} of them with no human action "
        "since.</p>"
        + (f"<p><strong>Needs a human first:</strong></p><ul>{rows}</ul>" if rows else "")
        + "<p style='color:#64748b;font-size:12px'>The agent never sends vendor "
          "email; every vendor message is a draft a person sends.</p>"
    )
