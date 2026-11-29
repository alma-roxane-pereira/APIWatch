"""The login route."""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm

from ..config import settings
from ..schemas import TokenRead
from ..security import authenticate, create_access_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/token", response_model=TokenRead)
def issue_token(form: OAuth2PasswordRequestForm = Depends()):
    """Exchange a username and password for a bearer token.

    Takes form-encoded credentials rather than JSON, which is what the OAuth2
    password flow specifies and what the generated API documentation's login
    button and every standard client already send.

    A wrong username and a wrong password produce the identical response, so
    the endpoint cannot be used to find out whether an account name is
    correct.
    """
    username = authenticate(form.username, form.password)

    if username is None:
        # Logged without the attempted username. On a single-account instance
        # the only interesting thing an attacker could put there is a payload,
        # and writing it to the log would be storing their input in a file an
        # operator later reads.
        logger.warning("Rejected a login attempt with invalid credentials.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    logger.info("Issued an access token for %s.", username)

    return TokenRead(
        access_token=create_access_token(username),
        token_type="bearer",
        expires_in_seconds=settings.access_token_expire_minutes * 60,
    )
