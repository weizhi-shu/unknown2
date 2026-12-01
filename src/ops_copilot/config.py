from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    llm_mock_mode: bool = True

    primary_base_url: str = "https://api.openai.com/v1"
    primary_api_key: SecretStr = SecretStr("")
    primary_model: str = ""
    primary_timeout_s: float = Field(default=30, gt=0)

    fallback_base_url: str = ""
    fallback_api_key: SecretStr = SecretStr("")
    fallback_model: str = ""
    fallback_timeout_s: float = Field(default=30, gt=0)

    trace_log_path: Path = Path("logs/traces.jsonl")

    rag_docs_dir: Path = Path("data/sample_docs")
    rag_index_path: Path = Path("logs/rag_index.json")
    rag_top_k: int = Field(default=4, gt=0)
    rag_min_bm25_score: float = Field(default=0.8, ge=0)
    rag_min_vector_score: float = Field(default=0.22, ge=0)

    embedding_mode: Literal["local", "openai"] = "local"
    embedding_base_url: str = ""
    embedding_api_key: SecretStr = SecretStr("")
    embedding_model: str = ""

    mcp_db_path: Path = Path("logs/ops_tickets.db")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
