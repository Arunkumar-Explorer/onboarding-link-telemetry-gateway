from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    use_in_memory_fallback: bool = True
    database_url: str | None = None
    mysql_url: str = "mysql+pymysql://gateway:gateway@localhost:3306/telemetry_gateway"
    redis_url: str = "redis://localhost:6379/0"
    api_key: str = "dtp_link_live_key_99"
    api_key_hash_secret: str = "local-development-secret-change-in-production"
    rate_limit_requests: int = 120
    rate_limit_window_seconds: int = 60
    public_base_url: str = "http://localhost:8002"

    @property
    def effective_database_url(self) -> str:
        if self.use_in_memory_fallback:
            return "sqlite:///./gateway.db"
        return self.database_url or self.mysql_url


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
