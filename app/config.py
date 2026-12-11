from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = Field(
        default="sqlite:///./warehouse.db",
        validation_alias=AliasChoices("DATABASE_URL", "database_url"),
    )
    planner_mode: Literal["test", "real"] = Field(
        default="test",
        validation_alias=AliasChoices("PLANNER_MODE", "LLM_MODE", "planner_mode"),
    )
    openai_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OPENAI_API_KEY", "openai_api_key"),
    )
    openai_model: str = Field(
        default="gpt-4o",
        validation_alias=AliasChoices("OPENAI_MODEL", "openai_model"),
    )
    openai_timeout_seconds: float = Field(
        default=20.0,
        ge=1.0,
        le=120.0,
        validation_alias=AliasChoices("OPENAI_TIMEOUT_SECONDS", "openai_timeout_seconds"),
    )
    rag_model_name: str = Field(
        default="sentence-transformers/all-MiniLM-L6-v2",
        validation_alias=AliasChoices("RAG_MODEL_NAME", "rag_model_name"),
    )
    rag_index_path: str = Field(
        default="data/warehouse.faiss",
        validation_alias=AliasChoices("RAG_INDEX_PATH", "rag_index_path"),
    )
    rag_top_k: int = Field(
        default=5,
        ge=1,
        le=20,
        validation_alias=AliasChoices("RAG_TOP_K", "rag_top_k"),
    )
    rag_min_score: float = Field(
        default=0.12,
        ge=-1.0,
        le=1.0,
        validation_alias=AliasChoices("RAG_MIN_SCORE", "rag_min_score"),
    )

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
