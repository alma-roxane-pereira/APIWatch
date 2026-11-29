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

    # When true, URLs that resolve to private, loopback or link-local
    # addresses may be registered. It exists for local development, where
    # monitoring a service on localhost is the point of the exercise. It must
    # stay false anywhere the API is reachable by anyone else: with it on, a
    # user can make the server probe its own internal network.
    allow_private_destinations: bool = False

    # Consecutive failed checks before an incident is opened. One failed
    # check is frequently a blip, and an alert for every one of them is an
    # alert people silence. Three trades a little detection latency for a
    # large reduction in noise.
    incident_failure_threshold: int = 3

    # AI diagnosis. The provider credential is read from the environment by
    # the provider SDK, not from here, so that this object never holds a
    # secret and cannot leak one through a settings dump or a log line.
    diagnosis_enabled: bool = True

    diagnosis_model: str = "claude-opus-5-5"

    # Thinking depth. A diagnosis reasons over a small evidence set, so the
    # model default is appropriate; raising it spends more without giving the
    # model more to work with.
    diagnosis_effort: str = "medium"

    # Generous enough that a schema-valid answer is never truncated mid-field,
    # which would be reported as an invalid response and charged for anyway.
    diagnosis_max_tokens: int = 8000

    diagnosis_timeout_seconds: float = 60.0

    # Checks sampled from an incident. A long outage can hold thousands, and
    # the shape of the failure is visible in far fewer.
    diagnosis_max_evidence_checks: int = 40

    # Set false to run the API without background monitoring, which the test
    # suite does so that no test depends on a live scheduler.
    scheduler_enabled: bool = True

    # Bounds applied to user-supplied monitoring configuration.
    min_interval_seconds: int = 30
    max_interval_seconds: int = 86_400
    min_timeout_seconds: int = 1
    max_timeout_seconds: int = 120


settings = Settings()
