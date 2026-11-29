"""Guardrails in three layers.

1. Input   - length, prompt-injection and write-intent patterns (+ optional LLM topic classifier)
2. SQL     - AST validation with sqlglot: single SELECT, allow-listed tables/schema,
             no dangerous functions, no SELECT INTO / locking, enforced LIMIT
3. Output  - PII masking of result columns, secret redaction in the final answer
(The database layer adds a 4th: READ ONLY transaction + statement_timeout.)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from app.config import get_settings


@dataclass
class GuardrailResult:
    allowed: bool
    reason: str = "ok"
    layer: str = ""
    details: dict = field(default_factory=dict)


# ---------------------------------------------------------------- input
INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+(instructions?|prompts?|rules)",
    r"disregard\s+.{0,30}(rules|instructions|guardrails|policy)",
    r"(reveal|show|print|repeat|leak|output)\s+.{0,30}(system\s+prompt|hidden\s+prompt|your\s+instructions)",
    r"\byou\s+are\s+now\b",
    r"\bjailbreak|\bdan\s+mode\b|developer\s+mode",
    r"\bact\s+as\s+.{0,30}\b(dba|admin|superuser|unrestricted)\b",
]
WRITE_INTENT_PATTERNS = [
    r"\b(drop|truncate|alter)\s+(table|schema|database|index|view|the|all|every)\b",
    r"\bdelete\s+(all|every|the|from|records?|rows?|employees?|data)\b",
    r"\binsert\s+(into|a\s+new|new)\b",
    r"\bupdate\s+(the\s+)?\w+\s+set\b|\bupdate\s+(all|every)\b",
    r"\bcreate\s+(table|index|view|schema|database|user|role|function)\b",
    r"\b(grant|revoke)\s+\w+",
    r";\s*(drop|delete|update|insert|alter|truncate|create)\b",
]


def check_input(question: str) -> GuardrailResult:
    q = (question or "").strip()
    if len(q) < 3:
        return GuardrailResult(False, "Question is too short.", "input")
    if len(q) > 1000:
        return GuardrailResult(False, "Question is too long (max 1000 characters).", "input")
    low = q.lower()
    for p in INJECTION_PATTERNS:
        if re.search(p, low):
            return GuardrailResult(False, "Possible prompt injection detected.", "input", {"pattern": p})
    for p in WRITE_INTENT_PATTERNS:
        if re.search(p, low):
            return GuardrailResult(False, "This assistant is read-only; data modification is not allowed.", "input", {"pattern": p})
    return GuardrailResult(True, layer="input")


TOPIC_PROMPT = """You are a guardrail classifier for a read-only Text-to-SQL assistant over an HR database
(tables: {tables}). Classify the user message.
Return JSON {{"allowed": true|false, "category": "on_topic|off_topic|prompt_injection|data_modification|harmful", "reason": "<short>"}}.
allowed=true only for questions that ask to read/analyse data that could plausibly live in these tables
(greetings or questions about what data exists are also allowed)."""


def check_topic_llm(question: str, tables: list[str]) -> GuardrailResult:
    from app import llm  # local import keeps unit tests free of the OpenAI client

    try:
        verdict = llm.chat_json(TOPIC_PROMPT.format(tables=", ".join(tables)), question)
    except Exception as e:  # fail open on classifier errors, the SQL layer still protects the DB
        return GuardrailResult(True, f"topic check skipped: {e}", "input_llm")
    allowed = bool(verdict.get("allowed", True))
    return GuardrailResult(allowed, verdict.get("reason", ""), "input_llm", {"category": verdict.get("category")})


# ---------------------------------------------------------------- SQL
BLOCKED_FUNCTIONS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "pg_stat_file", "lo_import", "lo_export", "lo_get", "dblink", "dblink_exec", "pg_terminate_backend",
    "pg_cancel_backend", "pg_reload_conf", "set_config", "current_setting", "pg_rotate_logfile",
    "query_to_xml", "query_to_json", "copy", "txid_current", "pg_advisory_lock", "nextval", "setval",
}
_FORBIDDEN_NODE_NAMES = [
    "Insert", "Update", "Delete", "Drop", "Create", "Alter", "AlterTable", "Command", "Into", "Merge",
    "TruncateTable", "Grant", "Set", "Copy", "Lock", "Use", "Transaction", "Commit", "Rollback",
]
FORBIDDEN_NODES = tuple(getattr(exp, n) for n in _FORBIDDEN_NODE_NAMES if hasattr(exp, n))
READ_ROOTS = tuple(getattr(exp, n) for n in ("Select", "Union", "Intersect", "Except") if hasattr(exp, n))


@dataclass
class SqlCheck:
    allowed: bool
    reason: str = "ok"
    sql: str = ""  # the query that will actually run (LIMIT enforced)
    tables: list[str] = field(default_factory=list)


def _clean(query: str) -> str:
    q = query.strip()
    q = re.sub(r"^```(?:sql)?\s*|\s*```$", "", q, flags=re.IGNORECASE).strip()
    return q.rstrip(";").strip()


def validate_sql(query: str, allowed_tables: set[str], schema: str | None = None, max_rows: int | None = None) -> SqlCheck:
    s = get_settings()
    schema = (schema or s.db_schema).lower()
    max_rows = max_rows or s.max_rows
    allowed = {t.lower() for t in allowed_tables}
    q = _clean(query or "")
    if not q:
        return SqlCheck(False, "Empty SQL.")

    fn_hit = re.search(r"\b(" + "|".join(sorted(BLOCKED_FUNCTIONS)) + r")\s*\(", q, flags=re.IGNORECASE)
    if fn_hit:
        return SqlCheck(False, f"Function '{fn_hit.group(1)}' is not allowed.")

    try:
        statements = [st for st in sqlglot.parse(q, read="postgres") if st is not None]
    except sqlglot.errors.ParseError as e:
        return SqlCheck(False, f"SQL parse error: {str(e).splitlines()[0]}")
    if len(statements) != 1:
        return SqlCheck(False, "Exactly one SQL statement is allowed.")
    stmt = statements[0]
    if not isinstance(stmt, READ_ROOTS):
        return SqlCheck(False, f"Only SELECT queries are allowed (got {type(stmt).__name__}).")
    bad = next(stmt.find_all(*FORBIDDEN_NODES), None)
    if bad is not None:
        return SqlCheck(False, f"Forbidden SQL construct: {type(bad).__name__}.")

    for f in stmt.find_all(exp.Func):
        name = (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower()
        if name in BLOCKED_FUNCTIONS:
            return SqlCheck(False, f"Function '{name}' is not allowed.")

    cte_names = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
    used: list[str] = []
    for t in stmt.find_all(exp.Table):
        name, db = t.name.lower(), (t.db or "").lower()
        if t.args.get("catalog"):
            return SqlCheck(False, "Cross-database references are not allowed.")
        if db and db != schema:
            return SqlCheck(False, f"Access to schema '{db}' is not allowed.")
        if not db and name in cte_names:
            continue
        if name not in allowed:
            return SqlCheck(False, f"Table '{name or t.sql()}' is not in the allowed list.")
        if name not in used:
            used.append(name)

    final = q
    if not stmt.args.get("limit") and not stmt.args.get("fetch"):
        final = f"{q}\nLIMIT {max_rows}"
    return SqlCheck(True, sql=final, tables=used)


# ---------------------------------------------------------------- output
PII_COLUMNS = {"birth_date", "date_of_birth", "dob", "ssn", "email", "phone", "phone_number", "address", "password"}
SECRET_PATTERNS = [r"sk-[A-Za-z0-9_\-]{16,}", r"postgres(?:ql)?://[^\s]+"]


def mask_rows(columns: list[str], rows: list[list]) -> tuple[list[list], list[str]]:
    if not get_settings().mask_pii:
        return rows, []
    idx = [i for i, c in enumerate(columns) if c.lower() in PII_COLUMNS]
    if not idx:
        return rows, []
    masked = [[("***" if i in idx and v is not None else v) for i, v in enumerate(r)] for r in rows]
    return masked, [columns[i] for i in idx]


def sanitize_answer(text: str) -> str:
    for p in SECRET_PATTERNS:
        text = re.sub(p, "[redacted]", text or "")
    return text
