"""Code rules skip files that cannot match (``code_rules.required_literals``).

Field test: on a 4,410-file C project (a vendored ffmpeg) ``archmap audit``
took 36 s, 10.6 s of it in six C rules finding 46 matches in total. Each
pattern starts with a lookbehind, so the regex engine tries every position of
the 70 MB instead of jumping to ``strcpy``/``system``.
"""

from __future__ import annotations

from archmap.core.audit import code_rules
from archmap.core.audit.code_rules import CODE_RULES, required_literals, scan_code


def test_literals_of_a_lookbehind_and_alternation() -> None:
    pattern = r"(?<![\w.:>])(?:strcpy|strcat|lstrcpy[AW]?)\s*\("
    assert required_literals(pattern) == ("lstrcpy", "strcat", "strcpy")


def test_literals_follow_literal_runs_into_groups() -> None:
    assert required_literals(r"\bos\.(?:system|popen)\s*\(") == ("os.popen", "os.system")
    assert required_literals(r"\bProcess\.Start\s*\(") == ("Process.Start",)


def test_an_optional_part_ends_a_run_but_later_literals_count() -> None:
    assert required_literals(r"(?<![\w.:>])[fs]?scanf\s*\(") == ("scanf",)


def test_no_literals_when_none_is_required() -> None:
    assert required_literals(r"(?i)select\s") is None  # case-insensitive
    assert required_literals(r"\.(?:x|y)\s*\(") is None  # too short to filter on
    assert required_literals(r"(?:foo)?bar?") is None


def test_every_c_rule_has_literals() -> None:
    c_rules = [rule for rule in CODE_RULES if "c" in rule["languages"]]
    assert c_rules
    unfiltered = [
        rule["id"] for rule in c_rules if required_literals(rule["pattern"].pattern) is None
    ]
    assert unfiltered == []


def test_scan_code_finds_the_same_matches() -> None:
    source = (
        "void f(char *d, const char *s) {\n"
        "    strcpy(d, s);\n"
        '    sscanf(s, "%s", d);\n'
        "    system(s);\n"
        "}\n"
    )
    found = {match["rule"] for match in scan_code("x.c", source)}
    assert {"c-unbounded-copy", "c-scanf-s", "c-system"} <= found
    assert scan_code("y.c", "int main(void) { return 0; }\n") == []
    assert code_rules.LANGUAGE_BY_EXT[".c"] == "c"
