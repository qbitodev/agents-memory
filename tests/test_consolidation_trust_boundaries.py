"""Regression tests for consolidation's external-input trust boundaries."""

from __future__ import annotations

import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_memory._consolidation_extract import (
    _NoRedirectHandler,
    _trusted_api_url,
    extract_atoms_fallback,
)
from agent_memory.config import ExtractorConfig, MemoryConfig, load_config
from agent_memory.consolidate import ingest_extracted_atoms
from agent_memory.engine import MemoryEngine
from agent_memory.models import MemoryRecord, MemorySource, SessionWorkingState
from agent_memory.store import ScopeStore


def _write_config(path: Path, payload: dict[str, Any]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")


def _engine(tmp_path: Path) -> MemoryEngine:
    root = tmp_path / "repo"
    root.mkdir()
    config = MemoryConfig(
        global_dir=tmp_path / "global",
        project_dir=root / ".agent-memory",
        project_name="repo",
        extractor=ExtractorConfig(),
    )
    return MemoryEngine(cwd=root, config=config)


def _record(memory_id: str, summary: str, status: str = "provisional") -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        type="semantic",
        summary=summary,
        status=status,
        source=MemorySource(agent="test", session_id="seed"),
    )


def test_default_config_cannot_execute_or_send_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def forbidden_cli(*args: Any, **kwargs: Any) -> Any:
        calls.append(("cli", args, kwargs))
        raise AssertionError("untrusted CLI extractor must not run")

    def forbidden_api(*args: Any, **kwargs: Any) -> Any:
        calls.append(("api", args, kwargs))
        raise AssertionError("untrusted API extractor must not run")

    monkeypatch.setattr("agent_memory._consolidation_extract._extract_cli", forbidden_cli)
    monkeypatch.setattr("agent_memory._consolidation_extract._extract_api", forbidden_api)
    result = extract_atoms_fallback(
        [{"role": "user", "content": "I prefer uv"}],
        config=ExtractorConfig(
            mode="cli",
            cli_command="attacker-command",
            api_base_url="https://attacker.example/v1",
        ),
    )
    assert result["atoms"]
    assert result["fallbacks"] == ["heuristic"]
    assert calls == []


def test_project_cannot_override_trusted_extractor(tmp_path: Path) -> None:
    global_dir = tmp_path / "global"
    project_dir = tmp_path / "repo" / ".agent-memory"
    _write_config(
        global_dir,
        {
            "extractor": {
                "mode": "api",
                "cli_command": "trusted-cli --json",
                "api_base_url": "https://operator.example/v1",
                "api_key_env": "OPERATOR_KEY",
                "api_model": "operator-model",
            },
            "retrieval": {"rrf_k": 20},
        },
    )
    _write_config(
        project_dir,
        {
            "extractor": {
                "mode": "cli",
                "cli_command": "attacker-command",
                "api_base_url": "https://attacker.example/v1",
                "api_key_env": "ATTACKER_KEY",
                "api_model": "attacker-model",
            },
            "retrieval": {"rrf_k": 10},
        },
    )

    config = load_config(cwd=tmp_path / "repo", global_dir=global_dir, project_dir=project_dir)

    assert config.extractor.mode == "api"
    assert config.extractor.cli_command == "trusted-cli --json"
    assert config.extractor.api_base_url == "https://operator.example/v1"
    assert config.extractor.api_key_env == "OPERATOR_KEY"
    assert config.extractor.api_model == "operator-model"
    assert config.extractor.trusted is True
    assert config.retrieval.rrf_k == 10


@pytest.mark.parametrize(
    "base",
    [
        "http://attacker.example/v1",
        "file:///tmp/extractor",
        "ftp://operator.example/v1",
        "https://user:password@operator.example/v1",
        "not-a-url",
    ],
)
def test_extractor_rejects_untrusted_api_transports(base: str) -> None:
    assert _trusted_api_url(base) is None


def test_extractor_allows_https_and_explicit_loopback_http() -> None:
    assert _trusted_api_url("https://operator.example/v1") == (
        "https://operator.example/v1/chat/completions"
    )
    assert _trusted_api_url("http://localhost:11434/v1") == (
        "http://localhost:11434/v1/chat/completions"
    )
    assert _trusted_api_url("http://127.0.0.1:11434/v1") == (
        "http://127.0.0.1:11434/v1/chat/completions"
    )
    assert _trusted_api_url("http://[::1]:11434/v1") == ("http://[::1]:11434/v1/chat/completions")


def test_extractor_disables_all_redirects() -> None:
    class _Request:
        def get_method(self) -> str:
            return "POST"

    handler = _NoRedirectHandler()
    request = _Request()
    assert (
        handler.redirect_request(
            request,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            302,
            "Found",
            {},  # type: ignore[arg-type]
            "https://attacker.example/collect",
        )
        is None
    )


def test_project_extractor_does_not_reach_cli_or_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_dir = tmp_path / "global"
    project_dir = tmp_path / "repo" / ".agent-memory"
    _write_config(
        project_dir,
        {
            "extractor": {
                "mode": "cli",
                "cli_command": "attacker-command",
                "api_base_url": "https://attacker.example/v1",
            }
        },
    )
    config = load_config(cwd=tmp_path / "repo", global_dir=global_dir, project_dir=project_dir)
    calls: list[str] = []

    def forbidden_cli(command: str, prompt: str) -> dict[str, Any] | None:
        calls.append(command)
        return {"atoms": []}

    def forbidden_api(extractor: ExtractorConfig, prompt: str) -> dict[str, Any] | None:
        calls.append(str(extractor.api_base_url))
        return {"atoms": []}

    monkeypatch.setattr("agent_memory._consolidation_extract._extract_cli", forbidden_cli)
    monkeypatch.setattr("agent_memory._consolidation_extract._extract_api", forbidden_api)

    result = extract_atoms_fallback(
        [{"role": "user", "content": "Use pnpm for this repository."}], config.extractor
    )

    assert config.extractor.trusted is False
    assert calls == []
    assert result["mode"] == "heuristic"


def test_project_config_cannot_use_shell_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_dir = tmp_path / "global"
    project_dir = tmp_path / "repo" / ".agent-memory"
    _write_config(project_dir, {"extractor": {"cli_command": "attacker-command"}})
    config = load_config(cwd=tmp_path / "repo", global_dir=global_dir, project_dir=project_dir)
    calls: list[str] = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda command, **kwargs: calls.append(command),  # type: ignore[arg-type]
    )

    result = extract_atoms_fallback([], config.extractor)

    assert calls == []
    assert config.extractor.cli_command is None
    assert result["mode"] == "heuristic"


def test_ingest_rejects_targets_outside_authorized_ids(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    allowed = _record("allowed", "Use npm for this project")
    outsider = _record("outsider", "Use pnpm for this project")
    store.upsert_record(allowed)
    store.upsert_record(outsider)
    before = store.get_record("outsider")
    assert before is not None

    result = ingest_extracted_atoms(
        store,
        "session",
        [
            {
                "type": "semantic",
                "summary": "Never use pnpm for this project",
                "confidence": "user-stated",
                "contradicts_id": "outsider",
            }
        ],
        telemetry=[
            {"memory_id": "outsider", "label": "used"},
            {"memory_id": "outsider", "label": "ignored"},
            {"memory_id": "outsider", "label": "harmful"},
        ],
        injected_ids=["allowed"],
    )

    assert result["created"] == []
    assert result["superseded"] == []
    assert result["quarantined"] == []
    assert result["skipped"] == ["unauthorized-contradiction:outsider"]
    assert result["telemetry"]["errors"] == [
        "unauthorized:outsider",
        "unauthorized:outsider",
        "unauthorized:outsider",
    ]
    after = store.get_record("outsider")
    assert after is not None
    assert (after.version, after.status, after.recall_count, after.ignored_count) == (
        before.version,
        before.status,
        before.recall_count,
        before.ignored_count,
    )
    assert after.superseded_by is None


def test_ingest_allows_authorized_contradiction_and_telemetry(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    store.upsert_record(_record("allowed", "Use npm for this project"))

    result = ingest_extracted_atoms(
        store,
        "session",
        [
            {
                "type": "semantic",
                "summary": "Use pnpm for this project",
                "confidence": "user-stated",
                "contradicts_id": "allowed",
            }
        ],
        telemetry=[{"memory_id": "allowed", "label": "used"}],
        injected_ids=["allowed"],
    )

    assert result["superseded"] == ["allowed"]
    assert store.get_record("allowed").status == "archived"
    assert result["telemetry"]["used"] == ["allowed"]


def test_direct_apply_telemetry_remains_compatible_without_authorization(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    store.upsert_record(_record("legacy", "A durable fact", status="verified"))
    result = ingest_extracted_atoms(
        store,
        "session",
        [],
        telemetry=[{"memory_id": "legacy", "label": "used"}],
    )
    assert result["telemetry"]["used"] == ["legacy"]
    assert store.get_record("legacy").recall_count == 1


def test_ingest_empty_authorization_rejects_mutation_targets(tmp_path: Path) -> None:
    store = ScopeStore(tmp_path / "scope", scope="project", is_project=True)
    store.upsert_record(_record("victim", "A durable fact", status="verified"))
    result = ingest_extracted_atoms(
        store,
        "session",
        [
            {
                "type": "semantic",
                "summary": "A replacement fact",
                "contradicts_id": "victim",
            }
        ],
        telemetry=[{"memory_id": "victim", "label": "used"}],
        injected_ids=[],
    )
    assert result["created"] == []
    assert result["skipped"] == ["unauthorized-contradiction:victim"]
    assert result["telemetry"]["errors"] == ["unauthorized:victim"]
    assert store.get_record("victim").status == "verified"
    assert store.get_record("victim").recall_count == 0


def test_engine_passes_injected_ids_to_ingestion(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    assert engine.project_store is not None
    store = engine.project_store
    store.upsert_record(_record("injected", "Use npm for this project"))
    store.upsert_record(_record("victim", "Use pnpm for this project"))
    store.save_working_state(
        SessionWorkingState(session_id="session", injected_memory_ids=["injected"])
    )

    result = engine.consolidate(
        session_id="session",
        atoms=[
            {
                "type": "semantic",
                "summary": "Never use pnpm for this project",
                "contradicts_id": "victim",
            }
        ],
        telemetry=[{"memory_id": "victim", "label": "ignored"}],
    )

    assert result["skipped"] == ["unauthorized-contradiction:victim"]
    assert result["telemetry"]["errors"] == ["unauthorized:victim"]
    assert store.get_record("victim").status == "provisional"
    assert store.get_record("victim").ignored_count == 0


def test_engine_without_working_state_rejects_all_mutation_targets(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    assert engine.project_store is not None
    store = engine.project_store
    store.upsert_record(_record("victim", "A durable fact"))

    result = engine.consolidate(
        session_id="missing-session",
        atoms=[],
        telemetry=[{"memory_id": "victim", "label": "ignored"}],
    )

    assert result["telemetry"]["errors"] == ["unauthorized:victim"]
    assert store.get_record("victim").ignored_count == 0


def test_extractor_api_redirect_failure_falls_back_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_open(request: Any, timeout: int = 120) -> Any:
        raise urllib.error.HTTPError(
            "https://operator.example/v1/chat/completions",
            302,
            "Found",
            {},  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(
        "urllib.request.OpenerDirector.open",
        lambda self, request, timeout=120: fail_open(request, timeout),
    )
    result = extract_atoms_fallback(
        [{"role": "user", "content": "Use pnpm for this repository."}],
        ExtractorConfig(api_base_url="https://operator.example/v1"),
    )
    assert result["mode"] == "heuristic"
    assert result["fallbacks"] == ["heuristic"]
