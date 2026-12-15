"""One mail backend per deployment, chosen in config — never in code.

W9 (2026-08-11): ``config/tenant.json -> mail_provider`` selects the single
deployment-wide backend (``"gmail"`` | ``"office365"``). Every mail pathway
goes through ``get_mail_provider(purpose=...)`` and NO caller passes a provider
name — a literal name would defeat the switch.

Per-purpose MAILBOXES are a separate concern and live beside it:
``mail_mailboxes``[purpose] -> ``mail_mailbox`` -> company-profile sender.
``office365`` REQUIRES a resolved mailbox: an app-only Graph token has no
``/me``. On Gmail the mailbox follows the CREDENTIAL, so the same ``purpose``
resolves ``credentials/token-<purpose>.json`` instead.

The ``._svc`` escape hatch is retired: W9.4 migrated every consumer onto the
protocol and W9.5 deleted the adapter, so the ratchet below is ZERO.

Two structural rules keep the guards from rotting, both learned the hard way
on this branch:

  * The consumer list is DERIVED, not hand-maintained. It was a hand-written
    five-file list that W9.4 grew past without updating, so ten of the fifteen
    consumers were unguarded and a hardcoded provider name in seven of them
    would not have failed the build.
  * Nothing here mutates module state without ``monkeypatch``. Three tests
    assigned ``factory._tenant_config`` directly (while *taking* a monkeypatch
    fixture they never used), leaving the factory pinned to a stub office365
    tenant with an empty mailbox resolver for the rest of the session.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Directories whose .py files are application consumers of the mail factory.
_CONSUMER_ROOTS = ("modules", "core", "dashboard", "scripts", "agents")


def _code(path: Path) -> str:
    src = path.read_text(encoding="utf-8", errors="replace")
    src = re.sub(r'("""|\'\'\')(?:.|\n)*?\1', "", src)
    return re.sub(r"#.*", "", src)


def _iter_sources():
    for root in _CONSUMER_ROOTS:
        base = ROOT / root
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if any(p in path.parts for p in ("__pycache__", "node_modules", ".git")):
                continue
            yield path


def _consumers() -> list[str]:
    """Every file that asks the factory for a provider — discovered, not listed.

    ``core/providers/mail/`` is excluded: it *is* the factory.
    """
    out = []
    for path in _iter_sources():
        rel = str(path.relative_to(ROOT))
        if rel.startswith("core/providers/mail/"):
            continue
        if "get_mail_provider(" in _code(path):
            out.append(rel)
    return sorted(out)


CONSUMERS = _consumers()


def test_the_consumer_list_is_not_empty():
    """If discovery silently matches nothing, every guard below passes
    vacuously — which is the failure mode a hand-written list already had."""
    assert len(CONSUMERS) >= 10, CONSUMERS


@pytest.mark.parametrize("rel", CONSUMERS)
def test_no_consumer_pins_a_provider_name(rel):
    """A literal provider name would make the tenant.json switch a no-op."""
    assert not re.search(r"get_mail_provider\(\s*['\"]", _code(ROOT / rel)), (
        f"{rel} passes a literal provider name to get_mail_provider(), so "
        "tenant.json -> mail_provider is ignored and the tenant cannot be "
        "moved by config"
    )


@pytest.mark.parametrize("rel", CONSUMERS)
def test_every_consumer_declares_its_purpose(rel):
    """``purpose=`` is how BOTH the mailbox (office365) and the credential
    (gmail) resolve. A missing purpose reads the default mailbox under
    delegation and falls through to ambient application-default credentials
    under plain OAuth — neither of which fails loudly."""
    squashed = re.sub(r"\s+", "", _code(ROOT / rel))
    assert "get_mail_provider(purpose=" in squashed, (
        f"{rel} calls get_mail_provider() without declaring purpose=; a "
        "consumer must state which flow it is so the mailbox and the token "
        "both resolve to that flow"
    )


@pytest.mark.parametrize("rel", CONSUMERS)
def test_no_consumer_hand_rolls_the_token_lookup(rel):
    """``token-<purpose>.json`` -> ``credentials.json`` belongs to the factory.

    While it did not, every caller copied the four lines and two of them
    (`6-vendor-reports.py`, `scrape-incorp.py`) omitted them, so those two
    silently addressed the default mailbox. A copy here is that bug waiting to
    recur; use ``get_mail_provider(purpose=...)``, or ``token_fallbacks=`` for
    the one flow that borrows another purpose's token.

    `run-ap-checker.py` is exempt: it points GDRIVE_OAUTH_TOKEN_FILE at
    token-ap.json because that token carries Drive scopes too. That is a
    STORAGE credential, and storage auth is not what this guard owns.
    """
    # Not a skip: a skip reads as "environment unavailable" and this is a
    # permanent, reasoned exemption that should stay visible as a pass.
    ALLOWED = {"modules/ap-checker/scripts/run-ap-checker.py"}
    if rel in ALLOWED:
        return

    # AST over regex, twice over. An earlier version required a quote
    # immediately before `token-`, so `ROOT + "/credentials/token-om.json"`
    # walked past it; dropping the anchor then flagged `3-dispatch.py`'s
    # "re-run OAuth, then upload credentials/token-om.json" — human guidance,
    # not a lookup. What matters is whether the literal FEEDS code.
    import ast
    HUMAN = {"print", "info", "warning", "error", "debug", "exception", "critical"}
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8", errors="replace"))

    # Prose, not code: strings spoken to a human (print/log) and docstrings.
    # Several of these files explain in their docstring which token the factory
    # now resolves for them, which is documentation of the fix, not the defect.
    spoken: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name in HUMAN:
                spoken.update(id(a) for a in ast.walk(node))
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            spoken.add(id(body[0].value))

    offenders = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and re.search(r"token-[a-z-]+\.json", node.value)
        and id(node) not in spoken
    ]
    assert not offenders, (
        f"{rel} lines {offenders}: builds a token-<purpose>.json path by hand — "
        "the factory owns that lookup (mail_token_path_for)"
    )


def test_no_module_reaches_the_raw_gmail_service():
    """The `_svc` escape hatch is RETIRED (W9.5).

    Any reference now is an unconditional Gmail lock-in: a config switch to
    office365 would find a module that no longer has a `_svc` to call.

    The predecessor of this test matched three hardcoded variable names
    (``client._svc`` / ``_client._svc`` / ``get_email_client(...)._svc``) and so
    did NOT catch ``provider._svc`` — which is the name W9.4 introduced in the
    very files it was written to protect. It matches any receiver now.

    The Drive store (`bank-downloader/scripts/migrate-statement-names.py`)
    legitimately names `store._svc` — that is the Drive provider, not mail.
    """
    ALLOWED = {"modules/bank-downloader/scripts/migrate-statement-names.py"}
    offenders = sorted(
        str(p.relative_to(ROOT))
        for p in (ROOT / "modules").rglob("*.py")
        if re.search(r"\w\._svc\b", _code(p))
        and str(p.relative_to(ROOT)) not in ALLOWED
    )
    assert not offenders, (
        f"{len(offenders)} module(s) still reach a raw provider service:\n  "
        + "\n  ".join(offenders)
        + "\nThe _svc escape hatch is retired (W9.5) — migrate onto MailProvider."
    )


def test_factory_reads_the_switch_from_tenant_config():
    """The switch lives in tenant.json keys mail_provider / mail_mailbox /
    mail_mailboxes. If that moves, every consumer above silently falls back to
    Gmail and nobody notices."""
    import inspect

    from core import google_delegation
    from core.providers.mail import factory

    src = inspect.getsource(factory)
    assert '"mail_provider"' in src
    assert 'get_config("tenant")' in src
    # The old office-config providers.mail.active key must be gone.
    assert 'get_config("office-config")' not in src
    assert "providers.mail.active" not in src

    # The mailbox keys are read by the shared resolver (see below), not by a
    # second copy inside the factory.
    resolver = inspect.getsource(google_delegation.mailbox_for_purpose)
    assert '"mail_mailboxes"' in resolver
    assert '"mail_mailbox"' in resolver


# ── mailbox resolution ──────────────────────────────────────────────────────


@pytest.fixture
def tenant(monkeypatch):
    """Stub tenant.json for both the factory and the delegation resolver.

    A fixture, not a bare assignment: the previous direct assignment to
    ``factory._tenant_config`` was never undone, so every later test in the
    session saw a stub office365 tenant.
    """
    def _apply(cfg: dict):
        from core import google_delegation
        from core.providers.mail import factory

        monkeypatch.setattr(factory, "_tenant_config", lambda: cfg)
        monkeypatch.setattr(google_delegation, "_tenant", lambda: cfg)
        monkeypatch.delenv("GMAIL_DELEGATED_USER", raising=False)
        return factory
    return _apply


def test_mailbox_resolution_order_per_purpose_then_default(tenant):
    factory = tenant({
        "mail_mailboxes": {"ap": "ap@x.com", "om": "om@x.com"},
        "mail_mailbox": "default@x.com",
    })
    assert factory.mail_mailbox_for("ap") == "ap@x.com"
    assert factory.mail_mailbox_for("unknown-purpose") == "default@x.com"


def test_mailbox_resolution_is_shared_with_gmail_delegation(tenant):
    """One resolver, both backends.

    ``mail_mailboxes`` was read only by the factory while Gmail's mailbox came
    from ``google_delegation``'s own copy, which knew only the older
    ``gmail_delegated_users`` key. Setting the documented W9 key on a Gmail
    tenant — the default backend — therefore did nothing at all.
    """
    from core.google_delegation import delegated_subject

    factory = tenant({
        "mail_provider": "gmail",
        "mail_mailboxes": {"om": "om-team@x.com"},
        "mail_mailbox": "default@x.com",
    })
    assert factory.mail_mailbox_for("om") == "om-team@x.com"
    assert delegated_subject("om") == "om-team@x.com"
    assert delegated_subject("unknown") == "default@x.com"


def test_the_older_gmail_delegation_keys_still_work(tenant):
    """W9 added keys; it must not strand a tenant already on the old ones."""
    from core.google_delegation import delegated_subject

    factory = tenant({
        "gmail_delegated_users": {"ap": "ap-legacy@x.com"},
        "gmail_delegated_user": "legacy-default@x.com",
    })
    assert delegated_subject("ap") == "ap-legacy@x.com"
    assert factory.mail_mailbox_for("ap") == "ap-legacy@x.com"
    assert factory.mail_mailbox_for("om") == "legacy-default@x.com"


def test_w9_keys_win_where_both_are_configured(tenant):
    factory = tenant({
        "mail_mailboxes": {"ap": "ap-new@x.com"},
        "gmail_delegated_users": {"ap": "ap-old@x.com"},
    })
    assert factory.mail_mailbox_for("ap") == "ap-new@x.com"


def test_unknown_purpose_falls_back_not_to_another_backend(tenant):
    """An unknown purpose must fall back to the DEFAULT MAILBOX on the SAME
    backend — never silently switch provider."""
    factory = tenant({"mail_provider": "office365", "mail_mailbox": "ops@x.com"})
    p = factory.get_mail_provider(purpose="no-such-flow", client=object())
    assert p.name == "office365"
    assert p._user_id == "ops@x.com"


def test_office365_requires_a_resolved_mailbox(tenant, monkeypatch):
    """App-only Graph has no /me. With no client injected and no config
    mailbox, get_mail_provider must refuse loudly rather than build a provider
    that would 400 on first use."""
    factory = tenant({"mail_provider": "office365"})
    # Stub the mailbox fallback to empty: on a configured tenant the
    # company-profile sender can resolve a mailbox, which is legitimate —
    # the guard is about there being NO mailbox at all.
    monkeypatch.setattr(factory, "mail_mailbox_for", lambda purpose: "")
    with pytest.raises(ValueError, match="office365"):
        factory.get_mail_provider(purpose="ap")


# ── credential resolution (the Gmail half of `purpose`) ─────────────────────


def test_gmail_purpose_resolves_the_per_purpose_token(tmp_path, tenant):
    factory = tenant({"mail_provider": "gmail"})
    (tmp_path / "token-ap.json").write_text("{}")
    (tmp_path / "credentials.json").write_text("{}")
    got = factory.mail_token_path_for("ap", credentials_dir=tmp_path)
    assert got == str(tmp_path / "token-ap.json")


def test_gmail_purpose_falls_back_to_the_shared_credentials_file(tmp_path, tenant):
    factory = tenant({"mail_provider": "gmail"})
    (tmp_path / "credentials.json").write_text("{}")
    got = factory.mail_token_path_for("ap", credentials_dir=tmp_path)
    assert got == str(tmp_path / "credentials.json")


def test_token_fallbacks_borrow_another_purposes_token(tmp_path, tenant):
    """cash-management has no mailbox of its own and borrows O&M's token —
    declared at the call site, resolved here, never re-implemented."""
    factory = tenant({"mail_provider": "gmail"})
    (tmp_path / "token-om.json").write_text("{}")
    (tmp_path / "credentials.json").write_text("{}")
    got = factory.mail_token_path_for("cash", ("om",), credentials_dir=tmp_path)
    assert got == str(tmp_path / "token-om.json")


def test_no_credentials_at_all_resolves_to_none(tmp_path, tenant):
    """``None`` is 'this machine has no Gmail credentials', which the provider
    reports. It must not be confused with 'use whatever ADC is lying around'."""
    factory = tenant({"mail_provider": "gmail"})
    assert factory.mail_token_path_for("ap", credentials_dir=tmp_path) is None


def test_gmail_provider_receives_both_purpose_and_token(tmp_path, tenant, monkeypatch):
    """The regression this pins: the factory took a ``purpose`` and, on the
    Gmail branch, dropped it entirely — no token path, no purpose. Under
    delegation that read the DEFAULT mailbox; under OAuth it built a Gmail
    service from ``google.auth.default()`` with no Gmail scope, so the failure
    surfaced only at the first API call."""
    from core.providers.mail import factory as f

    factory = tenant({"mail_provider": "gmail"})
    (tmp_path / "token-om.json").write_text("{}")
    monkeypatch.setattr(f, "CREDENTIALS_DIR", tmp_path)

    p = factory.get_mail_provider(purpose="om")
    assert p.name == "gmail"
    assert p._purpose == "om"
    assert p._credentials_path == str(tmp_path / "token-om.json")


def test_an_explicit_credentials_path_still_wins(tenant):
    factory = tenant({"mail_provider": "gmail"})
    p = factory.get_mail_provider(purpose="om", credentials_path="/tmp/pinned.json")
    assert p._credentials_path == "/tmp/pinned.json"


def test_delegation_prefers_the_explicit_purpose_over_the_token_filename(monkeypatch):
    """Under domain-wide delegation the impersonated mailbox used to be derived
    from the token FILENAME. With no token file the filename defaulted to
    "gmail", so the purpose was lost exactly when it mattered most."""
    from core.providers.mail.gmail_provider import GmailProvider
    import core.google_delegation as gd

    seen = {}
    monkeypatch.setattr(gd, "is_delegation_enabled", lambda: True)
    monkeypatch.setattr(gd, "build_gmail_service",
                        lambda scopes, purpose: seen.setdefault("purpose", purpose))

    GmailProvider(purpose="om")._get_service()
    assert seen["purpose"] == "om"


def test_gmail_ignores_a_mailbox_kwarg_rather_than_swallowing_it(tenant):
    """``mailbox`` is office365 addressing. GmailProvider would absorb it into
    **kwargs and ignore it, which reads as 'configured and honoured'."""
    factory = tenant({"mail_provider": "gmail"})
    p = factory.get_mail_provider(purpose="om", mailbox="someone@x.com",
                                  service=object())
    assert "mailbox" not in p._extra


# ── the env override ────────────────────────────────────────────────────────


def test_env_override_wins_over_tenant_json(tenant, monkeypatch):
    """`config/` is bind-mounted into the running dashboard and scheduler, so
    editing tenant.json to try the other backend mutates the live stack mid-run.
    SIPP_MAIL_PROVIDER is how one run switches without touching config."""
    factory = tenant({"mail_provider": "gmail"})
    assert factory.mail_provider_name() == "gmail"
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "office365")
    assert factory.mail_provider_name() == "office365"


def test_env_override_accepts_the_same_aliases(tenant, monkeypatch):
    factory = tenant({"mail_provider": "gmail"})
    for value, expected in (("outlook", "office365"), ("m365", "office365"),
                            ("graph", "office365"), ("google", "gmail")):
        monkeypatch.setenv("SIPP_MAIL_PROVIDER", value)
        assert factory.mail_provider_name() == expected


def test_an_invalid_env_override_raises_rather_than_falling_back(tenant, monkeypatch):
    """Silently ignoring a typo would be indistinguishable from 'not set', and
    the caller would quietly get the tenant's backend while believing it had
    switched."""
    factory = tenant({"mail_provider": "gmail"})
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "outlok")
    with pytest.raises(ValueError, match="SIPP_MAIL_PROVIDER"):
        factory.mail_provider_name()


def test_an_empty_env_override_is_ignored(tenant, monkeypatch):
    """An exported-but-empty var is 'not set', not an error."""
    factory = tenant({"mail_provider": "office365", "mail_mailbox": "ops@x.com"})
    monkeypatch.setenv("SIPP_MAIL_PROVIDER", "")
    assert factory.mail_provider_name() == "office365"


# ── protocol default audit (W11.1) ─────────────────────────────────────────


def _noop_defaults() -> list[tuple[str, int]]:
    """Concrete MailProvider defaults whose body is a pure no-op
    (``pass`` / ``return None`` / ``return []`` / ``return {}``).

    These are exactly the defaults the W11.1 audit must justify: a no-op is
    correct only where "this backend has no such concept" is a truthful answer
    (labels), and it is NOT truthful for threads — which is why get_thread
    raises instead and is therefore not listed here.
    """
    import ast

    tree = ast.parse((ROOT / "core/providers/mail/base.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "MailProvider")

    def _is_noop(statements: list[ast.stmt]) -> bool:
        # A docstring is a statement too (an Expr over a string constant);
        # strip it before judging the code body, or every documented method
        # looks like a two-statement body and nothing is ever flagged.
        if statements and isinstance(statements[0], ast.Expr) \
                and isinstance(statements[0].value, ast.Constant) \
                and isinstance(statements[0].value.value, str):
            statements = statements[1:]
        if len(statements) != 1:
            return False
        st = statements[0]
        if isinstance(st, ast.Pass):
            return True
        if isinstance(st, ast.Return):
            v = st.value
            if v is None or (isinstance(v, ast.Constant) and v.value is None):
                return True
            if isinstance(v, ast.List) and not v.elts:
                return True
            if isinstance(v, ast.Dict) and not v.keys:
                return True
        return False

    out = []
    for node in cls.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("__"):
            continue
        if any(isinstance(d, ast.Name) and d.id == "abstractmethod"
               for d in node.decorator_list):
            continue
        if _is_noop(node.body):
            out.append((node.name, node.lineno))
    return out


def test_every_concrete_noop_default_is_justified():
    """W11.1 guard: every concrete protocol default that silently does nothing
    must say *why* in its docstring (marker 'Base no-op'). A raise is always
    acceptable and needs no marker; a silent no-op without justification is
    exactly how get_thread's ``return {}`` hid a broken Graph thread scan."""
    import ast

    offenders = [
        (name, line) for name, line in _noop_defaults()
        if "Base no-op" not in (ast.get_docstring(_fn_node(name)) or "")
    ]
    assert not offenders, (
        f"{len(offenders)} MailProvider concrete default(s) silently do nothing "
        "without a 'Base no-op' justification:\n  "
        + "\n  ".join(f"{n} (line {l})" for n, l in offenders)
    )


def _fn_node(name: str):
    import ast

    tree = ast.parse((ROOT / "core/providers/mail/base.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "MailProvider")
    return next(n for n in cls.body
                if isinstance(n, ast.FunctionDef) and n.name == name)


def test_no_module_calls_get_full_message():
    """W11.3 ratchet: `get_full_message` is Gmail-only (returns Gmail's
    payload tree; Graph raises NotImplementedError naming the provider).
    Callers only needed headers/body/attachments, which the protocol's
    get_message(include_body=True)/fetch_attachments now provide — so no
    `modules/` file may reach for the raw Gmail shape anymore.

    This is the same derived-discovery pattern as `_svc`: scan every .py
    under modules/ for a `.get_full_message(` receiver call.
    """
    offenders = sorted(
        str(p.relative_to(ROOT))
        for p in (ROOT / "modules").rglob("*.py")
        if re.search(r"\.get_full_message\(", _code(p))
    )
    assert not offenders, (
        f"{len(offenders)} module(s) still call the Gmail-only "
        "get_full_message():\n  "
        + "\n  ".join(offenders)
        + "\nW11.3: use get_message(include_body=True) / fetch_attachments()."
    )


def test_get_thread_base_default_raises_loudly():
    """W11.1: a silent ``{}`` is indistinguishable from an empty thread, and
    the O&M recovery path keys on a 404 EXCEPTION to rediscover a stale draft
    id. The base default must raise, naming the provider, exactly like
    ``get_full_message`` does."""
    from core.providers.mail.base import MailProvider

    class _Bare(MailProvider):
        name = "bare-test"

        def fetch_messages(self, *a, **k):
            raise NotImplementedError

        def fetch_attachments(self, *a, **k):
            return []

        def send_message(self, *a, **k):
            return ""

        def close(self):
            return None

    with pytest.raises(NotImplementedError, match="_Bare"):
        _Bare().get_thread("any-thread-id")


def test_microsoft_get_thread_does_not_swallow_into_empty():
    """W11.1: MicrosoftProvider HAD an override that caught Exception and
    returned {} — visually 'implemented', behaviourally equal to the silent
    base default, and the O&M 404 recovery at 3-dispatch.py/4-monitor-threads.py
    never fired. No bare ``except: return {}`` may survive in get_thread."""
    import ast

    tree = ast.parse(
        (ROOT / "core/providers/mail/microsoft_provider.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "MicrosoftProvider")
    fn = next(n for n in cls.body
              if isinstance(n, ast.FunctionDef) and n.name == "get_thread")

    for node in ast.walk(fn):
        if isinstance(node, ast.ExceptHandler):
            body = node.body
            if (len(body) == 1 and isinstance(body[0], ast.Return)
                    and isinstance(body[0].value, ast.Dict)
                    and not body[0].value.keys):
                pytest.fail(
                    "MicrosoftProvider.get_thread swallows errors into {} — "
                    "the O&M thread-recovery path would never fire."
                )
