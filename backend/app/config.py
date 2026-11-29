"""Application settings, loaded from the environment.

Values are read from environment variables or a .env file, never hardcoded, so
that secrets stay out of source control.
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# The project root, derived from this file's location rather than from the
# current working directory.
#
# A bare env_file=".env" is resolved against the directory the process was
# started in, so `uvicorn` launched from the repository root found the file and
# the same command launched from `backend/` did not. The configuration then
# differed by launch directory: in the better case startup failed with a
# complaint about missing credentials, and in the worse case a setting the
# operator believed they had applied was silently the default.
#
# Anchoring to __file__ makes the file location a property of the project. A
# .env in the working directory is still honoured, and listed second so it
# takes precedence, which keeps per-deployment overrides possible.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", ".env"),
        extra="ignore",
    )

    app_name: str = "APIWatch"

    # Anchored to the project root for the same reason as the .env path, and
    # with a sharper consequence. A CWD-relative SQLite path does not fail
    # when the working directory changes: SQLite creates a new empty file and
    # `create_all` populates it, so the application starts cleanly, reports no
    # error, and shows an empty dashboard. Launching from `backend/` instead of
    # the repository root produced exactly that - a second database, and data
    # that appeared to have vanished.
    #
    # An absolute default removes the ambiguity. DATABASE_URL in the
    # environment still overrides it, which is how a deployment points at
    # PostgreSQL.
    database_url: str = f"sqlite:///{PROJECT_ROOT / 'apiwatch.db'}"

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

    # --- Alerting ---------------------------------------------------------
    #
    # Without this, APIWatch records outages and tells nobody, which makes it
    # a dashboard somebody has to remember to look at.
    #
    # The webhook URL is operator-supplied through the environment, so the
    # SSRF guard that protects monitored endpoints is deliberately not applied
    # to it - an internal relay on a private address is a legitimate target.
    # See app/alerting.py.

    alerts_enabled: bool = False

    # Anything that accepts a JSON POST: a Slack, Discord or Teams incoming
    # webhook, or your own receiver. The payload carries a `text` field for
    # chat clients and structured fields beside it.
    alert_webhook_url: str = ""

    alert_timeout_seconds: float = 10.0

    # Attempts per alert before giving up. The row is kept either way, so a
    # misconfigured webhook leaves a record of what nobody was told.
    alert_max_attempts: int = 5

    # How often the delivery job runs. Low, because an alert's value decays
    # fast; it is a cheap query that usually finds nothing.
    alert_tick_seconds: int = 15

    # --- Rate limits ------------------------------------------------------
    #
    # Only the two expensive routes are limited. Counters are per process, so
    # behind several workers each enforces its own allowance; see
    # app/rate_limit.py.

    # Manual checks make an outbound request, so an unbounded caller could
    # direct traffic at a third party.
    check_limit_per_minute: int = 20

    # Diagnosis spends money. Reuse already prevents accidental repeat
    # charges, but ?force=true bypasses it deliberately.
    diagnose_limit_per_hour: int = 20

    # --- Data retention ---------------------------------------------------
    #
    # Checks accumulate forever otherwise: one endpoint at a 60 second
    # interval produces about 43,000 rows a month. Set to 0 to keep
    # everything.
    retention_days: int = 90

    # --- Authentication ---------------------------------------------------
    #
    # APIWatch has one operator account. Set false only on a machine nobody
    # else can reach: an open instance lets anyone read which services are
    # being watched, see the error details those services returned, and spend
    # money on diagnosis calls.
    auth_enabled: bool = True

    auth_username: str = "admin"

    # A bcrypt hash, not a password. Generate it with:
    #     python -m app.hash_password
    auth_password_hash: str = ""

    # Signs the access tokens. Startup fails if this is empty or shorter than
    # 32 characters while authentication is enabled, rather than falling back
    # to a value present in this source file.
    jwt_secret: str = ""

    # Twelve hours: long enough to avoid logging in repeatedly during a
    # working day, short enough that a token copied from a browser does not
    # stay useful indefinitely.
    access_token_expire_minutes: int = 12 * 60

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
