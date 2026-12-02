from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="AUDIT_", extra="ignore")

    port: int = 8001

    database_url: str = Field(default="postgresql+asyncpg://postgres:postgres@postgres:5432/audit_db")
    rabbitmq_url: str | None = Field(default=None)
    redis_url: str | None = Field(default="redis://redis:6379/0")

    psi_api_key: str | None = Field(default=None)

    user_agent: str = Field(default="SEO-Master-AuditBot/1.0")
    default_timeout_s: float = Field(default=10.0)
    max_internal_link_checks: int = Field(default=50)
    domain_verification_fresh_days: int = Field(default=30, ge=1, le=365)
    # ТЗ §7.2: общий дедлайн полного обхода. Мягкая граница (бюджет запросов) наступает раньше жёсткой.
    full_audit_deadline_s: float = Field(default=1800.0, ge=60.0, le=7200.0)


settings = Settings()
