"""Regression test for FastAPI route registration order."""
from __future__ import annotations

import ast
from pathlib import Path


def test_keyword_groups_router_precedes_generic_asin_router() -> None:
    """Specific /track/groups must not be captured by /track/{asin}."""
    main_path = Path(__file__).resolve().parents[1] / "app" / "main.py"
    module = ast.parse(main_path.read_text(encoding="utf-8"))

    router_positions: dict[str, int] = {}
    for position, node in enumerate(module.body):
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "app"
            and call.func.attr == "include_router"
            and call.args
            and isinstance(call.args[0], ast.Name)
        ):
            continue
        router_positions[call.args[0].id] = position

    assert "rank_tracker_groups_router" in router_positions
    assert "rank_tracker_router" in router_positions
    assert (
        router_positions["rank_tracker_groups_router"]
        < router_positions["rank_tracker_router"]
    )
