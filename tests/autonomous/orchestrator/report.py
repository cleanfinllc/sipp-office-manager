"""Report generation — Phase 3 of the orchestrator.

Produces a structured report summarizing:
- Session metadata
- Components attempted, passed, failed
- Each attempt's verdict, evidence, and remediation
- Aggregate statistics
"""

from __future__ import annotations

from datetime import datetime, timezone
from tests.autonomous.orchestrator.model import Component, SessionContext
from typing import List


def generate_session_report(
    ctx: SessionContext,
    components: List[Component],
) -> dict:
    """Generate a structured session report.

    Returns a dict suitable for JSON serialization or markdown rendering.
    """
    total = len(components)
    attempted = sum(1 for c in components if c.attempt_count > 0)
    passed = sum(1 for c in components if c.passed)
    failed = attempted - passed
    total_attempts = sum(c.attempt_count for c in components)
    total_remediations = sum(
        1 for c in components
        for a in c.attempts
        if a.remediation and a.remediation.applied
    )

    component_reports = []
    for comp in components:
        v = comp.latest_verdict
        attempts = [
            {
                "number": a.number,
                "verdict": {
                    "color": a.verdict.color,
                    "summary": a.verdict.summary,
                    "findings": a.verdict.findings,
                },
                "duration_secs": round(a.duration_secs, 1),
                "remediation": {
                    "applied": a.remediation.applied if a.remediation else False,
                    "patch_summary": a.remediation.patch_summary if a.remediation else "",
                } if a.remediation else None,
            }
            for a in comp.attempts
        ]
        component_reports.append({
            "scenario_id": comp.scenario_id,
            "title": comp.title,
            "risk": comp.risk,
            "tab": comp.tab,
            "verdict": {
                "color": v.color if v else "unknown",
                "summary": v.summary if v else "not attempted",
            } if v else {"color": "unknown", "summary": "not attempted"},
            "attempt_count": comp.attempt_count,
            "attempts": attempts,
        })

    report = {
        "session": {
            "id": ctx.session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "stack": ctx.stack,
            "phases": ctx.phases,
            "remediate": ctx.remediate,
            "promote": ctx.promote,
            "max_loop": ctx.max_loop,
        },
        "summary": {
            "total_components": total,
            "attempted": attempted,
            "passed": passed,
            "failed": failed,
            "success_rate": round(passed / attempted * 100, 1) if attempted > 0 else 0,
            "total_attempts": total_attempts,
            "total_remediations": total_remediations,
        },
        "components": component_reports,
    }

    return report


def render_markdown(report: dict) -> str:
    """Render the session report as markdown."""
    lines = [
        f"# Orchestrator Report — {report['session']['id']}",
        "",
        f"- **Timestamp:** {report['session']['timestamp']}",
        f"- **Stack:** {report['session']['stack']}",
        f"- **Phases:** {', '.join(str(p) for p in report['session']['phases'])}",
        f"- **Remediate:** {report['session']['remediate']}",
        f"- **Promote:** {report['session']['promote']}",
        f"- **Max loop:** {report['session']['max_loop']}",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Components | {report['summary']['total_components']} |",
        f"| Attempted | {report['summary']['attempted']} |",
        f"| Passed | {report['summary']['passed']} |",
        f"| Failed | {report['summary']['failed']} |",
        f"| Success rate | {report['summary']['success_rate']}% |",
        f"| Total attempts | {report['summary']['total_attempts']} |",
        f"| Total remediations | {report['summary']['total_remediations']} |",
        "",
        "## Component Details",
        "",
    ]

    for comp in report["components"]:
        v = comp["verdict"]
        status_icon = {"green": "✅", "yellow": "⚠️", "red": "❌", "unknown": "❓"}
        icon = status_icon.get(v["color"], "❓")
        lines += [
            f"### {icon} {comp['scenario_id']} — {comp['title']}",
            "",
            f"- **Risk:** {comp['risk']}",
            f"- **Tab:** {comp['tab']}",
            f"- **Verdict:** {v['color'].upper()} — {v['summary']}",
            f"- **Attempts:** {comp['attempt_count']}",
            "",
        ]
        for att in comp.get("attempts", []):
            av = att["verdict"]
            lines += [
                f"  **Attempt {att['number']}:** {av['color'].upper()} "
                f"({att['duration_secs']}s)",
            ]
            if av["findings"]:
                for f in av["findings"]:
                    lines.append(f"    - {f.get('type', 'finding')}: {f.get('detail', '')}")
            if att.get("remediation") and att["remediation"]["applied"]:
                lines.append(f"    ✅ Remediation: {att['remediation']['patch_summary']}")

    return "\n".join(lines)