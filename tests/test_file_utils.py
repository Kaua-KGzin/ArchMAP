from archmap.utils.file_utils import (
    discover_source_files,
    normalize_file_id,
    percentile,
    should_ignore_parts,
    to_file_id,
)


def test_normalize_file_id():
    assert normalize_file_id("./src/main.py") == "src/main.py"
    assert normalize_file_id("src\\main.py") == "src/main.py"


def test_should_ignore_parts():
    assert should_ignore_parts(["src", "node_modules", "package"]) is True
    assert should_ignore_parts(["src", "main", "package"]) is False
    assert should_ignore_parts(["src", "tests", "unit"]) is True
    assert should_ignore_parts(["src", "feature", "package"], {"feature"}) is True


def test_discover_source_files(tmp_path):
    # Test file path input
    single_file = tmp_path / "test.py"
    single_file.write_text("print('test')")
    assert discover_source_files(single_file) == [single_file]

    # Test directory input
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('main')")
    (tmp_path / "src" / "utils.js").write_text("console.log('utils')")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "test.js").write_text("console.log('test')")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_main.py").write_text("print('test-main')")
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "sample.py").write_text("print('sample')")
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "bundle.js").write_text("console.log('bundle')")

    # Text file shouldn't be picked up
    (tmp_path / "test.txt").write_text("text")

    discovered = discover_source_files(tmp_path)
    assert set(discovered) == {
        single_file,
        tmp_path / "src" / "main.py",
        tmp_path / "src" / "utils.js",
    }

    # test single file not supported
    unsupported = tmp_path / "unsupported.txt"
    unsupported.write_text("hello")
    assert discover_source_files(unsupported) == []


def test_discover_source_files_includes_direct_tests_root(tmp_path):
    tests_root = tmp_path / "tests"
    tests_root.mkdir()
    target = tests_root / "test_parser.py"
    target.write_text("print('ok')")

    assert discover_source_files(tests_root) == [target]


def test_discover_source_files_supports_extra_ignored_dirs(tmp_path):
    (tmp_path / "src").mkdir()
    kept = tmp_path / "main.py"
    kept.write_text("print('main')")
    ignored = tmp_path / "src" / "main.py"
    ignored.write_text("print('src-main')")

    assert discover_source_files(tmp_path, extra_ignored_dirs={"src"}) == [kept]


def test_discover_source_files_size_limit(tmp_path):
    small = tmp_path / "small.py"
    small.write_text("print('small')")

    large = tmp_path / "large.py"
    large.write_text("print('large')" * 1000)  # ~13KB

    # Limit at 1KB (1024 bytes)
    discovered = discover_source_files(tmp_path, max_file_size_bytes=1024)
    assert discovered == [small]

    # No limit
    discovered_all = discover_source_files(tmp_path, max_file_size_bytes=0)
    assert set(discovered_all) == {small, large}


def _record_scandir(monkeypatch):
    """Record every directory the walker lists, whatever walker it uses."""
    import os

    visited: list[str] = []
    real_scandir = os.scandir

    def spy(path="."):
        visited.append(os.fspath(path).replace("\\", "/"))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", spy)
    return visited


def test_discover_source_files_never_descends_into_ignored_dirs(tmp_path, monkeypatch):
    # A dependency tree is pruned, not walked and filtered afterwards: on a
    # JS project node_modules holds tens of thousands of files.
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.ts").write_text("export {}")
    deep = tmp_path / "node_modules" / "pkg" / "lib"
    deep.mkdir(parents=True)
    (deep / "index.js").write_text("module.exports = {}")
    (tmp_path / "custom_out" / "nested").mkdir(parents=True)

    visited = _record_scandir(monkeypatch)
    found = discover_source_files(tmp_path, extra_ignored_dirs={"custom_out"})

    assert found == [tmp_path / "src" / "main.ts"]
    assert any(v.endswith("/src") for v in visited)
    assert not any("node_modules" in v for v in visited)
    assert not any("custom_out" in v for v in visited)


def test_discover_source_files_extra_ignored_dir_given_as_path(tmp_path):
    # `.archmap.toml` users write ignore_dirs as paths; the last segment is
    # what matches, as it already does for should_ignore_parts.
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "out.py").write_text("x = 1")
    kept = tmp_path / "app.py"
    kept.write_text("x = 2")

    assert discover_source_files(tmp_path, extra_ignored_dirs={"src/gen"}) == [kept]


def test_endpoint_scanner_never_descends_into_ignored_dirs(tmp_path, monkeypatch):
    from archmap.core.exposure.endpoint_scanner import scan_endpoint_references

    (tmp_path / ".env").write_text("REDIS_URL=redis://cache:6379\n")
    deep = tmp_path / "node_modules" / "pkg"
    deep.mkdir(parents=True)
    (deep / ".env").write_text("REDIS_URL=redis://other:6379\n")

    visited = _record_scandir(monkeypatch)
    refs = scan_endpoint_references(tmp_path)

    assert {r["file"] for r in refs} == {".env"}
    assert not any("node_modules" in v for v in visited)


def test_fingerprint_ignores_changes_in_config_ignored_dirs(tmp_path):
    from archmap.cache import compute_fingerprint

    (tmp_path / "app.py").write_text("x = 1")
    (tmp_path / "generated").mkdir()
    noise = tmp_path / "generated" / "stub.py"
    noise.write_text("y = 1")
    config = {"analysis": {"ignore_dirs": ["generated"]}}

    before = compute_fingerprint(tmp_path, config)
    noise.write_text("y = 2 # regenerated, larger")
    assert compute_fingerprint(tmp_path, config) == before

    (tmp_path / "app.py").write_text("x = 1 # edited, larger")
    assert compute_fingerprint(tmp_path, config) != before


def test_to_file_id(tmp_path):
    # If the root is a file and equals the file_path
    single_file = tmp_path / "test.py"
    single_file.write_text("test")
    assert to_file_id(single_file, single_file) == "test.py"

    # If the root is a directory
    file_path = tmp_path / "src" / "main.py"
    assert to_file_id(tmp_path, file_path) == "src/main.py"


def test_percentile():
    assert percentile([], 0.5) == 0
    assert percentile([1, 2, 3], -0.1) == 1
    assert percentile([1, 2, 3], 1.5) == 3
    assert percentile([1, 2, 3], 0.5) == 2


def test_discover_source_files_skips_dotnet_test_projects(tmp_path):
    """.NET keeps tests in projects of their own, which are skipped like ``tests/``.

    Field test: a 242-file solution had 46 files from ``Archlab.Backend.Tests``
    in the graph, and they were 10 of its 26 god modules.
    """
    kept = tmp_path / "Acme.Api" / "SaleService.cs"
    kept.parent.mkdir()
    kept.write_text("class SaleService {}")
    for project in ("Acme.Api.Tests", "Acme.UnitTests", "Acme.IntegrationTests"):
        (tmp_path / project).mkdir()
        (tmp_path / project / "SaleServiceTests.cs").write_text("class T {}")

    assert discover_source_files(tmp_path) == [kept]
    assert should_ignore_parts(["Acme.Api.Tests", "SaleServiceTests.cs"]) is True
    assert should_ignore_parts(["Acme.Api", "SaleService.cs"]) is False


def test_discover_test_files_walks_dotnet_test_projects(tmp_path):
    from archmap.core.analyzer.test_mapping import discover_test_files

    (tmp_path / "Acme.Api").mkdir()
    (tmp_path / "Acme.Api" / "SaleService.cs").write_text("class SaleService {}")
    (tmp_path / "Acme.Api.Tests").mkdir()
    (tmp_path / "Acme.Api.Tests" / "SaleServiceTests.cs").write_text("class T {}")

    assert set(discover_test_files(tmp_path)) == {"Acme.Api.Tests/SaleServiceTests.cs"}


def test_discover_source_files_skips_maven_and_jest_test_dirs(tmp_path):
    """``src/test/java`` (Maven/Gradle) and ``__tests__/`` (Jest) are tests too.

    Field test: on a 66-file Spring Boot project, 3 of the 11 god modules were
    ``src/test/java/.../*Test.java`` files.
    """
    kept = tmp_path / "src" / "main" / "java" / "Service.java"
    kept.parent.mkdir(parents=True)
    kept.write_text("class Service {}")
    maven = tmp_path / "src" / "test" / "java" / "ServiceTest.java"
    maven.parent.mkdir(parents=True)
    maven.write_text("class ServiceTest {}")
    jest = tmp_path / "web" / "__tests__" / "app.test.ts"
    jest.parent.mkdir(parents=True)
    jest.write_text("test('x', () => {})")

    assert discover_source_files(tmp_path) == [kept]

    from archmap.core.analyzer.test_mapping import discover_test_files

    assert set(discover_test_files(tmp_path)) == {
        "src/test/java/ServiceTest.java",
        "web/__tests__/app.test.ts",
    }
