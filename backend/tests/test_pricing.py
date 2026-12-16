"""Every model the app is configured to call must have a price, or its calls are
logged as costing USD 0 and spend reports and budget checks silently miss them."""
import importlib
import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

import pytest  # noqa: E402

import app.finops as finops  # noqa: E402
from app.config import Settings  # noqa: E402


@pytest.fixture
def fresh_finops(monkeypatch):
    """finops with no MODEL_PRICING_JSON, reloaded again afterwards so other tests see a clean module."""
    monkeypatch.delenv("MODEL_PRICING_JSON", raising=False)
    importlib.reload(finops)
    yield finops
    monkeypatch.delenv("MODEL_PRICING_JSON", raising=False)
    importlib.reload(finops)


def test_default_models_are_priced(fresh_finops, monkeypatch):
    for var in ("FLASH_MODEL", "PRO_MODEL", "EMBEDDING_MODEL"):
        monkeypatch.delenv(var, raising=False)
    s = Settings(_env_file=None)
    assert fresh_finops.unpriced_models(fresh_finops.configured_models(s)) == []


def test_models_in_this_environment_are_priced(fresh_finops):
    """Fails in any environment (CI, a developer's .env) that names a model with no price."""
    s = Settings()
    assert fresh_finops.unpriced_models(fresh_finops.configured_models(s)) == []


def test_unpriced_model_is_reported(fresh_finops):
    assert fresh_finops.unpriced_models(["gemini-9-imaginary", "gemini-2.5-flash", None, ""]) == ["gemini-9-imaginary"]
    # fixture mode logs calls as fixture/<model>; the prefix is ignored
    assert fresh_finops.unpriced_models(["fixture/gemini-3.5-flash-lite"]) == []
    assert fresh_finops.unpriced_models(["fixture/gemini-9-imaginary"]) == ["fixture/gemini-9-imaginary"]


def test_warn_unpriced_logs_an_error(fresh_finops, caplog):
    s = Settings(_env_file=None, FLASH_MODEL="gemini-9-imaginary")
    with caplog.at_level("ERROR", logger="app.finops"):
        assert fresh_finops.warn_unpriced(s) == ["gemini-9-imaginary"]
    assert "gemini-9-imaginary" in caplog.text


def test_pricing_json_prices_a_new_model(fresh_finops, monkeypatch):
    monkeypatch.setenv("MODEL_PRICING_JSON", '{"gemini-9-imaginary": [1.0, 0.1, 4.0]}')
    f = importlib.reload(fresh_finops)
    assert f.unpriced_models(["gemini-9-imaginary"]) == []
    assert f.compute_cost_usd("gemini-9-imaginary", 1_000_000, 0, 500_000) == 3.0


def test_invalid_pricing_json_keeps_built_in_prices(fresh_finops, monkeypatch):
    monkeypatch.setenv("MODEL_PRICING_JSON", "{not json")
    f = importlib.reload(fresh_finops)
    assert f.compute_cost_usd("gemini-2.5-flash", 1_000_000, 0, 0) == 0.3


def test_default_flash_model_cost(fresh_finops):
    # Google AI paid tier: USD 0.30 input, 0.03 cached input, 2.50 output per 1M tokens
    assert fresh_finops.compute_cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000, 1_000_000) == 2.83
