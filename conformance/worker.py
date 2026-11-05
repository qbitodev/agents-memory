"""Worker: run one conformance case or one retrieval scenario in an engine.

The worker is the only thing that touches a peer implementation. It is
started in the peer's own interpreter (``tigerless-agent-memory`` and
``semantica``) or in this repository's interpreter (``agent-memory`` and the
HTTP-only ``xerj`` client), and it always writes exactly one JSON object to
stdout. Everything else — including incidental output from the peer — is
redirected to stderr so the protocol JSON stays parseable.

Usage::

    python -m conformance.worker --adapter NAME --root PATH --describe
    python -m conformance.worker --adapter NAME --root PATH --case NAME
    python -m conformance.worker --adapter NAME --root PATH --case NAME \\
        --persistence-phase seed|verify
    python -m conformance.worker --adapter NAME --root PATH --retrieval FIXTURE.json
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .adapters import create_adapter, module_name
from .protocol import AdapterUnavailableError, UnsupportedOperationError
from .retrieval import load_fixture, run_retrieval
from .spec import (
    PERSISTENCE_CASE,
    PERSISTENCE_CONTENT,
    PERSISTENCE_MARKER,
    select_cases,
)

#: The file the persistence phases use to hand the record id over.
STATE_FILE = ".conformance-persistence.json"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conformance.worker",
        description="Run one conformance case or retrieval scenario against one engine.",
    )
    parser.add_argument("--adapter", required=True, help="Registered adapter name.")
    parser.add_argument("--root", required=True, type=Path, help="Harness-owned root directory.")
    parser.add_argument("--case", default="", help="Case name to execute.")
    parser.add_argument(
        "--retrieval",
        default="",
        type=Path,
        help="Fixture file for the retrieval scenario.",
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="Report the adapter's capabilities and origin without running a case.",
    )
    parser.add_argument(
        "--persistence-phase",
        default="",
        choices=("", "seed", "verify"),
        help="Run one half of the two-process persistence case.",
    )
    parser.add_argument("--repos-root", default="", type=Path, help="Repositories root.")
    parser.add_argument("--top-k", type=int, default=10, help="Results requested per query.")
    parser.add_argument("--warm-passes", type=int, default=5, help="Warm query passes.")
    parser.add_argument("--base-url", default="", help="Base URL for HTTP-backed engines.")
    return parser


def _protocol_stream():
    """Redirect stdout to stderr and keep a private handle for the JSON result."""
    handle = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout = sys.stderr
    return handle


def _module_identity(module_name_: str) -> str:
    """Return the resolved file of a peer module."""
    if not module_name_:
        return ""
    module = importlib.import_module(module_name_)
    path = getattr(module, "__file__", None)
    return str(Path(path).resolve()) if path else ""


def _distribution_identity(distribution_name: str) -> tuple[str, str]:
    """Return ``(version, direct_url)`` for an installed distribution."""
    if not distribution_name:
        return "", ""
    try:
        dist = importlib.metadata.distribution(distribution_name)
    except importlib.metadata.PackageNotFoundError:
        return "", ""
    direct = ""
    try:
        raw = dist.read_text("direct_url.json")
    except OSError:
        raw = None
    if raw:
        try:
            parsed = json.loads(raw)
            direct = str(parsed.get("url") or "")
        except json.JSONDecodeError:
            direct = raw.strip()
    return dist.version, direct


def _verify_origin(
    origin: str,
    expect_local_source: bool,
    distribution: str,
    direct_url: str,
    repos_root: Path | None,
    expected_subdir: str,
) -> None:
    """Refuse an adapter that imported this repository instead of the peer."""
    repo_root = Path(__file__).resolve().parents[1]
    local_src = (repo_root / "src").resolve()
    if origin:
        origin_path = Path(origin).resolve()
        inside_local = str(origin_path).startswith(str(local_src) + os.sep)
        if expect_local_source and not inside_local:
            raise AdapterUnavailableError(
                f"adapter resolved {origin} instead of this repository's source"
            )
        if not expect_local_source and inside_local:
            raise AdapterUnavailableError(
                f"adapter imported this repository's package ({origin}) instead of the peer"
            )
    if not expect_local_source and repos_root and expected_subdir:
        expected = (repos_root / expected_subdir).resolve()
        if direct_url:
            from urllib.parse import unquote, urlparse

            url_path = unquote(urlparse(direct_url).path)
            if expected.as_posix() not in url_path:
                raise AdapterUnavailableError(
                    f"installed distribution {distribution!r} came from {direct_url!r}, "
                    f"not from the expected clone {expected}"
                )


def _adapter_metadata(name: str) -> dict[str, Any]:
    """Read the peer identity declared by the adapter module."""
    try:
        module = importlib.import_module(f"conformance.adapters.{module_name(name)}")
    except ImportError as exc:
        raise AdapterUnavailableError(
            f"adapter {name!r} could not be imported in this interpreter: {exc}"
        ) from exc
    return {
        "peer_module": getattr(module, "PEER_MODULE", ""),
        "peer_distribution": getattr(module, "PEER_DISTRIBUTION", ""),
        "peer_repo_subdir": getattr(module, "PEER_REPO_SUBDIR", ""),
        "expect_local_source": bool(getattr(module, "EXPECT_LOCAL_SOURCE", False)),
        "mode": getattr(module, "MODE", ""),
    }


def _state_path(root: Path) -> Path:
    return Path(root) / STATE_FILE


def _run_persistence_phase(adapter: Any, root: Path, phase: str) -> dict[str, str]:
    """Run one half of the two-process persistence case."""
    state_file = _state_path(root)
    if phase == "seed":
        adapter.setup(reset=True)
        memory_id = adapter.add(PERSISTENCE_CONTENT)
        state_file.write_text(
            json.dumps({"memory_id": memory_id, "marker": PERSISTENCE_MARKER}),
            encoding="utf-8",
        )
        return {"status": "passed", "detail": f"seeded {memory_id}"}
    if not state_file.is_file():
        return {"status": "failed", "detail": "the seed phase left no state file"}
    state = json.loads(state_file.read_text(encoding="utf-8"))
    adapter.setup(reset=False)
    hits = adapter.search(PERSISTENCE_MARKER)
    found = [hit for hit in hits if PERSISTENCE_MARKER in hit.text or PERSISTENCE_MARKER in hit.id]
    if not found:
        return {
            "status": "failed",
            "detail": f"record lost across processes: {[hit.text for hit in hits]}",
        }
    if state.get("memory_id") and found[0].id != state["memory_id"]:
        return {
            "status": "failed",
            "detail": f"id changed across processes: {found[0].id!r} != {state['memory_id']!r}",
        }
    return {"status": "passed", "detail": f"recovered {found[0].id}"}


def main(argv: list[str] | None = None) -> int:
    out = _protocol_stream()
    arguments = list(argv) if argv is not None else sys.argv[1:]
    started = time.perf_counter()
    payload = execute(arguments)
    payload.setdefault("duration_ms", round((time.perf_counter() - started) * 1000.0, 3))
    return _emit(out, payload, started)


def execute(arguments: list[str]) -> dict[str, Any]:
    """Run the worker and return its result payload.

    The payload is the same object :func:`main` writes to stdout, so tests can
    assert on it without parsing the protocol stream.
    """
    args = _build_parser().parse_args(arguments)
    payload: dict[str, Any] = {"adapter": args.adapter, "status": "failed", "detail": ""}
    started = time.perf_counter()
    try:
        metadata = _adapter_metadata(args.adapter)
        origin = _module_identity(metadata["peer_module"])
        version, direct_url = _distribution_identity(metadata["peer_distribution"])
        _verify_origin(
            origin,
            metadata["expect_local_source"],
            metadata["peer_distribution"],
            direct_url,
            args.repos_root or None,
            metadata["peer_repo_subdir"],
        )
        payload.update(
            {
                "module_origin": origin,
                "distribution": metadata["peer_distribution"],
                "distribution_version": version,
                "direct_url": direct_url,
                "mode": metadata["mode"],
            }
        )

        options: dict[str, Any] = {"base_url": args.base_url}
        adapter = create_adapter(args.adapter, args.root, options)

        if args.describe:
            payload["status"] = "passed"
            payload["capabilities"] = sorted(adapter.capabilities())
            payload["project"] = adapter.project
            return payload

        if args.persistence_phase:
            if args.case != PERSISTENCE_CASE:
                payload["detail"] = f"--persistence-phase only applies to {PERSISTENCE_CASE!r}"
                return payload
            try:
                result = _run_persistence_phase(adapter, args.root, args.persistence_phase)
            finally:
                adapter.teardown()
            payload["status"] = result["status"]
            payload["detail"] = result["detail"]
            payload["phase"] = args.persistence_phase
            return payload

        if args.case:
            try:
                cases = select_cases([args.case])
            except KeyError as exc:
                payload["detail"] = f"unknown case: {exc.args[0]}"
                return payload
            case = cases[0]
            missing = [cap for cap in case.requires if cap not in adapter.capabilities()]
            if missing:
                payload["status"] = "unsupported"
                payload["detail"] = f"missing capability: {', '.join(missing)}"
                return payload
            error_detail = ""
            try:
                adapter.setup(reset=True)
                case.body(adapter)
            except AssertionError as exc:
                error_detail = str(exc) or "assertion failed"
            except UnsupportedOperationError as exc:
                error_detail = f"adapter contract error: {exc}"
            except Exception as exc:  # noqa: BLE001 - the worker reports every error
                error_detail = f"{type(exc).__name__}: {exc}"
            try:
                adapter.teardown()
            except Exception as exc:  # noqa: BLE001 - teardown errors are failures
                error_detail = (
                    f"{error_detail}; " if error_detail else ""
                ) + f"teardown failed: {type(exc).__name__}: {exc}"
            if error_detail:
                payload["status"] = "failed"
                payload["detail"] = error_detail
            else:
                payload["status"] = "passed"
                payload["detail"] = ""
            return payload

        if args.retrieval:
            fixture = load_fixture(args.retrieval)
            try:
                adapter.setup(reset=True)
                result = run_retrieval(
                    adapter,
                    fixture,
                    top_k=args.top_k,
                    warm_passes=args.warm_passes,
                    mode=metadata["mode"],
                )
            finally:
                adapter.teardown()
            payload["status"] = "passed"
            payload["retrieval"] = result.as_dict()
            payload["project"] = adapter.project
            return payload

        payload["detail"] = "one of --case, --retrieval or --describe is required"
        return payload
    except AdapterUnavailableError as exc:
        payload["status"] = "unavailable"
        payload["detail"] = str(exc)
        return payload
    except Exception as exc:  # noqa: BLE001 - the worker reports every error
        payload["status"] = "failed"
        payload["detail"] = f"{type(exc).__name__}: {exc}"
        return payload
    finally:
        payload["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)


def _emit(out, payload: dict[str, Any], started: float) -> int:
    payload["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
    out.write(json.dumps(payload))
    out.write("\n")
    out.flush()
    return 0 if payload.get("status") in ("passed", "unsupported") else 1


if __name__ == "__main__":
    raise SystemExit(main())
