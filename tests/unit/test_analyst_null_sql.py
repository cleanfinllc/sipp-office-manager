"""The analyst chat must survive the model answering ``"sql": null``.

``config/prompts/sql_system.md`` tells the model to set ``sql`` to null when a
question needs no database query, so null is a contracted answer. The parser
called ``None.strip()`` on it and the chat crashed (OPEN_WORK §15, found in the
2026-12-01 production pass). The fake model returns the exact text a real one
does; the analyst is driven through ``answer()``, the public entry point.
"""
from __future__ import annotations

import pytest

from core.data_analyst import DataAnalyst
from core.llm_client import LLMClient


@pytest.mark.parametrize("raw", [
    '{"sql": null, "reasoning": "General knowledge; no query needed."}',
    '```json\n{"sql": null, "reasoning": "x"}\n```',
    '{"reasoning": "no sql key at all"}',
    '{"sql": 42}',
])
def test_extract_sql_reads_no_query_as_empty(raw):
    assert LLMClient._extract_sql(raw) == ""


def test_extract_sql_still_reads_a_query():
    raw = '{"sql": "  SELECT 1  ", "reasoning": "r"}'
    assert LLMClient._extract_sql(raw) == "SELECT 1"
    assert LLMClient._extract_sql("```sql\nSELECT 2\n```") == "SELECT 2"


def test_answer_reports_no_query_instead_of_crashing(monkeypatch):
    class _LLM:
        def generate_sql(self, question, schema):
            return LLMClient._extract_sql('{"sql": null, "reasoning": "n/a"}')

    monkeypatch.setattr("core.rag_retriever.retrieve_similar_queries",
                        lambda q, k, scope_key: [])
    analyst = DataAnalyst(_LLM())
    monkeypatch.setattr(analyst, "_execute",
                        lambda *a, **k: pytest.fail("must not execute"))

    out = analyst.answer("what is a PPA?")

    assert out["sql"] is None
    assert out["rows"] == []
    assert "query" in out["answer"]
