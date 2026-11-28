"""Cloud Scheduler OIDC auth for the three /internal cron routes."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError

from app.auth.scheduler_oidc import (
    SCHEDULER_HTTP_PATHS,
    verify_scheduler_oidc_token,
)
from app.config import Settings, get_settings
from app.db import get_db
from app.deps import require_cron_or_scheduler, require_cron_secret
from app.main import app
from app.routers.internal import router as internal_router
from app.routers.ranking_catalog import router as ranking_router
from app.routers.sync import router as sync_router

SA = "midtable-scheduler@sitebot-532e0.iam.gserviceaccount.com"
AUDIENCE = "https://midtable-api/scheduler"
CRON = "prod-cron-secret-value"


@pytest.fixture(scope="module")
def rsa_private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "auth_bypass_email": "",
        "cron_secret": CRON,
        "scheduler_service_account": SA,
        "scheduler_oidc_audience": AUDIENCE,
    }
    values.update(overrides)
    return Settings(**values)


def _token(
    private_key,
    *,
    email=SA,
    audience=AUDIENCE,
    issuer="https://accounts.google.com",
    email_verified=True,
    exp_delta=300,
    kid="test-key",
    algorithm="RS256",
    include_email=True,
):
    now = int(time.time())
    payload = {
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + exp_delta,
        "sub": "scheduler-sub",
    }
    if include_email:
        payload["email"] = email
        payload["email_verified"] = email_verified
    headers = {"kid": kid} if kid is not None else None
    return jwt.encode(payload, private_key, algorithm=algorithm, headers=headers)


class _KeyClient:
    def __init__(self, key):
        self.key = key

    def get_signing_key(self, kid):
        assert kid == "test-key"
        return SimpleNamespace(key=self.key)


def _use_key(monkeypatch, public_key):
    monkeypatch.setattr(
        "app.auth.scheduler_oidc.get_jwks_client",
        lambda: _KeyClient(public_key),
    )


def test_scheduled_routes_use_scheduler_dependency():
    found = set()
    for route in internal_router.routes:
        path = getattr(route, "path", None)
        if path in SCHEDULER_HTTP_PATHS:
            deps = [item.dependency for item in route.dependencies]
            assert require_cron_or_scheduler in deps
            assert require_cron_secret not in deps
            found.add(path)
    assert found == set(SCHEDULER_HTTP_PATHS)


def test_worker_callbacks_stay_on_cron_secret():
    seen = []
    for route in list(sync_router.routes) + list(ranking_router.routes):
        path = getattr(route, "path", "")
        if path.startswith("/internal/"):
            deps = [item.dependency for item in route.dependencies]
            assert require_cron_secret in deps
            assert require_cron_or_scheduler not in deps
            seen.append(path)
    assert "/internal/league-jobs/{job_id}/run" in seen
    assert "/internal/platform-jobs/{job_id}/run" in seen


def test_oidc_accepts_google_token(monkeypatch, rsa_private_key):
    _use_key(monkeypatch, rsa_private_key.public_key())
    email = verify_scheduler_oidc_token(_token(rsa_private_key), _settings())
    assert email == SA


def test_oidc_accepts_email_verified_string(monkeypatch, rsa_private_key):
    _use_key(monkeypatch, rsa_private_key.public_key())
    email = verify_scheduler_oidc_token(
        _token(rsa_private_key, email_verified="true"),
        _settings(),
    )
    assert email == SA


def test_oidc_accepts_email_case_insensitive(monkeypatch, rsa_private_key):
    _use_key(monkeypatch, rsa_private_key.public_key())
    email = verify_scheduler_oidc_token(
        _token(rsa_private_key, email=SA.upper()),
        _settings(),
    )
    assert email == SA


@pytest.mark.parametrize(
    "kwargs",
    [
        {"email": "other@sitebot-532e0.iam.gserviceaccount.com"},
        {"audience": "https://example.invalid/scheduler"},
        {"issuer": "https://evil.example"},
        {"email_verified": False},
        {"exp_delta": -120},
        {"include_email": False},
        {"kid": None},
        {"algorithm": "HS256", "kid": "test-key"},
    ],
)
def test_oidc_rejects_bad_token(monkeypatch, rsa_private_key, kwargs):
    def _boom():
        raise AssertionError("JWKS client should not be used for a rejected header")

        skip_jwks = ("kid" in kwargs and kwargs["kid"] is None) or kwargs.get(
            "algorithm"
        ) == "HS256"
        if skip_jwks:
            monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", _boom)
        else:
            _use_key(monkeypatch, rsa_private_key.public_key())
    token_kwargs = dict(kwargs)
    algorithm = token_kwargs.pop("algorithm", "RS256")
    key = rsa_private_key if algorithm == "RS256" else "x" * 32
    token = _token(key, algorithm=algorithm, **token_kwargs)
    with pytest.raises(HTTPException) as exc_info:
        verify_scheduler_oidc_token(token, _settings())
    assert exc_info.value.status_code == 401


def test_oidc_rejects_wrong_signing_key(monkeypatch, rsa_private_key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _use_key(monkeypatch, other.public_key())
    with pytest.raises(Exception) as exc_info:
        verify_scheduler_oidc_token(_token(rsa_private_key), _settings())
    assert exc_info.value.status_code == 401


def test_oidc_jwks_outage_is_503(monkeypatch):
    class _Down:
        def get_signing_key(self, kid):
            raise PyJWKClientConnectionError('Fail to fetch data from the url, err: "timed out"')

    monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", lambda: _Down())
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(Exception) as exc_info:
        verify_scheduler_oidc_token(_token(private), _settings())
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Scheduler token verification unavailable"


def test_oidc_unknown_kid_is_401(monkeypatch):
    class _Missing:
        def get_signing_key(self, kid):
            raise PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')

    monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", lambda: _Missing())
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(Exception) as exc_info:
        verify_scheduler_oidc_token(_token(private), _settings())
    assert exc_info.value.status_code == 401


def test_oidc_disabled_when_unconfigured(monkeypatch, rsa_private_key):
    def _boom():
        raise AssertionError("JWKS should not be fetched when OIDC is not configured")

    monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", _boom)
    with pytest.raises(Exception) as exc_info:
        verify_scheduler_oidc_token(
            _token(rsa_private_key),
            _settings(scheduler_service_account="", scheduler_oidc_audience=""),
        )
    assert exc_info.value.status_code == 401


def test_accounts_google_issuer_without_scheme(monkeypatch, rsa_private_key):
    _use_key(monkeypatch, rsa_private_key.public_key())
    email = verify_scheduler_oidc_token(
        _token(rsa_private_key, issuer="accounts.google.com"),
        _settings(),
    )
    assert email == SA


def _install_overrides(settings: Settings):
    def _db():
        yield MagicMock()

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = _db


def _clear_overrides():
    app.dependency_overrides.pop(get_settings, None)
    app.dependency_overrides.pop(get_db, None)


def test_cron_secret_still_runs_draft_maintenance(monkeypatch):
    settings = _settings()
    _install_overrides(settings)
    monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", lambda: (_ for _ in ()).throw(AssertionError("jwks")))
    try:
        with patch("app.middleware.get_settings", return_value=settings):
            with patch(
                "app.routers.internal.run_draft_maintenance",
                return_value={"ok": True, "leagues_considered": 0, "results": []},
            ) as run:
                response = TestClient(app).post(
                    "/internal/draft-maintenance",
                    headers={"X-Cron-Secret": CRON},
                )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        run.assert_called_once()
    finally:
        _clear_overrides()


def test_scheduler_bearer_runs_draft_maintenance(monkeypatch, rsa_private_key):
    settings = _settings()
    _install_overrides(settings)
    _use_key(monkeypatch, rsa_private_key.public_key())
    try:
        with patch("app.middleware.get_settings", return_value=settings):
            with patch(
                "app.routers.internal.run_draft_maintenance",
                return_value={"ok": True, "leagues_considered": 1, "results": []},
            ) as run:
                response = TestClient(app).post(
                    "/internal/draft-maintenance",
                    headers={"Authorization": f"Bearer {_token(rsa_private_key)}"},
                )
        assert response.status_code == 200
        assert response.json()["leagues_considered"] == 1
        run.assert_called_once()
    finally:
        _clear_overrides()


def test_wrong_cron_secret_does_not_fall_through_to_oidc(monkeypatch, rsa_private_key):
    settings = _settings()
    _install_overrides(settings)

    def _boom():
        raise AssertionError("a bad cron secret must not be checked as OIDC")

    monkeypatch.setattr("app.auth.scheduler_oidc.get_jwks_client", _boom)
    try:
        with patch("app.middleware.get_settings", return_value=settings):
            with patch(
                "app.routers.internal.run_draft_maintenance",
            ) as run:
                response = TestClient(app).post(
                    "/internal/draft-maintenance",
                    headers={
                        "X-Cron-Secret": "wrong-secret",
                        "Authorization": f"Bearer {_token(rsa_private_key)}",
                    },
                )
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid cron secret"
        run.assert_not_called()
    finally:
        _clear_overrides()


def test_internal_without_credentials_is_401():
    settings = _settings()
    _install_overrides(settings)
    try:
        with patch("app.middleware.get_settings", return_value=settings):
            response = TestClient(app).post("/internal/sync-fifa-rankings")
        assert response.status_code == 401
        assert response.json()["detail"] == "Bearer token required"
    finally:
        _clear_overrides()


def test_league_job_bearer_alone_is_rejected_by_gate():
    settings = _settings()
    try:
        with patch("app.middleware.get_settings", return_value=settings):
            response = TestClient(app).post(
                f"/internal/league-jobs/{uuid4()}/run",
                headers={"Authorization": "Bearer not-a-scheduler-token"},
            )
        assert response.status_code == 401
        assert response.json()["detail"] == "Bearer token required"
    finally:
        _clear_overrides()
