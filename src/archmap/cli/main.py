from __future__ import annotations

import sys

from archmap import __version__
from archmap.cli.arch_hub import run_hub_report as _run_hub_report
from archmap.cli.args import apply_default_command as _apply_default_command
from archmap.cli.args import build_parser as _build_parser
from archmap.cli.commands import run_advise as _run_advise
from archmap.cli.commands import run_analyze as _run_analyze
from archmap.cli.commands import run_diff as _run_diff
from archmap.cli.commands import run_explain as _run_explain
from archmap.cli.commands import run_expose as _run_expose
from archmap.cli.commands import run_history as _run_history
from archmap.cli.commands import run_improve as _run_improve
from archmap.cli.commands import run_init as _run_init
from archmap.cli.commands import run_mcp as _run_mcp
from archmap.cli.commands import run_memory as _run_memory
from archmap.cli.commands import run_netscan as _run_netscan
from archmap.cli.commands import run_network as _run_network
from archmap.cli.commands import run_risk as _run_risk
from archmap.cli.commands import run_serve as _run_serve
from archmap.cli.commands import run_temporal as _run_temporal
from archmap.cli.commands import run_trace as _run_trace
from archmap.cli.commands import run_watch as _run_watch
from archmap.cli.defaults import DEFAULT_HOST, DEFAULT_PORT  # noqa: F401
from archmap.cli.inspect_commands import run_audit as _run_audit
from archmap.cli.inspect_commands import run_commands as _run_commands
from archmap.cli.inspect_commands import run_context as _run_context
from archmap.cli.inspect_commands import run_hexdump as _run_hexdump
from archmap.cli.inspect_commands import run_inspect as _run_inspect
from archmap.cli.inspect_commands import run_strings as _run_strings

_NO_BANNER_COMMANDS = {"mcp", "memory", "hexdump", "strings", "commands"}


def _print_banner() -> None:
    banner = rf"""
    ___          _      __  __   _   ___
   / _ \ _ _ ___| |_   |  \/  | /_\ | _ \
  | (_) | '_/ __| ' \  | |\/| |/ _ \|  _/
   \___/|_| \___|_||_| |_|  |_/_/ \_\_|

   ArchMAP v{__version__} — Map Your Architecture. Control Your Future.
   by Kaua-KGzin
    """
    print(banner)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, AttributeError):
            pass


def _resolve_command_handler(command: str | None):
    if command is None:
        return None
    handlers = {
        "analyze": _run_analyze,
        "serve": _run_serve,
        "diff": _run_diff,
        "explain": _run_explain,
        "risk": _run_risk,
        "improve": _run_improve,
        "history": _run_history,
        "init": _run_init,
        "watch": _run_watch,
        "trace": _run_trace,
        "advise": _run_advise,
        "mcp": _run_mcp,
        "temporal": _run_temporal,
        "netscan": _run_netscan,
        "expose": _run_expose,
        "network": _run_network,
        "memory": _run_memory,
        "inspect": _run_inspect,
        "hexdump": _run_hexdump,
        "strings": _run_strings,
        "audit": _run_audit,
        "commands": _run_commands,
        "context": _run_context,
        "hub-report": _run_hub_report,
    }
    return handlers.get(command)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = _build_parser()

    try:
        import argcomplete

        argcomplete.autocomplete(parser)
    except ImportError:
        pass

    args = parser.parse_args(argv)
    _apply_default_command(args)

    if getattr(args, "print_completion", None):
        shell = args.print_completion
        if shell in ("bash", "zsh"):
            print('eval "$(register-python-argcomplete archmap)"')
        elif shell == "fish":
            print("register-python-argcomplete --shell fish archmap | source")
        return 0

    command: str | None = getattr(args, "command", None)
    if command == "version":
        _print_banner()
        print(f"archmap {__version__}")
        return 0

    # Commands whose stdout is meant to be piped or parsed never get the banner.
    if sys.stdout.isatty() and command not in _NO_BANNER_COMMANDS:
        _print_banner()

    handler = _resolve_command_handler(command)
    if handler is None:
        parser.print_help()
        return 1

    try:
        return handler(args)
    except KeyboardInterrupt:
        print("\n[info] Interrupted.", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        if getattr(sys, "frozen", False):
            input("\n[info] Press Enter to exit...")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
