"""``explain`` reads every folder of a file's path, not only the top-level one.

Field test: on a real .NET solution (``Archlab.Backend/Services``, ``/Domain``,
``/Endpoints``, ``/Data``) ``explain`` said "General Project ... no common
patterns" right under "Detected style: modular_monolith", because nodes carry
only their first path segment in ``folder``.
"""

from __future__ import annotations

from archmap.core.analyzer.project_explainer import explain_project


def _node(file_id: str) -> dict:
    return {"id": file_id, "type": "file", "folder": file_id.split("/")[0]}


def test_nested_folders_are_seen() -> None:
    nodes = [
        _node("Shop.Api/Services/OrderService.cs"),
        _node("Shop.Api/Domain/Order.cs"),
        _node("Shop.Api/Endpoints/OrderEndpoints.cs"),
        _node("Shop.Api/Data/ShopDbContext.cs"),
    ]
    result = explain_project(nodes, [])
    assert result["patterns"]["logic"] and result["patterns"]["api"]
    assert result["patterns"]["database"]
    assert result["architecture"] != "General Project"
    assert "services" in result["technical"]
