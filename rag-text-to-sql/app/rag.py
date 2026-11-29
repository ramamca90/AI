"""RAG layer: builds the knowledge base (schema docs, few-shot examples, glossary),
embeds it, retrieves relevant context and generates SQL in a single shot."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from functools import lru_cache

from app import llm
from app.config import get_settings
from app.db import Table, introspect_schema
from app.vector_store import Doc, VectorStore, fingerprint


def render_table(t: Table, schema: str, note: str = "") -> str:
    lines = [f"Table {schema}.{t.name} (~{t.row_estimate} rows)"]
    if note:
        lines.append(f"Description: {note}")
    lines.append("Columns:")
    for c in t.columns:
        flags = [c.data_type, "NULL" if c.nullable else "NOT NULL"]
        if c.is_pk:
            flags.append("PRIMARY KEY")
        if c.fk:
            flags.append(f"-> {c.fk}")
        line = f"  - {c.name} ({', '.join(flags)})"
        if c.categorical_values:
            line += f" values: {', '.join(c.categorical_values)}"
        lines.append(line)
    if t.sample_rows:
        lines.append("Sample rows: " + json.dumps(t.sample_rows[:2], default=str))
    return "\n".join(lines)


@dataclass
class Retrieval:
    tables: list[str]  # selected table names (top-k + tables used by matched examples)
    table_ranking: list[tuple[str, float]]  # full ranking, for evaluation
    table_docs: list[str]
    examples: list[dict]
    glossary: list[str]
    scores: dict[str, float] = field(default_factory=dict)

    def as_prompt(self) -> str:
        parts = ["### Relevant tables", *self.table_docs]
        if self.glossary:
            parts += ["### Business rules", *[f"- {g}" for g in self.glossary]]
        if self.examples:
            parts.append("### Similar solved examples")
            for ex in self.examples:
                parts.append(f"Q: {ex['question']}\nSQL: {ex['sql']}")
        return "\n\n".join(parts)


class Retriever:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.store: VectorStore | None = None
        self.tables: dict[str, Table] = {}
        self._lock = threading.Lock()

    # ---------- indexing ----------
    def _build_docs(self) -> list[Doc]:
        s = self.settings
        notes = json.loads((s.data_dir / "table_notes.json").read_text(encoding="utf-8"))
        examples = json.loads((s.data_dir / "sql_examples.json").read_text(encoding="utf-8"))
        glossary = json.loads((s.data_dir / "glossary.json").read_text(encoding="utf-8"))

        docs = [
            Doc(f"table:{t.name}", "table", render_table(t, s.db_schema, notes.get(t.name, "")), {"table": t.name})
            for t in self.tables.values()
        ]
        docs += [
            Doc(f"example:{i}", "example", ex["question"], {"sql": ex["sql"], "tables": ex.get("tables", [])})
            for i, ex in enumerate(examples)
        ]
        docs += [Doc(f"glossary:{g['id']}", "glossary", g["text"]) for g in glossary]
        return docs

    def build(self, force: bool = False) -> dict:
        with self._lock:
            self.tables = {t.name: t for t in introspect_schema(self.settings.db_schema)}
            if not self.tables:
                raise RuntimeError(f"No tables found in schema '{self.settings.db_schema}'")
            docs = self._build_docs()
            fp = fingerprint(docs, self.settings.embedding_model)
            store = None if force else VectorStore.load(self.settings.index_path, fp)
            reused = store is not None
            if store is None:
                store = VectorStore(docs, llm.embed([d.text for d in docs]))
                store.save(self.settings.index_path, fp)
            self.store = store
            return {"documents": len(docs), "tables": sorted(self.tables), "reused_cache": reused}

    def ensure_ready(self) -> None:
        if self.store is None:
            self.build()

    # ---------- retrieval ----------
    def retrieve(self, question: str, k_tables: int | None = None, k_examples: int | None = None) -> Retrieval:
        self.ensure_ready()
        assert self.store is not None
        s = self.settings
        k_tables = k_tables or s.top_k_tables
        k_examples = k_examples or s.top_k_examples
        q = llm.embed([question])[0]

        ranking = [(d.metadata["table"], score) for d, score in self.store.search(q, k=len(self.tables), kind="table")]
        examples = [
            {"question": d.text, "sql": d.metadata["sql"], "tables": d.metadata["tables"], "score": round(sc, 4)}
            for d, sc in self.store.search(q, k=k_examples, kind="example")
        ]
        glossary = [d.text for d, sc in self.store.search(q, k=3, kind="glossary") if sc > 0.2]

        selected = [name for name, _ in ranking[:k_tables]]
        for ex in examples:  # pull in tables that strongly matching examples rely on
            if ex["score"] > 0.5:
                selected += [t for t in ex["tables"] if t in self.tables and t not in selected]

        docs_by_table = {d.metadata.get("table"): d.text for d in self.store.docs if d.kind == "table"}
        return Retrieval(
            tables=selected,
            table_ranking=ranking,
            table_docs=[docs_by_table[t] for t in selected],
            examples=examples,
            glossary=glossary,
            scores={name: round(sc, 4) for name, sc in ranking},
        )

    def describe_tables(self) -> list[dict]:
        self.ensure_ready()
        notes = json.loads((self.settings.data_dir / "table_notes.json").read_text(encoding="utf-8"))
        return [
            {"table": t.name, "rows": t.row_estimate, "columns": [c.name for c in t.columns], "note": notes.get(t.name, "")}
            for t in self.tables.values()
        ]


@lru_cache
def get_retriever() -> Retriever:
    return Retriever()


SQL_SYSTEM_PROMPT = """You are an expert PostgreSQL analyst. Write ONE read-only SELECT query that answers the
user's question using ONLY the tables and columns given in the context (schema "{schema}", already on
the search_path, so do not prefix table names). Follow the business rules. Prefer explicit JOINs,
meaningful column aliases and ORDER BY for ranked results. Never modify data.
Respond as JSON: {{"sql": "<query or null>", "explanation": "<one sentence>"}}.
If the question cannot be answered from this data, return {{"sql": null, "explanation": "<why>"}}."""


def generate_sql(question: str, retrieval: Retrieval, feedback: str | None = None) -> dict:
    """Single-shot (non-agentic) RAG SQL generation."""
    user = f"{retrieval.as_prompt()}\n\n### Question\n{question}"
    if feedback:
        user += f"\n\n### Your previous attempt failed\n{feedback}\nFix the query."
    return llm.chat_json(SQL_SYSTEM_PROMPT.format(schema=get_settings().db_schema), user)
