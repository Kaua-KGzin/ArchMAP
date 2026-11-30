"""The web UI groups big graphs by folder (``static/graph-groups.js``).

Field test: the full file graph of a 196-file C#/TypeScript solution was an
unreadable hairball. Above ``GROUP_THRESHOLD`` files the UI now opens on one
node per folder, at the shallowest depth that gives enough groups.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "archmap"
    / "web-ui"
    / "static"
    / "graph-groups.js"
)
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _run(expression: str, payload: object) -> object:
    script = (
        f"import * as g from {json.dumps(MODULE.as_uri())};\n"
        "const input = JSON.parse(process.argv[1]);\n"
        f"console.log(JSON.stringify({expression}));\n"
    )
    result = subprocess.run(
        [str(NODE), "--input-type=module", "-e", script, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _solution() -> list[str]:
    files = [f"Shop.Api/Services/S{i}.cs" for i in range(60)]
    files += [f"Shop.Api/Domain/E{i}.cs" for i in range(40)]
    files += [f"Shop.Api/Endpoints/X{i}.cs" for i in range(20)]
    files += [f"Shop.Api/Data/D{i}.cs" for i in range(10)]
    files += [f"Shop.Desktop/Forms/F{i}.cs" for i in range(15)]
    files += [f"Shop.Desktop/Devices/V{i}.cs" for i in range(10)]
    files += [f"web/src/components/C{i}.tsx" for i in range(20)]
    files += [f"web/src/api/A{i}.ts" for i in range(5)]
    files += ["Shop.Api/Program.cs", "Shop.Desktop/Program.cs"]
    return files


def test_groups_only_big_graphs() -> None:
    assert _run("[g.shouldGroup(150), g.shouldGroup(151)]", None) == [False, True]


def test_depth_is_the_shallowest_with_enough_groups() -> None:
    # Depth 1 gives 3 groups (Shop.Api, Shop.Desktop, web): too coarse.
    # Depth 2 gives Shop.Api/{Services,Domain,Endpoints,Data}, Shop.Api,
    # Shop.Desktop/{Forms,Devices}, Shop.Desktop, web/src = 9.
    assert _run("g.groupingDepth(input)", _solution()) == 2
    assert _run("g.groupKey('Shop.Api/Services/S1.cs', 2)", None) == "Shop.Api/Services"
    assert _run("g.groupKey('Shop.Api/Program.cs', 2)", None) == "Shop.Api"
    assert _run("g.groupKey('README.md', 2)", None) == "."


def test_grouped_elements_sum_edges_between_folders() -> None:
    nodes = [{"id": f, "type": "file", "isCircular": f.endswith("E0.cs")} for f in _solution()]
    nodes.append({"id": "Newtonsoft.Json", "type": "package"})
    edges = [
        {"source": "Shop.Api/Services/S1.cs", "target": "Shop.Api/Domain/E0.cs"},
        {"source": "Shop.Api/Services/S2.cs", "target": "Shop.Api/Domain/E1.cs"},
        {"source": "Shop.Api/Services/S1.cs", "target": "Shop.Api/Services/S2.cs"},
        {"source": "Shop.Api/Services/S1.cs", "target": "Newtonsoft.Json"},
    ]
    out = _run("g.buildGroupedElements(input.nodes, input.edges)", {"nodes": nodes, "edges": edges})

    groups = {e["data"]["id"]: e["data"] for e in out["elements"] if "source" not in e["data"]}
    links = [e["data"] for e in out["elements"] if "source" in e["data"]]
    assert out["depth"] == 2
    assert len(groups) == 9
    assert groups["group:Shop.Api/Services"]["count"] == 60
    assert groups["group:Shop.Api/Services"]["label"] == "Shop.Api/Services (60)"
    assert groups["group:Shop.Api/Domain"]["isCircular"] is True
    assert groups["group:Shop.Api/Services"]["isCircular"] is False
    # Same-folder edges and package edges are left out; the rest are summed.
    assert links == [
        {
            "id": "gedge:Shop.Api/Services->Shop.Api/Domain",
            "source": "group:Shop.Api/Services",
            "target": "group:Shop.Api/Domain",
            "weight": 2,
            "isCircular": False,
        }
    ]


def test_app_wires_the_grouped_view() -> None:
    static = MODULE.parent
    app = (static / "app.js").read_text(encoding="utf-8")
    html = (static / "index.html").read_text(encoding="utf-8")
    assert 'from "./graph-groups.js"' in app
    assert 'id="groupBtn"' in html
    # Features that select a file must leave the folder view first.
    for caller in (
        "function focusGraphNode",
        "function highlightGraphFiles",
        "function traceFromNodeId",
    ):
        body = app[app.index(caller) : app.index(caller) + 400]
        assert "ensureFilesShown(" in body, caller


def test_a_big_opened_folder_is_grouped_one_level_down() -> None:
    """Opening a 2,327-file folder of a vendored library showed a hairball again.

    Grouping is recursive: a folder with more than ``GROUP_THRESHOLD`` files
    opens as its sub-folders, and the files directly in it form a group of
    their own (``<folder>/.``), so every click goes one level down.
    """
    files = [f"lib/codec/x86/k{i}.c" for i in range(90)]
    files += [f"lib/codec/arm/a{i}.c" for i in range(40)]
    files += [f"lib/codec/c{i}.c" for i in range(30)]
    files += [f"lib/util/u{i}.c" for i in range(20)]
    nodes = [{"id": f, "type": "file"} for f in files]
    edges = [
        {"source": "lib/codec/c1.c", "target": "lib/codec/x86/k1.c"},
        {"source": "lib/codec/c1.c", "target": "lib/util/u1.c"},
    ]
    out = _run(
        "g.buildGroupedElements(input.nodes, input.edges, 'lib/codec')",
        {"nodes": nodes, "edges": edges},
    )
    groups = {e["data"]["id"]: e["data"] for e in out["elements"] if "source" not in e["data"]}
    links = [e["data"]["id"] for e in out["elements"] if "source" in e["data"]]

    assert set(groups) == {"group:lib/codec/x86", "group:lib/codec/arm", "group:lib/codec/."}
    assert groups["group:lib/codec/."]["count"] == 30
    assert groups["group:lib/codec/."]["label"] == "lib/codec (30 files here)"
    assert links == ["gedge:lib/codec/.->lib/codec/x86"]  # lib/util is outside the folder
    assert _run(
        "[g.inFolder('lib/codec/c1.c', 'lib/codec/.'),"
        " g.inFolder('lib/codec/x86/k1.c', 'lib/codec/.'),"
        " g.inFolder('lib/codec/x86/k1.c', 'lib/codec'), g.inFolder('main.c', '.')]",
        None,
    ) == [True, False, True, True]
