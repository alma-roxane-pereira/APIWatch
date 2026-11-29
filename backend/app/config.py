"""Application settings, loaded from the environment.

Values are read from environment variables or a .env file, never hardcoded, so
that secrets stay out of source control.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "APIWatch"

    database_url: str = "sqlite:///./apiwatch.db"

    # Origins allowed to call the API from a browser. The dashboard runs on the
    # Vite development server during development.
    cors_origins: list[str] = ["http://localhost:5173"]

    # Bounds applied to user-supplied monitoring configuration.
    min_interval_seconds: int = 30
    max_interval_seconds: int = 86_400
    min_timeout_seconds: int = 1
    max_timeout_seconds: int = 120


settings = Settings()
