"""Adapter registry for the conformance suite.

Only *real, executable* adapters live here. Every entry maps a short name to
a module in this package and a ``create(root, options)`` factory inside it.
The modules are imported lazily, so importing this package never pulls in a
peer dependency that happens to be missing.

The peer adapters are executed inside the peer's own interpreter by
:mod:`conformance.worker`; this registry is what both the worker and the
parent process agree on.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..protocol import AdapterUnavailableError, MemoryAdapter

#: ``name -> (module, factory attribute)``.
_REGISTRY: dict[str, tuple[str, str]] = {
    "agent-memory": ("agent_memory", "create"),
    "tigerless-agent-memory": ("tigerless", "create"),
    "semantica": ("semantica", "create"),
    "xerj": ("xerj", "create"),
}


def adapter_names() -> list[str]:
    """Return every registered adapter name."""
    return sorted(_REGISTRY)


def has_adapter(name: str) -> bool:
    """True when ``name`` is a registered, runnable adapter."""
    return name in _REGISTRY


def module_name(name: str) -> str:
    """Return the module file name backing a registered adapter."""
    if name not in _REGISTRY:
        raise AdapterUnavailableError(f"unknown adapter: {name}")
    return _REGISTRY[name][0]


def create_adapter(
    name: str,
    root: Path,
    options: dict[str, Any] | None = None,
) -> MemoryAdapter:
    """Instantiate a registered adapter over the harness-owned ``root``.

    Raises :class:`AdapterUnavailableError` when the name is unknown or the peer's
    own dependencies are missing.
    """
    if name not in _REGISTRY:
        raise AdapterUnavailableError(f"unknown adapter: {name}")
    module_name, factory_name = _REGISTRY[name]
    try:
        module = __import__(f"{__package__}.{module_name}", fromlist=[factory_name])
    except ImportError as exc:
        raise AdapterUnavailableError(f"adapter {name!r} could not be imported: {exc}") from exc
    factory: Callable[..., MemoryAdapter] = getattr(module, factory_name)
    return factory(root, dict(options or {}))
