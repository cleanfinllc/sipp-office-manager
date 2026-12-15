"""
SOC2 Type 2 / ISO 27001 compliance testing framework.

Each check produces a ComplianceResult stored in the session-scoped
ResultsCollector. At the end of the session conftest writes results.json
and the HTML report.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import List

ROOT = Path(__file__).parent.parent.parent


# ── Status ────────────────────────────────────────────────────────────────────

class Status(str, Enum):
    PASS    = "PASS"
    FAIL    = "FAIL"
    PARTIAL = "PARTIAL"
    MANUAL  = "MANUAL"   # requires human verification


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class ComplianceResult:
    control_id:     str
    framework:      str   # "SOC2" | "ISO27001"
    category:       str
    title:          str
    status:         Status
    evidence:       str
    recommendation: str  = ""
    severity:       str  = "medium"   # low | medium | high | critical
    test_fn:        str  = ""


# ── Collector (session-scoped singleton) ─────────────────────────────────────

class ResultsCollector:
    def __init__(self):
        self._results: List[ComplianceResult] = []

    def add(self, result: ComplianceResult) -> None:
        self._results.append(result)

    @property
    def results(self) -> List[ComplianceResult]:
        return list(self._results)

    def by_framework(self, fw: str) -> List[ComplianceResult]:
        return [r for r in self._results if r.framework == fw]

    def counts(self) -> dict:
        d = {s.value: 0 for s in Status}
        for r in self._results:
            d[r.status.value] += 1
        return d

    def score(self) -> float:
        total = len(self._results)
        if not total:
            return 0.0
        weights = {Status.PASS: 1.0, Status.PARTIAL: 0.5,
                   Status.FAIL: 0.0, Status.MANUAL: 0.5}
        return sum(weights[r.status] for r in self._results) / total * 100

    def save_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "score": round(self.score(), 1),
            "counts": self.counts(),
            "results": [asdict(r) for r in self._results],
        }
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ── Source-search helpers ─────────────────────────────────────────────────────

def grep(pattern: str, path: Path, flags: int = re.IGNORECASE) -> List[tuple[int, str]]:
    """Return [(lineno, line), ...] of all matches.

    ``path`` may be a single file or a directory; a directory is scanned
    recursively over ``**/*.py`` (so a control satisfied across several modules
    — e.g. routes split from dashboard/app.py into dashboard/blueprints/ — is
    still detected). Line numbers are per-file; callers use them only for
    evidence strings, so aggregating across files is safe.
    """
    if not path.exists():
        return []
    files = sorted(path.glob("**/*.py")) if path.is_dir() else [path]
    results = []
    for fpath in files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
            for i, line in enumerate(text.splitlines(), 1):
                if re.search(pattern, line, flags):
                    results.append((i, line.strip()))
        except Exception:
            pass
    return results


def grep_dir(pattern: str, directory: Path, glob: str = "**/*.py",
             flags: int = re.IGNORECASE) -> List[tuple[Path, int, str]]:
    """Return [(file, lineno, line), ...] across a directory tree."""
    results = []
    if not directory.exists():
        return results
    for fpath in directory.glob(glob):
        for lineno, line in grep(pattern, fpath, flags):
            results.append((fpath, lineno, line))
    return results


def file_contains(pattern: str, path: Path, flags: int = re.IGNORECASE) -> bool:
    return bool(grep(pattern, path, flags))


def read_file(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="ignore")


# ── Report generator ─────────────────────────────────────────────────────────

_STATUS_COLOR = {
    "PASS":    "#16a34a",
    "FAIL":    "#dc2626",
    "PARTIAL": "#d97706",
    "MANUAL":  "#2563eb",
}

_STATUS_BG = {
    "PASS":    "#dcfce7",
    "FAIL":    "#fee2e2",
    "PARTIAL": "#fef3c7",
    "MANUAL":  "#dbeafe",
}

_SEVERITY_COLOR = {
    "critical": "#7f1d1d",
    "high":     "#dc2626",
    "medium":   "#d97706",
    "low":      "#16a34a",
}


def _badge(status: str) -> str:
    c = _STATUS_COLOR.get(status, "#6b7280")
    bg = _STATUS_BG.get(status, "#f3f4f6")
    return (f'<span style="background:{bg};color:{c};padding:2px 10px;'
            f'border-radius:12px;font-weight:700;font-size:12px">{status}</span>')


def _sev_badge(sev: str) -> str:
    c = _SEVERITY_COLOR.get(sev, "#6b7280")
    return (f'<span style="color:{c};font-weight:600;font-size:11px;'
            f'text-transform:uppercase">{sev}</span>')


def generate_html_report(collector: ResultsCollector, path: Path,
                         system_name: str = "SIPP Office Manager",
                         period_start: str = "2025-06-07",
                         period_end: str = "2026-06-07") -> None:
    counts = collector.counts()
    score  = collector.score()
    total  = sum(counts.values())
    now    = datetime.now(timezone.utc).strftime("%B %d, %Y %H:%M UTC")

    # Score color
    if score >= 80:
        score_color = "#16a34a"
    elif score >= 60:
        score_color = "#d97706"
    else:
        score_color = "#dc2626"

    # Group results by framework then category
    frameworks = {}
    for r in collector.results:
        fw = r.framework
        cat = r.category
        frameworks.setdefault(fw, {}).setdefault(cat, []).append(r)

    def _rows_html(results: List[ComplianceResult]) -> str:
        rows = []
        for r in results:
            rec_html = (f'<div style="margin-top:4px;font-size:11px;color:#92400e;'
                        f'background:#fef3c7;padding:4px 8px;border-radius:4px">'
                        f'<b>Recommendation:</b> {r.recommendation}</div>'
                        if r.recommendation else "")
            rows.append(f"""
            <tr style="border-bottom:1px solid #e5e7eb">
              <td style="padding:10px 8px;font-family:monospace;font-size:12px;
                         color:#374151;white-space:nowrap">{r.control_id}</td>
              <td style="padding:10px 8px;font-weight:500;color:#111827">{r.title}</td>
              <td style="padding:10px 8px;text-align:center">{_badge(r.status.value if isinstance(r.status, Status) else r.status)}</td>
              <td style="padding:10px 8px;text-align:center">{_sev_badge(r.severity)}</td>
              <td style="padding:10px 8px;font-size:12px;color:#4b5563">
                {r.evidence}{rec_html}
              </td>
            </tr>""")
        return "".join(rows)

    fw_sections = []
    fw_display = {"SOC2": "SOC 2 Type 2 — Trust Services Criteria",
                  "ISO27001": "ISO/IEC 27001:2022 — Annex A Controls"}
    for fw, cats in frameworks.items():
        cat_html = []
        for cat, results in cats.items():
            cat_html.append(f"""
            <h3 style="margin:24px 0 8px;color:#1e3a5f;font-size:14px;
                       font-weight:700;text-transform:uppercase;letter-spacing:0.5px;
                       border-left:4px solid #3b82f6;padding-left:10px">{cat}</h3>
            <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:8px">
              <thead>
                <tr style="background:#f8fafc;border-bottom:2px solid #e5e7eb">
                  <th style="padding:8px;text-align:left;color:#6b7280;font-size:11px;text-transform:uppercase">Control ID</th>
                  <th style="padding:8px;text-align:left;color:#6b7280;font-size:11px;text-transform:uppercase">Control Title</th>
                  <th style="padding:8px;text-align:center;color:#6b7280;font-size:11px;text-transform:uppercase">Status</th>
                  <th style="padding:8px;text-align:center;color:#6b7280;font-size:11px;text-transform:uppercase">Severity</th>
                  <th style="padding:8px;text-align:left;color:#6b7280;font-size:11px;text-transform:uppercase">Evidence / Finding</th>
                </tr>
              </thead>
              <tbody>
                {_rows_html(results)}
              </tbody>
            </table>""")

        fw_label = fw_display.get(fw, fw)
        fw_pass  = sum(1 for r in collector.by_framework(fw) if r.status == Status.PASS)
        fw_total = len(collector.by_framework(fw))
        fw_pct   = round(fw_pass / fw_total * 100) if fw_total else 0

        fw_sections.append(f"""
        <div style="background:white;border:1px solid #e5e7eb;border-radius:8px;
                    padding:24px;margin-bottom:24px">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px">
            <h2 style="margin:0;color:#1e3a5f;font-size:18px;font-weight:700">{fw_label}</h2>
            <div style="font-size:13px;color:#6b7280">{fw_pass}/{fw_total} controls passing
              <span style="font-weight:700;color:{score_color};margin-left:8px">{fw_pct}%</span>
            </div>
          </div>
          {"".join(cat_html)}
        </div>""")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SOC 2 Type 2 / ISO 27001 Compliance Report — {system_name}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background:#f1f5f9;margin:0;padding:32px;color:#1f2937 }}
  @media print {{
    body {{ background:white;padding:16px }}
    .no-print {{ display:none }}
  }}
</style>
</head>
<body>

<!-- Cover Page -->
<div style="background:linear-gradient(135deg,#1e3a5f 0%,#2563eb 100%);
            color:white;padding:48px;border-radius:12px;margin-bottom:32px;
            text-align:center">
  <div style="font-size:12px;text-transform:uppercase;letter-spacing:2px;
              opacity:0.7;margin-bottom:8px">Independent Compliance Assessment</div>
  <h1 style="margin:0 0 8px;font-size:32px;font-weight:800">
    SOC 2 Type 2 / ISO 27001 Report
  </h1>
  <div style="font-size:20px;opacity:0.9;margin-bottom:24px">{system_name}</div>
  <div style="display:inline-block;background:rgba(255,255,255,0.15);
              padding:8px 24px;border-radius:8px;font-size:14px">
    Assessment Period: {period_start} → {period_end} &nbsp;|&nbsp; Report Date: {now}
  </div>
</div>

<!-- Executive Summary -->
<div style="background:white;border:1px solid #e5e7eb;border-radius:8px;
            padding:32px;margin-bottom:24px">
  <h2 style="margin:0 0 24px;color:#1e3a5f">Executive Summary</h2>
  <div style="display:flex;gap:24px;flex-wrap:wrap;margin-bottom:24px">
    <div style="flex:1;min-width:140px;background:#f8fafc;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:42px;font-weight:800;color:{score_color}">{score:.0f}%</div>
      <div style="font-size:13px;color:#6b7280;margin-top:4px">Overall Score</div>
    </div>
    <div style="flex:1;min-width:100px;background:#dcfce7;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:36px;font-weight:800;color:#16a34a">{counts["PASS"]}</div>
      <div style="font-size:13px;color:#166534;margin-top:4px">Passing</div>
    </div>
    <div style="flex:1;min-width:100px;background:#fee2e2;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:36px;font-weight:800;color:#dc2626">{counts["FAIL"]}</div>
      <div style="font-size:13px;color:#991b1b;margin-top:4px">Failing</div>
    </div>
    <div style="flex:1;min-width:100px;background:#fef3c7;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:36px;font-weight:800;color:#d97706">{counts["PARTIAL"]}</div>
      <div style="font-size:13px;color:#92400e;margin-top:4px">Partial</div>
    </div>
    <div style="flex:1;min-width:100px;background:#dbeafe;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:36px;font-weight:800;color:#2563eb">{counts["MANUAL"]}</div>
      <div style="font-size:13px;color:#1e40af;margin-top:4px">Manual Review</div>
    </div>
    <div style="flex:1;min-width:100px;background:#f3f4f6;border-radius:8px;
                padding:20px;text-align:center">
      <div style="font-size:36px;font-weight:800;color:#374151">{total}</div>
      <div style="font-size:13px;color:#6b7280;margin-top:4px">Total Controls</div>
    </div>
  </div>

  <div style="background:#f0f9ff;border:1px solid #bae6fd;border-radius:6px;
              padding:16px;margin-bottom:16px">
    <b>System Under Assessment:</b> {system_name} — Gemini-powered solar asset management orchestrator.<br>
    <b>Assessment Method:</b> Automated static analysis of source code, configuration files,
    infrastructure declarations, and schema definitions. Controls marked MANUAL require
    human verification of operational procedures.<br>
    <b>Frameworks:</b> AICPA SOC 2 Trust Services Criteria (2017 + 2022 updates);
    ISO/IEC 27001:2022 Annex A Controls.
  </div>

  <table style="width:100%;border-collapse:collapse;font-size:13px">
    <tr style="background:#f8fafc">
      <th style="padding:10px;text-align:left;border:1px solid #e5e7eb">Framework</th>
      <th style="padding:10px;text-align:center;border:1px solid #e5e7eb">Controls Assessed</th>
      <th style="padding:10px;text-align:center;border:1px solid #e5e7eb">Passing</th>
      <th style="padding:10px;text-align:center;border:1px solid #e5e7eb">Score</th>
      <th style="padding:10px;text-align:left;border:1px solid #e5e7eb">Key Strengths</th>
      <th style="padding:10px;text-align:left;border:1px solid #e5e7eb">Key Gaps</th>
    </tr>
    {_exec_summary_rows(collector, fw_display, score_color)}
  </table>
</div>

<!-- Detailed Findings -->
{"".join(fw_sections)}

<!-- Auditor Statement -->
<div style="background:white;border:2px solid #1e3a5f;border-radius:8px;
            padding:32px;margin-top:32px">
  <h2 style="margin:0 0 16px;color:#1e3a5f">Auditor Statement</h2>
  <p style="color:#4b5563;font-size:14px;line-height:1.7">
    This report was generated by an automated compliance testing framework that performed
    static analysis of the {system_name} codebase, configuration files, and infrastructure
    declarations. Controls are assessed against the AICPA Trust Services Criteria (SOC 2 Type 2)
    and ISO/IEC 27001:2022 Annex A.
  </p>
  <p style="color:#4b5563;font-size:14px;line-height:1.7">
    Controls marked <strong>MANUAL</strong> require supplementary evidence from operational
    procedures, personnel interviews, or runtime testing and are not fully assessed by
    automated analysis alone. Findings marked <strong>PARTIAL</strong> indicate controls
    that are partially implemented and require remediation before a full attestation.
  </p>
  <p style="color:#4b5563;font-size:14px;line-height:1.7">
    This automated assessment does not constitute a formal SOC 2 attestation or ISO 27001
    certification. Formal certification requires engagement with an accredited third-party auditor.
  </p>
  <div style="margin-top:24px;padding-top:16px;border-top:1px solid #e5e7eb;
              font-size:12px;color:#9ca3af">
    Report generated: {now}<br>
    System: {system_name}<br>
    Assessment tool: sipp-office-manager/tests/compliance<br>
    Total controls assessed: {total}
  </div>
</div>

</body>
</html>"""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")


def _exec_summary_rows(collector: ResultsCollector, fw_display: dict,
                       score_color: str) -> str:
    _FW_STRENGTHS = {
        "SOC2":     "Layered auth, RBAC, security headers, parameterized SQL, audit logs",
        "ISO27001": "Secret Manager, TLS enforced, least-privilege IAM, PBKDF2 hashing",
    }
    _FW_GAPS = {
        "SOC2":     "CSRF tokens absent, no rate limiting, dev secrets in .env",
        "ISO27001": "CSRF missing, no brute-force throttle, .env secrets in repo",
    }
    rows = []
    for fw, label in fw_display.items():
        results = collector.by_framework(fw)
        total = len(results)
        passing = sum(1 for r in results if r.status == Status.PASS)
        pct = round(passing / total * 100) if total else 0
        c = "#16a34a" if pct >= 80 else ("#d97706" if pct >= 60 else "#dc2626")
        rows.append(f"""
        <tr>
          <td style="padding:10px;border:1px solid #e5e7eb;font-weight:600">{label}</td>
          <td style="padding:10px;border:1px solid #e5e7eb;text-align:center">{total}</td>
          <td style="padding:10px;border:1px solid #e5e7eb;text-align:center">{passing}</td>
          <td style="padding:10px;border:1px solid #e5e7eb;text-align:center;
                     font-weight:700;color:{c}">{pct}%</td>
          <td style="padding:10px;border:1px solid #e5e7eb;font-size:12px;color:#059669">
            {_FW_STRENGTHS.get(fw, "")}</td>
          <td style="padding:10px;border:1px solid #e5e7eb;font-size:12px;color:#dc2626">
            {_FW_GAPS.get(fw, "")}</td>
        </tr>""")
    return "".join(rows)
