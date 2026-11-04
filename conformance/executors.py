"""Executors: run the shared cases and the retrieval scenario against engines.

Every engine — including this repository's own — is driven through the same
worker protocol, so a case body, a timeout, an error classification and the
persistence proof behave identically everywhere.

The parent process owns the temporary root of a scenario; the worker only
writes inside the root it is given and closes its own handles on teardown.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .protocol import Status
from .spec import PERSISTENCE_CASE, Case
from .subprocess_runner import WorkerResult, XerjServer, run_worker


@dataclass
class CaseOutcome:
    """The outcome of one case (or retrieval scenario) against one engine."""

    status: Status
    detail: str = ""
    duration_ms: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def retrieval(self) -> dict[str, Any]:
        return dict(self.payload.get("retrieval") or {})


class EngineExecutor:
    """Base class for the engine executors."""

    name = ""
    project = ""
    engine_binary = ""

    def capabilities(self) -> frozenset[str]:
        raise NotImplementedError

    def run_case(self, case: Case, root: Path) -> CaseOutcome:
        raise NotImplementedError

    def run_retrieval(
        self,
        fixture_path: Path,
        root: Path,
        top_k: int = 10,
        warm_passes: int = 5,
    ) -> CaseOutcome:
        raise NotImplementedError

    def close(self) -> None:
        """Release any resources the executor owns."""


class WorkerExecutor(EngineExecutor):
    """Run cases in a worker process inside the engine's own interpreter."""

    def __init__(
        self,
        name: str,
        project: str,
        python: str,
        *,
        options: dict[str, Any] | None = None,
        repos_root: Path | None = None,
        base_url: str = "",
        server: XerjServer | None = None,
        engine_binary: str = "",
    ) -> None:
        self.name = name
        self.project = project
        self.engine_binary = engine_binary
        self.python = python
        self.options = dict(options or {})
        self.repos_root = repos_root
        self.base_url = base_url
        self.server = server
        self._capabilities: frozenset[str] | None = None
        self._describe: dict[str, Any] = {}

    # -- preflight ---------------------------------------------------------
    def describe(self) -> WorkerResult:
        """Ask the worker for the engine's capabilities and origin."""
        arguments = ["--adapter", self.name, "--root", str(Path.cwd()), "--describe"]
        arguments.extend(self._common_arguments())
        return run_worker(self.python, arguments)

    def capabilities(self) -> frozenset[str]:
        if self._capabilities is None:
            result = self.describe()
            if result.status != "passed":
                raise RuntimeError(result.detail or "the worker could not describe the engine")
            self._capabilities = frozenset(result.payload.get("capabilities") or [])
            self._describe = result.payload
        return self._capabilities

    @property
    def identity(self) -> dict[str, Any]:
        """The origin/distribution identity the worker reported."""
        if not self._describe:
            self.capabilities()
        return {
            "module_origin": self._describe.get("module_origin", ""),
            "distribution": self._describe.get("distribution", ""),
            "distribution_version": self._describe.get("distribution_version", ""),
            "direct_url": self._describe.get("direct_url", ""),
            "mode": self._describe.get("mode", ""),
        }

    # -- execution ---------------------------------------------------------
    def run_case(self, case: Case, root: Path) -> CaseOutcome:
        if case.name == PERSISTENCE_CASE:
            return self._run_persistence_case(case, root)
        arguments = [
            "--adapter",
            self.name,
            "--root",
            str(root),
            "--case",
            case.name,
        ]
        arguments.extend(self._common_arguments())
        result = run_worker(self.python, arguments)
        return _to_outcome(result)

    def _run_persistence_case(self, case: Case, root: Path) -> CaseOutcome:
        """Seed in one process, reopen in another, then verify."""
        seed = self._phase(case, root, "seed")
        if seed.status != "passed":
            return seed
        if self.server is not None:
            try:
                self.server.restart()
            except Exception as exc:  # noqa: BLE001 - a failed restart is a failure
                return CaseOutcome(
                    status="failed",
                    detail=f"the engine could not be restarted over its data directory: {exc}",
                )
        verify = self._phase(case, root, "verify")
        if verify.status != "passed":
            return verify
        return CaseOutcome(
            status="passed",
            detail=f"seeded and recovered across two processes ({verify.detail})",
            duration_ms=seed.duration_ms + verify.duration_ms,
        )

    def _phase(self, case: Case, root: Path, phase: str) -> CaseOutcome:
        arguments = [
            "--adapter",
            self.name,
            "--root",
            str(root),
            "--case",
            case.name,
            "--persistence-phase",
            phase,
        ]
        arguments.extend(self._common_arguments())
        return _to_outcome(run_worker(self.python, arguments))

    def run_retrieval(
        self,
        fixture_path: Path,
        root: Path,
        top_k: int = 10,
        warm_passes: int = 5,
    ) -> CaseOutcome:
        arguments = [
            "--adapter",
            self.name,
            "--root",
            str(root),
            "--retrieval",
            str(fixture_path),
            "--top-k",
            str(top_k),
            "--warm-passes",
            str(warm_passes),
        ]
        arguments.extend(self._common_arguments())
        return _to_outcome(run_worker(self.python, arguments))

    def close(self) -> None:
        if self.server is not None:
            self.server.stop()
            shutil.rmtree(self.server.root, ignore_errors=True)

    # -- helpers -----------------------------------------------------------
    def _common_arguments(self) -> list[str]:
        arguments: list[str] = []
        if self.repos_root is not None:
            arguments.extend(["--repos-root", str(self.repos_root)])
        if self.base_url:
            arguments.extend(["--base-url", self.base_url])
        for key, value in self.options.items():
            arguments.extend([f"--{key}", str(value)])
        return arguments


def _to_outcome(result: WorkerResult) -> CaseOutcome:
    return CaseOutcome(
        status=result.status,  # type: ignore[arg-type]
        detail=result.detail,
        duration_ms=result.duration_ms,
        payload=result.payload,
    )
