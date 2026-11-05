"""Command line entry point: ``python -m conformance``.

Examples::

    python -m conformance --list
    python -m conformance --adapter agent-memory
    python -m conformance --all --report benchmarks/results/memory_comparison.json
    python -m conformance --all --json

Exit codes:

``0``
    The requested run executed at least one engine and nothing failed.
``1``
    At least one executed case failed.
``2``
    Invalid names, cases or options; no executable engine was requested; or
    a fixture is malformed.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .adapters import adapter_names, has_adapter
from .catalog import CATALOG
from .executors import EngineExecutor, WorkerExecutor
from .retrieval import FixtureError, load_fixture
from .runner import (
    build_catalog_rows,
    build_report,
    measure_retrieval,
    render_json,
    render_markdown,
    run_case_set,
)
from .spec import CASES, select_cases
from .subprocess_runner import XerjServer

#: The default benchmark corpus.
DEFAULT_FIXTURES = (
    Path(__file__).resolve().parents[1] / "benchmarks" / "fixtures" / "memory_comparison.json"
)

#: Exit codes.
EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_USAGE = 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conformance",
        description="Run one shared behavioral and retrieval suite against every memory engine.",
    )
    parser.add_argument(
        "--adapter",
        action="append",
        default=[],
        metavar="NAME",
        help="Registered adapter to run; repeatable.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Cover the complete catalog and run every registered adapter.",
    )
    parser.add_argument("--list", action="store_true", help="List known adapters and exit.")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown.")
    parser.add_argument("--report", type=Path, metavar="PATH", help="Write the report to PATH.")
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="NAME",
        help="Run only the named case; repeatable.",
    )
    parser.add_argument(
        "--suite",
        choices=("behavior", "retrieval", "all"),
        default="all",
        help="Which suite to run (default: all).",
    )
    parser.add_argument(
        "--fixtures",
        type=Path,
        default=DEFAULT_FIXTURES,
        metavar="PATH",
        help="Benchmark corpus for the retrieval suite.",
    )
    parser.add_argument(
        "--repos-root",
        type=Path,
        default=None,
        metavar="PATH",
        help="Root that holds the cloned peer repositories.",
    )
    parser.add_argument(
        "--peer-python",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="Interpreter for a peer adapter; repeatable.",
    )
    parser.add_argument(
        "--xerj-binary",
        type=Path,
        default=None,
        metavar="PATH",
        help="The built xerj-server binary.",
    )
    return parser


def _parse_peer_pythons(values: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise ValueError(f"--peer-python expects NAME=PATH, got {item!r}")
        name, _, path = item.partition("=")
        name = name.strip()
        path = path.strip()
        if not name or not path:
            raise ValueError(f"--peer-python expects NAME=PATH, got {item!r}")
        mapping[name] = path
    return mapping


def _list_names() -> int:
    print("Registered adapters (runnable):")
    for name in adapter_names():
        print(f"  {name}")
    print("")
    print("Catalog entries (source-reviewed, not necessarily runnable):")
    for entry in CATALOG:
        adapter = entry.adapter or "—"
        suffix = f" [adapter: {adapter}]" if entry.adapter else ""
        print(f"  {entry.key}: {entry.name} — {entry.tier}{suffix}")
    return EXIT_OK


def _build_executors(
    requested: list[str],
    peer_pythons: dict[str, str],
    xerj_binary: Path | None,
    repos_root: Path | None,
) -> tuple[list[EngineExecutor], list[tuple[str, str]]]:
    """Create the executors for the requested adapters.

    Returns the executors plus the list of ``(adapter, reason)`` pairs for
    adapters that cannot run here.
    """
    executors: list[EngineExecutor] = []
    blocked: list[tuple[str, str]] = []
    for name in requested:
        if name == "agent-memory":
            executors.append(
                WorkerExecutor(
                    name,
                    "agents-memory (this repository)",
                    sys.executable,
                    repos_root=repos_root,
                )
            )
            continue
        if name == "xerj":
            if xerj_binary is None:
                blocked.append((name, "no --xerj-binary was provided"))
                continue
            if not Path(xerj_binary).is_file():
                blocked.append((name, f"the xerj binary does not exist: {xerj_binary}"))
                continue
            server_root = Path(tempfile.mkdtemp(prefix="conformance-xerj-"))
            server = XerjServer(Path(xerj_binary), server_root)
            try:
                base_url = server.start()
            except Exception as exc:  # noqa: BLE001 - a failed start is unavailability
                server.stop()
                shutil.rmtree(server_root, ignore_errors=True)
                blocked.append((name, f"the xerj server could not start: {exc}"))
                continue
            executors.append(
                WorkerExecutor(
                    name,
                    "Xerj",
                    sys.executable,
                    repos_root=repos_root,
                    base_url=base_url,
                    server=server,
                    engine_binary=str(Path(xerj_binary).resolve()),
                )
            )
            continue
        python = peer_pythons.get(name)
        if not python:
            blocked.append((name, f"no interpreter was provided for {name}"))
            continue
        if not Path(python).is_file():
            blocked.append((name, f"the interpreter for {name} does not exist: {python}"))
            continue
        executors.append(
            WorkerExecutor(
                name,
                _project_name(name),
                python,
                repos_root=repos_root,
            )
        )
    return executors, blocked


def _project_name(name: str) -> str:
    for entry in CATALOG:
        if entry.adapter == name:
            return entry.name
    return name


def _write_reports(report, json_output: bool, report_path: Path | None) -> None:
    """Write the report in the selected format plus its companion format."""
    if report_path is None:
        return
    report_path.parent.mkdir(parents=True, exist_ok=True)
    stem = report_path.with_suffix("")
    if json_output:
        report_path.write_text(render_json(report) + "\n", encoding="utf-8")
        companion = stem.with_suffix(".md")
        companion.write_text(render_markdown(report) + "\n", encoding="utf-8")
        print(f"report written to {report_path} and {companion}", file=sys.stderr)
    else:
        report_path.write_text(render_markdown(report) + "\n", encoding="utf-8")
        companion = stem.with_suffix(".json")
        companion.write_text(render_json(report) + "\n", encoding="utf-8")
        print(f"report written to {report_path} and {companion}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list:
        return _list_names()

    if args.all and args.adapter:
        print("--all and --adapter are mutually exclusive", file=sys.stderr)
        return EXIT_USAGE

    try:
        peer_pythons = _parse_peer_pythons(args.peer_python)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE

    if args.all:
        requested = list(adapter_names())
    elif args.adapter:
        requested = list(dict.fromkeys(args.adapter))
    else:
        requested = ["agent-memory"]

    unknown = [name for name in requested if not has_adapter(name)]
    if unknown:
        print(
            f"unknown adapter(s): {', '.join(unknown)}. "
            f"Runnable adapters: {', '.join(adapter_names())}",
            file=sys.stderr,
        )
        return EXIT_USAGE

    cases = CASES
    if args.case:
        if args.suite == "retrieval":
            print("--case cannot be combined with --suite retrieval", file=sys.stderr)
            return EXIT_USAGE
        try:
            cases = select_cases(args.case)
        except KeyError as exc:
            print(f"unknown case(s): {', '.join(exc.args[0])}", file=sys.stderr)
            return EXIT_USAGE

    fixture_payload: dict[str, Any] = {}
    fixture = None
    if args.suite in ("retrieval", "all"):
        try:
            fixture = load_fixture(args.fixtures)
        except FixtureError as exc:
            print(f"malformed fixture: {exc}", file=sys.stderr)
            return EXIT_USAGE
        fixture_payload = {
            "name": fixture.name,
            "path": str(fixture.path),
            "sha256": fixture.sha256,
            "records": len(fixture.records),
            "queries": len(fixture.queries),
        }

    executors, blocked = _build_executors(
        requested, peer_pythons, args.xerj_binary, args.repos_root
    )
    if not executors:
        for name, reason in blocked:
            print(f"{name}: {reason}", file=sys.stderr)
        print("no executable adapter was requested", file=sys.stderr)
        return EXIT_USAGE

    results = []
    retrieval_entries: list[dict[str, Any]] = []
    try:
        for executor in executors:
            if args.suite in ("behavior", "all"):
                results.append(run_case_set(executor, cases))
            if args.suite in ("retrieval", "all") and fixture is not None:
                retrieval_entries.append(measure_retrieval(executor, fixture.path))
            executor.close()
    finally:
        for executor in executors:
            executor.close()

    for name, reason in blocked:
        results.append(_blocked_result(name, reason))

    catalog_rows = build_catalog_rows(args.repos_root)
    report = build_report(
        invocation=["python", "-m", "conformance", *(argv if argv is not None else sys.argv[1:])],
        adapters=results,
        retrieval=retrieval_entries,
        catalog=catalog_rows,
        fixture=fixture_payload,
        cases=cases,
    )

    if args.json:
        print(render_json(report))
    else:
        print(render_markdown(report, cases))

    _write_reports(report, args.json, args.report)

    return exit_code_for(results, retrieval_entries)


def exit_code_for(results: list[Any], retrieval_entries: list[dict[str, Any]]) -> int:
    """Turn the measured outcome of a run into the process exit code.

    Both suites count. The behavioural suite contributes its executed cases and
    its failures; the retrieval suite contributes one executed scenario per
    engine that actually ran, and one failure per scenario that ran and
    failed. A suite that never ran (``unavailable``) contributes neither — it
    is a runtime difference, not an executed failure.

    ``0`` — something executed and nothing failed.
    ``1`` — an executed case or scenario failed.
    ``2`` — nothing executed at all (no executable engine was requested, or
    every requested engine was unavailable).
    """
    executed = sum(result.executed for result in results)
    failures = sum(result.failed for result in results)
    for entry in retrieval_entries:
        status = str(entry.get("status") or "")
        if status == "failed":
            failures += 1
            executed += 1
        elif status in ("passed", "unsupported"):
            executed += 1
    if failures:
        return EXIT_FAILURES
    if executed == 0:
        return EXIT_USAGE
    return EXIT_OK


def _blocked_result(name: str, reason: str) -> Any:
    from .protocol import AdapterResult

    return AdapterResult(
        adapter=name,
        project=_project_name(name),
        status="unavailable",
        detail=reason,
    )


if __name__ == "__main__":
    raise SystemExit(main())
