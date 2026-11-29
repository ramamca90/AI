from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import db
from app.agent import SqlAgent
from app.config import PROJECT_ROOT, get_settings
from app.pipeline import input_guard, run_simple
from app.rag import get_retriever

app = FastAPI(
    title="RAG Text-to-SQL Assistant",
    description="OpenAI + FastAPI + PostgreSQL: RAG over schema, agentic tool loop, guardrails and evaluation.",
    version="0.1.0",
)


class Question(BaseModel):
    question: str = Field(..., examples=["Which department has the highest average current salary?"])


class SqlRequest(Question):
    execute: bool = True


def _guard(question: str) -> dict:
    get_retriever().ensure_ready()
    verdict = input_guard(question)
    if not verdict.allowed:
        raise HTTPException(status_code=400, detail={"guardrail": verdict.layer, "reason": verdict.reason, **verdict.details})
    return {"layer": verdict.layer, "reason": verdict.reason}


@app.get("/", include_in_schema=False)
def ui() -> FileResponse:
    return FileResponse(PROJECT_ROOT / "app" / "static" / "index.html")


@app.get("/health")
def health() -> dict:
    s = get_settings()
    try:
        db_ok = db.ping()
    except Exception as e:
        db_ok = f"error: {e}"
    return {"database": db_ok, "schema": s.db_schema, "openai_key_set": bool(s.openai_api_key), "model": s.chat_model}


@app.post("/ask", summary="Agentic answer: tool-calling loop with self-correction")
def ask(body: Question) -> dict:
    guard = _guard(body.question)
    result = SqlAgent().run(body.question)
    return {"question": body.question, "input_guardrail": guard, **result.to_dict()}


@app.post("/sql", summary="Single-shot RAG: retrieve context -> generate SQL -> validate -> execute")
def text_to_sql(body: SqlRequest) -> dict:
    guard = _guard(body.question)
    return {"input_guardrail": guard, **run_simple(body.question, execute=body.execute)}


@app.post("/retrieve", summary="Debug the vector search: which tables/examples/rules are retrieved")
def retrieve(body: Question) -> dict:
    r = get_retriever().retrieve(body.question)
    return {"tables": r.tables, "table_scores": r.scores, "examples": r.examples, "glossary": r.glossary, "prompt_context": r.as_prompt()}


@app.post("/index/rebuild", summary="Re-introspect the schema and re-embed the knowledge base")
def rebuild() -> dict:
    return get_retriever().build(force=True)


@app.get("/schema")
def schema() -> list[dict]:
    return get_retriever().describe_tables()
