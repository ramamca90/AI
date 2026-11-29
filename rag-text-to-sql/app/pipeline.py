"""Orchestration shared by the API and the evaluation script."""

from __future__ import annotations

import time

from app import guardrails
from app.config import get_settings
from app.db import run_readonly_query
from app.rag import generate_sql, get_retriever


def input_guard(question: str, use_llm: bool | None = None) -> guardrails.GuardrailResult:
    res = guardrails.check_input(question)
    if not res.allowed:
        return res
    use_llm = get_settings().llm_input_guard if use_llm is None else use_llm
    if use_llm:
        return guardrails.check_topic_llm(question, sorted(get_retriever().tables) or ["employees HR data"])
    return res


def run_simple(question: str, execute: bool = True, max_attempts: int = 2) -> dict:
    """Non-agentic RAG: retrieve -> generate SQL -> validate -> execute (one self-repair retry)."""
    start = time.perf_counter()
    retriever = get_retriever()
    retrieval = retriever.retrieve(question)
    out: dict = {
        "question": question,
        "retrieved_tables": retrieval.tables,
        "table_scores": retrieval.scores,
        "examples_used": [e["question"] for e in retrieval.examples],
        "sql": None,
        "explanation": "",
        "error": None,
        "attempts": 0,
    }
    feedback = None
    for attempt in range(1, max_attempts + 1):
        out["attempts"] = attempt
        gen = generate_sql(question, retrieval, feedback)
        out["explanation"] = gen.get("explanation", "")
        if not gen.get("sql"):
            out["error"] = "Model could not answer from this database."
            break
        check = guardrails.validate_sql(gen["sql"], set(retriever.tables))
        if not check.allowed:
            out["error"], feedback = f"Guardrail: {check.reason}", f"SQL: {gen['sql']}\nError: {check.reason}"
            continue
        out["sql"], out["error"] = check.sql, None
        if not execute:
            break
        try:
            res = run_readonly_query(check.sql)
        except Exception as e:
            msg = str(e).strip().splitlines()[0]
            out["error"], feedback = f"Database error: {msg}", f"SQL: {check.sql}\nError: {msg}"
            continue
        rows, masked = guardrails.mask_rows(res["columns"], res["rows"])
        out.update(columns=res["columns"], rows=rows, row_count=res["row_count"], truncated=res["truncated"], masked_columns=masked)
        break
    out["latency_ms"] = int((time.perf_counter() - start) * 1000)
    return out
