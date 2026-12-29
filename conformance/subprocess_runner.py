"""Run conformance workers and the Xerj server as isolated subprocesses.

The parent process owns every temporary root; the worker only ever writes
inside the root it is given. Child environments are rebuilt from scratch:
inherited ``PYTHONPATH``/``PYTHONHOME`` are dropped, live-memory directory
overrides are removed, and provider/telemetry credentials are disabled without
being printed.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The per-scenario timeout for one worker run.
WORKER_TIMEOUT_SECONDS = 120

#: The readiness deadline for the Xerj server.
SERVER_READY_TIMEOUT_SECONDS = 30

#: Environment variables that point at a live memory store. They must never
#: leak into a child process: the child would then write into the
#: developer's real memory.
_LIVE_MEMORY_ENV = (
    "AGENT_MEMORY_CWD",
    "AGENT_MEMORY_PROJECT_DIR",
    "AGENT_MEMORY_GLOBAL_DIR",
    "AGENT_MEMORY_HOME",
)

#: Provider and telemetry credentials. The comparison is credential-free, so
#: these are removed from every child environment. Their values are never
#: read, printed or reported.
_CREDENTIAL_ENV = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "COHERE_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "MISTRAL_API_KEY",
    "GROQ_API_KEY",
    "TOGETHER_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "JINA_API_KEY",
    "VOYAGE_API_KEY",
    "HUGGINGFACE_HUB_TOKEN",
    "HF_TOKEN",
    "REPLICATE_API_TOKEN",
    "ZEP_API_KEY",
    "SUPERMEMORY_API_KEY",
    "MEM0_API_KEY",
    "MEMU_API_KEY",
    "LANGCHAIN_API_KEY",
    "LANGSMITH_API_KEY",
    "POSTHOG_API_KEY",
    "SENTRY_DSN",
)

#: Telemetry switches turned off for every child.
_TELEMETRY_ENV = {
    "DO_NOT_TRACK": "1",
    "LANGSMITH_TRACING": "false",
    "POSTHOG_DISABLE": "1",
    "ANONYMIZED_TELEMETRY": "False",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "RUST_LOG": "error",
    # The Xerj binary can submit a field report to a public endpoint.
    "XERJ_DISABLE_FEEDBACK": "true",
}

#: The repository root: the worker imports ``conformance`` from here.
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class WorkerResult:
    """The outcome of one worker invocation."""

    status: str
    detail: str
    duration_ms: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)
    stderr: str = ""


def child_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a clean environment for a child process."""
    env = dict(os.environ)
    for name in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(name, None)
    for name in _LIVE_MEMORY_ENV:
        env.pop(name, None)
    for name in _CREDENTIAL_ENV:
        env.pop(name, None)
    env.update(_TELEMETRY_ENV)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra:
        env.update(extra)
    return env


def run_worker(
    python: str,
    arguments: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = WORKER_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> WorkerResult:
    """Run one worker process and parse its single JSON result object."""
    command = [python, "-m", "conformance.worker", *arguments]
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd or REPO_ROOT),
            env=child_environment(env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return WorkerResult(
            status="failed",
            detail=f"worker timed out after {timeout}s",
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )
    except OSError as exc:
        return WorkerResult(
            status="unavailable",
            detail=f"could not start the worker: {exc}",
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )
    duration_ms = (time.perf_counter() - started) * 1000.0
    stdout = completed.stdout or ""
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return WorkerResult(
            status="failed",
            detail=f"worker did not emit one JSON object: {exc}",
            duration_ms=duration_ms,
            stderr=(completed.stderr or "")[-4000:],
        )
    if not isinstance(payload, dict):
        return WorkerResult(
            status="failed",
            detail="worker emitted a JSON value that is not an object",
            duration_ms=duration_ms,
            stderr=(completed.stderr or "")[-4000:],
        )
    return WorkerResult(
        status=str(payload.get("status") or "failed"),
        detail=str(payload.get("detail") or ""),
        duration_ms=float(payload.get("duration_ms") or duration_ms),
        payload=payload,
        stderr=(completed.stderr or "")[-4000:],
    )


def free_port() -> int:
    """Return a free loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class XerjServer:
    """A harness-owned Xerj server bound to loopback.

    The server is started from the built clone, writes into a harness-owned
    data directory and listens on three free loopback ports. A port collision
    is a startup failure, never a reason to connect to another instance.
    """

    def __init__(self, binary: Path, root: Path) -> None:
        self.binary = Path(binary)
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.config_path = self.root / "xerj.toml"
        self.log_path = self.root / "server.log"
        self.process: subprocess.Popen[bytes] | None = None
        self.rest_port = 0
        self.grpc_port = 0
        self.es_compat_port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.es_compat_port}"

    def _write_config(self) -> None:
        """Write the server config the harness owns.

        TOML basic strings process backslash escapes, so a drive-letter path
        must have its backslashes doubled: otherwise the parser reads the
        drive separator as a unicode escape and rejects the file. POSIX paths
        are unaffected.
        """
        data_dir = str(self.data_dir).replace("\\", "\\\\")
        self.config_path.write_text(
            "[server]\n"
            f'data_dir = "{data_dir}"\n'
            f"rest_port = {self.rest_port}\n"
            f"grpc_port = {self.grpc_port}\n"
            f"es_compat_port = {self.es_compat_port}\n",
            encoding="utf-8",
        )

    def start(self) -> str:
        """Start the server and wait until it answers; return its base URL."""
        if not self.binary.is_file():
            raise FileNotFoundError(f"xerj binary not found: {self.binary}")
        self.root.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.rest_port:
            self._allocate_ports()
        self._write_config()
        command = [
            str(self.binary),
            "--insecure",
            "--bind",
            "127.0.0.1",
            "--embed-mode",
            "lexical",
            "--disable-feedback",
            "--config",
            str(self.config_path),
        ]
        log = self.log_path.open("wb")
        self.process = subprocess.Popen(
            command,
            cwd=str(self.root),
            stdout=log,
            stderr=subprocess.STDOUT,
            env=child_environment(),
        )
        deadline = time.time() + SERVER_READY_TIMEOUT_SECONDS
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"the xerj server exited with code {self.process.returncode}: "
                    f"{self._log_tail()}"
                )
            try:
                with socket.create_connection(("127.0.0.1", self.es_compat_port), timeout=1):
                    pass
            except OSError:
                time.sleep(0.25)
                continue
            try:
                import urllib.request

                with urllib.request.urlopen(self.base_url + "/", timeout=5) as response:
                    response.read()
            except Exception:  # noqa: BLE001 - the port is open but the API is not ready yet
                time.sleep(0.25)
                continue
            return self.base_url
        self.stop()
        raise RuntimeError(
            f"the xerj server did not become ready within "
            f"{SERVER_READY_TIMEOUT_SECONDS}s: {self._log_tail()}"
        )

    def _allocate_ports(self) -> None:
        """Pick three distinct free loopback ports, once per server instance."""
        self.rest_port = free_port()
        self.grpc_port = free_port()
        self.es_compat_port = free_port()
        while len({self.rest_port, self.grpc_port, self.es_compat_port}) != 3:
            self.rest_port = free_port()
            self.grpc_port = free_port()
            self.es_compat_port = free_port()

    def stop(self) -> None:
        """Stop the harness's server process and wait for it."""
        process = self.process
        self.process = None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)

    def restart(self) -> str:
        """Restart the server over the same data directory and ports."""
        self.stop()
        try:
            return self.start()
        except RuntimeError:
            # The listening socket may still be in TIME_WAIT; give it a beat
            # and try once more over the same data directory.
            time.sleep(2.0)
            return self.start()

    def _log_tail(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            return ""


def default_peer_python() -> str:
    """The interpreter used for adapters that run in this repository."""
    return sys.executable
