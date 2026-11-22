from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHIFTLESS_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://shiftless:shiftless@localhost:5548/shiftless"
    # 1: reads/writes `phone` (the trigger keeps phone_e164 in sync). 2: reads/writes phone_e164.
    app_version: int = 1
    # How long a request waits for a pooled connection before failing with 503, instead of
    # piling up behind a blocked database.
    pool_timeout_s: float = 2.0

    @property
    def async_database_url(self) -> str:
        return self.database_url.replace("+psycopg", "+asyncpg")


@lru_cache
def get_settings() -> Settings:
    return Settings()
