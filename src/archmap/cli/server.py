from __future__ import annotations

import importlib.resources
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape as _xml_escape

from archmap.cli.reporting import announce_budget
from archmap.core import analyze_project
from archmap.core.advisor import advise_architecture
from archmap.utils.file_utils import normalize_file_id
from archmap.utils.paths import resolve_inside


@dataclass
class ReportState:
    path: Path
    report: dict[str, Any]
    history_cache: dict[tuple[str, int], dict] = field(default_factory=dict)
    _listeners: list[threading.Event] = field(default_factory=list, repr=False)
    _listeners_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_path(cls, path: str | Path, **_kwargs) -> ReportState:
        resolved = Path(path).resolve()
        report = analyze_project(resolved)
        announce_budget(report)
        return cls(path=resolved, report=report)

    def set_path(self, new_path: Path) -> None:
        self.path = new_path.resolve()
        self.reanalyze()

    def reanalyze(self) -> None:
        self.report = analyze_project(self.path)
        announce_budget(self.report)
        self.history_cache.clear()
        self.notify_listeners()

    def notify_listeners(self) -> None:
        with self._listeners_lock:
            for event in self._listeners:
                event.set()

    def history(self, *, ref: str = "HEAD", limit: int = 12) -> dict:
        cache_key = (ref, limit)
        if cache_key not in self.history_cache:
            self.history_cache[cache_key] = {"snapshots": [], "windowSize": 0, "ref": ref}
        return self.history_cache[cache_key]


def resolve_static_dir() -> Path:
    # PyInstaller frozen bundle
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "web-ui" / "static"

    # Installed wheel: static files are bundled inside the archmap package
    try:
        pkg_ref = importlib.resources.files("archmap") / "web-ui" / "static"
        pkg_path = Path(str(pkg_ref))
        if pkg_path.is_dir():
            return pkg_path
    except (TypeError, AttributeError):
        pass

    # Source-checkout fallback: src/archmap/web-ui/static
    return Path(__file__).resolve().parents[1] / "web-ui" / "static"


_REANALYZE_COOLDOWN: float = 2.0


def build_http_handler(state: ReportState, static_dir: Path) -> type[SimpleHTTPRequestHandler]:
    health_payload = {"status": "ok"}
    _reanalyze_lock = threading.Lock()
    _reanalyze_last: list[float] = [0.0]

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(static_dir), **kwargs)

        def _is_local_request(self) -> bool:
            return self.client_address[0] in {"127.0.0.1", "::1", "localhost"}

        # All POST endpoints mutate server state, read local files, switch the
        # analyzed directory, or trigger outbound LLM requests. None of these
        # are safe to expose to other hosts, so every one is gated to loopback.
        _LOCAL_ONLY_POST = {
            "/api/advise": "_handle_advise",
            "/api/open": "_handle_open_project",
            "/api/open-file": "_handle_open_file",
            "/api/project": "_handle_set_project",
            "/api/reanalyze": "_handle_reanalyze",
            "/api/context": "_handle_context",
            "/api/inspect": "_handle_inspect",
            "/api/hexdump": "_handle_hexdump",
            "/api/strings": "_handle_strings",
            "/api/audit": "_handle_audit",
            # POST + local-only like the toolkit: hosts and open ports of the
            # user's network must not be readable by whoever reaches the port.
            "/api/network": "_handle_network",
        }

        def do_POST(self):  # noqa: N802
            handler_name = self._LOCAL_ONLY_POST.get(self.path)
            if handler_name is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if not self._is_local_request():
                self._write_json(
                    HTTPStatus.FORBIDDEN,
                    {"status": "error", "message": "only available on localhost"},
                )
                return
            # A page on another origin can only send JSON after a CORS preflight,
            # which this server never approves; requiring it blocks CSRF from any
            # website the user visits while `archmap serve` is running.
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._write_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"status": "error", "message": "Content-Type must be application/json"},
                )
                return
            getattr(self, handler_name)()

        def do_GET(self):  # noqa: N802
            parsed_url = urlsplit(self.path)
            request_path = parsed_url.path

            if request_path == "/api/graph":
                self._write_json(HTTPStatus.OK, state.report)
                return

            if request_path == "/api/history":
                self._handle_history(parsed_url.query)
                return

            if request_path == "/api/project":
                self._write_json(HTTPStatus.OK, {"path": str(state.path)})
                return

            if request_path == "/api/health":
                self._write_json(HTTPStatus.OK, health_payload)
                return

            if request_path == "/api/badge":
                self._handle_badge()
                return

            if request_path == "/api/events":
                self._handle_events()
                return

            if request_path == "/":
                self.path = "/index.html"
            elif request_path != self.path:
                self.path = request_path

            super().do_GET()

        def _handle_open_project(self) -> None:
            new_path, picker_error = self._pick_directory()
            if picker_error:
                self._write_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    {
                        "status": "unsupported",
                        "mode": "manual_path",
                        "message": picker_error,
                    },
                )
                return

            if not new_path:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return

            try:
                state.set_path(new_path)
            except (OSError, RuntimeError, ValueError) as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "message": str(exc)},
                )
                return

            self._write_json(
                HTTPStatus.OK,
                {"status": "success", "path": str(new_path.resolve())},
            )

        def _handle_set_project(self) -> None:
            payload = self._read_json_body()
            next_path = str(payload.get("path", "")).strip()
            if not next_path:
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": "body.path is required"},
                )
                return

            resolved = Path(next_path).expanduser().resolve()
            if not resolved.is_dir():
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": f"not a directory: {resolved}"},
                )
                return

            try:
                state.set_path(resolved)
            except (OSError, RuntimeError, ValueError) as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "message": str(exc)},
                )
                return

            self._write_json(
                HTTPStatus.OK,
                {"status": "success", "path": str(state.path)},
            )

        def _handle_open_file(self) -> None:
            payload = self._read_json_body()
            node_id = str(payload.get("nodeId", "")).strip()
            if not node_id:
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": "body.nodeId is required"},
                )
                return

            target_path = _resolve_node_file_path(state.path, state.report, node_id)
            if target_path is None:
                self._write_json(
                    HTTPStatus.NOT_FOUND,
                    {
                        "status": "error",
                        "message": f"File node not found or unavailable: {node_id}",
                    },
                )
                return

            try:
                _open_local_path(target_path)
            except (OSError, RuntimeError) as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "message": str(exc)},
                )
                return

            self._write_json(
                HTTPStatus.OK,
                {"status": "success", "path": str(target_path)},
            )

        def _handle_reanalyze(self) -> None:
            now = time.monotonic()
            with _reanalyze_lock:
                elapsed = now - _reanalyze_last[0]
                if elapsed < _REANALYZE_COOLDOWN:
                    self._write_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {
                            "status": "error",
                            "message": (
                                f"rate limit: wait {_REANALYZE_COOLDOWN:.0f}s between requests"
                            ),
                        },
                    )
                    return
                _reanalyze_last[0] = now

            try:
                state.reanalyze()
            except (OSError, RuntimeError, ValueError) as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "message": str(exc)},
                )
                return

            self._write_json(HTTPStatus.OK, {"status": "success", "path": str(state.path)})

        def _handle_history(self, query_string: str) -> None:
            query = parse_qs(query_string)
            ref = str(query.get("ref", ["HEAD"])[0] or "HEAD").strip() or "HEAD"
            limit = _parse_history_limit(query.get("limit", ["12"])[0])

            try:
                history = state.history(ref=ref, limit=limit)
            except (OSError, RuntimeError, ValueError) as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "message": str(exc)},
                )
                return

            self._write_json(HTTPStatus.OK, history)

        def _handle_events(self) -> None:
            event = threading.Event()
            with state._listeners_lock:
                state._listeners.append(event)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            try:
                # Initial connected message
                self.wfile.write(b"data: connected\n\n")
                self.wfile.flush()

                while True:
                    # Wait for 30s or until notified
                    if event.wait(timeout=30):
                        self.wfile.write(b"data: reload\n\n")
                        self.wfile.flush()
                        event.clear()
                    else:
                        # Keep-alive ping
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError, OSError):
                # Client disconnected
                pass
            finally:
                with state._listeners_lock:
                    if event in state._listeners:
                        state._listeners.remove(event)

        def end_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self';"
                " script-src 'self';"
                " style-src 'self' 'unsafe-inline' https://fonts.googleapis.com;"
                " font-src 'self' https://fonts.gstatic.com;"
                " img-src 'self' data:;"
                " connect-src 'self'",
            )
            super().end_headers()

        def _write_json(self, status: HTTPStatus, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            _MAX_BODY_BYTES = 1_048_576  # 1 MB

            try:
                content_length = int(self.headers.get("Content-Length", "0") or "0")
            except (ValueError, TypeError):
                return {}

            if content_length <= 0 or content_length > _MAX_BODY_BYTES:
                return {}

            body = self.rfile.read(content_length)
            if not body:
                return {}

            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

            return payload if isinstance(payload, dict) else {}

        def _pick_directory(self) -> tuple[Path | None, str | None]:
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                try:
                    root.withdraw()
                    root.attributes("-topmost", True)
                    directory = filedialog.askdirectory(title="ArchMAP - Select Project Folder")
                    return (Path(directory), None) if directory else (None, None)
                finally:
                    root.destroy()
            except (ImportError, OSError, RuntimeError) as exc:
                return None, _describe_directory_picker_error(exc)

        def _handle_badge(self) -> None:
            health = state.report.get("architecture", {}).get("health", {})
            score = int(health.get("score", 100))
            grade = str(health.get("grade", "A"))
            svg = _build_badge_svg(score, grade)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(svg)))
            self.send_header("Cache-Control", "no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(svg)

        def _handle_advise(self) -> None:
            payload = self._read_json_body()
            provider = str(payload.get("provider", "ollama")).strip().lower()
            if provider not in _VALID_LLM_PROVIDERS:
                valid = ", ".join(sorted(_VALID_LLM_PROVIDERS))
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": f"provider must be one of: {valid}"},
                )
                return

            model = payload.get("model") or None
            base_url = payload.get("base_url") or None
            if base_url is not None and not _is_safe_base_url(str(base_url)):
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "status": "error",
                        "message": "base_url must be an http(s) URL",
                    },
                )
                return
            api_key = payload.get("api_key") or None
            try:
                timeout = int(payload.get("timeout") or 90)
            except (ValueError, TypeError):
                timeout = 90

            try:
                result = advise_architecture(
                    state.report,
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    base_url=base_url,
                    timeout=timeout,
                )
            except RuntimeError as exc:
                self._write_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"status": "error", "message": str(exc)},
                )
                return
            except (TimeoutError, OSError) as exc:
                self._write_json(
                    HTTPStatus.GATEWAY_TIMEOUT,
                    {
                        "status": "error",
                        "message": f"LLM request timed out or connection failed: {exc}",
                    },  # noqa: E501
                )
                return

            self._write_json(HTTPStatus.OK, {"status": "success", **result})

        # -- Toolkit endpoints (context, reverse engineering, audit) ---------------

        def _run_tool(self, func: Any) -> None:
            """Run a toolkit call, mapping user errors to 400 and the rest to 500."""
            try:
                result = func()
            except (ValueError, FileNotFoundError, NotADirectoryError) as exc:
                self._write_json(HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)})
                return
            except OSError as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "message": str(exc)}
                )
                return
            self._write_json(HTTPStatus.OK, {"status": "success", "result": result})

        def _handle_context(self) -> None:
            from archmap.core.context.relevance import rank_relevant_files

            payload = self._read_json_body()
            task = str(payload.get("task", "")).strip()
            if not task:
                self._write_json(
                    HTTPStatus.BAD_REQUEST, {"status": "error", "message": "body.task is required"}
                )
                return
            budget = _bounded_int(payload.get("budget"), 8000, 500, 200_000)
            max_files = _bounded_int(payload.get("maxFiles"), 15, 1, 50)
            self._run_tool(
                lambda: rank_relevant_files(
                    state.report, task, budget_tokens=budget, max_files=max_files
                )
            )

        def _handle_inspect(self) -> None:
            from archmap.core.binary.analyzer import inspect_file
            from archmap.core.inspect.inventory import inspect_directory

            payload = self._read_json_body()
            include_strings = bool(payload.get("strings", True))

            def run() -> dict:
                target = resolve_inside(state.path, str(payload.get("path", "")))
                if target.is_dir():
                    result = inspect_directory(target, max_files=2000)
                    result["kind"] = "directory"
                    return result
                report = inspect_file(
                    target, include_strings=include_strings, max_interesting_strings=200
                )
                report["kind"] = "file"
                report["relativePath"] = target.relative_to(state.path).as_posix()
                return report

            self._run_tool(run)

        def _handle_hexdump(self) -> None:
            from archmap.core.binary.hexdump import hexdump
            from archmap.core.binary.reader import open_binary

            payload = self._read_json_body()
            offset = _bounded_int(payload.get("offset"), 0, -(1 << 62), 1 << 62)
            length = _bounded_int(payload.get("length"), 512, 1, 4096)

            def run() -> dict:
                target = resolve_inside(state.path, str(payload.get("path", "")))
                if not target.is_file():
                    raise ValueError("path must be a file")
                with open_binary(target) as data:
                    size = len(data)
                    start = max(0, size + offset) if offset < 0 else min(offset, size)
                    dump = hexdump(data, offset=start, length=length)
                return {"size": size, "offset": start, "length": length, "hexdump": dump}

            self._run_tool(run)

        def _handle_strings(self) -> None:
            from archmap.core.binary.reader import open_binary
            from archmap.core.binary.strings import analyze_strings, extract_strings

            payload = self._read_json_body()
            min_length = _bounded_int(payload.get("minLength"), 4, 2, 64)
            limit = _bounded_int(payload.get("limit"), 500, 1, 5000)
            interesting = bool(payload.get("interesting", True))

            def run() -> dict:
                target = resolve_inside(state.path, str(payload.get("path", "")))
                if not target.is_file():
                    raise ValueError("path must be a file")
                with open_binary(target) as data:
                    if interesting:
                        return analyze_strings(data, min_length=min_length, max_interesting=limit)
                    found = extract_strings(data, min_length=min_length, limit=limit)
                return {"strings": found, "truncated": len(found) >= limit}

            self._run_tool(run)

        def _handle_audit(self) -> None:
            from archmap.core.audit.project_audit import audit_project

            self._run_tool(lambda: audit_project(state.path))

        def _handle_network(self) -> None:
            from archmap.core.exposure.network_view import build_network_view

            # Read-only: shows stored snapshots, never starts a scan.
            self._run_tool(lambda: build_network_view(state.path))

        def log_message(self, _format: str, *args) -> None:
            return

    return Handler


def _bounded_int(raw: object, default: int, low: int, high: int) -> int:
    """Parse an integer from a JSON body, falling back to ``default`` and clamping."""
    try:
        value = int(str(raw)) if raw is not None and raw != "" else default
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _is_safe_base_url(base_url: str) -> bool:
    """Reject anything that is not a well-formed http(s) URL.

    The advise endpoint POSTs the report to ``base_url`` server-side, so a
    non-http scheme (file://, gopher://, …) or a malformed value must never be
    forwarded to ``urllib``.
    """
    candidate = base_url.strip()
    if not candidate:
        return False
    parts = urlsplit(candidate)
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


def _describe_directory_picker_error(exc: Exception) -> str:
    exc_name = exc.__class__.__name__
    message = str(exc).strip()
    fallback_message = (
        "Native folder picker unavailable in this environment. Enter the project path manually."
    )

    if exc_name in {"ImportError", "ModuleNotFoundError"}:
        return fallback_message
    if message:
        return f"Native folder picker unavailable: {message}. Enter the project path manually."
    return fallback_message


def _resolve_node_file_path(project_path: Path, report: dict, node_id: str) -> Path | None:
    nodes = report.get("nodes", [])
    node = next((entry for entry in nodes if entry.get("id") == node_id), None)
    if not node or node.get("type") != "file":
        return None

    normalized_node_id = normalize_file_id(node_id)
    project_root = Path(report.get("projectRoot", project_path)).resolve()
    candidate = _candidate_file_path(project_root, normalized_node_id)
    if candidate is None or not candidate.is_file():
        return None
    return candidate


def _candidate_file_path(project_root: Path, normalized_node_id: str) -> Path | None:
    relative_path = Path(normalized_node_id.replace("/", os.sep))
    resolved_root = project_root.resolve()

    if resolved_root.is_file():
        if normalize_file_id(resolved_root.name) == normalized_node_id:
            return resolved_root
        candidate = (resolved_root.parent / relative_path).resolve()
        try:
            candidate.relative_to(resolved_root.parent)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    candidate = (resolved_root / relative_path).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _open_local_path(target_path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(target_path))  # type: ignore[attr-defined,unused-ignore]
        return
    if sys.platform == "darwin":
        try:
            subprocess.Popen(
                ["open", str(target_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
        return
    if _is_termux():
        try:
            subprocess.Popen(
                ["termux-open", str(target_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
        return
    try:
        subprocess.Popen(
            ["xdg-open", str(target_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _is_termux() -> bool:
    if os.environ.get("TERMUX_VERSION"):
        return True
    prefix = os.environ.get("PREFIX", "")
    if prefix.startswith("/data/data/com.termux") or prefix.startswith("/data/user/"):
        return True
    return Path("/data/data/com.termux").exists()


def _has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _parse_history_limit(raw_value: object) -> int:
    try:
        parsed = int(str(raw_value))
    except (TypeError, ValueError):
        return 12
    return max(1, min(50, parsed))


_VALID_LLM_PROVIDERS: frozenset[str] = frozenset({"claude", "openai", "ollama", "custom"})

_BADGE_COLORS: dict[str, str] = {
    "A": "#4c1",
    "B": "#a3c51c",
    "C": "#dfb317",
    "D": "#fe7d37",
    "F": "#e05d44",
}


def _build_badge_svg(score: int, grade: str) -> bytes:
    safe_grade = _xml_escape(str(grade))
    color = _BADGE_COLORS.get(grade, "#9f9f9f")
    label = "ArchMAP"
    value = f"{score} {safe_grade}"
    label_w = 62
    value_w = max(36, len(value) * 7 + 10)
    total_w = label_w + value_w
    label_cx = label_w // 2
    value_cx = label_w + value_w // 2
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="20">'
        f'<rect width="{label_w}" height="20" fill="#555"/>'
        f'<rect x="{label_w}" width="{value_w}" height="20" fill="{color}"/>'
        f'<text x="{label_cx}" y="14" fill="#fff" font-size="11" text-anchor="middle"'
        f' font-family="DejaVu Sans,Verdana,Geneva,sans-serif">{label}</text>'
        f'<text x="{value_cx}" y="14" fill="#fff" font-size="11" text-anchor="middle"'
        f' font-family="DejaVu Sans,Verdana,Geneva,sans-serif">{value}</text>'
        f"</svg>"
    )
    return svg.encode("utf-8")


def can_open_browser(host: str) -> bool:
    if _is_termux():
        return False
    if sys.platform.startswith("linux") and not _has_display():
        return False
    return host in {"localhost", "127.0.0.1", "0.0.0.0", "::", "::1"}


def browser_host(host: str) -> str:
    if host in {"0.0.0.0", "::"}:
        return "localhost"
    return host


def _is_loopback_host(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"}
