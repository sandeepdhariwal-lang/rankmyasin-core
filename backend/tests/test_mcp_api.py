"""Regression guards for nullable MCP reporting filters.

PostgreSQL cannot infer the type of a NULL bind used only in an IS NULL
predicate. Keep explicit SQL casts on every optional filter bind.
"""
from pathlib import Path

MCP_API_SOURCE = Path(__file__).resolve().parents[1] / "app" / "mcp_api.py"


def test_sales_traffic_optional_filters_have_explicit_postgres_types():
    source = MCP_API_SOURCE.read_text()
    assert "CAST(:start_date AS date) IS NULL" in source
    assert "t.week_start_date >= CAST(:start_date AS date)" in source
    assert "CAST(:end_date AS date) IS NULL" in source
    assert "t.week_start_date <= CAST(:end_date AS date)" in source
    assert "CAST(:asin AS text) IS NULL" in source
    assert "a.asin = CAST(:asin AS text)" in source


def test_search_query_performance_optional_filters_have_explicit_postgres_types():
    source = MCP_API_SOURCE.read_text()
    assert source.count("CAST(:asin AS text) IS NULL") == 2
    assert source.count("a.asin = CAST(:asin AS text)") == 2
    assert "CAST(:week AS date) IS NULL" in source
    assert "q.week_start_date = CAST(:week AS date)" in source
