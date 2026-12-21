"""
Startup guard for the token-signing secret and the development auth bypass.

Run with: pytest test_security_config.py -v
"""
import asyncio

import pytest

import app.main as main
from app.security import DEV_JWT_SECRET, get_jwt_secret, validate_auth_config

PLATFORM_VARS = (
    "RAILWAY_ENVIRONMENT",
    "RAILWAY_PROJECT_ID",
    "RENDER",
    "RENDER_SERVICE_ID",
)
STRONG_SECRET = "s" * 32


@pytest.fixture(autouse=True)
def off_platform(monkeypatch):
    for name in (*PLATFORM_VARS, "AUTH_BYPASS", "JWT_SECRET"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("secret", [None, "", " " * 40, DEV_JWT_SECRET, "x" * 31])
def test_platform_rejects_missing_or_weak_secret(monkeypatch, secret):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    if secret is not None:
        monkeypatch.setenv("JWT_SECRET", secret)

    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        validate_auth_config()


def test_error_does_not_reveal_the_secret(monkeypatch):
    secret = "x" * 31
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setenv("JWT_SECRET", secret)

    with pytest.raises(RuntimeError) as excinfo:
        validate_auth_config()

    assert secret not in str(excinfo.value)


@pytest.mark.parametrize("value", ["true", "TRUE"])
def test_platform_rejects_auth_bypass(monkeypatch, value):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setenv("JWT_SECRET", STRONG_SECRET)
    monkeypatch.setenv("AUTH_BYPASS", value)

    with pytest.raises(RuntimeError, match="AUTH_BYPASS"):
        validate_auth_config()


@pytest.mark.parametrize("platform_var", ["RAILWAY_ENVIRONMENT", "RENDER"])
def test_platform_accepts_strong_secret(monkeypatch, platform_var):
    monkeypatch.setenv(platform_var, "true")
    monkeypatch.setenv("JWT_SECRET", STRONG_SECRET)

    validate_auth_config()


def test_local_development_needs_no_configuration(monkeypatch):
    validate_auth_config()
    assert get_jwt_secret() == DEV_JWT_SECRET

    monkeypatch.setenv("AUTH_BYPASS", "true")
    validate_auth_config()


def test_startup_fails_before_the_database_and_workers(monkeypatch):
    touched = []

    class Engine:
        def connect(self):
            touched.append("engine")
            raise AssertionError("database reached")

    def scheduler():
        touched.append("scheduler")
        raise AssertionError("scheduler reached")

    monkeypatch.setattr(main, "engine", Engine())
    monkeypatch.setattr(main, "get_scheduler", scheduler)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")

    async def boot():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        asyncio.run(boot())
    assert touched == []
