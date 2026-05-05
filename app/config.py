# config.py
import os
from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Application
    app_name: str = "MpesaBridge"
    app_version: str = "1.0.0"
    debug: bool = False
    secret_key: str
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24  # 24 hours

    # Database
    database_url: str

    # Daraja API
    daraja_consumer_key: str
    daraja_consumer_secret: str
    daraja_shortcode: str
    daraja_passkey: str
    daraja_callback_url: str
    daraja_environment: str = "sandbox"  # sandbox | production

    # Bridge Engine
    max_retry_attempts: int = 3
    retry_delay_seconds: int = 5
    transaction_timeout_seconds: int = 30
    gsm_fallback_enabled: bool = True

    # Billing
    billing_shortcode: str
    billing_callback_url: str

    # Redis (retry queue)
    redis_url: str = "redis://localhost:6379"

    class Config:
        env_file = ".env"
        case_sensitive = False


@lru_cache()
def get_settings() -> Settings:
    return Settings()