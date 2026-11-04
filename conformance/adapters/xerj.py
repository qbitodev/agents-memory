"""Conformance adapter for the Xerj engine's agent-memory REST API.

Xerj is a Rust binary, so this adapter is an HTTP client against a
harness-owned server instance — never against a developer's running server.
Only the real memory API is used:

* ``POST /_memory/{namespace}`` with ``{text, metadata?, id?}`` → ``id``
* ``POST /_memory/{namespace}/_recall`` with ``{query, k, semantic, hybrid}``
  → ``hits`` with ``id``/``text``/``score``/``metadata``
* ``DELETE /_memory/{namespace}/{id}`` → ``forgotten`` (404 means absent)

The main run is lexical only: no caller-supplied vector, no semantic recall,
no semantic dedup, no recency reweighting and no graph coupling. Those are
real features of the engine, but mixing them in would measure a different
retrieval mode than the other engines in the comparison.

Durability is proven across two worker processes with the server restarted
over the same data directory in between; that restart belongs to the harness,
so :meth:`XerjAdapter.restart` is not available inside a case.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..protocol import Hit, UnsupportedOperationError

#: The peer is a native binary; there is no Python distribution to inspect.
PEER_MODULE = ""
PEER_DISTRIBUTION = ""
#: The peer is a separate project: it must not import this repository's source.
EXPECT_LOCAL_SOURCE = False

#: The label this adapter's measurements carry.
MODE = "xerj-lexical-bm25"

#: The default namespace used by the benchmark.
NAMESPACE = "conformance"


class XerjAdapter:
    """Drive Xerj's agent-memory API through the conformance protocol."""

    name = "xerj"
    project = "Xerj"

    def __init__(self, root: Path, base_url: str = "") -> None:
        self.root = Path(root)
        self.base_url = base_url.rstrip("/")
        if not self.base_url:
            raise UnsupportedOperationError("no Xerj base URL was provided")
        self._namespaces: dict[str, str] = {}

    # -- lifecycle ---------------------------------------------------------
    def capabilities(self) -> frozenset[str]:
        return frozenset(
            {
                "add",
                "search",
                "delete",
                "persist",
                "namespace",
                "metadata",
            }
        )

    @property
    def mode(self) -> str:
        return MODE

    def setup(self, *, reset: bool = True) -> None:
        """Nothing to prepare: the server owns the data directory."""
        self._namespaces.clear()
        if not reset:
            return
        for namespace in ("alpha", "beta", NAMESPACE):
            status, _ = self._request_raw("DELETE", f"/_memory/{namespace}", None)
            if status not in (200, 404):
                raise UnsupportedOperationError(
                    f"could not clear the Xerj namespace {namespace!r} (HTTP {status})"
                )

    def teardown(self) -> None:
        """No client-side resources to release."""

    def restart(self) -> None:
        """The server is owned by the harness; it restarts the engine itself."""
        raise UnsupportedOperationError("the Xerj server is restarted by the harness")

    def flush(self) -> None:
        """Xerj's memtable is always visible to search."""

    # -- operations --------------------------------------------------------
    def add(
        self,
        content: str,
        *,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        body: dict[str, Any] = {"text": content}
        if metadata:
            body["metadata"] = dict(metadata)
        namespace_name = self._ns(namespace)
        payload = self._request("POST", f"/_memory/{namespace_name}", body)
        memory_id = payload.get("id")
        if not memory_id:
            raise UnsupportedOperationError("the store response carried no id")
        self._namespaces[str(memory_id)] = namespace_name
        return str(memory_id)

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        namespace: str | None = None,
        metadata_filter: dict[str, Any] | None = None,
        tier: str | None = None,
    ) -> list[Hit]:
        if metadata_filter:
            raise UnsupportedOperationError("metadata filtering is not part of this run")
        if tier is not None:
            raise UnsupportedOperationError("the memory API exposes no disclosure tiers")
        body = {"query": query, "k": limit, "semantic": False, "hybrid": False}
        payload = self._request("POST", f"/_memory/{self._ns(namespace)}/_recall", body)
        hits: list[Hit] = []
        for item in payload.get("hits") or []:
            hits.append(
                Hit(
                    id=str(item.get("id")),
                    text=str(item.get("text") or ""),
                    score=_as_float(item.get("score")),
                    metadata=dict(item.get("metadata") or {}),
                )
            )
        return hits

    def delete(self, memory_id: str) -> bool:
        namespace = self._namespaces.get(memory_id, NAMESPACE)
        status, payload = self._request_raw("DELETE", f"/_memory/{namespace}/{memory_id}", None)
        if status == 404:
            self._namespaces.pop(memory_id, None)
            return False
        if status >= 400:
            raise UnsupportedOperationError(f"delete failed with HTTP {status}: {payload}")
        self._namespaces.pop(memory_id, None)
        return bool(payload.get("forgotten", True))

    def update(self, memory_id: str, content: str) -> bool:
        """The agent-memory API has no update route."""
        raise UnsupportedOperationError("the Xerj agent-memory API has no update operation")

    def pending_updates(self) -> int:
        """No review gate in the agent-memory API."""
        return 0

    def approve_updates(self) -> int:
        """No review gate in the agent-memory API."""
        return 0

    def canonical_path(self, memory_id: str) -> Path | None:
        """The engine stores documents, not canonical Markdown files."""
        return None

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _ns(namespace: str | None) -> str:
        if namespace is None:
            return NAMESPACE
        if namespace in ("alpha", "beta"):
            return namespace
        raise UnsupportedOperationError(
            f"namespace {namespace!r} is not mapped to an Xerj namespace"
        )

    def _request(self, method: str, path: str, body: Any) -> dict[str, Any]:
        status, payload = self._request_raw(method, path, body)
        if status >= 400:
            raise UnsupportedOperationError(f"{method} {path} failed with HTTP {status}: {payload}")
        return payload

    def _request_raw(self, method: str, path: str, body: Any) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read().decode("utf-8")
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            status = exc.code
        except urllib.error.URLError as exc:
            raise UnsupportedOperationError(
                f"{method} {path} could not reach the server: {exc}"
            ) from exc
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        if not isinstance(payload, dict):
            payload = {"raw": payload}
        return status, payload


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def create(root: Path, options: dict[str, Any]) -> XerjAdapter:
    """Factory used by the conformance registry and the worker."""
    return XerjAdapter(root, base_url=str(options.get("base_url") or ""))
