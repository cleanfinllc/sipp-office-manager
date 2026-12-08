#!/usr/bin/env python3
"""Generate the SIPP Office Manager customer intake questionnaire as .docx."""

from docx import Document
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

GREEN = RGBColor(0x1A, 0x6B, 0x3C)
DARK = RGBColor(0x33, 0x33, 0x33)
GREY = RGBColor(0x66, 0x66, 0x66)

doc = Document()

# ---------- base styles ----------
style = doc.styles["Normal"]
style.font.name = "Calibri"
style.font.size = Pt(10.5)
style.font.color.rgb = DARK

for name, size, color, bold in [
    ("Heading 1", 16, GREEN, True),
    ("Heading 2", 13, GREEN, True),
    ("Heading 3", 11.5, DARK, True),
]:
    h = doc.styles[name]
    h.font.name = "Calibri"
    h.font.size = Pt(size)
    h.font.color.rgb = color
    h.font.bold = bold


def set_cell_bg(cell, hex_color):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shd)


def q_table(rows, col_widths=(3.3, 2.4, 1.6), headers=("Question", "Answer", "Notes / examples")):
    """rows: list of (question, hint) tuples -> 3-col table with blank Answer col."""
    t = doc.add_table(rows=1 + len(rows), cols=3)
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.LEFT
    hdr = t.rows[0].cells
    for i, htxt in enumerate(headers):
        hdr[i].text = ""
        p = hdr[i].paragraphs[0]
        r = p.add_run(htxt)
        r.bold = True
        r.font.size = Pt(10)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        set_cell_bg(hdr[i], "1A6B3C")
    for ridx, (q, hint) in enumerate(rows, start=1):
        cells = t.rows[ridx].cells
        cells[0].text = ""
        rq = cells[0].paragraphs[0].add_run(q)
        rq.font.size = Pt(10)
        cells[1].text = ""
        cells[2].text = ""
        if hint:
            rh = cells[2].paragraphs[0].add_run(hint)
            rh.font.size = Pt(8.5)
            rh.font.color.rgb = GREY
        if ridx % 2 == 0:
            for c in cells:
                set_cell_bg(c, "F2F7F4")
    for row in t.rows:
        for i, w in enumerate(col_widths):
            row.cells[i].width = Inches(w)
    doc.add_paragraph()
    return t


def free_table(headers, rows, widths=None, blank_rows=0, hint_col=None):
    """Generic table; rows are tuples of strings. blank_rows appends empty rows."""
    ncols = len(headers)
    total = 1 + len(rows) + blank_rows
    t = doc.add_table(rows=total, cols=ncols)
    t.style = "Table Grid"
    hdr = t.rows[0].cells
    for i, htxt in enumerate(headers):
        hdr[i].text = ""
        r = hdr[i].paragraphs[0].add_run(htxt)
        r.bold = True
        r.font.size = Pt(9.5)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        set_cell_bg(hdr[i], "1A6B3C")
    for ridx, row in enumerate(rows, start=1):
        for cidx, val in enumerate(row):
            cell = t.rows[ridx].cells[cidx]
            cell.text = ""
            r = cell.paragraphs[0].add_run(val)
            r.font.size = Pt(9) if (hint_col is None or cidx != hint_col) else Pt(8.5)
            if hint_col is not None and cidx == hint_col:
                r.font.color.rgb = GREY
        if ridx % 2 == 0:
            for c in t.rows[ridx].cells:
                set_cell_bg(c, "F2F7F4")
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Inches(w)
    doc.add_paragraph()
    return t


def para(text, size=10.5, italic=False, bold=False, color=None, space_after=6):
    p = doc.add_paragraph()
    r = p.add_run(text)
    r.font.size = Pt(size)
    r.italic = italic
    r.bold = bold
    if color:
        r.font.color.rgb = color
    p.paragraph_format.space_after = Pt(space_after)
    return p


def bullets(items, size=10):
    for it in items:
        p = doc.add_paragraph(style="List Bullet")
        r = p.add_run(it)
        r.font.size = Pt(size)


def checkline(items):
    for it in items:
        p = doc.add_paragraph()
        r = p.add_run("☐  " + it)
        r.font.size = Pt(10)
        p.paragraph_format.left_indent = Inches(0.25)
        p.paragraph_format.space_after = Pt(2)


# =====================================================================
# COVER
# =====================================================================
title = doc.add_paragraph()
title.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = title.add_run("\nSIPP Office Manager")
r.font.size = Pt(28)
r.font.bold = True
r.font.color.rgb = GREEN
sub = doc.add_paragraph()
sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = sub.add_run("New Customer Onboarding — Intake Questionnaire")
r.font.size = Pt(16)
r.font.color.rgb = DARK
sub2 = doc.add_paragraph()
sub2.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = sub2.add_run("Self-hosted deployment on GCP, AWS, or Azure\nVersion 1.0 — August 2026")
r.font.size = Pt(11)
r.font.color.rgb = GREY
doc.add_paragraph()

free_table(
    ["Field", "Value"],
    [
        ("Customer company name", ""),
        ("Primary contact (name, title)", ""),
        ("Email / phone", ""),
        ("Date completed", ""),
        ("Completed by", ""),
        ("Onboarding engineer", ""),
    ],
    widths=(2.5, 4.8),
)

doc.add_heading("How to use this questionnaire", level=1)
para(
    "SIPP Office Manager is an AI-powered back-office platform for solar asset owners. It runs 25 automation "
    "agents covering O&M dispatch, PPA invoicing, AR/AP reconciliation, cash management, bank statement handling, "
    "debt & covenant monitoring, reserve tracking, preventive maintenance, compliance calendars, REC/tax tracking, "
    "and live fleet monitoring — orchestrated by an LLM and presented in a web dashboard."
)
para(
    "Every answer in this document maps directly to a configuration file, credential, or deployment parameter in "
    "your private instance. Nothing here is optional busywork: complete answers mean your instance can be "
    "provisioned, configured, and verified in days rather than weeks. Where a section does not apply to your "
    "portfolio (e.g., you have no battery storage), mark it N/A and move on."
)
bullets([
    "Sections 1–4 (company, cloud, email/documents platform, LLM) are required for every deployment. "
    "Google Workspace is natively supported; Microsoft 365 is supported via an adaptation delivered during onboarding — Section 3 covers both.",
    "Sections 5–8 (portfolio, monitoring, revenue, banking) define your asset and financial data.",
    "Sections 9–12 (accounting, financing, O&M, compliance) enable the finance and operations agents.",
    "Sections 13–17 (market data, documents, security, scheduling, migration) tune the deployment.",
    "Section 18 chooses which agents go live in which phase.",
    "Appendices A–C are checklists: credentials to gather, documents to provide, and a glossary of all 25 agents.",
])
para(
    "SECURITY NOTE — do not write passwords, API keys, or tokens into this document. The questionnaire asks WHICH "
    "credentials exist and WHO holds them; actual secret values are exchanged later through a password manager "
    "vault or your cloud provider's secret manager, never over email or in this file.",
    bold=True,
)
doc.add_page_break()

# =====================================================================
# 1. COMPANY PROFILE
# =====================================================================
doc.add_heading("1. Company Profile & Contacts", level=1)
para("Populates: config/tenant.json, config/company-profile.json. Used for branding, email identity, "
     "timezone-aware scheduling, and notification routing.", italic=True, size=9, color=GREY)

q_table([
    ("Legal company name (asset management entity)", 'e.g. "Acme Solar Partners LLC"'),
    ("Short name / abbreviation", "Used in report headers and file names"),
    ("Tenant ID (short lowercase slug, no spaces)", 'e.g. "acme" — names your cloud stack and resources'),
    ("Company mailing address", ""),
    ("Company website", ""),
    ("Administrator name (primary operator of the platform)", ""),
    ("Administrator email", "Default sender & recipient for all summaries"),
    ("Administrator phone", "Appears in PPA invoice email signatures"),
    ("Notification email (if different from admin)", "Daily digest and agent-run notifications"),
    ("Additional users who need dashboard access (names + emails)", ""),
    ("Time zone (IANA name)", 'e.g. "America/Los_Angeles" — drives all agent schedules'),
    ("Fiscal year start month", "1 = January"),
    ("Currency", "USD default"),
    ("Internal email subject prefix", 'Default "SIPP - "; one Gmail filter can route all platform mail to a label'),
    ("Branding: primary color (hex), logo text", "Dashboard and report branding; default green #1a6b3c"),
])

# =====================================================================
# 2. CLOUD PLATFORM
# =====================================================================
doc.add_heading("2. Cloud Platform & Deployment Model", level=1)
para("Populates: infra/ Pulumi stack (Pulumi.<tenant>.yaml), deploy.py parameters, deploy profile. "
     "Infrastructure is provisioned as code via Pulumi.", italic=True, size=9, color=GREY)

doc.add_heading("2.1 Platform choice", level=2)
para("Which cloud will host your instance? (GCP is the reference platform — most mature; AWS and Azure "
     "infrastructure programs exist but have seen less production mileage. Discuss with your onboarding "
     "engineer if choosing AWS/Azure.)")
checkline([
    "Google Cloud Platform (recommended) — Cloud Run + Cloud SQL Postgres + Secret Manager + Cloud Scheduler",
    "AWS — ECS Fargate + RDS PostgreSQL + Secrets Manager + EventBridge Scheduler",
    "Azure — Container Apps + Azure Database for PostgreSQL + Key Vault",
    "Local-only (Docker Compose on a Linux host — dev/pilot, no cloud budget needed)",
    "Hybrid (cloud for scheduled agents + a local machine for the three desktop agents — see 2.4)",
])

doc.add_heading("2.2 Cloud account details", level=2)
q_table([
    ("Do you already have an organization/account on the chosen cloud?", "Yes / No — if no, we create one during onboarding"),
    ("Project ID / Account ID / Subscription ID to deploy into", "GCP project, AWS account, or Azure subscription"),
    ("Preferred region", 'e.g. us-central1 (GCP), us-east-1 (AWS), eastus (Azure)'),
    ("Who owns billing on this account?", "Name + email"),
    ("Who has admin (Owner/IAM) rights and will run the first deployment?", ""),
    ("Any organization policies or restrictions we should know about?", "e.g. VPC-SC, allowed regions, mandated CMEK, no public ingress"),
    ("Monthly cloud budget expectation", "Reference GCP footprint runs roughly $30–100/mo depending on Cloud SQL tier and job frequency"),
    ("Data residency requirements", "e.g. all data must remain in US regions"),
])

doc.add_heading("2.3 Infrastructure-as-code & secrets handling", level=2)
q_table([
    ("Does your team use Pulumi already?", "The stack is Pulumi Python; no prior experience required"),
    ("Where will the Pulumi passphrase and other master secrets be vaulted?", "1Password, Bitwarden, cloud KMS, etc."),
    ("Who is authorized to run deployments (deploy.py) after go-live?", ""),
    ("Do you want CI/CD for redeployments, or manual deploys from a workstation?", "Manual `python deploy.py` is the default"),
    ("Secret rotation policy / cadence", "e.g. rotate quarterly; platform has an infra_check agent that verifies credentials daily"),
])

doc.add_heading("2.4 The local-services machine (required even for cloud deployments)", level=2)
para(
    "Three agents cannot run in the cloud because they need a human at a desktop: the Bank Statement Downloader "
    "(drives a visible browser so you can complete bank MFA), Cash Management (interactive live-balance fetch), and "
    "the File Renamer (on-demand OCR of local folders). These run on a Linux machine — native Linux or Windows with "
    "WSL2 — via Docker Compose, alongside or instead of the cloud stack."
)
q_table([
    ("What machine will host the local services?", "OS + whether WSL2; needs Docker and a graphical desktop"),
    ("Who operates it on the monthly bank-download day?", "A human completes MFA prompts interactively"),
    ("Is that machine on 24/7, or powered on as needed?", "Affects local scheduling"),
    ("Any corporate endpoint security that restricts Docker or browser automation?", ""),
])

# =====================================================================
# 3. GOOGLE WORKSPACE
# =====================================================================
doc.add_heading("3. Email, Documents & Tasks Platform", level=1)
para("Populates: tenant.json (auth mode, delegated users, storage folders), storage.json, credentials/. "
     "The platform is deeply integrated with your email (all inbound/outbound mail flows), your document store "
     "(invoice and statement filing), and your task tool (approval workflow).", italic=True, size=9, color=GREY)

para(
    "Google Workspace (Gmail + Drive + Tasks) is the natively supported platform today. Microsoft 365 "
    "(Outlook/Exchange + SharePoint/OneDrive + Planner/To Do) is supported through an adaptation layer built via "
    "the Microsoft Graph API and delivered as part of your onboarding — the agent behavior is identical "
    "(drafts-only outbound mail, label/category-driven intake, task-based approvals); only the connectors differ. "
    "Answer the platform question below, then complete EITHER Section 3.A (Google) or Section 3.B (Microsoft)."
)
q_table([
    ("Which platform does your company run on?", "Google Workspace / Microsoft 365 / Mixed — if Mixed, note which functions live where"),
    ("Primary email domain", 'e.g. acmesolar.com — also gates dashboard login ("oauth_allowed_domain")'),
    ("Do you have tenant admin access (Workspace Super Admin or Microsoft 365 Global Admin), or someone who does?", "Needed to authorize the platform's app access"),
])

doc.add_heading("3.A — Google Workspace deployments", level=2)
para("Complete this section only if you run Google Workspace. Otherwise skip to 3.B.", italic=True, size=9.5)

doc.add_heading("3.A.1 Gmail authentication mode", level=3)
para(
    "Two modes are supported. Service account with domain-wide delegation is strongly recommended for unattended "
    "operation: no tokens to refresh, no 7-day expiry. OAuth user tokens are the fallback where delegation can't "
    "be granted, but a consent screen left in Testing status revokes them every 7 days."
)
checkline([
    "Service account + domain-wide delegation (recommended — requires a Workspace admin, ~30 min one-time setup)",
    "OAuth user tokens per agent purpose (om, ap, ar, cash, invoicing, file-renamer)",
    "Undecided — advise us",
])
q_table([
    ("Which mailbox should agents act as?", 'e.g. ops@acmesolar.com — can be one shared mailbox or per-function mailboxes'),
    ("If per-function mailboxes, list them", "O&M, AP intake, AR, cash, invoicing may each impersonate a different user"),
    ("Who will authorize the delegation in the Google Admin console?", ""),
])

doc.add_heading("3.A.2 Mail routing conventions", level=3)
q_table([
    ("Gmail label under which inbound AP (vendor bill) emails arrive", "A label/filter you or your team applies; the AP agent processes and marks Completed"),
    ("How do vendor bills reach you today?", "Direct-to-mailbox, human forwards, both — forwarded bills are fully supported"),
    ("Email address(es) that receive monitoring/uptime report emails", "AlsoEnergy alerts, daily briefs, CF reports"),
    ("Anyone else who should receive the daily digest email?", ""),
])

doc.add_heading("3.A.3 Google Drive document store", level=3)
q_table([
    ("Base Drive folder name for all filed documents", 'One folder tree holds invoices, statements, reports'),
    ("Is it on a Shared Drive or My Drive?", "Shared Drives need the folder ID from the URL"),
    ("Existing folder structure to preserve, if any", "Default: Invoices / Financial Statements/Bank Statements / Reports / PDFs / Archive / Staging"),
    ("Approximate volume of existing documents to migrate", ""),
    ("Should we use cloud object storage (GCS/S3) instead of Drive for filing?", "Supported alternative backend; Drive is the default"),
])

doc.add_heading("3.A.4 Google Tasks", level=3)
q_table([
    ("Approvals (AP invoices, high-priority dispatches) create Google Tasks for the admin. Is Google Tasks acceptable as your approval inbox?", "Marking a task complete auto-files the related invoice"),
])

doc.add_heading("3.B — Microsoft 365 deployments", level=2)
para(
    "Complete this section only if you run Microsoft 365. The M365 adaptation uses a Microsoft Entra ID app "
    "registration with Microsoft Graph API permissions (Mail, Files/Sites, Tasks) authorized once by a Global "
    "Admin — the M365 equivalent of Google's domain-wide delegation. All platform policies carry over unchanged: "
    "outbound vendor and offtaker emails are created as OUTLOOK DRAFTS for human review, never auto-sent."
)
doc.add_heading("3.B.1 Tenant & authorization", level=3)
q_table([
    ("Microsoft 365 tenant domain(s)", "e.g. acmesolar.onmicrosoft.com + custom domains"),
    ("Who (Global Admin) will create/consent the Entra ID app registration?", "One-time: app registration + Graph API application permissions + admin consent"),
    ("Any conditional-access, DLP, or transport rules that could block API-driven mail access or draft creation?", "e.g. legacy-auth blocks are fine (Graph is modern auth); DLP rules on attachments matter"),
    ("Certificate-based or secret-based app credentials preferred?", "Client secret is simplest; certificates supported"),
])
doc.add_heading("3.B.2 Mailboxes & mail routing", level=3)
q_table([
    ("Which mailbox should agents act as?", "A shared mailbox (e.g. ops@) or a licensed service mailbox; can be one mailbox or per-function"),
    ("If per-function mailboxes, list them", "O&M, AP intake, AR, cash, invoicing"),
    ("How should inbound AP (vendor bill) emails be marked for intake?", "Outlook category, subfolder, or a dedicated mailbox — the M365 equivalent of the Gmail label workflow"),
    ("How do vendor bills reach you today?", "Direct-to-mailbox, human forwards, both — forwarded bills are fully supported"),
    ("Mailbox that receives monitoring/uptime report emails", "AlsoEnergy alerts, daily briefs, CF reports"),
    ("Anyone else who should receive the daily digest email?", ""),
])
doc.add_heading("3.B.3 Document store — SharePoint / OneDrive", level=3)
q_table([
    ("Where should filed documents live?", "A SharePoint site + document library (recommended) or a OneDrive folder"),
    ("SharePoint site / library name (or URL)", ""),
    ("Existing folder structure to preserve, if any", "Default: Invoices / Financial Statements/Bank Statements / Reports / PDFs / Archive / Staging"),
    ("Approximate volume of existing documents to migrate", ""),
    ("Alternatively, should we file to cloud object storage (GCS/S3/Azure Blob) instead?", "Supported backend; SharePoint is the M365 default"),
])
doc.add_heading("3.B.4 Tasks & approvals", level=3)
q_table([
    ("Preferred approval surface", "Microsoft To Do / Planner / email-based approval — completing the item auto-files the related invoice"),
    ("Who receives approval tasks?", "Usually the platform administrator"),
])

# =====================================================================
# 4. LLM PROVIDER
# =====================================================================
doc.add_heading("4. LLM Provider", level=1)
para("Populates: config/llm.json, GEMINI_API_KEY secret. The LLM routes natural-language requests, classifies "
     "and parses documents, drafts emails, generates SQL for the analyst, and reviews agent output.",
     italic=True, size=9, color=GREY)
q_table([
    ("Preferred LLM provider", "Google Gemini (default, gemini-2.5-flash) — or any LiteLLM provider: OpenAI, Anthropic via Bedrock, etc."),
    ("Do you already have an API key/account with that provider?", "For Gemini: aistudio.google.com"),
    ("Any policy restrictions on sending business documents to an LLM API?", "Invoices, statements, and vendor emails are sent to the provider for parsing"),
    ("Expected monthly LLM budget", "Typical portfolio runs are low tens of dollars/month on gemini-2.5-flash"),
    ("Model preferences/overrides", "Separate models configurable for routing, chat, and extraction"),
])

# =====================================================================
# 5. PORTFOLIO STRUCTURE
# =====================================================================
doc.add_heading("5. Portfolio, Entities & Sites", level=1)
para("Populates: config/portfolios.json, entities.json, sites.json. This is the backbone: every agent keys off "
     "the entity (LLC/SPV) list and the site registry. Attach spreadsheets if easier — the tables below show "
     "exactly which columns we need.", italic=True, size=9, color=GREY)

doc.add_heading("5.1 Holding companies / portfolios", level=2)
free_table(
    ["Portfolio legal name", "Short name", "Type", "Asset class"],
    [("", "", "holding_company", "commercial_solar / residential_solar / storage")],
    widths=(2.6, 1.3, 1.6, 1.8),
    blank_rows=3,
)

doc.add_heading("5.2 Legal entities (one row per LLC / SPV)", level=2)
para("Entity type matters: 'spv' = a project company; a cash-purchased residential portfolio with no debt/PPA is "
     "a different type and is deliberately excluded from 'project company' analytics.", size=9.5)
free_table(
    ["Legal name", "Short name", "Type (spv / residential_portfolio / other)", "Portfolio", "Financing (sale-leaseback / debt / tax equity / cash)", "State/Region"],
    [],
    widths=(1.9, 1.0, 1.3, 0.9, 1.3, 0.9),
    blank_rows=8,
)
para("For each entity above, also provide (attach as spreadsheet if preferred):", size=9.5)
bullets([
    "PPA rate ($/kWh) and revenue model (PPA / lease / merchant)",
    "Total system size (kW DC) and default capacity factor (%)",
    "Monitoring provider for its sites (AlsoEnergy / Enphase / Tesla / other)",
    "Every name variant that appears on invoices, bank memos, or QuickBooks classes ('invoice name aliases')",
    "Bank + control account and operating account (name and last-4 only — see Section 8)",
], size=9.5)

doc.add_heading("5.3 Physical sites (one row per site)", level=2)
para("The monitoring-system site name must match EXACTLY what your monitoring platform calls the site — this is "
     "how alerts are mapped to entities.", size=9.5)
free_table(
    ["Site display name", "Owning entity", "Monitoring-system name (exact)", "kW DC", "# inverters", "Address", "Lat / Long"],
    [],
    widths=(1.4, 1.0, 1.5, 0.6, 0.7, 1.3, 0.8),
    blank_rows=8,
)

doc.add_heading("5.4 Battery storage (BESS), if any", level=2)
free_table(
    ["Entity / site", "OEM", "Model", "kW", "kWh", "Install date", "Warranty end"],
    [],
    widths=(1.5, 0.9, 1.1, 0.6, 0.6, 1.0, 1.0),
    blank_rows=4,
)

# =====================================================================
# 6. MONITORING & TELEMETRY
# =====================================================================
doc.add_heading("6. Monitoring & Telemetry", level=1)
para("Populates: config/monitoring.json, entities.json monitoring_provider, PT_TOKEN / AE credentials secrets. "
     "Drives the O&M manager, storage monitor, meter true-up, KPI computation, and AE Live chat.",
     italic=True, size=9, color=GREY)

doc.add_heading("6.1 Monitoring platforms", level=2)
checkline([
    "AlsoEnergy PowerTrack (full support: alerts, daily briefs, hardware, charts, meter kWh, MCP live chat)",
    "Enphase Enlighten (supported — rotated OAuth token store)",
    "Tesla (supported — rotated OAuth token store)",
    "Other (name it — integration scope to be assessed): ______________________",
])
q_table([
    ("AlsoEnergy: do you have portal credentials and can you obtain an API token?", "Username + password + PowerTrack API token"),
    ("AlsoEnergy: is alert email delivery configured, and to which mailbox?", "The O&M agent parses alert emails and daily performance briefs"),
    ("What are the exact senders/subject formats of your alert emails?", 'Defaults: sender powertrack@alsoenergy.com, subjects "Detected:" / "Stem PowerTrack Alert Summary for"'),
    ("Do you receive a daily inverter performance brief email? Subject format?", ""),
    ("Do you receive periodic capacity-factor report emails with attachments?", ".xlsx/.csv attachments supported"),
    ("Enphase/Tesla: developer app credentials available?", "Client ID/secret; tokens rotate automatically once seeded"),
    ("Revenue meter data: is it available through the monitoring platform?", "Used by the meter true-up watchdog to cross-check telemetry and invoices"),
])

# =====================================================================
# 7. REVENUE & PPA INVOICING
# =====================================================================
doc.add_heading("7. Revenue — PPA Invoicing, Offtakers & Incentives", level=1)
para("Populates: config/ppa-contacts.json, incentives.json, production-baseline.json. Drives the monthly "
     "invoicing pipeline (2nd of month), uptime screening, REC/SREC tracking.", italic=True, size=9, color=GREY)

doc.add_heading("7.1 Offtaker contacts (one row per entity)", level=2)
free_table(
    ["Entity", "Offtaker / counterparty", "Invoice To: email(s)", "CC email(s)", "Contact name", "Subject line convention"],
    [],
    widths=(1.1, 1.3, 1.5, 1.3, 1.0, 1.1),
    blank_rows=8,
)

doc.add_heading("7.2 Invoicing process", level=2)
q_table([
    ("Who generates PPA invoices today, and from what data?", "Meter reads, monitoring kWh, offtaker portal?"),
    ("Where do the invoice PDFs come from?", "The pipeline scans a mailbox sender / document-store folder for them"),
    ("What sender or mailbox delivers the monthly uptime report?", "Parsed to screen sites before invoicing"),
    ("Invoice email body/signature preferences", "A default professional template is provided; customizable"),
    ("Monthly uptime threshold for flagging underperformance", "Default 98% monthly average — an O&M signal"),
    ("Single-day outage threshold for a pre-billing review flag", "Default: any day under 10% uptime routes the site to a human before invoicing. These two thresholds are deliberately separate."),
    ("Confirm: invoices are prepared as email DRAFTS (Gmail or Outlook) for human review, never auto-sent. OK?", "Platform-wide policy: external mail is drafted, only admin notifications send automatically"),
])

doc.add_heading("7.3 RECs, incentives & depreciation", level=2)
q_table([
    ("Do any entities generate RECs/SRECs? Which registry/program?", ""),
    ("ITC / MACRS depreciation schedules to track?", "Provide cost basis, in-service dates, ITC %"),
    ("Any performance-based incentives (PBI) or state programs?", ""),
])

doc.add_heading("7.4 Curtailment policy", level=2)
para(
    "The curtailment tracker detects lost generation but NEVER creates invoices or billing adjustments — deemed "
    "generation is only billable when the loss is attributable to the offtaker or grid, and attribution requires "
    "human judgment. It records events and values them for O&M prioritization only.", size=9.5,
)
q_table([
    ("Do any of your PPAs have deemed-generation / curtailment compensation clauses?", "If yes, provide the PPA sections; the record-only policy still applies"),
])

# =====================================================================
# 8. BANKING & CASH
# =====================================================================
doc.add_heading("8. Banking, Cash & Reserves", level=1)
para("Populates: config/banks.json, entities.json account fields, reserves.json, Plaid config, bank-downloader "
     "module config. NEVER write passwords in this document.", italic=True, size=9, color=GREY)

doc.add_heading("8.1 Banks (one row per institution)", level=2)
free_table(
    ["Bank name", "Online portal URL", "MFA type (SMS / app / token)", "Statement download available in portal?", "Plaid-supported?", "# accounts"],
    [],
    widths=(1.3, 1.7, 1.1, 1.2, 0.9, 0.6),
    blank_rows=6,
)

doc.add_heading("8.2 Accounts (one row per account — last 4 digits only)", level=2)
free_table(
    ["Entity", "Bank", "Account name", "Last 4", "Purpose (operating / control / reserve / other)"],
    [],
    widths=(1.3, 1.1, 1.8, 0.7, 1.9),
    blank_rows=10,
)

doc.add_heading("8.3 Balance access & statement downloads", level=2)
q_table([
    ("Do you have (or can you create) a Plaid developer account?", "Plaid gives read-only balance feeds for reserves & cash checks; free tier often suffices"),
    ("Which institutions are NOT on Plaid?", "Those fall back to the interactive Playwright portal scraper with a human doing MFA"),
    ("Who is the human that completes bank MFA on download day (10th) and cash-check day (25th)?", ""),
    ("Where should downloaded statement PDFs be filed?", "Default: document store > Financial Statements/Bank Statements/<year>"),
    ("Statement file-naming convention, if you have one", 'e.g. "YYYY-MM <Entity> <Bank> <last4>.pdf"'),
    ("Is there a backlog of unnamed/old statements to OCR and rename?", "A Gemini-OCR pipeline can propose names for the whole archive"),
])

doc.add_heading("8.4 Reserve accounts (one block per pooled reserve)", level=2)
para(
    "Reserves are evaluated from explicit config — deliberately not an LLM prompt — because they feed lender "
    "covenant reporting. A pooled account serving several leases is checked against the AGGREGATE requirement.",
    size=9.5,
)
free_table(
    ["Entity", "Reserve name", "Account (bank + last 4)", "Balance source (Plaid / scraper / manual)",
     "Requirement rule (N months of rent / fixed $ / N× debt service)", "Committed deductions against the balance"],
    [],
    widths=(1.0, 1.0, 1.2, 1.1, 1.6, 1.4),
    blank_rows=6,
)

# =====================================================================
# 9. ACCOUNTING — QBO
# =====================================================================
doc.add_heading("9. Accounting — QuickBooks Online", level=1)
para("Populates: QBO OAuth credentials secret, entities.json invoice_name_aliases, qbo redirect URI. "
     "Drives AR reconciliation (deposits vs invoices) and O&M cost ingestion.", italic=True, size=9, color=GREY)
q_table([
    ("Do you use QuickBooks Online?", "Yes / No — if No: what accounting system? (integration scope to assess)"),
    ("One QBO company file or several?", "Company ID(s)"),
    ("Do you track entities as QBO Classes?", "The platform maps Class names to entities; drifted/legacy class names are handled via aliases + LLM-assisted classification (each verdict recorded once)"),
    ("List your QBO Class names as they appear today", "Attach a screenshot/export if easier"),
    ("How are parent-company or unclassified costs treated?", "Default: allocated across SPVs by kW share"),
    ("Who can create/authorize a QBO app connection (OAuth)?", "Intuit developer account + admin consent"),
    ("Bank deposits: are PPA receipts deposited per-entity or pooled?", "Affects AR matching"),
    ("How far back should AR reconciliation look at go-live?", "e.g. 2 years of invoices + deposits"),
])

# =====================================================================
# 10. FINANCING
# =====================================================================
doc.add_heading("10. Financing — Debt, Leases, Tax Equity, Covenants", level=1)
para("Populates: config/debt.json, leases.json, tax-equity.json, reserves.json, lender templates. Drives the "
     "debt register, DSCR monitor, reserve manager, sale-leaseback engine, and lender packager.",
     italic=True, size=9, color=GREY)

doc.add_heading("10.1 Debt instruments (one row per loan)", level=2)
free_table(
    ["Entity", "Lender", "Original principal", "Rate", "Amortization / maturity", "Payment day", "DSCR covenant?"],
    [],
    widths=(1.1, 1.2, 1.1, 0.7, 1.3, 0.8, 1.0),
    blank_rows=5,
)

doc.add_heading("10.2 Leases / sale-leasebacks (one row per lease)", level=2)
free_table(
    ["Entity", "Lessor", "Sale price", "Monthly rent", "Term / end date", "Purchase option", "Coverage covenant?"],
    [],
    widths=(1.1, 1.2, 1.0, 1.0, 1.1, 1.0, 1.0),
    blank_rows=6,
)

doc.add_heading("10.3 Covenants & documents", level=2)
para(
    "Covenant thresholds are extracted from your executed loan/lease PDFs by an LLM pipeline that PROPOSES values "
    "with page-number citations; a human approves each before it enters config. Covenants can attach to an entity "
    "even where no debt instrument exists (typical for sale-leaseback SPVs, where rent coverage is measured on the "
    "same basis as DSCR).", size=9.5,
)
q_table([
    ("Can you provide executed PDFs of every loan and lease agreement?", "Required for covenant extraction — see Appendix B"),
    ("Covenant test frequency per document", "Annual is common; monthly readings below threshold are then indicative, not breaches"),
    ("Any cash-trap / cash-sweep triggers (distinct from covenants)?", ""),
    ("Tax equity partnerships? (investor, structure, flip date, ITC allocation)", "Partnership-flip engine tracks capital accounts"),
    ("Lender reporting obligations", "Which lenders, what package, what cadence — the lender packager generates DSCR certificates and reserve attestations"),
    ("Lender contact(s) for report delivery", "Reports are prepared for your review, not auto-sent"),
])

# =====================================================================
# 11. O&M
# =====================================================================
doc.add_heading("11. Operations & Maintenance", level=1)
para("Populates: config/vendors.json, PM templates, incident thresholds. Drives daily O&M triage, vendor "
     "dispatch, thread monitoring, PM scheduling, and the weekly report.", italic=True, size=9, color=GREY)

doc.add_heading("11.1 O&M vendors (one row per vendor)", level=2)
free_table(
    ["Company", "Contact name", "Dispatch email", "Phone", "Specialty (O&M / electrical / vegetation / cleaning / roofing…)", "Sites or entities covered", "Primary for which entities?"],
    [],
    widths=(1.1, 0.9, 1.3, 0.8, 1.3, 1.0, 0.9),
    blank_rows=8,
)

doc.add_heading("11.2 Dispatch policy", level=2)
q_table([
    ("Confirm: vendor dispatch emails are created as DRAFTS (Gmail or Outlook) for your review — the platform never emails vendors directly. OK, or do you want to discuss?", "Hard platform policy"),
    ("Priority economics: non-working inverters are always high priority; underperformance is prioritized by revenue at risk (kW × capacity factor × PPA rate). Acceptable?", ""),
    ("Response-time expectations per vendor, if contractual", ""),
])

doc.add_heading("11.3 Preventive maintenance", level=2)
free_table(
    ["PM activity (e.g. panel wash, IR scan, vegetation)", "Cadence", "Applies to (all / region / specific entities)", "Preferred vendor"],
    [],
    widths=(2.2, 1.0, 2.0, 1.5),
    blank_rows=5,
)

doc.add_heading("11.4 Existing O&M history", level=2)
q_table([
    ("Do you have an existing incident/ticket log to import?", "Spreadsheet or export"),
    ("Historical O&M invoices for $/kW-year benchmarking?", "Or we build the history from QBO"),
])

# =====================================================================
# 12. ENTITY COMPLIANCE
# =====================================================================
doc.add_heading("12. Entity Compliance Calendar", level=1)
para("Populates: InCorp credentials secret; entity-calendar agent. Tracks annual reports, franchise tax, "
     "statements of information — reminds at 14 days out and daily once overdue until filed.",
     italic=True, size=9, color=GREY)
q_table([
    ("Who is your registered agent?", "InCorp is natively integrated (direct API). Another agent = integration scope to assess"),
    ("If InCorp: do you have EMS portal credentials?", ""),
    ("If not InCorp: how do you track filing deadlines today?", "A manual deadline list can seed the calendar"),
    ("States where entities are registered / foreign-qualified", ""),
    ("Other recurring compliance obligations to track", "Insurance renewals, property tax, permits — the contract ledger can carry these"),
])

# =====================================================================
# 13. MARKET DATA
# =====================================================================
doc.add_heading("13. Market Data (optional)", level=1)
para("Populates: config/market.json. The market feed ingests CAISO day-ahead LMPs for benchmarking only — it "
     "never touches billing. Leave unconfigured to disable cleanly.", italic=True, size=9, color=GREY)
q_table([
    ("Are your assets in CAISO territory?", "CAISO OASIS is the currently supported ISO (public API, no credentials)"),
    ("Which price nodes / DLAPs?", "e.g. DLAP_PGAE-APND, DLAP_SCE-APND, TH_NP15_GEN-APND"),
    ("Other ISOs needed (ERCOT, PJM, NYISO…)?", "Flag for roadmap — not yet supported"),
])

# =====================================================================
# 14. DOCUMENTS & FILE NAMING
# =====================================================================
doc.add_heading("14. Document Management & File Naming", level=1)
para("Populates: file-renamer conventions, storage paths. The File Renamer OCRs PDF financial documents and "
     "renames them to your convention.", italic=True, size=9, color=GREY)
q_table([
    ("Current file-naming convention for financial documents", "Show 3–4 real examples (redact numbers)"),
    ("Document types to auto-rename", "Bank statements, lease invoices, 1099s, utility bills…"),
    ("Staging folder location for documents awaiting renaming", "Default: document store > Staging"),
    ("Archive structure preference", "By year / by entity / by type"),
])

# =====================================================================
# 15. SECURITY & ACCESS
# =====================================================================
doc.add_heading("15. Security, Access Control & Data Governance", level=1)
para("Populates: dashboard auth settings, OAuth client, IAP config, secret manager layout.",
     italic=True, size=9, color=GREY)
q_table([
    ("Who needs dashboard access, and at what level?", "Login is OAuth restricted to your company domain (Google today; Entra ID SSO as part of the M365 adaptation)"),
    ("Cloud deployments can sit behind Google Identity-Aware Proxy (IAP). Required?", "Recommended for internet-facing instances"),
    ("Any SSO / MFA policy the deployment must comply with?", ""),
    ("Security review or vendor assessment required before go-live?", "The repo ships secret-scanning (gitleaks) and config-sanitization CI guards"),
    ("Data retention expectations", "Runs, incidents, and financial rows accumulate in Postgres; default is retain-all"),
    ("Backup expectations", "Cloud SQL automated backups on GCP; config backed up to object storage"),
    ("Who may approve schema changes / DB migrations after go-live?", ""),
])

# =====================================================================
# 16. SCHEDULING & NOTIFICATIONS
# =====================================================================
doc.add_heading("16. Scheduling & Notifications", level=1)
para("Populates: office-config.json schedules and notification block. Defaults shown; override any of them.",
     italic=True, size=9, color=GREY)
free_table(
    ["Agent", "Default schedule", "Keep / change to"],
    [
        ("O&M Manager (alerts → triage → dispatch)", "Daily 7:00 AM", ""),
        ("O&M Thread Monitor (vendor replies)", "Daily 2:00 PM", ""),
        ("O&M Weekly Report", "Monday 8:00 AM", ""),
        ("AP Checker (vendor bill intake)", "Monday 8:00 AM", ""),
        ("AR Checker (invoice vs deposit reconciliation)", "Tuesday 8:00 AM", ""),
        ("PPA Invoicing pipeline", "2nd of month, 8:00 AM", ""),
        ("Bank Statement Downloader (interactive)", "10th of month, 9:00 AM", ""),
        ("Cash Management (interactive)", "25th of month, 8:00 AM", ""),
        ("DSCR / Covenant Monitor", "5th of month, 8:00 AM", ""),
        ("Reserve Manager", "5th of month, 9:00 AM", ""),
        ("REC / Tax Tracker", "9th of month, 9:00 AM", ""),
        ("Meter True-Up", "1st of month, 6:30 AM", ""),
        ("Curtailment Tracker", "5th of month", ""),
        ("Entity Calendar", "Daily 6:00 AM", ""),
        ("Contract Ledger", "Daily 6:00 AM", ""),
        ("Market Feed", "Daily 6:00 AM", ""),
        ("Infra Check (credential health)", "Daily 6:30 AM", ""),
        ("PM Scheduler", "Daily 6:45 AM", ""),
        ("Storage Monitor (BESS)", "Daily 7:00 AM", ""),
    ],
    widths=(2.9, 1.9, 2.2),
)
q_table([
    ("Daily digest email: keep enabled? What hour?", "Default 6:00 PM to the notification address"),
    ("SMS alerting (Twilio) wanted for anything?", "Optional integration"),
])

# =====================================================================
# 17. HISTORICAL DATA
# =====================================================================
doc.add_heading("17. Historical Data Migration", level=1)
q_table([
    ("How many years of history should the platform ingest at go-live?", "Invoice scan window, QBO deposit window, statement archive — partial-year gaps create false mismatches, so choose whole years"),
    ("Existing spreadsheets/trackers to import", "AR logs, incident logs, debt schedules, reserve trackers"),
    ("Known data-quality issues we should expect", "Renamed entities, changed bank accounts, missing months"),
    ("Production baselines: do you have historical monthly kWh per site?", "Used for underperformance detection; can be built from monitoring history"),
])

# =====================================================================
# 18. GO-LIVE PHASING
# =====================================================================
doc.add_heading("18. Agent Activation Plan", level=1)
para(
    "Not everything must go live at once. A typical rollout: Phase 1 — visibility (monitoring, infra check, "
    "calendars); Phase 2 — money-in (invoicing, AR); Phase 3 — money-out and financing (AP, cash, DSCR, "
    "reserves); Phase 4 — the rest. Mark each agent with your intended phase (1/2/3/4/skip)."
)
free_table(
    ["Agent", "What it does (one line)", "Phase"],
    [
        ("infra_check", "Daily health-check of every external credential", ""),
        ("om_manager / om_threads / om_weekly", "Alert triage, vendor dispatch drafts, reply tracking, weekly Excel", ""),
        ("entity_calendar", "Filing-deadline reminders", ""),
        ("contract_ledger", "Contract critical-date reminders", ""),
        ("market_feed", "CAISO price benchmarking", ""),
        ("ppa_invoicing", "Monthly invoice drafts per entity", ""),
        ("ar_checker", "Invoices vs QBO deposits reconciliation", ""),
        ("meter_trueup", "Meter vs telemetry vs invoice integrity watchdog", ""),
        ("ap_checker", "Vendor bill intake, parse, approval task, auto-file", ""),
        ("bank_downloader", "Monthly statement downloads (interactive MFA)", ""),
        ("cash_management", "Monthly surplus/deficit check before debt payments", ""),
        ("dscr_monitor", "DSCR/CFADS/covenant compliance", ""),
        ("reserve_manager", "Reserve adequacy vs requirements", ""),
        ("debt_register", "Amortization schedules & payment tracking", ""),
        ("lender_packager", "Lender compliance packages on demand", ""),
        ("rec_tracker", "REC/SREC + MACRS refresh", ""),
        ("curtailment_tracker", "Lost-generation detection (record-only)", ""),
        ("pm_scheduler", "Preventive-maintenance work orders", ""),
        ("storage_monitor", "BESS SOC/availability monitoring", ""),
        ("file_renamer", "On-demand OCR renaming of PDFs", ""),
        ("bess_sizing / tax_equity / sale_leaseback", "On-demand calculators", ""),
    ],
    widths=(1.9, 4.1, 1.0),
)

# =====================================================================
# APPENDIX A — CREDENTIALS
# =====================================================================
doc.add_page_break()
doc.add_heading("Appendix A — Credential Checklist", level=1)
para(
    "Gather these before deployment week. Deliver secret VALUES only via the agreed vault — never email, never "
    "this document. 'Provider' = who on your side owns it.", size=9.5,
)
free_table(
    ["Credential", "Needed for", "Required?", "Provider (name)", "Ready? (Y/N)"],
    [
        ("Gemini API key (or alt LLM key)", "All AI features", "Yes", "", ""),
        ("Google Workspace: service-account key + domain-wide delegation, or OAuth consents", "Gmail, Drive, Tasks", "If Google", "", ""),
        ("Microsoft 365: Entra ID app registration (client ID + secret/cert) with Graph permissions + admin consent", "Outlook, SharePoint/OneDrive, To Do/Planner", "If M365", "", ""),
        ("OAuth client for dashboard login (Google OAuth or Entra ID)", "Dashboard login", "Yes", "", ""),
        ("Cloud account admin access (GCP/AWS/Azure)", "Provisioning", "Yes", "", ""),
        ("Pulumi passphrase (chosen at setup, vaulted)", "Infra as code", "Yes", "", ""),
        ("Dashboard API key + Flask secret (generated at setup)", "Dashboard auth", "Yes", "", ""),
        ("Database passwords (generated at setup)", "Postgres", "Yes", "", ""),
        ("QuickBooks Online OAuth app + admin consent", "AR, O&M costs", "If QBO", "", ""),
        ("AlsoEnergy portal login + PowerTrack API token", "O&M, meters, AE Live", "If AlsoEnergy", "", ""),
        ("Enphase / Tesla developer credentials", "Residential monitoring", "If applicable", "", ""),
        ("Plaid client ID + secret + linked institutions", "Balances, reserves", "Recommended", "", ""),
        ("Bank portal logins (per bank; passwords stay with the human operator)", "Statement download, cash checks", "Yes", "", ""),
        ("InCorp EMS login", "Compliance calendar", "If InCorp", "", ""),
        ("Twilio auth token", "SMS alerts", "Optional", "", ""),
    ],
    widths=(2.3, 1.6, 0.9, 1.2, 0.8),
)

# =====================================================================
# APPENDIX B — DOCUMENTS
# =====================================================================
doc.add_heading("Appendix B — Documents to Provide", level=1)
free_table(
    ["Document set", "Used for", "Format"],
    [
        ("Executed loan agreements (all)", "Covenant extraction, debt register", "PDF"),
        ("Executed lease / sale-leaseback agreements (all)", "Covenants, rent schedules, reserves", "PDF"),
        ("PPA contracts (all)", "Rates, terms, curtailment clauses, contract ledger", "PDF"),
        ("Recent PPA invoices (3–6 months, all entities)", "Invoice format & alias learning", "PDF"),
        ("Recent bank statements (1–2 months, all accounts)", "Naming convention & parser validation", "PDF"),
        ("Entity org chart / structure summary", "Portfolio configuration", "Any"),
        ("O&M contracts / vendor agreements", "Dispatch policy, response times", "PDF"),
        ("Existing AR / incident / debt trackers", "Historical import", "XLSX/CSV"),
        ("Insurance certificates & renewal dates", "Contract ledger", "PDF"),
        ("Monitoring platform site list export", "Site-name mapping", "CSV/screenshot"),
    ],
    widths=(2.7, 3.0, 1.1),
)

# =====================================================================
# APPENDIX C — GLOSSARY OF AGENTS
# =====================================================================
doc.add_heading("Appendix C — The 25 Agents at a Glance", level=1)
free_table(
    ["Agent", "Cadence", "Function"],
    [
        ("file_renamer", "On demand", "OCR-renames PDF financial documents to your convention"),
        ("ar_checker", "Weekly", "Reconciles PPA invoices against QBO bank deposits"),
        ("bank_downloader", "Monthly", "Downloads bank statement PDFs (human completes MFA)"),
        ("cash_management", "Monthly", "Surplus/deficit analysis before next month's debt payments"),
        ("ppa_invoicing", "Monthly", "Generates per-entity PPA invoice email drafts"),
        ("om_manager", "Daily", "Monitoring alerts → triage → vendor dispatch drafts"),
        ("om_weekly", "Weekly", "6-tab Excel O&M report with $/kW-year benchmarking"),
        ("om_threads", "Daily", "Tracks vendor replies, quotes, and completions"),
        ("ap_checker", "Weekly", "Gmail AP intake → classify → parse → approval → file"),
        ("entity_calendar", "Daily", "Filing-deadline tracking and reminders"),
        ("infra_check", "Daily", "Health-checks every external API credential"),
        ("storage_monitor", "Daily", "BESS SOC cycling, availability, dispatch events"),
        ("bess_sizing", "On demand", "BESS sizing calculator (NPV/IRR)"),
        ("debt_register", "On demand", "Amortization schedules and payment tracking"),
        ("tax_equity", "On demand", "Partnership-flip tax equity engine"),
        ("sale_leaseback", "On demand", "SLB schedules, rent, purchase options, ASC 842"),
        ("dscr_monitor", "Monthly", "DSCR/CFADS/covenant compliance, breach flags"),
        ("reserve_manager", "Monthly", "Reserve balances vs aggregate requirements"),
        ("lender_packager", "On demand", "Lender compliance report packages"),
        ("pm_scheduler", "Daily", "PM templates → work orders → dispatch tickets"),
        ("contract_ledger", "Daily", "Contract critical dates and obligation reminders"),
        ("rec_tracker", "Monthly", "REC/SREC issuance + MACRS depreciation"),
        ("curtailment_tracker", "Monthly", "Lost-generation detection (record-only, never bills)"),
        ("meter_trueup", "Monthly", "Meter vs telemetry vs invoice integrity check"),
        ("market_feed", "Daily", "CAISO day-ahead LMP ingestion for benchmarking"),
    ],
    widths=(1.5, 1.0, 4.4),
)

para("— End of questionnaire —", italic=True, color=GREY)
para(
    "Return the completed document (plus attachments) to your onboarding engineer. Expect a follow-up working "
    "session to walk the credential vault handoff and confirm the agent activation plan.", size=9.5,
)

import os
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SIPP-Office-Manager-Customer-Intake-Questionnaire.docx")
doc.save(out)
print("saved", out)
