"""Cash management --dry-run writes nothing to cash_payments (OPEN_WORK §16).

--dry-run is documented as "skip Cloud SQL writes", but the payments preflight
ran before anything looked at the flag: the JSON seed upserted and the
previous-month fallback INSERTed. A dry run now plans the same rows through a
read-only twin and hands them to the report in a file nothing seeds from.

The equivalence test runs the REAL path and the dry-run twin against the same
fake database and requires the plan to be exactly what the real run inserts.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "cash-management" / "scripts"
MONTH, PREV = "2027-02", "2027-01"
LLCS = {"Pine Hollow Solar LLC": {}, "Fairhaven Solar LLC": {}}


def _prev_row(project_co, amount):
    return {"project_co": project_co, "payment_type": "sale_leaseback",
            "amount": amount, "payee": "Lessor", "due_day": 25, "notes": None}


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeDB:
    """cash_payments as {month: {project_co: row}}; records every write."""

    def __init__(self, table):
        self.table = table
        self.writes = []
        self.commits = 0

    def __call__(self, db):          # stands in for _get_db_conn(db)
        return self

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith(("INSERT", "UPDATE", "DELETE")):
            self.writes.append((s.split()[0], params))
            month, project_co, ptype, amount, payee, due_day, notes, source = params
            self.table.setdefault(month, {})[project_co] = {
                "project_co": project_co, "payment_type": ptype, "amount": amount,
                "payee": payee, "due_day": due_day, "notes": notes, "source": source}
            return _Cur([])
        month = params[0]
        rows = list(self.table.get(month, {}).values())
        if "COUNT(*)" in s:
            return _Cur([{"n": len(rows)}])
        return _Cur([{**{"source": None}, **r} for r in rows])

    def commit(self):
        self.commits += 1

    def close(self):
        pass


class _Log:
    def __getattr__(self, _name):
        return lambda *a, **k: None


@pytest.fixture
def runner(tmp_path, monkeypatch):
    name = "_cash_run_dry"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "run-cash-management.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BASE_DIR", tmp_path)
    # One LLC has a schedule row for the month, the other is carried forward.
    monkeypatch.setattr(mod, "_schedule_amount",
                        lambda co, m: 19_000.0 if co.startswith("Pine") else None)
    yield mod
    sys.modules.pop(name, None)


def _table():
    return {PREV: {"Pine Hollow Solar LLC": _prev_row("Pine Hollow Solar LLC", 18_250.00),
                   "Fairhaven Solar LLC": _prev_row("Fairhaven Solar LLC", 9_100.00)}}


def test_dry_run_fallback_plans_rows_and_writes_none(runner, monkeypatch, tmp_path):
    db = _FakeDB(_table())
    monkeypatch.setattr(runner, "_get_db_conn", db)

    out = runner._plan_payments_dry_run(MONTH, {"llcs": LLCS}, _Log())

    assert db.writes == [] and db.commits == 0
    assert MONTH not in db.table
    assert out == tmp_path / "payments" / f"{MONTH}_payments.dryrun.json"
    assert not (tmp_path / "payments" / f"{MONTH}_payments.json").exists(), \
        "the canonical file is a seed source: a dry run must never create it"
    plan = json.loads(out.read_text())
    assert plan["Pine Hollow Solar LLC"]["amount"] == 19_000.0
    assert plan["Pine Hollow Solar LLC"]["source"] == "schedule"
    assert plan["Fairhaven Solar LLC"]["source"] == f"fallback_from_{PREV}"


def test_dry_run_plans_exactly_what_the_real_run_inserts(runner, monkeypatch):
    real = _FakeDB(_table())
    monkeypatch.setattr(runner, "_get_db_conn", real)
    assert runner._ensure_payments_in_db(MONTH, {"llcs": LLCS}, _Log())
    inserted = {co: {k: r[k] for k in ("amount", "notes", "source", "payee", "due_day")}
                for co, r in real.table[MONTH].items()}

    dry = _FakeDB(_table())
    monkeypatch.setattr(runner, "_get_db_conn", dry)
    plan = json.loads(runner._plan_payments_dry_run(MONTH, {"llcs": LLCS}, _Log()).read_text())
    planned = {co: {k: plan[co][k] for k in ("amount", "notes", "source", "payee", "due_day")}
               for co in LLCS}

    assert real.writes and not dry.writes
    assert planned == inserted


def test_dry_run_reads_the_json_seed_without_upserting_it(runner, monkeypatch, tmp_path):
    seed = tmp_path / "payments" / f"{MONTH}_payments.json"
    seed.parent.mkdir()
    seed.write_text(json.dumps({"_month": MONTH, **{
        co: {"payment_type": "sale_leaseback", "amount": 1.0, "payee": "L", "due_day": 1}
        for co in LLCS}}))
    db = _FakeDB({})
    monkeypatch.setattr(runner, "_get_db_conn", db)

    plan = json.loads(runner._plan_payments_dry_run(MONTH, {"llcs": LLCS}, _Log()).read_text())

    assert db.writes == []
    assert {plan[co]["source"] for co in LLCS} == {"seed_from_json"}


def test_dry_run_with_nothing_to_plan_returns_none(runner, monkeypatch):
    monkeypatch.setattr(runner, "_get_db_conn", _FakeDB({}))
    assert runner._plan_payments_dry_run(MONTH, {"llcs": LLCS}, _Log()) is None


def test_main_dry_run_never_calls_the_writer_and_feeds_the_plan_to_the_report(
        runner, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "get_config", lambda name: {
        "entities": {"entities": [{"legal_name": co, "bank_id": "b1"} for co in LLCS]},
        "banks": {"banks": [{"id": "b1"}]}}[name])
    monkeypatch.setattr(runner, "_get_db_conn", _FakeDB(_table()))
    monkeypatch.setattr(runner, "_ensure_payments_in_db",
                        lambda *a, **k: pytest.fail("dry run reached the DB writer"))
    monkeypatch.setattr(runner, "_ensure_payments_json",
                        lambda *a, **k: pytest.fail("dry run wrote the canonical seed file"))
    steps = []
    monkeypatch.setattr(runner, "run_step",
                        lambda name, script, args, logger: steps.append((script, args)) or True)
    monkeypatch.setattr(sys, "argv", ["run-cash-management.py", "--month", MONTH,
                                      "--dry-run", "--no-email"])

    runner.main()

    report = dict(steps)["2-build-report.py"]
    assert report[report.index("--payments-file") + 1] == str(
        tmp_path / "payments" / f"{MONTH}_payments.dryrun.json")
    assert "--dry-run" in dict(steps)["1-fetch-balances.py"]


def test_build_report_accepts_a_payments_file():
    src = (SCRIPTS / "2-build-report.py").read_text()
    assert '"--payments-file"' in src
