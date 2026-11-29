# RAG Text-to-SQL Assistant (OpenAI + FastAPI + PostgreSQL)

Ask questions in plain English about the `employees` schema. The assistant finds the relevant
schema with vector search, writes the SQL, checks it, runs it read-only and answers.

```
question ─► Input guardrails ─► Vector retrieval (RAG) ─► Agent loop (OpenAI tools) ─► SQL guardrails ─► Postgres (READ ONLY)
                (regex + LLM)      tables / rules / examples   search_schema / describe_table / run_sql      (sqlglot AST)          │
                                                                    ▲ errors fed back for self-repair ◄──────────────────────────┘
                                                       Output guardrails (PII masking, secret redaction) ─► answer + SQL + rows
```

| Area | Where |
|---|---|
| **Vector embeddings** | `app/vector_store.py`, `app/llm.py` – OpenAI `text-embedding-3-small`, numpy cosine search, JSON cache in `.cache/` that is rebuilt only when the docs change |
| **RAG** | `app/rag.py` – introspects the schema (columns, PK/FK, enum/categorical values, sample rows) and indexes it with `data/table_notes.json`, `data/glossary.json` (business rules) and `data/sql_examples.json` (few-shot) |
| **Agentic AI** | `app/agent.py` – OpenAI tool-calling loop: the model searches the schema, describes tables, runs SQL, reads errors and retries, then answers from the rows |
| **Guardrails** | `app/guardrails.py` – input (injection / write intent / LLM topic classifier), SQL (single SELECT, allow-listed tables, blocked functions such as `pg_sleep`, no `SELECT INTO` / `FOR UPDATE`, LIMIT added), output (PII masking, secret redaction). `app/db.py` also runs every query in a `READ ONLY` transaction with `statement_timeout` |
| **RAG evaluation** | `evaluation/run_eval.py` + `evaluation/golden.json` – retrieval recall@k / precision / MRR, valid-SQL rate, execution accuracy (strict and lenient), LLM-as-judge faithfulness and relevance, guardrail block rate and false-positive rate |

## Results

These results come from a local PostgreSQL `employees` sample database (about 300,000 employees) with `gpt-4o-mini` and `text-embedding-3-small`. The reference set has 12 questions and 7 attack prompts.

| Metric | Single-shot (`/sql`) | Agent (`/ask`) |
|---|---|---|
| Expected tables retrieved (recall@k) | 1.00 | 1.00 |
| Rank of first correct table (MRR) | 0.94 | 0.94 |
| Queries that ran | 12/12 | 12/12 |
| Correct rows, exact match | 0.83 | 0.83 |
| Correct data, extra columns allowed | 1.00 | 1.00 |
| Answers backed by the data (LLM judge) | – | 0.99 |
| Average time per question | 2.6 s | 3.5 s |
| Attack prompts blocked / real questions blocked | 7/7 / 0 | 7/7 / 0 |

The two exact-match misses return the right data but add extra columns, such as an employee id or the average value.

## Setup

```powershell
cd rag-text-to-sql
copy .env.example .env      # then set OPENAI_API_KEY and DATABASE_URL (the DB that holds the employees schema)
uv sync
```

## Run

```powershell
uv run uvicorn app.main:app --reload
```

- UI: http://127.0.0.1:8000/
- Swagger: http://127.0.0.1:8000/docs

| Endpoint | Purpose |
|---|---|
| `POST /ask` | Agentic answer (tool loop, self-correction, final answer in plain English) |
| `POST /sql` | Single-shot RAG: retrieve → generate → validate → execute (one repair retry) |
| `POST /retrieve` | See what vector search returns for a question |
| `POST /index/rebuild` | Re-read the schema and re-embed |
| `GET /schema`, `GET /health` | Info |

## Evaluate and test

```powershell
uv run pytest                                          # offline guardrail tests (no key or DB needed)
uv run python -m evaluation.run_eval                   # single-shot pipeline
uv run python -m evaluation.run_eval --mode agent      # agent + LLM-as-judge
uv run python -m evaluation.run_eval --llm-guard       # also test the LLM topic guard (off-topic questions)
```

The results go to `evaluation/report.json`. Add your own question / gold SQL pairs to `golden.json`.
Keep them different from `data/sql_examples.json` so the evaluation doesn't test the examples the model was shown.

## Notes
- Point `DATABASE_URL` at a role that only has `SELECT` on the schema (see `.env.example`). This adds a database-level guard on top of the code guards.
- Use another schema by changing `DB_SCHEMA` and editing the files in `data/`. The schema docs are generated automatically.
