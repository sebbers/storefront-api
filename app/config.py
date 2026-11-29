"""Every setting the app reads. Values come from the environment or backend/.env."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+psycopg://localhost:5433/storefront_dev"
    log_level: str = "INFO"
    # JSON logs in prod; readable console logs everywhere else.
    log_json: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
