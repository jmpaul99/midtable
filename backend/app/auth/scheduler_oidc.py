"""Google OIDC tokens minted by Cloud Scheduler for three /internal cron routes.

Cloud Run stays public (`--allow-unauthenticated`) because browsers and the
Next.js app call it with Supabase user JWTs. The platform therefore does not
check the scheduler token. These routes verify the signature against Google's
JWKS, then require the configured audience and service-account email.
"""

from __future__ import annotations

import logging
from functools import lru_cache

import jwt
from fastapi import HTTPException, status
from jwt.exceptions import (
    InvalidTokenError,
    PyJWKClientConnectionError,
    PyJWKClientError,
    PyJWKSetError,
)

from app.config import Settings

logger = logging.getLogger(__name__)

GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
CLOCK_LEEWAY_SECONDS = 10

# Paths Cloud Scheduler calls. Other /internal routes stay cron-secret only.
SCHEDULER_HTTP_PATHS = frozenset(
    {
        "/internal/sync-and-score",
        "/internal/draft-maintenance",
        "/internal/sync-fifa-rankings",
    }
)


@lru_cache
def get_jwks_client() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(GOOGLE_CERTS_URL, cache_keys=True, lifespan=3600)


def verify_scheduler_oidc_token(token: str, settings: Settings) -> str:
    """Return the verified service-account email, or raise HTTPException.

    Configuration is checked before any JWKS fetch so a server that has not
    been cut over does not depend on Google to reject a bearer token.
    """
    audience = settings.scheduler_oidc_audience.strip()
    expected_email = settings.scheduler_service_account.strip().lower()
    if not audience or not expected_email:
        logger.warning("scheduler oidc rejected reason=not_configured")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        )

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        logger.warning("scheduler oidc rejected reason=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        ) from exc
    kid = header.get("kid")
    if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
        logger.warning("scheduler oidc rejected reason=header")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        )

    try:
        signing_key = get_jwks_client().get_signing_key(kid).key
    except (PyJWKClientConnectionError, PyJWKSetError) as exc:
        logger.warning("scheduler oidc jwks unavailable error=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scheduler token verification unavailable",
        ) from exc
    except (PyJWKClientError, InvalidTokenError) as exc:
        logger.warning("scheduler oidc rejected reason=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        ) from exc

    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=audience,
            leeway=CLOCK_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "aud", "iss", "email"]},
        )
    except InvalidTokenError as exc:
        logger.warning("scheduler oidc rejected reason=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        ) from exc

    if claims.get("iss") not in GOOGLE_ISSUERS:
        logger.warning("scheduler oidc rejected reason=issuer")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        )

    email = claims.get("email")
    if not isinstance(email, str) or email.strip().lower() != expected_email:
        logger.warning("scheduler oidc rejected reason=email")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        )

    verified = claims.get("email_verified")
    if verified is not True and verified != "true":
        logger.warning("scheduler oidc rejected reason=email_verified")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler token",
        )
    return expected_email
