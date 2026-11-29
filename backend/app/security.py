"""Authentication for the single operator account.

APIWatch has one user. That is a deliberate limit, not an unfinished feature:
the project's purpose is monitoring, and a full account system would be a
second project. What this module provides is a real password check and a real
signed token, so that "one user" does not quietly mean "no protection".

Why this matters more here than in most CRUD applications: an unauthenticated
APIWatch is a tool for making a server send arbitrary HTTP requests. The URL
policy stops those requests reaching private networks, but an open instance
still lets anyone enumerate the endpoints being watched, read the recorded
error details of other people's services, and spend money on diagnosis calls.
The SSRF guard protects the network; this protects everything else.

Two decisions are worth stating because they trade convenience for safety.

**The application refuses to start misconfigured.** With authentication
enabled and no password hash or no signing secret, startup fails with an
explanation. The alternatives are worse: generating a secret at import time
would silently invalidate every token on restart and would differ between
worker processes, and falling back to a default secret would mean anyone who
has read this source can mint a valid token.

**Failures do not say which half was wrong.** A wrong username and a wrong
password produce the same response, so the endpoint cannot be used to discover
whether an account name is right.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated

import bcrypt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt

from .config import settings

logger = logging.getLogger(__name__)

# tokenUrl is what the generated API documentation offers as its login form. It
# does not affect verification.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/token", auto_error=False)

ALGORITHM = "HS256"

# bcrypt truncates silently at 72 bytes, so a longer password would have its
# tail ignored without any error. Rejected explicitly instead, because silent
# truncation means a user believes they have more entropy than they do.
MAX_PASSWORD_BYTES = 72


class ConfigurationError(RuntimeError):
    """Raised at startup when authentication is enabled but unusable."""


def hash_password(password: str) -> str:
    """Hash a password for storage in the environment.

    Used by the `python -m app.hash_password` helper rather than at runtime:
    the application only ever verifies against a hash it is given, and never
    stores a password itself.
    """
    encoded = password.encode("utf-8")
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise ValueError(
            f"Password is {len(encoded)} bytes; bcrypt ignores anything beyond "
            f"{MAX_PASSWORD_BYTES}. Use a shorter one so its full length counts."
        )
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Check a password against a bcrypt hash.

    Returns False rather than raising on a malformed hash. A corrupt
    configuration value should fail every login, not crash the endpoint with a
    traceback that reveals what the stored value looks like.
    """
    encoded = password.encode("utf-8")[:MAX_PASSWORD_BYTES]
    try:
        return bcrypt.checkpw(encoded, password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        logger.error(
            "The configured password hash is not a valid bcrypt hash; every "
            "login attempt will fail until it is corrected."
        )
        return False


def check_configuration() -> None:
    """Fail fast when authentication is enabled but cannot work.

    Called from the application lifespan so the process stops at startup with
    an actionable message, rather than accepting requests and rejecting every
    login, or worse, running open.
    """
    if not settings.auth_enabled:
        logger.warning(
            "Authentication is DISABLED. Every endpoint is open, including the "
            "ones that make outbound requests and the one that spends money on "
            "diagnosis. Do not run this way anywhere reachable by anyone else."
        )
        return

    problems: list[str] = []

    if not settings.auth_password_hash:
        problems.append(
            "AUTH_PASSWORD_HASH is not set. Generate one with:\n"
            "    python -m app.hash_password"
        )
    if not settings.jwt_secret:
        problems.append(
            "JWT_SECRET is not set. Generate one with:\n"
            "    python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )
    elif len(settings.jwt_secret) < 32:
        problems.append(
            f"JWT_SECRET is only {len(settings.jwt_secret)} characters. Use at "
            "least 32 so it cannot be guessed by brute force."
        )

    if problems:
        raise ConfigurationError(
            "Authentication is enabled but not configured:\n\n"
            + "\n\n".join(f"  - {problem}" for problem in problems)
            + "\n\nSet these in .env, or set AUTH_ENABLED=false to run without "
            "authentication on a machine only you can reach."
        )


def create_access_token(username: str, *, expires_in: timedelta | None = None) -> str:
    """Issue a signed token for the operator account.

    `jti` is included so a token can be identified in a log without logging
    the token itself, which would be a credential in the log file.
    """
    expires_in = expires_in or timedelta(
        minutes=settings.access_token_expire_minutes
    )
    issued_at = datetime.now(timezone.utc)

    payload = {
        "sub": username,
        "iat": issued_at,
        "exp": issued_at + expires_in,
        "jti": secrets.token_urlsafe(8),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def decode_access_token(token: str) -> str | None:
    """Return the subject of a valid token, or None.

    Every rejection returns None rather than distinguishing expired from
    malformed from wrongly signed. The client can do nothing different with
    that detail, and an attacker probing the signing key can.
    """
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    except JWTError:
        return None

    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject:
        return None
    return subject


def authenticate(username: str, password: str) -> str | None:
    """Verify credentials and return the username, or None.

    The username is compared with `hmac.compare_digest` and the password check
    runs **even when the username is wrong**. Returning early on an unknown
    username would make a wrong name measurably faster than a wrong password,
    which turns the endpoint into a way to confirm the account name.
    """
    expected_user = settings.auth_username
    username_ok = hmac.compare_digest(username.encode(), expected_user.encode())

    # Deliberately not short-circuited: bcrypt is the slow part, so it must run
    # in both cases for the timings to match.
    password_ok = verify_password(password, settings.auth_password_hash)

    if username_ok and password_ok:
        return expected_user
    return None


CREDENTIALS_EXCEPTION = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Not authenticated",
    # Tells a client which scheme to use, which the OpenAPI docs and any
    # standard HTTP client rely on.
    headers={"WWW-Authenticate": "Bearer"},
)


def require_user(
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> str:
    """Dependency that admits a request only with a valid token.

    Attached to whole routers rather than to individual routes. A per-route
    decorator is one `@` away from being forgotten on the next route somebody
    adds, and a forgotten authentication check looks exactly like a working
    one until somebody goes looking.

    When authentication is disabled this returns a fixed name instead of
    rejecting, so that a single-user local instance works without a token
    while every route keeps the same signature and the same dependency.
    """
    if not settings.auth_enabled:
        return "anonymous"

    if not token:
        raise CREDENTIALS_EXCEPTION

    username = decode_access_token(token)
    if username is None:
        raise CREDENTIALS_EXCEPTION

    # Checked against the configured account, so that a token signed before the
    # username changed stops working rather than naming an account that no
    # longer exists.
    if not hmac.compare_digest(
        username.encode(), settings.auth_username.encode()
    ):
        raise CREDENTIALS_EXCEPTION

    return username


CurrentUser = Annotated[str, Depends(require_user)]


__all__ = [
    "ALGORITHM",
    "ConfigurationError",
    "CurrentUser",
    "authenticate",
    "check_configuration",
    "create_access_token",
    "decode_access_token",
    "hash_password",
    "require_user",
    "verify_password",
]
