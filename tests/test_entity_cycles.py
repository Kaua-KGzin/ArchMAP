"""Cycles of ORM entities (EF Core navigation properties) weigh less than code cycles.

Field test: on a 242-file C#/TypeScript solution, 3 of 6 cycles were EF Core
entities that reference each other from both ends of a relation
(``Sale.Customer`` / ``Customer.Sales``). That is how EF models relations, not
a design problem, yet each was a high-severity finding worth 12 health points.
"""

from __future__ import annotations

from pathlib import Path

from archmap.core import analyze_project

_SALE = """namespace Shop.Domain;

public sealed class Sale
{
    public int Id { get; set; }
    // The buyer, when known.
    public int? CustomerId { get; set; }
    public Customer? Customer { get; set; }
    public List<SaleItem> Items { get; set; } = [];
}
"""
_CUSTOMER = """namespace Shop.Domain;

public sealed class Customer
{
    public int Id { get; set; }
    public required string Name { get; init; }
    public ICollection<Sale> Sales { get; set; } = new List<Sale>();
}
"""
_SALE_ITEM = """namespace Shop.Domain;

public sealed class SaleItem
{
    public int Id { get; set; }
    public virtual Sale Sale { get; private set; } = null!;
}
"""
_LINK = """namespace Shop.Devices;

public interface IPrinterLink
{
    static IPrinterLink Create(bool simulated) => simulated ? new FakeLink() : null!;
}
"""
_FAKE = """namespace Shop.Devices;

public sealed class FakeLink : IPrinterLink
{
}
"""


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _cycles_by_kind(report: dict) -> dict[str, list[list[str]]]:
    kinds: dict[str, list[list[str]]] = {}
    for detail in report["cycleDetails"]:
        kinds.setdefault(detail["kind"], []).append(sorted(detail["members"]))
    return kinds


def test_navigation_property_cycle_is_an_entity_cycle(tmp_path: Path) -> None:
    root = _write(
        tmp_path,
        {
            "Domain/Sale.cs": _SALE,
            "Domain/Customer.cs": _CUSTOMER,
            "Domain/SaleItem.cs": _SALE_ITEM,
            "Devices/IPrinterLink.cs": _LINK,
            "Devices/FakeLink.cs": _FAKE,
        },
    )
    report = analyze_project(root, use_cache=False)

    assert _cycles_by_kind(report) == {
        "entity": [["Domain/Customer.cs", "Domain/Sale.cs", "Domain/SaleItem.cs"]],
        "code": [["Devices/FakeLink.cs", "Devices/IPrinterLink.cs"]],
    }
    assert report["metrics"]["entityCycleCount"] == 1

    severity = {
        f["message"].split(":")[0]: f["severity"]
        for f in report["findings"]
        if f["category"] == "circular_dependency"
    }
    assert severity == {"Circular dependency": "high", "Entity navigation cycle": "low"}


def test_entity_cycles_cost_less_health_than_code_cycles(tmp_path: Path) -> None:
    entities = _write(
        tmp_path / "entities",
        {
            "Domain/Sale.cs": _SALE,
            "Domain/Customer.cs": _CUSTOMER,
            "Domain/SaleItem.cs": _SALE_ITEM,
        },
    )
    code = _write(
        tmp_path / "code",
        {"Devices/IPrinterLink.cs": _LINK, "Devices/FakeLink.cs": _FAKE},
    )
    entity_health = analyze_project(entities, use_cache=False)["architecture"]["health"]
    code_health = analyze_project(code, use_cache=False)["architecture"]["health"]

    assert entity_health["score"] > code_health["score"]
    assert "1 entity navigation cycle(s)" in entity_health["drivers"]
    assert "1 circular dependency group(s)" in code_health["drivers"]


def test_a_method_call_between_entities_makes_it_a_code_cycle(tmp_path: Path) -> None:
    customer = _CUSTOMER.replace(
        "    public ICollection<Sale> Sales",
        "    public decimal Total() => Sales.Sum(s => Sale.TotalOf(s));\n"
        "    public ICollection<Sale> Sales",
    )
    root = _write(
        tmp_path,
        {"Domain/Sale.cs": _SALE, "Domain/Customer.cs": customer, "Domain/SaleItem.cs": _SALE_ITEM},
    )

    assert set(_cycles_by_kind(analyze_project(root, use_cache=False))) == {"code"}


def test_an_initialiser_that_calls_the_other_entity_is_code(tmp_path: Path) -> None:
    from archmap.core.analyzer.entity_cycles import classify_cycle

    owner = "class B\n{\n    public A? Owner { get; set; }\n}\n"
    calls = "class A\n{\n    public B Other { get; set; } = B.Create();\n}\n"
    empty = "class A\n{\n    public List<B> Others { get; set; } = new List<B>();\n}\n"
    adjacency = {"A.cs": ["B.cs"], "B.cs": ["A.cs"]}

    root = _write(tmp_path, {"A.cs": calls, "B.cs": owner})
    assert classify_cycle(["A.cs", "B.cs"], adjacency, root) == "code"
    root = _write(tmp_path, {"A.cs": empty})
    assert classify_cycle(["A.cs", "B.cs"], adjacency, root) == "entity"


def test_only_csharp_cycles_can_be_entity_cycles(tmp_path: Path) -> None:
    from archmap.core.analyzer.entity_cycles import classify_cycle

    adjacency = {"a.py": ["b.py"], "b.py": ["a.py"]}
    assert classify_cycle(["a.py", "b.py"], adjacency, tmp_path) == "code"
    assert classify_cycle(["A.cs", "B.cs"], {"A.cs": ["B.cs"]}, tmp_path) == "code"  # unreadable
