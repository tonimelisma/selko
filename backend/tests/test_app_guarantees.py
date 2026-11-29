"""Guarantees of the app as a whole: the error path and the start."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from selko.api.app import create_app, lifespan
from selko.config import Config
from selko.services.accounts import TokenKeys


# Validates: SEL-666
def test_an_unhandled_error_is_a_500_the_browser_can_read():
    from selko.config import load_config

    app = create_app()
    origin = load_config().allowed_origins[0]  # what create_app gave CORSMiddleware

    @app.get("/boom-for-test")
    async def boom():
        raise RuntimeError("detail that must not leak")

    response = TestClient(app, raise_server_exceptions=False).get("/boom-for-test", headers={"Origin": origin})

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "detail": "Internal server error"}
    assert response.headers["access-control-allow-origin"] == origin
    assert "detail that must not leak" not in response.text


# Validates: SEL-652
def test_an_unhandled_error_counts_as_a_server_error():
    from selko.services.request_metrics import request_metrics

    app = create_app()

    @app.get("/boom-for-metrics")
    async def boom():
        raise RuntimeError("x")

    before = request_metrics.snapshot()["server_error_routes"].get("/boom-for-metrics", 0)
    TestClient(app, raise_server_exceptions=False).get("/boom-for-metrics")

    assert request_metrics.snapshot()["server_error_routes"]["/boom-for-metrics"] == before + 1


# Validates: SEL-413
def test_token_keys_refuse_a_secret_shorter_than_32_bytes():
    with pytest.raises(ValueError, match="at least 32 bytes"):
        TokenKeys("x" * 31)
    TokenKeys("x" * 32)


# Validates: SEL-671
def test_a_short_signing_secret_refuses_the_start_before_the_database_opens(tmp_path):
    config = Config(environment="development", data_dir=str(tmp_path), jwt_secret="too-short")

    async def start():
        with patch("selko.api.app.load_config", return_value=config):
            async with lifespan(MagicMock()):
                pass

    with pytest.raises(ValueError, match="at least 32 bytes"):
        asyncio.run(start())
    assert not (tmp_path / "selko.db").exists()
