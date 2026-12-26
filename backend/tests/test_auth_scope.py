"""D-016 guardrails: the gateway token opens only rank tracker routes, and the
tracker service (crawler) is kept apart from the SP-API app's credentials."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr

from app import auth
from app.config import Settings, check_settings

BACKEND = Path(__file__).resolve().parents[1]


def _settings(**kw) -> Settings:
    return Settings(DATABASE_URL=SecretStr("postgresql://u:p@localhost/x"), _env_file=None, **kw)


def _creds(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


@pytest.fixture
def tokens(monkeypatch):
    s = _settings(API_TOKEN=SecretStr("api-secret"), CORE_GATEWAY_TOKEN=SecretStr("gateway-secret"))
    monkeypatch.setattr(auth, "get_settings", lambda: s)
    return s


def _rejected(fn, creds) -> bool:
    try:
        fn(creds)
    except HTTPException as e:
        assert e.status_code == 401
        return True
    return False


def test_gateway_token_cannot_open_intentgraph_routes(tokens):
    assert _rejected(auth.require_token, _creds("gateway-secret"))
    assert not _rejected(auth.require_token, _creds("api-secret"))
    assert _rejected(auth.require_token, None)
    assert _rejected(auth.require_token, _creds("wrong"))


def test_tracker_routes_accept_gateway_and_api_token(tokens):
    assert not _rejected(auth.require_tracker_token, _creds("gateway-secret"))
    assert not _rejected(auth.require_tracker_token, _creds("api-secret"))
    assert _rejected(auth.require_tracker_token, None)
    assert _rejected(auth.require_tracker_token, _creds("wrong"))


def test_tracker_service_accepts_only_gateway_token(tokens):
    assert not _rejected(auth.require_gateway_token, _creds("gateway-secret"))
    assert _rejected(auth.require_gateway_token, _creds("api-secret"))


def test_only_gateway_token_configured_keeps_intentgraph_closed(monkeypatch):
    s = _settings(CORE_GATEWAY_TOKEN=SecretStr("gateway-secret"))
    monkeypatch.setattr(auth, "get_settings", lambda: s)
    assert _rejected(auth.require_token, _creds("gateway-secret"))
    assert _rejected(auth.require_token, None)


_DUMMY = {"asin": "B000000000", "slug": "x", "task_id": "x", "product_type": "TEETHER"}
_UUID = "00000000-0000-0000-0000-000000000000"


def _operations(app) -> list[tuple[str, str]]:
    """Every (method, concrete path) the app serves, path parameters filled with dummies."""
    import re

    ops = []
    for path, item in app.openapi()["paths"].items():
        concrete = re.sub(r"\{(\w+)\}", lambda m: _DUMMY.get(m.group(1), _UUID), path)
        for method in item:
            ops.append((method.upper(), concrete))
    return ops


def _client(app, monkeypatch, s):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(auth, "get_settings", lambda: s)
    # No `with`: the lifespan (database, Redis) does not run, so no handler can reach storage.
    return TestClient(app, raise_server_exceptions=False)


def test_core_app_gateway_token_opens_only_track_routes(monkeypatch):
    from app.main import app

    s = _settings(API_TOKEN=SecretStr("api-secret"), CORE_GATEWAY_TOKEN=SecretStr("gateway-secret"))
    client = _client(app, monkeypatch, s)
    ops = _operations(app)
    assert ("POST", f"/listing-changes/{_UUID}/approve") in ops
    assert ("POST", "/track/provider/collect") in ops
    gateway = {"Authorization": "Bearer gateway-secret"}
    for method, path in ops:
        if path == "/health":
            continue
        if path == "/ads/oauth/callback":
            # Amazon must be able to reach the callback without an API bearer token.
            assert client.get(path).status_code == 400
            continue
        if path.startswith("/track"):
            # Accepted by auth; fails later (422 body / 503 no storage), never 401.
            assert client.request(method, path, headers=gateway, json={}).status_code != 401, (method, path)
            assert client.request(method, path, json={}).status_code == 401, (method, path)
        else:
            assert client.request(method, path, headers=gateway, json={}).status_code == 401, (method, path)


def test_core_app_api_token_still_opens_track_routes(monkeypatch):
    from app.main import app

    s = _settings(API_TOKEN=SecretStr("api-secret"), CORE_GATEWAY_TOKEN=SecretStr("gateway-secret"))
    client = _client(app, monkeypatch, s)
    r = client.post("/track/provider/collect", headers={"Authorization": "Bearer api-secret"}, json={})
    assert r.status_code == 422


def test_tracker_settings_refuse_sp_api_credentials(monkeypatch):
    for name in ("LWA_APP_ID", "LWA_CLIENT_SECRET", "SP_API_ACCESS_KEY", "SP_API_SECRET_KEY", "SP_API_ROLE_ARN"):
        monkeypatch.delenv(name, raising=False)
    check_settings(_settings(SERVICE_ROLE="tracker", CRAWLBASE_TOKEN=SecretStr("c")))

    with pytest.raises(RuntimeError, match="SP_API_REFRESH_TOKEN"):
        check_settings(_settings(SERVICE_ROLE="tracker", SP_API_REFRESH_TOKEN=SecretStr("r")))
    with pytest.raises(RuntimeError, match="INGEST_MODE"):
        check_settings(_settings(SERVICE_ROLE="tracker", INGEST_MODE="sp_api"))
    monkeypatch.setenv("LWA_CLIENT_SECRET", "x")
    with pytest.raises(RuntimeError, match="LWA_CLIENT_SECRET"):
        check_settings(_settings(SERVICE_ROLE="tracker"))


def test_tracker_production_requires_gateway_token_not_api_token():
    with pytest.raises(RuntimeError, match="CORE_GATEWAY_TOKEN"):
        check_settings(_settings(SERVICE_ROLE="tracker", ENVIRONMENT="production", API_TOKEN=SecretStr("a")))
    check_settings(_settings(SERVICE_ROLE="tracker", ENVIRONMENT="production",
                             CORE_GATEWAY_TOKEN=SecretStr("g")))


def test_web_production_still_requires_api_token(monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="API_TOKEN"):
        check_settings(_settings(ENVIRONMENT="production", CORE_GATEWAY_TOKEN=SecretStr("g")))


_TRACKER_PROBE = """
import sys
import app.tracker_main as t
paths = sorted(t.app.openapi()["paths"])
bad = [p for p in paths if p != "/health" and not p.startswith("/track")]
assert not bad, bad
assert "/track/provider/collect" in paths
loaded = [m for m in sys.modules if m == "sp_api" or m.startswith("sp_api.")
          or m in ("app.main", "app.worker", "app.listing_push", "app.push_gates", "app.pipeline")
          or m.startswith("app.layers")]
assert not loaded, loaded
print("ok")
"""


def _tracker_env(**extra) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API_", "LWA_"))}
    env.update(DATABASE_URL="postgresql://u:p@localhost/x", SERVICE_ROLE="tracker", INGEST_MODE="fixture",
               LLM_MODE="fixture", ENVIRONMENT="development")
    env.update(extra)
    return env


def test_tracker_app_serves_only_tracker_routes_and_loads_no_sp_api_code():
    r = subprocess.run([sys.executable, "-c", _TRACKER_PROBE], cwd=BACKEND, env=_tracker_env(),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "ok"


def test_tracker_app_refuses_to_start_with_sp_api_credentials():
    r = subprocess.run([sys.executable, "-c", "import app.tracker_main"], cwd=BACKEND,
                       env=_tracker_env(SP_API_CLIENT_SECRET="leak"), capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "SP_API_CLIENT_SECRET" in r.stderr



@pytest.mark.parametrize("name", ["SP_API_TOKEN_ENCRYPTION_KEY", "MCP_API_TOKEN"])
def test_tracker_settings_refuse_web_only_secrets(name):
    with pytest.raises(RuntimeError, match=name):
        check_settings(_settings(
            SERVICE_ROLE="tracker",
            **{name: SecretStr("test-only-secret")},
        ))
