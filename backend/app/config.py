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

    # How often the scheduler looks for endpoints that are due. This is the
    # resolution of the schedule, not the monitoring interval: an endpoint
    # configured for 300 seconds is checked on the first pass at or after that
    # time, so the tick must be well below the shortest interval allowed.
    scheduler_tick_seconds: int = 15

    # Checks run concurrently; this bounds how many are in flight at once so
    # that a large number of due endpoints cannot exhaust connections or
    # sockets.
    max_concurrent_checks: int = 10

    # Sent on every monitoring request so that an operator reading their own
    # access logs can tell what is calling them. It names the software, not
    # the user.
    monitor_user_agent: str = "APIWatch-Monitor/0.1"

    # Set false to run the API without background monitoring, which the test
    # suite does so that no test depends on a live scheduler.
    scheduler_enabled: bool = True

    # Bounds applied to user-supplied monitoring configuration.
    min_interval_seconds: int = 30
    max_interval_seconds: int = 86_400
    min_timeout_seconds: int = 1
    max_timeout_seconds: int = 120


settings = Settings()
