from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    openai_api_key: str = ""
    chat_model: str = "gpt-4o-mini"
    embedding_model: str = "text-embedding-3-small"

    database_url: str = "postgresql://postgres:postgres@localhost:5432/postgres"
    db_schema: str = "employees"

    max_rows: int = 200
    statement_timeout_ms: int = 5000

    top_k_tables: int = 4
    top_k_examples: int = 3
    agent_max_steps: int = 6

    llm_input_guard: bool = True
    mask_pii: bool = True

    index_path: Path = PROJECT_ROOT / ".cache" / "vector_index.json"
    data_dir: Path = PROJECT_ROOT / "data"


@lru_cache
def get_settings() -> Settings:
    return Settings()
