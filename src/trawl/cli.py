"""trawl command line: fan out a command or function over a list of items."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import __version__
from .runner import Event, Report, map_items, run_commands


def read_items(path: str) -> list[str]:
    if path == "-":
        return [line.rstrip("\r\n") for line in sys.stdin if line.strip()]
    return [
        line.rstrip("\r\n")
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def substitute(template: Sequence[str], item: str) -> list[str]:
    """Replace every ``{}`` in the template with the item, without a shell."""
    return [part.replace("{}", item) for part in template]


def progress_printer(stream=None) -> Callable[[Event], None]:
    target = sys.stderr if stream is None else stream

    def emit(event: Event) -> None:
        if event.event == "finish":
            state = "ok" if not event.error else f"failed: {event.error}"
            print(f"[{event.index}] {state}", file=target, flush=True)
        elif event.event == "retry":
            print(
                f"[{event.index}] attempt {event.attempt} failed, retrying",
                file=target,
                flush=True,
            )

    return emit


def write_events(path: str):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = target.open("w", encoding="utf-8", newline="\n")

    def emit(event: Event) -> None:
        handle.write(json.dumps(event.to_dict(), default=str) + "\n")
        handle.flush()

    return handle, emit


def _combine_events(
    *callbacks: Callable[[Event], None] | None,
) -> Callable[[Event], None] | None:
    active = [callback for callback in callbacks if callback is not None]
    if not active:
        return None
    if len(active) == 1:
        return active[0]

    def emit(event: Event) -> None:
        for callback in active:
            callback(event)

    return emit


def _add_common_run_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=None, help="seconds per attempt")
    parser.add_argument("--retries", type=int, default=0, help="extra attempts per item")
    parser.add_argument(
        "--backoff",
        type=float,
        default=0.0,
        help="seconds multiplier between retries (attempt n waits n * backoff)",
    )
    parser.add_argument("--fail-fast", action="store_true", help="stop after first failure")
    parser.add_argument(
        "--max-failures", type=int, default=None, help="stop starting new work after N failures"
    )
    parser.add_argument("--report", default=None, help="write the JSON report here")
    parser.add_argument("--events", default=None, help="write progress events as JSON lines here")
    parser.add_argument("--quiet", action="store_true", help="suppress stderr progress lines")
    parser.add_argument("--json", action="store_true", help="print the report on stdout")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trawl", description="Run a command over a list of items, with a bounded fan-out."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    xargs = sub.add_parser("xargs", help="run a command once per item")
    xargs.add_argument("--input", required=True, help="file with one item per line, or - for stdin")
    xargs.add_argument(
        "--capture-limit",
        type=int,
        default=4000,
        help="maximum trailing characters kept per stdout/stderr stream",
    )
    _add_common_run_flags(xargs)
    xargs.add_argument(
        "command", nargs=argparse.REMAINDER, help="command to run, {} is replaced by the item"
    )

    fan = sub.add_parser("fan", help="call a python function over a JSON list of items")
    fan.add_argument(
        "--function",
        required=True,
        help="import module.attribute from the current directory, e.g. mymodule.work",
    )
    fan.add_argument("--input", required=True, help="JSON file holding a list, or - for stdin")
    _add_common_run_flags(fan)

    ui = sub.add_parser("ui", help="open the interactive web UI explaining trawl")
    ui.add_argument("--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1)")
    ui.add_argument("--port", type=int, default=8765, help="port to bind (default: 8765)")
    ui.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    return parser


def _cmd_xargs(args: argparse.Namespace) -> int:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("trawl: pass the command after --", file=sys.stderr)
        return 2
    try:
        items = read_items(args.input)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"trawl: cannot read input {args.input!r}: {exc}", file=sys.stderr)
        return 2
    commands = [substitute(command, item) for item in items]

    handle = None
    try:
        file_emitter = None
        if args.events:
            handle, file_emitter = write_events(args.events)
        on_event = _combine_events(file_emitter, None if args.quiet else progress_printer())
        report = run_commands(
            commands,
            concurrency=args.concurrency,
            timeout=args.timeout,
            capture_limit=args.capture_limit,
            retries=args.retries,
            backoff=args.backoff,
            fail_fast=args.fail_fast,
            max_failures=args.max_failures,
            on_event=on_event,
        )
    except ValueError as exc:
        print(f"trawl: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"trawl: {exc}", file=sys.stderr)
        return 2
    finally:
        if handle is not None:
            handle.close()
    return _finish(report, args)


def _load_callable(dotted_path: str) -> Callable:
    module_name, _, attribute = dotted_path.rpartition(".")
    if not module_name or not attribute:
        raise ValueError("--function needs module.attribute")
    if "" not in sys.path:
        sys.path.insert(0, "")
    try:
        module = importlib.import_module(module_name)
        target = getattr(module, attribute)
    except (ImportError, AttributeError) as exc:
        search_root = sys.path[0] or str(Path.cwd())
        raise ValueError(f"{exc} (search starts at {search_root})") from exc
    if not callable(target):
        raise TypeError(f"{dotted_path} is not callable")
    return target


def _cmd_fan(args: argparse.Namespace) -> int:
    try:
        function = _load_callable(args.function)
    except (ValueError, TypeError, ImportError, AttributeError) as exc:
        print(f"trawl: cannot load function {args.function!r}: {exc}", file=sys.stderr)
        return 2

    try:
        if args.input == "-":
            raw = sys.stdin.read()
        else:
            raw = Path(args.input).read_text(encoding="utf-8")
        items = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"trawl: cannot read JSON input {args.input!r}: {exc}", file=sys.stderr)
        return 2

    if not isinstance(items, list):
        print("trawl: JSON input must be a list", file=sys.stderr)
        return 2

    handle = None
    try:
        file_emitter = None
        if args.events:
            handle, file_emitter = write_events(args.events)
        default_printer = None if (args.quiet or args.json) else progress_printer()
        on_event = _combine_events(file_emitter, default_printer)
        report = map_items(
            function,
            items,
            concurrency=args.concurrency,
            timeout=args.timeout,
            retries=args.retries,
            backoff=args.backoff,
            fail_fast=args.fail_fast,
            max_failures=args.max_failures,
            on_event=on_event,
        )
    except (ValueError, OSError) as exc:
        print(f"trawl: {exc}", file=sys.stderr)
        return 2
    finally:
        if handle is not None:
            handle.close()
    return _finish(report, args)


def _cmd_ui(args: argparse.Namespace) -> int:
    from .ui import serve

    try:
        serve(host=args.host, port=args.port, open_browser=not args.no_open)
    except ValueError as exc:
        print(f"trawl: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"trawl: cannot start UI server: {exc}", file=sys.stderr)
        return 2
    return 0


def _finish(report: Report, args: argparse.Namespace) -> int:
    payload = report.to_dict()
    encoded = json.dumps(payload, indent=2, default=str)
    report_path = getattr(args, "report", None)
    if report_path:
        target = Path(report_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(encoded + "\n", encoding="utf-8")
    if args.json:
        print(encoded)
    else:
        done = payload["succeeded"]
        print(f"{done}/{report.total} ok in {report.duration_ms:.0f} ms", file=sys.stderr)
        for outcome in report.failures:
            detail = outcome.error or {}
            print(
                f"  [{outcome.index}] {detail.get('type', 'error')}: {detail.get('message', '')}",
                file=sys.stderr,
            )
    return 0 if report.ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "xargs":
        return _cmd_xargs(args)
    if args.subcommand == "fan":
        return _cmd_fan(args)
    return _cmd_ui(args)


if __name__ == "__main__":
    raise SystemExit(main())
