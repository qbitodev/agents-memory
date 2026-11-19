"""Runner and reporter for the cross-project memory conformance suite.

The runner executes the same behavioral cases against every engine, records
per-case outcomes and renders one report object that both the JSON and the
Markdown output are derived from.

Status rules (the whole value of the suite depends on them):

* a case whose declared capability the engine does not have is *unsupported*
  and never runs;
* an engine that cannot run here (missing interpreter, dependency, service
  or binary) is *unavailable* — detected at preflight;
* everything else that did not hold is *failed*, including crashes, timeouts,
  invalid responses and teardown errors;
* an engine with zero executed successful cases never aggregates to *passed*.
"""

from __future__ import annotations

import hashlib
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import CATALOG, CatalogEntry
from .executors import CaseOutcome, EngineExecutor
from .protocol import AdapterResult, CaseResult, Status
from .spec import CASES, Case

#: Symbols used in the rendered matrices.
PASS = "pass"
FAIL = "FAIL"
UNSUPPORTED = "n/a"
UNAVAILABLE = "-"

#: The repository root (the conformance package's parent).
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class SuiteReport:
    """Everything one run measured."""

    generated_at: str = ""
    invocation: list[str] = field(default_factory=list)
    environment: dict[str, Any] = field(default_factory=dict)
    fixture: dict[str, Any] = field(default_factory=dict)
    adapters: list[AdapterResult] = field(default_factory=list)
    retrieval: list[dict[str, Any]] = field(default_factory=list)
    catalog: list[dict[str, Any]] = field(default_factory=list)
    cases: tuple[str, ...] = field(default_factory=tuple)

    @property
    def executed_failures(self) -> int:
        return sum(result.failed for result in self.adapters)

    @property
    def executed_adapters(self) -> int:
        return sum(1 for result in self.adapters if result.executed > 0)


def sha256_file(path: Path) -> str:
    """Return the SHA-256 of a file, or an empty string when it is missing."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def git_revision(path: Path) -> str:
    """Return the checked-out revision of a clone, or an empty string."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def run_case_set(
    executor: EngineExecutor,
    cases: Sequence[Case] = CASES,
) -> AdapterResult:
    """Run the selected cases against one engine."""
    try:
        capabilities = executor.capabilities()
    except Exception as exc:  # noqa: BLE001 - preflight failures are unavailability
        return AdapterResult(
            adapter=executor.name,
            project=executor.project,
            status="unavailable",
            detail=str(exc),
        )

    results: list[CaseResult] = []
    for case in cases:
        missing = [cap for cap in case.requires if cap not in capabilities]
        if missing:
            results.append(
                CaseResult(
                    adapter=executor.name,
                    case=case.name,
                    status="unsupported",
                    detail=f"missing capability: {', '.join(missing)}",
                )
            )
            continue
        root = Path(tempfile.mkdtemp(prefix=f"conformance-{executor.name}-"))
        try:
            outcome = executor.run_case(case, root)
        except Exception as exc:  # noqa: BLE001 - the runner reports every error
            outcome = CaseOutcome(status="failed", detail=f"{type(exc).__name__}: {exc}")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        results.append(
            CaseResult(
                adapter=executor.name,
                case=case.name,
                status=outcome.status,
                detail=outcome.detail,
                duration_ms=outcome.duration_ms,
            )
        )

    return _aggregate(executor, capabilities, results)


def _aggregate(
    executor: EngineExecutor,
    capabilities: frozenset[str],
    results: list[CaseResult],
) -> AdapterResult:
    failed = [r for r in results if r.status == "failed"]
    passed = [r for r in results if r.status == "passed"]
    unsupported = [r for r in results if r.status == "unsupported"]
    if failed:
        status: Status = "failed"
        detail = f"{len(failed)} case(s) failed"
    elif passed:
        status = "passed"
        detail = ""
    elif unsupported:
        status = "unsupported"
        detail = "every selected case needs a capability this engine does not have"
    else:
        status = "unavailable"
        detail = "no case could be executed"
    identity = _identity_of(executor)
    return AdapterResult(
        adapter=executor.name,
        project=executor.project,
        status=status,
        results=tuple(results),
        capabilities=frozenset(capabilities),
        detail=detail,
        module_origin=str(identity.get("module_origin") or ""),
        module_sha256=sha256_file(Path(str(identity.get("module_origin") or "")))
        if identity.get("module_origin")
        else "",
        engine_binary=str(getattr(executor, "engine_binary", "") or ""),
        engine_binary_sha256=sha256_file(Path(str(getattr(executor, "engine_binary", "") or "")))
        if getattr(executor, "engine_binary", "")
        else "",
        distribution=str(identity.get("distribution") or "")
        + (
            f" {identity.get('distribution_version')}".rstrip()
            if identity.get("distribution_version")
            else ""
        ),
    )


def measure_retrieval(
    executor: EngineExecutor,
    fixture_path: Path,
    *,
    top_k: int = 10,
    warm_passes: int = 5,
) -> dict[str, Any]:
    """Run the retrieval scenario against one engine."""
    root = Path(tempfile.mkdtemp(prefix=f"conformance-retrieval-{executor.name}-"))
    try:
        outcome = executor.run_retrieval(fixture_path, root, top_k=top_k, warm_passes=warm_passes)
    except Exception as exc:  # noqa: BLE001 - the runner reports every error
        outcome = CaseOutcome(status="failed", detail=f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    payload = outcome.retrieval
    payload.setdefault("adapter", executor.name)
    payload.setdefault("project", executor.project)
    payload["status"] = outcome.status
    payload["detail"] = outcome.detail
    identity = _identity_of(executor)
    payload["engine_binary"] = str(getattr(executor, "engine_binary", "") or "")
    payload["module_origin"] = str(identity.get("module_origin") or "")
    payload["module_sha256"] = (
        sha256_file(Path(str(identity.get("module_origin") or "")))
        if identity.get("module_origin")
        else ""
    )
    payload["distribution"] = str(identity.get("distribution") or "")
    payload["mode"] = str(identity.get("mode") or payload.get("mode") or "")
    return payload


def _identity_of(executor: EngineExecutor) -> dict[str, Any]:
    """Return the origin/distribution identity the executor reported.

    An engine that failed preflight has no identity, and asking for one must
    not raise: identity is informational, and a missing identity must not
    turn a reported *unavailable* engine into a crashed run.
    """
    try:
        identity = getattr(executor, "identity", None)
    except Exception:  # noqa: BLE001 - a failed preflight has no identity
        return {}
    if identity is None:
        return {}
    try:
        return dict(identity() if callable(identity) else identity)
    except Exception:  # noqa: BLE001 - identity is informational only
        return {}


def build_catalog_rows(repos_root: Path | None) -> list[dict[str, Any]]:
    """Describe every catalog entry with the evidence collected in this run."""
    rows: list[dict[str, Any]] = []
    for entry in CATALOG:
        row: dict[str, Any] = {
            "key": entry.key,
            "project": entry.name,
            "repository": entry.url,
            "recorded_revision": entry.revision,
            "language": entry.language,
            "license": entry.license,
            "tier": entry.tier,
            "adapter": entry.adapter,
            "reason": entry.reason,
            "notes": entry.notes,
        }
        if entry.repo and repos_root is not None:
            clone = repos_root / entry.repo
            row["clone_path"] = str(clone)
            row["clone_present"] = clone.is_dir()
            row["revision"] = git_revision(clone) if clone.is_dir() else ""
        elif entry.repo:
            row["clone_path"] = ""
            row["clone_present"] = False
            row["revision"] = entry.revision
        else:
            row["clone_path"] = ""
            row["clone_present"] = True
            row["revision"] = git_revision(REPO_ROOT) or entry.revision
        row["source_hashes"] = _source_hashes(entry)
        rows.append(row)
    return rows


def _source_hashes(entry: CatalogEntry) -> dict[str, str]:
    """Hash the adapter module that drives an engine."""
    hashes: dict[str, str] = {}
    if not entry.adapter:
        return hashes
    module_file = REPO_ROOT / "conformance" / "adapters" / f"{_adapter_module(entry.adapter)}.py"
    if module_file.is_file():
        hashes[f"conformance/adapters/{_adapter_module(entry.adapter)}.py"] = sha256_file(
            module_file
        )
    return hashes


def _adapter_module(adapter: str) -> str:
    from .adapters import module_name

    try:
        return module_name(adapter)
    except Exception:  # noqa: BLE001 - an unknown adapter simply has no module
        return adapter


def environment_report() -> dict[str, Any]:
    """Describe the machine the run happened on."""
    return {
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "implementation": platform.python_implementation(),
        "os": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
    }


def build_report(
    *,
    invocation: Sequence[str],
    adapters: Sequence[AdapterResult],
    retrieval: Sequence[dict[str, Any]],
    catalog: Sequence[dict[str, Any]],
    fixture: dict[str, Any],
    cases: Sequence[Case] = CASES,
) -> SuiteReport:
    """Assemble the report object every output format is rendered from."""
    return SuiteReport(
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        invocation=list(invocation),
        environment=environment_report(),
        fixture=dict(fixture),
        adapters=list(adapters),
        retrieval=list(retrieval),
        catalog=list(catalog),
        cases=tuple(case.name for case in cases),
    )


def _cell(result: AdapterResult, case_name: str) -> str:
    for case_result in result.results:
        if case_result.case == case_name:
            if case_result.status == "passed":
                return PASS
            if case_result.status == "failed":
                return FAIL
            if case_result.status == "unsupported":
                return UNSUPPORTED
            return UNAVAILABLE
    return UNAVAILABLE


def render_markdown(report: SuiteReport, cases: Sequence[Case] = CASES) -> str:
    """Render the report as Markdown."""
    lines: list[str] = []
    lines.append("# Memory conformance and retrieval comparison")
    lines.append("")
    lines.append(f"- Generated: `{report.generated_at}`")
    lines.append(f"- Invocation: `{' '.join(report.invocation)}`")
    env = report.environment
    lines.append(
        f"- Machine: Python {env.get('python')} on {env.get('system')} "
        f"{env.get('release')} ({env.get('machine')})"
    )
    if report.fixture:
        lines.append(
            f"- Fixture: `{report.fixture.get('name')}` "
            f"sha256 `{report.fixture.get('sha256')}`, "
            f"{report.fixture.get('records')} records, "
            f"{report.fixture.get('queries')} queries"
        )
    lines.append("")

    lines.append("## Projects")
    lines.append("")
    lines.append("| Project | Revision | Tier | Adapter | Result | Notes |")
    lines.append("|---|---|---|---|---|---|")
    executed = {result.adapter: result for result in report.adapters}
    for row in report.catalog:
        adapter = row.get("adapter") or ""
        result = executed.get(adapter)
        if result is not None:
            outcome = (
                f"{result.passed} passed / {result.failed} failed / "
                f"{result.unsupported} unsupported"
            )
            if result.detail:
                outcome += f" — {result.detail}"
        elif row.get("tier") == "executable":
            outcome = "not executed in this run"
        else:
            outcome = "not benchmarked in this tier"
        notes = row.get("reason") or row.get("notes") or ""
        lines.append(
            f"| {row.get('project')} | `{(row.get('revision') or '')[:12]}` | "
            f"{row.get('tier')} | {adapter or '—'} | {outcome} | {notes} |"
        )
    lines.append("")

    lines.append("## Capability matrix")
    lines.append("")
    all_caps = sorted({cap for result in report.adapters for cap in result.capabilities})
    header = "| Project | " + " | ".join(all_caps) + " |"
    lines.append(header)
    lines.append("|" + "---|" * (len(all_caps) + 1))
    for result in report.adapters:
        cells = ["yes" if cap in result.capabilities else "no" for cap in all_caps]
        lines.append(f"| {result.project} | " + " | ".join(cells) + " |")
    lines.append("")

    lines.append("## Conformance matrix")
    lines.append("")
    lines.append("| Case | " + " | ".join(r.adapter for r in report.adapters) + " |")
    lines.append("|" + "---|" * (len(report.adapters) + 1))
    for case in cases:
        row = [case.name] + [_cell(result, case.name) for result in report.adapters]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    lines.append("| Project | passed | failed | unsupported | status |")
    lines.append("|---|---|---|---|---|")
    for result in report.adapters:
        lines.append(
            f"| {result.project} | {result.passed} | {result.failed} | "
            f"{result.unsupported} | {result.status} |"
        )
    lines.append("")

    problems = [
        (result, case_result)
        for result in report.adapters
        for case_result in result.results
        if case_result.status in ("failed", "unavailable")
    ]
    if problems:
        lines.append("### Failures and unavailable cases")
        lines.append("")
        for result, case_result in problems:
            lines.append(
                f"- **{result.project}** / `{case_result.case}`: {case_result.status} — "
                f"{case_result.detail}"
            )
        lines.append("")

    if report.retrieval:
        lines.append("## Retrieval quality")
        lines.append("")
        lines.append(
            "Metrics are macro-averaged over the answerable queries only; the "
            "unanswerable queries are reported separately as an abstention "
            "measurement. This is a small local synthetic corpus, not a "
            "production accuracy claim."
        )
        lines.append("")
        lines.append(
            "| Engine | mode | Hit@1 | Hit@5 | Hit@10 | Recall@5 | Recall@10 | "
            "Precision@5 | Precision@10 | MRR@10 | nDCG@10 | empty-result rate |"
        )
        lines.append("|" + "---|" * 13)
        for entry in report.retrieval:
            summary = entry.get("summary") or {}
            unanswerable = summary.get("unanswerable") or {}
            hit = summary.get("hit_at") or {}
            recall = summary.get("recall_at") or {}
            precision = summary.get("precision_at") or {}
            empty_rate = unanswerable.get("empty_result_rate")
            lines.append(
                f"| {entry.get('project') or entry.get('adapter')} | "
                f"{entry.get('mode') or '—'} | "
                f"{_fmt(hit.get('1'))} | {_fmt(hit.get('5'))} | {_fmt(hit.get('10'))} | "
                f"{_fmt(recall.get('5'))} | {_fmt(recall.get('10'))} | "
                f"{_fmt(precision.get('5'))} | {_fmt(precision.get('10'))} | "
                f"{_fmt(summary.get('mrr_at_10'))} | {_fmt(summary.get('ndcg_at_10'))} | "
                f"{_fmt(empty_rate)} |"
            )
        lines.append("")
        lines.append("### Latency (measured inside the engine's own worker process)")
        lines.append("")
        lines.append(
            "| Engine | insertion (s) | index (s) | cold p50 (ms) | cold p95 (ms) | warm p50 (ms) | warm p95 (ms) |"
        )
        lines.append("|" + "---|" * 7)
        for entry in report.retrieval:
            latency = entry.get("latency") or {}
            cold = latency.get("cold") or {}
            warm = latency.get("warm") or {}
            lines.append(
                f"| {entry.get('project') or entry.get('adapter')} | "
                f"{_fmt(entry.get('insertion_seconds'), 3)} | "
                f"{_fmt(entry.get('index_seconds'), 3)} | "
                f"{_fmt(cold.get('p50_ms'), 3)} | {_fmt(cold.get('p95_ms'), 3)} | "
                f"{_fmt(warm.get('p50_ms'), 3)} | {_fmt(warm.get('p95_ms'), 3)} |"
            )
        lines.append("")
        lines.append(
            "Xerj's numbers are loopback-client latency against an HTTP server; "
            "they are not comparable with in-process Python timings."
        )
        lines.append("")

    lines.append("## Execution identity")
    lines.append("")
    lines.append("| Engine | module origin | distribution |")
    lines.append("|---|---|---|")
    for result in report.adapters:
        lines.append(
            f"| {result.project} | `{result.module_origin or '—'}` | {result.distribution or '—'} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_json(report: SuiteReport) -> str:
    """Render the report as JSON."""
    import json

    payload = {
        "generated_at": report.generated_at,
        "invocation": report.invocation,
        "environment": report.environment,
        "fixture": report.fixture,
        "cases": list(report.cases),
        "adapters": [
            {
                "adapter": result.adapter,
                "project": result.project,
                "status": result.status,
                "detail": result.detail,
                "capabilities": sorted(result.capabilities),
                "passed": result.passed,
                "failed": result.failed,
                "unsupported": result.unsupported,
                "unavailable": result.unavailable,
                "executed": result.executed,
                "module_origin": result.module_origin,
                "module_sha256": result.module_sha256,
                "engine_binary": result.engine_binary,
                "engine_binary_sha256": result.engine_binary_sha256,
                "distribution": result.distribution,
                "cases": [
                    {
                        "case": case_result.case,
                        "status": case_result.status,
                        "detail": case_result.detail,
                        "duration_ms": round(case_result.duration_ms, 3),
                    }
                    for case_result in result.results
                ],
            }
            for result in report.adapters
        ],
        "retrieval": list(report.retrieval),
        "catalog": list(report.catalog),
    }
    return json.dumps(payload, indent=2, default=str)


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{float(value):.{digits}f}"
    return str(value)
