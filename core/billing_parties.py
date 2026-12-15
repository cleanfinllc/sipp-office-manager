"""Billing-party lookup for the file renamer — config-backed and self-extending.

Two halves, deliberately in two files:

* the CURATED seed, ``config/billing-parties.json`` (three-tier resolved, so a
  real tenant's list lives in ``config/local/``). Humans own this one; nothing
  here ever rewrites it.
* the LEARNED additions, written by the renamer when Gemini identifies a biller
  the seed does not know. Machine-owned, and kept separate precisely so an
  automatic append can never clobber a hand-edited file.

Why this module is in ``core/`` rather than the renamer: ``core/`` is baked into
every image while ``modules/`` is bind-mounted locally, and this is the one
definition both the script and its tests read. Same rule as
``core/inverter_names.py`` and ``core/gcp_jobs.py``.

**Durability is the whole difficulty.** ``config_loader.save_config()`` writes
to ``config/local/``, which is correct on a workstation and USELESS inside a
Cloud Run job — the container filesystem dies with the execution, so a learned
biller would be re-learned (and re-charged to Gemini) on every single run while
appearing to work. That is the same shape as the rotated-token write-back that
silently lost every Enphase/Tesla refresh until 2026-08-17. So a cloud run
persists to the GCS bucket the deployment already uses for config, gated on
actually being in the cloud.
"""
from __future__ import annotations

import json
import os
import re
import threading

import structlog

from core.config_loader import config_path, get_config, save_config

logger = structlog.get_logger(__name__)

# Machine-owned store. Separate from the curated seed so `learn()` cannot
# rewrite a file a human maintains.
LEARNED_CONFIG = "billing-parties-learned"
GCS_OBJECT = f"config/local/{LEARNED_CONFIG}.json"

# A biller name shorter than this is not distinctive enough to match on: it
# would fire inside unrelated text on every later document.
MIN_PATTERN_LEN = 4

_lock = threading.Lock()


def token_for(name: str) -> str:
    """Canonical filename token for a biller. 'F&M Bank' -> FMBank."""
    return re.sub(r"[^A-Za-z0-9]", "", name or "")


def split_runtogether(name: str) -> str:
    """'PanelPolishers' -> 'Panel Polishers'; leave a spaced name alone.

    A PATTERN is matched against document text, so a run-together answer is
    worse than useless: 'PANELPOLISHERS' can never appear on a page that reads
    "Panel Polishers", so the biller would be re-learned and re-charged to
    Gemini forever while the store looked populated. The prompt now asks for
    the printed spelling; this is the belt to that braces, because the answer
    is a model's and the store is permanent.
    """
    name = str(name or "").strip()
    if not name or " " in name:
        return name
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)


def _normalise(table: dict) -> dict[str, list[str]]:
    """{token: [UPPERCASE patterns]}, deduped, longest first.

    Longest-first matters: the renamer returns the first key whose pattern
    appears, so a short alias listed ahead of a longer one decides the match.
    """
    out: dict[str, list[str]] = {}
    for token, pats in (table or {}).items():
        if not token:
            continue
        if isinstance(pats, str):
            pats = [pats]
        cleaned = sorted(
            {re.sub(r"\s+", " ", str(p)).strip().upper()
             for p in (pats or []) if p and len(str(p).strip()) >= MIN_PATTERN_LEN},
            key=len, reverse=True,
        )
        if cleaned:
            out.setdefault(str(token), []).extend(cleaned)
    return out


def _gcs_bucket() -> str:
    return os.environ.get("GCS_BUCKET", "").strip()


def _load_learned() -> dict:
    """Learned entries from the durable store, or {} when there are none.

    A read failure is NOT fatal: the seed still works and the worst case is
    re-learning a biller. A WRITE failure is reported, because that is the one
    that silently repeats forever.
    """
    bucket = _gcs_bucket()
    if bucket:
        try:
            from google.cloud import storage
            blob = storage.Client().bucket(bucket).blob(GCS_OBJECT)
            if blob.exists():
                return json.loads(blob.download_as_text())
            return {}
        except Exception as exc:
            logger.warning("billing_parties: GCS read failed, using seed only",
                           error=str(exc))
            return {}
    # config_path, not get_config: an absent learned store is the NORMAL first
    # run, and get_config warns loudly about a missing file. The warning would
    # fire on every run until the first unknown biller turned up, training the
    # reader to ignore it.
    path = config_path(f"{LEARNED_CONFIG}.json")
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.warning("billing_parties: learned store unreadable, using seed only",
                       path=str(path), error=str(exc))
        return {}


def _save_learned(table: dict) -> None:
    bucket = _gcs_bucket()
    if bucket:
        from google.cloud import storage
        blob = storage.Client().bucket(bucket).blob(GCS_OBJECT)
        blob.upload_from_string(json.dumps(table, indent=2) + "\n",
                                content_type="application/json")
        logger.info("billing_parties: learned entry persisted",
                    store=f"gs://{bucket}/{GCS_OBJECT}", count=len(table))
        return
    save_config(LEARNED_CONFIG, table)
    logger.info("billing_parties: learned entry persisted",
                store=f"config/local/{LEARNED_CONFIG}.json", count=len(table))


def load() -> dict[str, list[str]]:
    """The full lookup: curated seed first, then learned additions.

    Seed entries win a token collision — a human's spelling of a biller
    outranks a model's.
    """
    table = _normalise(get_config("billing-parties") or {})
    for token, pats in _normalise(_load_learned()).items():
        if token in table:
            for p in pats:
                if p not in table[token]:
                    table[token].append(p)
            table[token].sort(key=len, reverse=True)
        else:
            table[token] = pats
    return table


def learn(name: str, table: dict | None = None) -> str:
    """Record a biller the seed did not know. Returns its token, or "".

    Refuses anything too short to be a safe pattern, and anything already
    known, so a run cannot fill the store with noise. Read-merge-write, so two
    concurrent runs learning different billers do not drop each other's entry
    (the window is narrow, not zero — last writer wins on a true collision,
    which costs one re-learn).
    """
    name = split_runtogether(re.sub(r"\s+", " ", str(name or "")).strip())
    token = token_for(name)
    if len(name) < MIN_PATTERN_LEN or not token:
        return ""

    known = table if table is not None else load()
    pattern = name.upper()
    if token in known and pattern in known[token]:
        return token
    for pats in known.values():
        if pattern in pats:
            return ""   # already reachable under someone else's token

    with _lock:
        learned = _load_learned()
        entry = learned.setdefault(token, [])
        if pattern not in entry:
            entry.append(pattern)
            _save_learned(learned)
    return token
