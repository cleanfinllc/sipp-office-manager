"""Every `pulumi up` against a live stack previews first and refuses deletions.

Operator decision 2026-08-16 (F-2 resolution): wire the dashboard-probe env
into the Pulumi program and deploy it via `pulumi up` — "but build extensive
guardrails to prevent deletion." The reference incident is recorded at
deploy.py:1852: a 2026-08-15 `--action all` against the already-live `acme`
stack deleted 31 resources (the whole LB chain, all IAP bindings, all 22
Cloud Scheduler triggers) before deletion_protection stopped it.

The existing `_refuse_if_bootstrap_preview_deletes` guards only the
skipCloudRun bootstrap path. A plain `--action up` ran `pulumi up --yes` with
NO delete guard at all. These tests pin the general guard:

  * destructive plan ops (delete, delete-replaced, replace,
    create-replacement) -> refuse, listing op + URN, naming --allow-deletes
  * preview itself failing -> refuse (flying blind into --yes on a live
    production stack is not acceptable; the bootstrap guard's lenient
    behavior is for a stack with nothing to lose)
  * --allow-deletes -> proceed, with the plan printed for the record
  * create/update/same-only plans -> proceed silently
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import deploy  # noqa: E402


def _fake_run_returning(plan: dict | None, returncode: int = 0):
    def _fake(cmd, **kw):
        assert "preview" in cmd, f"guard ran something other than preview: {cmd}"
        return SimpleNamespace(
            returncode=returncode,
            stdout=json.dumps(plan) if plan is not None else "",
            stderr="")
    return _fake


def _plan(*ops: str) -> dict:
    return {"steps": [
        {"op": op, "urn": f"urn:pulumi:acme::sipp::gcp:x::resource-{i}"}
        for i, op in enumerate(ops)]}


def test_a_delete_in_the_plan_refuses(monkeypatch, capsys):
    monkeypatch.setattr(deploy, "run", _fake_run_returning(_plan("same", "delete")))
    with pytest.raises(SystemExit) as exc:
        deploy._refuse_if_preview_deletes("acme", "gcp")
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "resource-1" in err and "--allow-deletes" in err


@pytest.mark.parametrize("op", ["delete-replaced", "replace", "create-replacement"])
def test_replacement_ops_also_refuse(monkeypatch, op):
    """A replace IS a delete — deletion_protection was the only thing that
    saved the Cloud Run service on 2026-08-15."""
    monkeypatch.setattr(deploy, "run", _fake_run_returning(_plan(op)))
    with pytest.raises(SystemExit):
        deploy._refuse_if_preview_deletes("acme", "gcp")


def test_preview_failure_refuses(monkeypatch):
    monkeypatch.setattr(deploy, "run", _fake_run_returning(None, returncode=1))
    with pytest.raises(SystemExit):
        deploy._refuse_if_preview_deletes("acme", "gcp")


def test_clean_plan_proceeds(monkeypatch):
    monkeypatch.setattr(
        deploy, "run", _fake_run_returning(_plan("same", "create", "update")))
    deploy._refuse_if_preview_deletes("acme", "gcp")   # must not raise


def test_allow_deletes_proceeds_but_prints_the_plan(monkeypatch, capsys):
    monkeypatch.setattr(deploy, "run", _fake_run_returning(_plan("delete")))
    deploy._refuse_if_preview_deletes("acme", "gcp", allow_deletes=True)
    out = capsys.readouterr()
    assert "resource-0" in out.out + out.err, "the sanctioned deletion left no record"


def test_action_up_routes_through_the_guard():
    """Source-level pin: the non-bootstrap up must call the general guard
    (the bootstrap path keeps its own tailored one)."""
    import inspect
    src = inspect.getsource(deploy.action_up)
    assert "_refuse_if_preview_deletes" in src, (
        "action_up no longer routes a live-stack `pulumi up` through the "
        "delete guard — the 2026-08-15 incident class is unguarded again"
    )


def test_cli_exposes_allow_deletes():
    src = (ROOT / "deploy.py").read_text(encoding="utf-8")
    assert "--allow-deletes" in src, "no CLI escape hatch for sanctioned deletions"
