"""
Office Manager — Web Dashboard
Flask app serving the status dashboard at http://localhost:5050
"""

from __future__ import annotations

import json
import os
import time
import sys
import hmac
from datetime import datetime
from pathlib import Path


# Tenant vendor map. Real data lives under config/local/ (gitignored); the
# legacy in-module copy is the fallback for deployments that predate the move.
# Writes always go to the local path so tenant data never lands in tracked files.
# A1: ROOT itself moves to dashboard/state.py; keep this entrypoint shim
# self-contained so `python dashboard/app.py` still works (sys.path[0] is the
# dashboard/ dir for a bare script run).
sys.path.insert(0, str(Path(__file__).parent.parent))

import structlog
import secrets
from core.logging_config import configure_logging, _bind_cloud_trace
configure_logging()
from markupsafe import escape as _escape
from flask import (Flask, jsonify, render_template, request as flask_request, session as flask_session, redirect)
# Several v2 (Wave 2+) route handlers reference the bare name `request`; it is
# re-exported by dashboard/state.py (see the A1 import below).
from flask_login import LoginManager, current_user, login_user as _login_user, logout_user as _logout_user
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect, generate_csrf, ValidationError

from db.connection import get_connection, shutdown_pool

# A1: shared dashboard state lives in dashboard.state (blueprints import it
# from there; this re-import also re-exports the names for any external caller
# — hence the noqa: F401 for names app.py itself no longer touches directly).
from dashboard.state import (  # noqa: F401
    AGENT_RUN_CONFIGS,
    CONFIG,
    CONFIG_PATH,
    DASHBOARD_START,
    ROOT,
    SERVICE_STARTS_PATH,
    SPLASH_DURATION_MS,
    VENDOR_MAP_PATH,
    VERSION,
    cloud_run_job_name,
    _IAP_CERTS_URL,
    _IAP_JWT_AUDIENCE,
    _JOB_MODULE_OVERRIDES,
    _LLM_CFG,
    _PF_ROLE_NAMES,
    _RUNNABLE_AGENTS,
    _SEED_PROMPTS,
    _TRIAGE_CACHE_TTL,
    _UNSET,
    _derive_vendor_from_sender,
    _flags_to_cli_args,
    _get_ap_inbox_root,
    _iap_actor,
    _invalidate_triage_cache,
    _parse_dt,
    _stream_local,
    _trigger_cloud_run_job,
    _triage_cache,
    _triage_cache_lock,
    _verified_iap_email,
    history,
    logger,
    request,
)

app = Flask(__name__)

# Per-request profiling — no-op unless SIPP_PROFILE=1 (see core/profiling.py)
from core.profiling import init_flask_profiler
init_flask_profiler(app)

# ── Auth configuration ──────────────────────────────────────────────────────
_AUTH_ENABLED = os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") != "0"
DASHBOARD_API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
_SECRET_KEY = os.environ.get("DASHBOARD_SECRET_KEY", "")

# S3 — auth-off in a cloud runtime is a misconfiguration that would expose the
# dashboard unauthenticated behind IAP-less ingress. The K_SERVICE/CLOUD_PLATFORM
# RuntimeError guards below live INSIDE `if _AUTH_ENABLED:` (they are about
# missing secrets), so an auth-off deploy skipped them entirely. This check is
# UNCONDITIONAL — module-load, before anything else can run.
def _cloud_auth_disabled_in_cloud() -> bool:
    return (
        os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0"
        and bool(os.environ.get("K_SERVICE") or os.environ.get("CLOUD_PLATFORM"))
    )


def _enforce_cloud_auth_guard() -> None:
    if _cloud_auth_disabled_in_cloud():
        raise RuntimeError(
            "Refusing to start: DASHBOARD_REQUIRE_AUTH=0 is not allowed in a "
            "cloud runtime (K_SERVICE/CLOUD_PLATFORM set)."
        )


_enforce_cloud_auth_guard()

if _AUTH_ENABLED:
    if not _SECRET_KEY:
        if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_PLATFORM"):
            raise RuntimeError(
                "DASHBOARD_SECRET_KEY must be set in Cloud Run. "
                "Create a secret in GCP Secret Manager and mount it."
            )
        _SECRET_KEY = secrets.token_hex(32)
        print("[dashboard] WARNING: DASHBOARD_SECRET_KEY not set — sessions will reset on restart.\n")
    if not DASHBOARD_API_KEY:
        if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_PLATFORM"):
            raise RuntimeError(
                "DASHBOARD_API_KEY must be set in Cloud Run. "
                "Create a secret in GCP Secret Manager and mount it."
            )
        DASHBOARD_API_KEY = secrets.token_urlsafe(32)
        print("\n[dashboard] WARNING: DASHBOARD_API_KEY not set.")
        print(f"[dashboard] Using temporary key for this session: {DASHBOARD_API_KEY}")
        print("[dashboard] Set DASHBOARD_API_KEY in your environment to persist it.\n")

app.config["SECRET_KEY"] = _SECRET_KEY
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("DASHBOARD_HTTPS"))
# Asset Terms AI ingestion uploads (in-memory staged then written straight to Drive).
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB

# ── Rate limiting (brute-force protection on auth endpoints) ─────────────────
# Storage: in-memory for single-instance; set RATELIMIT_STORAGE_URI=redis://...
# for multi-instance Cloud Run deployments.
_limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=[],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
    headers_enabled=True,
)

# ── CSRF protection (SOC2 CC6.6 / ISO A.14.1.3) ──────────────────────────────
# WTF_CSRF_CHECK_DEFAULT=False: don't auto-protect JSON API routes (already
# guarded by SameSite=Strict session cookies + X-API-Key header requirement).
# Form-based endpoints (login) validate the token explicitly via validate_csrf().
app.config["WTF_CSRF_CHECK_DEFAULT"] = False
app.config["WTF_CSRF_TIME_LIMIT"] = 3600           # 1-hour token expiry
app.config["WTF_CSRF_HEADERS"] = ["X-CSRFToken", "X-CSRF-Token"]
csrf = CSRFProtect(app)

# ── Flask-Login setup ────────────────────────────────────────────────────────
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login_page"

from core.auth import get_or_create_user, load_user_by_id, require_role
from core.audit_log import write_audit_event

@login_manager.user_loader
def _load_user(user_id: str):
    """Load a DashboardUser by primary key for Flask-Login."""
    try:
        return load_user_by_id(int(user_id))
    except Exception:
        return None

# ── Flask-Dance Google OAuth (optional — only if creds configured) ────────────
_GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
_GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")

if _GOOGLE_CLIENT_ID and _GOOGLE_CLIENT_SECRET:
    from flask_dance.contrib.google import make_google_blueprint

    _google_bp = make_google_blueprint(
        client_id=_GOOGLE_CLIENT_ID,
        client_secret=_GOOGLE_CLIENT_SECRET,
        scope=["openid", "https://www.googleapis.com/auth/userinfo.email",
               "https://www.googleapis.com/auth/userinfo.profile"],
        redirect_to="google_oauth_callback",
    )
    app.register_blueprint(_google_bp, url_prefix="/login/google")

_EXEMPT_PATHS = {"/health", "/login", "/api/auth/login", "/api/auth/login-local",
                 "/api/auth/logout",
                 "/login/google", "/login/google/authorized", "/login/google/callback"}

@app.before_request
def _bind_structlog_request_ctx():
    """Bind request metadata into structlog contextvars for every log line in this request."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        request_id=flask_request.headers.get("X-Request-Id", ""),
        method=flask_request.method,
        path=flask_request.path,
    )
    # Cloud Run injects X-Cloud-Trace-Context; binding the trace resource name
    # lets Cloud Logging join app logs to the request log that caused them.
    _bind_cloud_trace(flask_request.headers.get("X-Cloud-Trace-Context"))
    # Start of the request clock, read back by _record_dashboard_usage.
    flask_request._usage_t0 = time.perf_counter()






@app.before_request
def _enforce_auth():
    """Global auth gate — checked before every request."""
    if flask_request.path in _EXEMPT_PATHS:
        return None
    if not _AUTH_ENABLED:
        return None
    # Layer 1: GCP IAP — the identity comes from the VERIFIED assertion JWT, not
    # the plaintext X-Goog-Authenticated-User-Email header, so a spoofed header
    # cannot mint a session. Establishes a Flask-Login session so @require_role
    # checks against the user's actual roles (not implicit admin).
    if flask_request.headers.get("X-Goog-IAP-JWT-Assertion"):
        if not current_user.is_authenticated:
            email = _verified_iap_email()
            if not email:
                return jsonify({"error": "Unauthorized — invalid IAP assertion"}), 401
            from core.auth import get_or_create_iap_user
            user = get_or_create_iap_user(email)
            if user and user.is_active:
                _login_user(user)
            elif user and not user.is_active:
                return jsonify({"error": "Account deactivated"}), 403
            # If email lookup failed entirely, fall through and let Layer 3+
            # decide (no implicit admin grant)
        return None
    # Layer 2: API key header (programmatic clients)
    # S2: constant-time comparison — `==` on an API-key secret is
    # timing-attackable. compare_digest is constant-time for equal-length
    # strings and still cheap; the "key is non-empty" guard is kept so an
    # empty configured key never accepts a caller.
    supplied_key = str(flask_request.headers.get("X-API-Key") or "")
    if DASHBOARD_API_KEY and hmac.compare_digest(supplied_key, DASHBOARD_API_KEY):
        flask_session["api_key_auth"] = True
        return None
    # Layer 3: Flask-Login OAuth session
    if current_user.is_authenticated:
        return None
    # Layer 4: Legacy API-key-only session cookie
    if flask_session.get("authenticated"):
        return None
    # Unauthenticated — API clients get JSON 401; browser gets redirect
    if flask_request.path.startswith("/api/"):
        return jsonify({"error": "Unauthorized — provide X-API-Key header or log in at /login"}), 401
    return redirect("/login")

_CSRF_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/login-local", "/api/auth/logout"}


@app.before_request
def _enforce_csrf():
    """CSRF protection for cookie-session state changes (SOC2 CC6.6 / ISO A.14.1.3).

    SameSite=Strict is the primary control; this is defense in depth. Applies to
    browser/cookie sessions (Flask-Login or the api-key cookie login) and to the
    IAP-fronted session — a cross-site forgery cannot read the same-origin CSRF
    token even when the IAP assertion rides along. Clients presenting the
    ``X-API-Key`` header are exempt (a custom header is not a CSRF vector, and
    they carry no rendered token). The login endpoints validate their own token.
    """
    if not _AUTH_ENABLED:
        return None
    if flask_request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if flask_request.path in _CSRF_EXEMPT_PATHS:
        return None
    if flask_request.headers.get("X-API-Key"):
        return None
    is_cookie_session = (current_user.is_authenticated
                         or flask_session.get("authenticated")
                         or flask_request.headers.get("X-Goog-IAP-JWT-Assertion"))
    if not is_cookie_session:
        return None
    token = (flask_request.headers.get("X-CSRFToken")
             or flask_request.headers.get("X-CSRF-Token")
             or (flask_request.form.get("csrf_token", "") if not flask_request.is_json else "")
             or "")
    try:
        from flask_wtf.csrf import validate_csrf
        validate_csrf(token)
    except ValidationError:
        return jsonify({"error": "CSRF validation failed — reload the page and retry."}), 400
    return None


@app.after_request
def _record_dashboard_usage(response):
    """Record what a human just did, for the autonomous loop to learn from.

    Registered BEFORE the security-header hook so a failure here cannot cost
    the response its headers (Flask runs after_request handlers in reverse
    registration order, so this one runs last). core/usage_tracker.record
    swallows its own errors as well — belt and braces, because this runs on
    every single response and telemetry must never fail a user's request.
    """
    try:
        from core.usage_tracker import record
        started = getattr(flask_request, "_usage_t0", None)
        duration_ms = int((time.perf_counter() - started) * 1000) if started else None
        actor = None
        try:
            actor = _verified_iap_email() or (
                current_user.email if current_user.is_authenticated else None
            )
        except Exception:
            actor = None
        record(flask_request.method, flask_request.path,
               response.status_code, duration_ms, identity=actor)
    except Exception:
        pass
    return response


@app.after_request
def _set_security_headers(response):
    """Add security response headers to every reply."""
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Never cache the dynamic HTML document or JSON API — only static assets
    # (served from /static with their own headers) may be cached. This prevents
    # the browser from showing a stale dashboard after a redeploy.
    if response.mimetype in ("text/html", "application/json"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    if os.environ.get("DASHBOARD_HTTPS"):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://unpkg.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
        "img-src 'self' data:; "
        "connect-src 'self' https://unpkg.com https://cdnjs.cloudflare.com; "
        "frame-ancestors 'none';"
    )
    return response

# ── Auth endpoints ──────────────────────────────────────────────────────────

_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SIPP Office Manager — Sign in</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#0f1117;color:#e2e8f0;display:flex;align-items:center;
     justify-content:center;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}
.card{background:#1e2535;border:1px solid #2d3748;border-radius:12px;padding:40px;width:360px}
h1{font-size:1.15rem;font-weight:700;margin-bottom:8px}
.sub{color:#64748b;font-size:.85rem;margin-bottom:28px}
label{display:block;font-size:.8rem;color:#94a3b8;font-weight:600;
      text-transform:uppercase;letter-spacing:.06em;margin-bottom:6px}
input[type=password],input[type=email],input[type=text]{width:100%;padding:10px 12px;background:#0f1117;
  border:1px solid #2d3748;border-radius:6px;color:#e2e8f0;font-size:.95rem;outline:none;margin-bottom:14px}
input[type=password]:focus,input[type=email]:focus{border-color:#3b82f6}
button{width:100%;padding:11px;background:#3b82f6;color:#fff;
       border:none;border-radius:6px;font-size:.95rem;font-weight:600;cursor:pointer}
button:hover{background:#2563eb}
.err{color:#f87171;font-size:.85rem;margin-top:14px;text-align:center}
.divider{display:flex;align-items:center;gap:10px;color:#475569;font-size:.78rem;margin:20px 0}
.divider hr{flex:1;border:none;border-top:1px solid #2d3748}
</style></head>
<body><div class="card">
<h1>SIPP Office Manager</h1>
<p class="sub">Solar asset management dashboard</p>
<form method="POST" action="/api/auth/login">
  <input type="hidden" name="csrf_token" value="{csrf_token}">
  <label for="k">API Key</label>
  <input id="k" type="password" name="api_key" placeholder="Enter API key" autofocus>
  <button type="submit">Sign in with API Key</button>
  {error_block}
</form>
<div class="divider"><hr><span>or sign in with password</span><hr></div>
<div>
  <label for="lp-email">Email</label>
  <input id="lp-email" type="email" placeholder="you@example.com">
  <label for="lp-pw">Password</label>
  <input id="lp-pw" type="password" placeholder="Password">
  <button type="button" onclick="doLocalLogin()">Sign In</button>
  <div id="lp-err" class="err" style="display:none"></div>
</div>
<script>
async function doLocalLogin(){
  var email=document.getElementById('lp-email').value.trim();
  var pw=document.getElementById('lp-pw').value;
  var errEl=document.getElementById('lp-err');
  errEl.style.display='none';
  if(!email||!pw){errEl.textContent='Email and password required.';errEl.style.display='block';return;}
  try{
    var r=await fetch('/api/auth/login-local',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:email,password:pw})});
    var d=await r.json();
    if(r.ok&&d.ok){window.location.href='/';}
    else{errEl.textContent=d.error||'Sign-in failed.';errEl.style.display='block';}
  }catch(e){errEl.textContent='Network error — try again.';errEl.style.display='block';}
}
document.getElementById('lp-pw').addEventListener('keydown',function(e){if(e.key==='Enter')doLocalLogin();});
</script>
</div></body></html>"""

@app.route("/login/google/callback")
def google_oauth_callback():
    """Flask-Dance redirects here after successful Google OAuth."""
    if not _GOOGLE_CLIENT_ID:
        return redirect("/login")
    from flask_dance.contrib.google import google
    if not google.authorized:
        return redirect("/login?error=oauth_failed")
    resp = google.get("/oauth2/v2/userinfo")
    if not resp.ok:
        return redirect("/login?error=oauth_failed")
    info = resp.json()
    email = info.get("email", "")
    google_id = info.get("id", "")
    if not email:
        return redirect("/login?error=oauth_failed")
    user = get_or_create_user(
        email=email,
        google_id=google_id,
        display_name=info.get("name", ""),
    )
    if user is None:
        # Domain not allowed
        return redirect("/login?error=wrong_domain")
    if not user.is_active:
        # Pending admin approval
        return redirect("/login?error=pending_approval")
    _login_user(user)
    flask_session["authenticated"] = True
    flask_session.permanent = False
    write_audit_event("login", actor=email, ip_address=flask_request.remote_addr,
                      detail="google_oauth")
    return redirect("/")

@app.route("/login")
def login_page():
    if current_user.is_authenticated or flask_session.get("authenticated"):
        return redirect("/")
    # Behind GCP IAP the user has already authenticated with Google at the load
    # balancer. /login is auth-exempt (so _enforce_auth's IAP bridge is skipped),
    # which would otherwise leave them staring at this fallback form. Bridge the
    # IAP identity here and send them straight to the dashboard. The error guard
    # prevents a redirect loop for inactive accounts.
    if (_AUTH_ENABLED and flask_request.headers.get("X-Goog-IAP-JWT-Assertion")
            and not flask_request.args.get("error")):
        iap_email = _verified_iap_email()
        from core.auth import get_or_create_iap_user
        user = get_or_create_iap_user(iap_email)
        if user and user.is_active:
            _login_user(user)
            return redirect("/")
        if user and not user.is_active:
            return redirect("/login?error=pending_approval")
    # Show Google Sign-In button if OAuth is configured
    google_btn = ""
    if _GOOGLE_CLIENT_ID:
        google_btn = """
        <div style="margin-top:18px;text-align:center">
          <a href="/login/google" style="display:inline-flex;align-items:center;gap:8px;
             background:#fff;color:#3c4043;padding:10px 20px;border-radius:6px;
             text-decoration:none;font-size:.9rem;font-weight:500;border:1px solid #dadce0">
            <svg width="18" height="18" viewBox="0 0 48 48"><path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/><path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/><path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/><path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/></svg>
            Sign in with Google
          </a>
        </div>
        <div style="text-align:center;color:#475569;font-size:.78rem;margin:10px 0">— or —</div>
        """
    error_msg = flask_request.args.get("error", "")
    error_block = ""
    if error_msg == "pending_approval":
        error_block = '<div class="err">Account pending approval — contact your administrator.</div>'
    elif error_msg == "wrong_domain":
        _allowed_domain = os.environ.get("OAUTH_ALLOWED_DOMAIN", "your company domain")
        error_block = f'<div class="err">Sign-in restricted to @{_allowed_domain} accounts.</div>'
    elif error_msg == "oauth_failed":
        error_block = '<div class="err">Google sign-in failed — please try again.</div>'
    return _LOGIN_HTML.replace("{csrf_token}", generate_csrf()).replace(
        "{error_block}", error_block).replace('</form>', google_btn + '</form>')

@app.route("/api/auth/login", methods=["POST"])
@_limiter.limit("10 per minute; 30 per hour")
def api_auth_login():
    """Accept API key via form POST or JSON body; set session cookie on success."""
    if flask_request.is_json:
        key = (flask_request.json or {}).get("api_key", "")
    else:
        # Validate CSRF token for HTML form submissions
        try:
            from flask_wtf.csrf import validate_csrf
            validate_csrf(flask_request.form.get("csrf_token", ""))
        except ValidationError:
            err = '<div class="err">Security validation failed — please reload the page and try again.</div>'
            return _LOGIN_HTML.replace("{csrf_token}", generate_csrf()).replace(
                "{error_block}", err).replace('</form>', '</form>'), 403
        key = flask_request.form.get("api_key", "")
    ip = flask_request.remote_addr
    # S2: constant-time comparison on the login form key too.
    if not _AUTH_ENABLED or (DASHBOARD_API_KEY and hmac.compare_digest(str(key or ""), DASHBOARD_API_KEY)):
        flask_session["authenticated"] = True
        flask_session["api_key_auth"] = True
        flask_session.permanent = False
        write_audit_event("login", actor="api_key", ip_address=ip)
        if flask_request.is_json:
            return jsonify({"ok": True})
        return redirect("/")
    write_audit_event("auth_failure", actor="api_key", ip_address=ip,
                      detail="Invalid API key")
    if flask_request.is_json:
        return jsonify({"error": "Invalid API key"}), 401
    err = '<div class="err">Invalid API key - try again</div>'
    return _LOGIN_HTML.replace("{error_block}", err), 401

@app.route("/api/auth/login-local", methods=["POST"])
@_limiter.limit("10 per minute; 30 per hour")
def api_auth_login_local():
    """Authenticate with email + password (local accounts created by admin)."""
    from core.auth import authenticate_local_user
    data = flask_request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    ip = flask_request.remote_addr
    user = authenticate_local_user(email, password)
    if not user:
        write_audit_event("auth_failure", actor=email or "unknown", ip_address=ip,
                          detail="Invalid local credentials")
        return jsonify({"error": "Invalid email or password"}), 401
    _login_user(user)
    flask_session["authenticated"] = True
    flask_session.permanent = False
    write_audit_event("login", actor=user.email, ip_address=ip, detail="local_password")
    return jsonify({"ok": True})

@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    actor = getattr(current_user, "email", None) or ("api_key" if flask_session.get("api_key_auth") else None)
    write_audit_event("logout", actor=actor, ip_address=flask_request.remote_addr)
    _logout_user()
    flask_session.clear()
    if flask_request.is_json:
        return jsonify({"ok": True})
    return redirect("/login")

# ── End auth configuration ──────────────────────────────────────────────────

# A run row is created before the agent starts and updated when it ends, so a
# container rebuild mid-run strands it at 'running' and the dashboard shows an
# agent that appears to be executing when no such process exists. Job #951 sat
# that way for hours. Reaping is age-thresholded because office_manager.py and
# the scheduler create 'running' rows too — the dashboard must not close a run
# that another process is legitimately still executing.
try:
    history.reap_orphaned_runs()
except Exception:      # never let startup housekeeping stop the dashboard
    logger.exception("Orphaned-run reaper failed at startup")



# Map of agent_key → AGENT_MODULE override for Cloud Run jobs that share one
# image but run a different module (e.g. om_weekly/om_threads reuse sipp-om-manager).
_NO_RUN_AGENTS: set = set()  # all remaining agents in the main grid have run buttons


# ── API endpoints ──────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    """Health check endpoint for Cloud Run / Docker HEALTHCHECK."""
    db_status = "error"
    conn = None
    try:
        conn = get_connection("office_manager")
        conn.execute("SELECT 1 AS n").fetchone()
        db_status = "postgres"
    except Exception:
        db_status = "error"
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    ok = db_status != "error"
    # build: which source this image was built from. A container left running
    # across a fix serves the OLD code, and its failures read as live bugs —
    # curtailment run #902 failed 3 minutes after its fix was committed. This
    # makes that answerable without archaeology.
    try:
        from core.build_info import staleness
        build = staleness()
    except Exception:
        build = {}
    return jsonify({
        "status": "ok" if ok else "error",
        "db": db_status,
        "timestamp": datetime.now().isoformat(),
        "version": VERSION,
        "build": build,
    }), 200 if ok else 503

# ── Pool teardown ────────────────────────────────────────────────────────────
import atexit
atexit.register(shutdown_pool)

@app.route("/api/auth/me")
def api_auth_me():
    """Return current user info for the session."""
    if current_user.is_authenticated:
        return jsonify({"authenticated": True, "user": current_user.to_dict()})
    if flask_session.get("api_key_auth"):
        return jsonify({"authenticated": True, "user": {
            "id": None, "email": "", "display_name": "API Key User",
            "roles": ["admin"], "portfolio_roles": {},
            "is_platform_admin": True, "is_api_key": True,
        }})
    return jsonify({"authenticated": False, "user": None})


@app.route("/api/auth/csrf-token")
def api_auth_csrf_token():
    """A fresh CSRF token for the CURRENT session.

    The dashboard is a single page that stays open for hours, and it reads its
    token once from <meta name="csrf-token"> at load. WTF_CSRF_TIME_LIMIT is one
    hour (a SOC2 control — kept), so every Approve / Dismiss / Parse clicked more
    than an hour after the page loaded failed with "CSRF validation failed"
    (2026-10-14: page loaded 16:04Z, Approve at 19:22Z → three 400s). The client
    fetch wrapper calls this on that rejection and retries once.

    Safe to expose: a GET with no side effect, the token is bound to the
    caller's own session, and a cross-site page cannot read the response
    (same-origin policy) — which is the property CSRF protection relies on.
    """
    return jsonify({"csrf_token": generate_csrf()})


# ── Phase 7: Portfolio dimension ──────────────────────────────────────────────
# Portfolio-scope helpers were extracted to dashboard/scope.py; the domain
# blueprints import them from there. app.py no longer references them directly.




# ── Phase 9: asset terms, expected-vs-actual, guarantees, pack download ───────


@app.route("/run/<int:run_id>")
@require_role("admin", "finance", "field_ops", "analyst")
def run_detail_page(run_id):
    from dashboard.scope import _redact_run
    run = _redact_run(history.get_run(run_id))
    if not run:
        return "<h2 style='font-family:sans-serif;padding:40px'>Run not found</h2>", 404
    STATUS_ICONS = {"success":"✅","failure":"❌","warning":"⚠️","partial":"🟡","running":"🔄"}
    RISK_COLOR   = {"low":"#4ade80","medium":"#fbbf24","high":"#f87171"}
    status   = run.get("status", "")
    icon     = STATUS_ICONS.get(status, "?")
    risk     = run.get("risk_level", "low")
    color    = RISK_COLOR.get(risk, "#e2e8f0")
    agent_name   = _escape(run.get("agent_name") or "")
    e_status     = _escape(status)
    e_risk       = _escape(risk.upper())
    e_triggered  = _escape(run.get("triggered_by") or "manual")
    e_reviewed   = _escape(run.get("reviewed_by") or "—")
    findings = "".join(f"<li>{_escape(f)}</li>" for f in (run.get("key_findings") or []))
    actions  = "".join(f"<li>{_escape(a)}</li>" for a in (run.get("action_items") or []))
    stdout   = (run.get("stdout_tail") or "").strip().replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
    started  = (run.get("started_at") or "")[:19].replace("T"," ")
    dur      = f"{run['duration_secs']:.1f}s" if run.get("duration_secs") else "—"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<title>Run #{run_id} — {agent_name}</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#0f1117;color:#e2e8f0;padding:32px;max-width:760px;margin:0 auto}}
  a{{color:#60a5fa;text-decoration:none}}a:hover{{text-decoration:underline}}
  h1{{font-size:1.3rem;margin-bottom:24px}}
  .row{{display:flex;gap:16px;margin-bottom:10px;font-size:.9rem}}
  .lbl{{color:#64748b;min-width:120px;font-weight:600}}
  .val{{color:#e2e8f0}}
  ul{{padding-left:20px;margin:8px 0}}
  li{{padding:3px 0;color:#94a3b8;font-size:.88rem}}
  .section{{margin-top:24px}}
  .section h2{{font-size:.85rem;color:#64748b;text-transform:uppercase;letter-spacing:.08em;border-bottom:1px solid #2d3748;padding-bottom:6px;margin-bottom:12px}}
  pre{{background:#1e2535;border:1px solid #2d3748;border-radius:8px;padding:14px;font-size:.78rem;color:#94a3b8;white-space:pre-wrap;word-break:break-all;max-height:300px;overflow-y:auto}}
  .badge{{display:inline-block;font-size:.75rem;padding:2px 10px;border-radius:9999px;font-weight:600}}
  .success{{background:#14532d;color:#4ade80}}.failure{{background:#450a0a;color:#f87171}}
  .warning{{background:#451a03;color:#fbbf24}}.partial{{background:#3f2b00;color:#fbbf24}}
</style></head><body>
<p><a href="/">&larr; Back to dashboard</a></p>
<h1>{icon} Run #{run_id} &mdash; {agent_name}</h1>
<div class="row"><span class="lbl">Status</span><span class="val"><span class="badge {e_status}">{icon} {e_status}</span></span></div>
<div class="row"><span class="lbl">Risk</span><span class="val" style="color:{color}">{e_risk}</span></div>
<div class="row"><span class="lbl">Started</span><span class="val">{started}</span></div>
<div class="row"><span class="lbl">Duration</span><span class="val">{dur}</span></div>
<div class="row"><span class="lbl">Triggered by</span><span class="val">{e_triggered}</span></div>
<div class="row"><span class="lbl">Reviewed by</span><span class="val">{e_reviewed}</span></div>
    {f'<div class="row"><span class="lbl">Headline</span><span class="val">{_escape(run["headline"])}</span></div>' if run.get("headline") else ""}
    {f'<div class="row"><span class="lbl">Summary</span><span class="val" style="line-height:1.7">{_escape(run["full_summary"])}</span></div>' if run.get("full_summary") else ""}
{f'<div class="section"><h2>Findings</h2><ul>{findings}</ul></div>' if findings else ""}
{f'<div class="section"><h2>Action Items</h2><ul style="color:#fbbf24">{actions}</ul></div>' if actions else ""}
{f'<div class="section"><h2>Output Tail</h2><pre>{stdout}</pre></div>' if stdout else ""}
</body></html>"""






# ── O&M Console API ───────────────────────────────────────────────────────────


# ── AR Aging API ─────────────────────────────────────────────────────────────


# ── Cash Management API ───────────────────────────────────────────────────────


# ── AP Console API ────────────────────────────────────────────────────────────



# ── Tier 4: Inbox Triage Endpoints ────────────────────────────────────────────



# ── AP Inbox Triage cache ────────────────────────────────────────────────────



# ── Inverter Health Matrix API ────────────────────────────────────────────────


# ── User Quick-Prompts API ────────────────────────────────────────────────────



# ── Dashboard HTML ─────────────────────────────────────────────────────────────

# ── Finance API routes (Wave 1) ──────────────────────────────────────────────


# ── Storage API routes (Wave 1) ──────────────────────────────────────────────


@app.route("/")
def index():
    if not _AUTH_ENABLED:
        # Local/dev mode (DASHBOARD_REQUIRE_AUTH=0): no login, full admin so
        # every tab renders. Empty roles here would hide all tabs client-side.
        user_ctx = {"id": None, "email": "", "display_name": "Admin",
                    "roles": ["admin", "finance", "field_ops", "analyst"],
                    "portfolio_roles": {}, "is_platform_admin": True,
                    "is_api_key": False}
    elif current_user.is_authenticated:
        user_ctx = current_user.to_dict()
    elif flask_session.get("api_key_auth"):
        user_ctx = {"id": None, "email": "", "display_name": "API Key User",
                    "roles": ["admin"], "portfolio_roles": {},
                    "is_platform_admin": True, "is_api_key": True}
    else:
        user_ctx = {"id": None, "email": "", "display_name": "Admin",
                    "roles": [], "portfolio_roles": {},
                    "is_platform_admin": False, "is_api_key": False}
    return render_template("dashboard.html", splash_ms=SPLASH_DURATION_MS,
                                  current_user_json=json.dumps(user_ctx))

PORT = int(CONFIG.get("dashboard_port", 5050))


# ═══════════════════════════════════════════════════════════════
# Wave 2 — Billing, Budget, Contracts API Routes
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
# Wave 3 — Storage Econ + O&M Field API Routes
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
# Wave 4+5 — Monitoring + Accounting API Routes
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
# Wave 4 — Monitoring breadth: A2 performance, A3 alert quality, C3 warranty
# ═══════════════════════════════════════════════════════════════



# ═══════════════════════════════════════════════════════════════
# Wave 1/5 — F6 lender report packs, E2 PO register + 3-way match status
# ═══════════════════════════════════════════════════════════════


# ── P3: Integration endpoints ──────────────────────────────────────────


# ── Phase 11: Monitoring Intelligence API ────────────────────────────────────


# ── Register domain blueprints (extracted route groups) ──────────────────────
def _register_domain_blueprints():
    """Import the domain blueprints and attach them to the app.

    The blueprints import shared state from ``dashboard.app``. That only works
    when this module is imported under its package name (gunicorn's
    ``dashboard.app:app``, or ``office_manager.py`` importing it). Registering
    while this file is executing as the ``__main__`` script would import a
    *second* ``dashboard.app`` module and deadlock on a circular import — so the
    script entrypoint below re-imports the package module instead.
    """
    from dashboard.blueprints.admin import admin_bp
    from dashboard.blueprints.om import om_bp
    from dashboard.blueprints.ap import ap_bp
    from dashboard.blueprints.finance import finance_bp
    from dashboard.blueprints.performance import performance_bp
    from dashboard.blueprints.ops import ops_bp
    from dashboard.blueprints.terms_ingest import terms_ingest_bp

    for _domain_bp in (admin_bp, om_bp, ap_bp, finance_bp, performance_bp,
                       ops_bp, terms_ingest_bp):
        app.register_blueprint(_domain_bp)


if __name__ != "__main__":
    _register_domain_blueprints()

if __name__ == "__main__":
    # Thin launcher: re-import as the package module so there is a single
    # dashboard.app instance (with blueprints registered) and serve it.
    import argparse

    _argp = argparse.ArgumentParser()
    _argp.add_argument("--port", type=int, default=PORT)
    _cli_args, _ = _argp.parse_known_args()
    from dashboard.app import app as _app
    _app.run(host="0.0.0.0", port=_cli_args.port, debug=False)
