"""Tell cycles of ORM entities apart from cycles of code.

Entity Framework (and ORMs like it) model a relation from both ends:
``Sale.Customer`` and ``Customer.Sales``. The two entity files then import
each other, which is a dependency cycle by the graph's definition but the
intended shape of the model, not a design problem. A cycle counts as an
entity cycle when every dependency between its members is a navigation
property: the other member's type appears in the file only in auto-property
declarations (``public Customer? Customer { get; set; }``). Any other use (a
method call, a constructor, a static member) makes it a code cycle.

Only C# is recognised for now; other languages always give code cycles.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

ENTITY = "entity"
CODE = "code"

_ENTITY_SUFFIXES = (".cs",)

# An auto-property: modifiers, a type, a name, then `{ get; set; }` (or init,
# or an access modifier on either accessor). What follows the closing brace
# may only name the type again in an empty collection initialiser
# (`= new List<Sale>();`); `= Sale.Create()` is a use of code.
_ACCESS = r"(?:(?:public|protected|internal|private)\s+)?"
_AUTO_PROPERTY = re.compile(
    r"^\s*(?:(?:public|protected|internal|private|virtual|override|required|new|static)\s+)*"
    r"(?P<type>[\w.<>?,\[\]\s]+?)\s+\w+\s*"
    rf"\{{\s*{_ACCESS}get;\s*{_ACCESS}(?:set|init);\s*\}}"
)
_ATTRIBUTE_LINE = re.compile(r"^\s*\[.*\]\s*$")
_EMPTY_NEW = re.compile(r"\s*=\s*new\s+[\w.<>,?\s]*\(\s*\)\s*;")


def classify_cycle(
    members: list[str],
    adjacency: dict[str, list[str]],
    project_root: str | Path | None,
) -> str:
    """``"entity"`` when only navigation properties link ``members``, else ``"code"``."""
    if not project_root or not all(m.endswith(_ENTITY_SUFFIXES) for m in members):
        return CODE
    root = Path(project_root)
    member_set = set(members)
    for source in members:
        try:
            text = (root / source).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return CODE
        lines = _code_lines(text)
        for target in adjacency.get(source, []):
            if target in member_set and not _only_navigation(lines, PurePosixPath(target).stem):
                return CODE
    return ENTITY


def mark_cycle_kinds(
    cycle_details: list[dict],
    adjacency: dict[str, list[str]],
    project_root: str | Path | None,
) -> int:
    """Set ``kind`` on every cycle detail; returns how many are entity cycles."""
    for detail in cycle_details:
        detail["kind"] = classify_cycle(detail["members"], adjacency, project_root)
    return sum(1 for detail in cycle_details if detail["kind"] == ENTITY)


def _code_lines(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("//", "/*", "*")) or _ATTRIBUTE_LINE.match(line):
            continue
        lines.append(line)
    return lines


def _only_navigation(lines: list[str], type_name: str) -> bool:
    """Every mention of ``type_name`` is the type of an auto-property (and one exists)."""
    word = re.compile(rf"\b{re.escape(type_name)}\b")
    found = False
    for line in lines:
        if not word.search(line):
            continue
        match = _AUTO_PROPERTY.match(line)
        if match is None or not word.search(match.group("type")):
            return False
        rest = line[match.end() :]
        if word.search(rest) and not _EMPTY_NEW.match(rest):
            return False
        found = True
    return found
