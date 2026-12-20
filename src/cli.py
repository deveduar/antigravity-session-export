from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any

from version import __version__
from content import CONTENT_CHOICES, DEFAULT_PRODUCTS, PRODUCT_CHOICES, ContentOptions
from exporter import DEFAULT_PRESET, PRESET_CHOICES, SURFACE_CHOICES, export_all, list_sessions
from selection import SelectionOptions


ORDERS = ("updated-asc", "updated-desc", "id-asc", "id-desc")
PROTOCOL_EXIT_NO_DATA = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export Antigravity conversations to Markdown, memory JSONL, or corpus JSONL run directories")
    parser.add_argument("--version", action="store_true", help="Print exporter version")
    parser.add_argument("--output", type=Path, default=Path("exports"),
                        help="Provider output directory that receives timestamped run directories (default: exports)")
    parser.add_argument("--antigravity-dir", type=Path, help="Override one brain directory")
    parser.add_argument("--surface", choices=SURFACE_CHOICES, default="auto",
                        help="Surface for --antigravity-dir; inferred from its parent path by default")
    parser.add_argument("--run-label", default="conversation", help="Label used in the run directory name")
    parser.add_argument("--preset", choices=PRESET_CHOICES, default=DEFAULT_PRESET,
                        help="Content preset used in run metadata and Markdown suffixes (default: conversation)")
    parser.add_argument("--last", type=int, help="Keep only the newest N sessions after sorting")
    parser.add_argument("--since", default="", help="Keep sessions updated at or after this ISO timestamp")
    parser.add_argument("--sessions", action="append", default=[],
                        help="Session id or surface:id; repeat or comma-separate")
    parser.add_argument("--filter", dest="filter_text", default="",
                        help="Case-insensitive text filter over title, id, surface and project")
    parser.add_argument("--order", choices=ORDERS, default="updated-desc", help="Session ordering")
    parser.add_argument("--product", dest="products", choices=PRODUCT_CHOICES, action="append",
                        default=None, help="Output product; repeat to combine (default: markdown)")
    parser.add_argument("--content", choices=CONTENT_CHOICES, action="append", default=None,
                         help="Content to include; repeat to combine (default: prompts answers reasoning)")

    parser.add_argument("--include-raw-reasoning", action="store_true",
                        help="Include raw thinking when reasoning is selected")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-sessions", action="store_true", help="List sessions without writing files")
    mode.add_argument("--check", action="store_true", help="Check session availability without writing files")
    parser.add_argument("--json", action="store_true", help="Emit the listing envelope as JSON")
    parser.add_argument("--dry-run", action="store_true", help="Resolve sessions without writing files")
    parser.add_argument("--antigravity-autostart", action="store_true",
                        help="Start Antigravity only if an offline .pb export needs live fallback")
    parser.add_argument("--antigravity-launcher",
                        help="Antigravity executable path for autostart fallback; overrides ANTIGRAVITY_LAUNCHER")
    return parser


def _session_values(values: list[str]) -> tuple[str, ...]:
    items: list[str] = []
    for value in values:
        items.extend(part.strip() for part in value.split(",") if part.strip())
    return tuple(items)


def _selection(args: argparse.Namespace) -> SelectionOptions:
    if args.last is not None and args.last < 0:
        raise ValueError("--last must be zero or greater")
    return SelectionOptions(
        last=args.last,
        since=args.since,
        sessions=_session_values(args.sessions),
        filter_text=args.filter_text,
        order=args.order,
    )

    PROTOCOL_EXIT_NO_DATA = 2

def _products(args: argparse.Namespace) -> tuple[str, ...]:
    return tuple(dict.fromkeys(args.products or DEFAULT_PRODUCTS))


def _envelope(sessions: list[dict[str, Any]], selection: SelectionOptions) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "tool": "antigravity_export",
        "status": "ready" if sessions else "no_data",
        "writes": False,
        "sessions": sessions,
        "no_data_reason": "" if sessions else "no Antigravity sessions matched the selection",
        "filters": selection.as_dict(),
        "filters_key": selection.key(),
    }


def _launcher_options(items: list[str]) -> list[str]:
    value_flags = {
        "antigravity_launcher": "--antigravity-launcher",
        "filter": "--filter",
        "last": "--last",
        "order": "--order",
        "sessions": "--sessions",
        "since": "--since",
        "surface": "--surface",
    }
    boolean_flags = {
        "antigravity_autostart": "--antigravity-autostart",
        "include_raw_reasoning": "--include-raw-reasoning",
    }
    parsed: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        key = key.strip().lower().replace("-", "_")
        if not separator or not key or key in parsed:
            raise ValueError(f"invalid or duplicate launcher option {item!r}")
        if key not in value_flags and key not in boolean_flags:
            raise ValueError(f"unsupported launcher option {key!r}")
        parsed[key] = value.strip()

    result: list[str] = []
    for key, value in parsed.items():
        if key in boolean_flags:
            if value.lower() not in {"true", "false"}:
                raise ValueError(f"launcher option {key!r} must be true or false")
            if value.lower() == "true":
                result.append(boolean_flags[key])
            continue
        result.extend([value_flags[key], value])
    return result


def run_launcher_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="export_sessions.py launcher")
    parser.add_argument("command", choices=("manifest", "check", "export", "sessions", "source-probe"))
    parser.add_argument("--source")
    parser.add_argument("--action")
    parser.add_argument("--output-dir")
    parser.add_argument("--run-label")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--option", action="append", default=[])
    parser.add_argument("--json", action="store_true", required=True)
    args = parser.parse_args(argv)

    if args.command == "manifest":
        print((Path(__file__).resolve().parents[1] / "launcher-exporter.json").read_text(encoding="utf-8"))
        return 0

    actions = {
        "conversation": ["--preset", "conversation", "--content", "prompts", "--content", "answers", "--content", "reasoning"],
        "prompts": ["--preset", "prompts", "--content", "prompts"],
        "markdown": ["--preset", "markdown"],
        "reasoning": ["--preset", "reasoning", "--content", "reasoning"],
        "tool-calls": ["--preset", "complete", "--content", "tool-calls"],
        "tool-results": ["--preset", "complete", "--content", "tool-results", "--content", "tool-steps"],
        "tool-steps": ["--preset", "complete", "--content", "tool-steps"],
        "jsonl": ["--preset", "complete", "--product", "corpus"],
        "corpus": ["--preset", "complete", "--product", "corpus"],
        "memory": ["--preset", "complete", "--product", "memory"],
        "complete": ["--preset", "complete", "--product", "markdown", "--product", "memory", "--product", "corpus"],
        "full": ["--preset", "complete", "--product", "markdown", "--product", "memory", "--product", "corpus"],
    }
    try:
        native_args: list[str] = []
        if args.source:
            native_args.extend(["--antigravity-dir", args.source])
        native_args.extend(_launcher_options(args.option))

        if args.command in {"check", "sessions", "source-probe"}:
            native_args.extend(["--check" if args.command == "check" else "--list-sessions", "--json"])
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = main(native_args)
            diagnostic = stderr.getvalue().strip()
            if diagnostic:
                print(diagnostic, file=sys.stderr)
            try:
                payload = json.loads(stdout.getvalue())
            except json.JSONDecodeError:
                payload = None
            if not isinstance(payload, dict):
                print(json.dumps({"status": "error", "error": diagnostic or "Antigravity exporter returned invalid JSON"}))
                return 1
            if result == 3 or payload.get("status") == "no_data":
                payload["status"] = "no_data"
                print(json.dumps(payload, ensure_ascii=False))
                return PROTOCOL_EXIT_NO_DATA
            if result != 0:
                payload["status"] = "error"
                payload["error"] = diagnostic or "Antigravity check failed"
                print(json.dumps(payload, ensure_ascii=False))
                return 1
            payload["status"] = "ready"
            print(json.dumps(payload, ensure_ascii=False))
            return 0

        action = args.action or DEFAULT_PRESET
        if action not in actions:
            raise ValueError(f"unsupported action {action!r}; choose {', '.join(sorted(actions))}")
        if not args.output_dir:
            raise ValueError("export requires --output-dir")
        output_root = Path(args.output_dir)
        before = {path.resolve() for path in output_root.iterdir() if path.is_dir()} if output_root.is_dir() else set()
        native_args.extend(actions[action])
        native_args.extend(["--output", args.output_dir, "--run-label", args.run_label or action])
        if args.dry_run:
            native_args.append("--dry-run")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main(native_args)
        diagnostic = stderr.getvalue().strip()
        if diagnostic:
            print(diagnostic, file=sys.stderr)
        if result != 0:
            print(json.dumps({"status": "error", "error": diagnostic or "Antigravity export failed"}))
            return 1
        if args.dry_run:
            print(json.dumps({"status": "ok", "dry_run": True, "run_dir": None}))
            return 0

        candidates = [
            path for path in output_root.iterdir()
            if path.is_dir() and path.resolve() not in before
        ] if output_root.is_dir() else []
        if not candidates:
            print(json.dumps({"status": "no_data", "no_data_reason": "no Antigravity sessions exported", "sessions_found": 0}))
            return PROTOCOL_EXIT_NO_DATA
        run_dir = candidates[0]
        try:
            metadata = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(json.dumps({"status": "error", "error": f"cannot read run metadata: {error}"}))
            return 1
        written = sorted(
            path.relative_to(run_dir).as_posix()
            for path in run_dir.rglob("*") if path.is_file() and path.name != "metadata.json"
        )
        print(json.dumps({
            "status": "ok",
            "run_dir": str(run_dir),
            "sessions_found": metadata.get("counts", {}).get("exported", 0),
            "artifacts": written,
        }, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "error", "error": str(error)}))
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["launcher"]:
        return run_launcher_command(argv[1:])
    args = build_parser().parse_args(argv)
    if args.version:
        print(f"antigravity-session-export {__version__}")
        return 0
    try:
        selection = _selection(args)
    except ValueError as exc:
        print(f"[antigravity] {exc}", file=sys.stderr)
        return 2
    surface = None if args.surface == "auto" else args.surface
    if surface and not args.antigravity_dir:
        print("[antigravity] --surface requires --antigravity-dir", file=sys.stderr)
        return 2
    content = ContentOptions.from_values(args.content, args.include_raw_reasoning)

    if args.list_sessions or args.check:
        sessions = list_sessions(
            brain_override=args.antigravity_dir,
            surface=surface,
            selection=selection,
        )
        if args.json:
            print(json.dumps(_envelope(sessions, selection), ensure_ascii=False))
        else:
            for session in sessions:
                print(f"{session['id']}\t{session['title']}\t{session['updated']}")
        return 0 if sessions else 3

    result = export_all(
        args.output,
        brain_override=args.antigravity_dir,
        surface=surface,
        run_label=args.run_label,
        preset=args.preset,
        selection=selection,
        dry_run=args.dry_run,
        autostart=args.antigravity_autostart,
        launcher=args.antigravity_launcher,
        content=content,
        products=_products(args),
    )
    suffix = " (dry-run)" if args.dry_run else ""
    print(
        f"[antigravity] run={result['run_id']} exported={result['exported']} "
        f"scanned={result['scanned']} failed={result['failed']}{suffix}"
    )
    for warning in result["warnings"]:
        print(
            f"[antigravity:{warning['surface']}] {warning['session_id']}: {warning['error']}",
            file=sys.stderr,
        )
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
