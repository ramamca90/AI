"""PostgreSQL access: schema introspection + read-only query execution."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.config import get_settings

TEXT_TYPES = {"text", "character varying", "character", "USER-DEFINED"}


@dataclass
class Column:
    name: str
    data_type: str
    nullable: bool
    is_pk: bool = False
    fk: str | None = None  # "table.column"
    categorical_values: list[str] | None = None


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    row_estimate: int = 0
    sample_rows: list[dict[str, Any]] = field(default_factory=list)


def connect() -> psycopg.Connection:
    return psycopg.connect(get_settings().database_url, row_factory=dict_row, connect_timeout=5)


def to_jsonable(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, memoryview)):
        return "<binary>"
    return value


def introspect_schema(schema: str) -> list[Table]:
    """Read tables, columns, PK/FK, row estimates, samples and low-cardinality values."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.table_name, c.column_name, c.data_type, c.udt_name, c.is_nullable
            FROM information_schema.columns c
            JOIN information_schema.tables t
              ON t.table_schema = c.table_schema AND t.table_name = c.table_name
            WHERE c.table_schema = %s AND t.table_type IN ('BASE TABLE', 'VIEW')
            ORDER BY c.table_name, c.ordinal_position
            """,
            (schema,),
        )
        tables: dict[str, Table] = {}
        for r in cur.fetchall():
            t = tables.setdefault(r["table_name"], Table(name=r["table_name"]))
            dtype = r["data_type"] if r["data_type"] != "USER-DEFINED" else f"enum {r['udt_name']}"
            t.columns.append(Column(r["column_name"], dtype, r["is_nullable"] == "YES"))

        cur.execute(
            """
            SELECT con.contype, rel.relname AS table_name, a.attname AS column_name,
                   frel.relname AS ref_table, fa.attname AS ref_column
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = rel.relnamespace
            CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
            LEFT JOIN pg_class frel ON frel.oid = con.confrelid
            LEFT JOIN pg_attribute fa ON fa.attrelid = con.confrelid AND fa.attnum = con.confkey[k.ord]
            WHERE n.nspname = %s AND con.contype IN ('p', 'f')
            """,
            (schema,),
        )
        for r in cur.fetchall():
            t = tables.get(r["table_name"])
            if not t:
                continue
            for col in t.columns:
                if col.name == r["column_name"]:
                    if r["contype"] == "p":
                        col.is_pk = True
                    else:
                        col.fk = f"{r['ref_table']}.{r['ref_column']}"

        cur.execute(
            """
            SELECT c.relname, c.reltuples::bigint AS est
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
            """,
            (schema,),
        )
        for r in cur.fetchall():
            if r["relname"] in tables:
                tables[r["relname"]].row_estimate = max(int(r["est"]), 0)

        for t in tables.values():
            ident = sql.Identifier(schema, t.name)
            cur.execute(sql.SQL("SELECT * FROM {} LIMIT 3").format(ident))
            t.sample_rows = [{k: to_jsonable(v) for k, v in row.items()} for row in cur.fetchall()]
            for col in t.columns:
                if col.data_type.startswith("enum") or col.data_type in TEXT_TYPES:
                    cur.execute(
                        sql.SQL("SELECT DISTINCT {c} AS v FROM {t} WHERE {c} IS NOT NULL LIMIT 26").format(
                            c=sql.Identifier(col.name), t=ident
                        )
                    )
                    values = [str(r["v"]) for r in cur.fetchall()]
                    if len(values) <= 25:
                        col.categorical_values = sorted(values)
        conn.rollback()
    return list(tables.values())


def run_readonly_query(query: str, max_rows: int | None = None) -> dict[str, Any]:
    """Execute inside a READ ONLY transaction with a statement timeout; always rolls back."""
    s = get_settings()
    max_rows = max_rows or s.max_rows
    with connect() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(s.statement_timeout_ms)))
                cur.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(s.db_schema)))
                cur.execute(query)
                columns = [d.name for d in cur.description] if cur.description else []
                rows = cur.fetchmany(max_rows + 1)
        finally:
            conn.rollback()
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    return {
        "columns": columns,
        "rows": [[to_jsonable(r[c]) for c in columns] for r in rows],
        "row_count": len(rows),
        "truncated": truncated,
    }


def ping() -> bool:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
        return True
