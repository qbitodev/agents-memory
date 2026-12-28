"""Structured logging, distributed trace propagation, error breadcrumbs, and alert evaluation."""

from __future__ import annotations

import json
import logging
import os
import traceback
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agent_memory._fsio import write_text_lf
from agent_memory.redaction import redact_secrets, redact_structure

_TRACE_ID: ContextVar[str] = ContextVar("agent_memory_trace_id", default="")
_SPAN_ID: ContextVar[str] = ContextVar("agent_memory_span_id", default="")
_BREADCRUMBS: deque[dict[str, Any]] = deque(maxlen=50)
_ANALYTICS_COUNTERS: dict[str, int] = {}


def get_trace_id() -> str:
    """Return the active trace ID or generate a new one if unset."""
    current = _TRACE_ID.get()
    if not current:
        current = f"tr_{uuid.uuid4().hex[:12]}"
        _TRACE_ID.set(current)
    return current


def get_span_id() -> str:
    """Return the active span ID."""
    return _SPAN_ID.get() or "sp_root"


@contextmanager
def trace_context(
    operation: str,
    trace_id: str | None = None,
    **attributes: Any,
) -> Iterator[str]:
    """Propagate a correlated trace_id and span_id across nested operations."""
    resolved_trace = trace_id or _TRACE_ID.get() or f"tr_{uuid.uuid4().hex[:12]}"
    resolved_span = f"sp_{uuid.uuid4().hex[:8]}"
    tok_trace = _TRACE_ID.set(resolved_trace)
    tok_span = _SPAN_ID.set(resolved_span)
    add_breadcrumb(category="trace.start", message=operation, data=attributes)
    try:
        yield resolved_trace
    except Exception as exc:
        capture_exception(exc, operation=operation, attributes=attributes)
        raise
    finally:
        add_breadcrumb(category="trace.end", message=operation, data=attributes)
        _SPAN_ID.reset(tok_span)
        _TRACE_ID.reset(tok_trace)


def add_breadcrumb(
    category: str,
    message: str,
    level: str = "info",
    data: dict[str, Any] | None = None,
) -> None:
    """Record a contextualized breadcrumb (scrubbed of secrets) for error diagnostics."""
    safe_msg = redact_secrets(str(message))
    safe_data = redact_structure(data or {})
    _BREADCRUMBS.append(
        {
            "timestamp": datetime.now(UTC).isoformat(),
            "trace_id": get_trace_id(),
            "span_id": get_span_id(),
            "category": category,
            "level": level,
            "message": safe_msg,
            "data": safe_data,
        }
    )


def get_breadcrumbs() -> list[dict[str, Any]]:
    """Return recent contextualized breadcrumbs."""
    return list(_BREADCRUMBS)


def capture_exception(
    exc: BaseException,
    operation: str = "unknown",
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture an exception with full stack trace, trace_id, and recent breadcrumbs."""
    report: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "trace_id": get_trace_id(),
        "span_id": get_span_id(),
        "operation": operation,
        "error_type": type(exc).__name__,
        "error_message": redact_secrets(str(exc)),
        "stacktrace": redact_secrets("".join(traceback.format_exception(exc))),
        "breadcrumbs": list(_BREADCRUMBS)[-10:],
        "attributes": attributes or {},
        "sentry_org": os.environ.get("SENTRY_ORG"),
        "sentry_project": os.environ.get("SENTRY_PROJECT"),
    }
    get_logger("agent_memory.errors").error(
        redact_secrets(f"{operation} failed: {exc}"),
        extra={"structured": report},
    )
    # Persist the fully-redacted report to a local JSONL error log so
    # reported issues can be triaged later without external network calls.
    # Persistence is opt-in via AGENT_MEMORY_ERROR_LOG (path) to avoid
    # polluting the user home during tests and unbounded growth.
    try:
        from pathlib import Path

        log_path_raw = os.environ.get("AGENT_MEMORY_ERROR_LOG")
        if log_path_raw:
            log_path = Path(log_path_raw)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if log_path.exists() and (log_path.stat().st_size > 5 * 1024 * 1024):
                try:
                    lines = log_path.read_text(encoding="utf-8").splitlines()
                    write_text_lf(log_path, "\n".join(lines[-500:]) + "\n")
                except Exception:
                    pass
            redacted_report = redact_structure(dict(report))
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(redacted_report, default=str) + "\n")
    except Exception:
        pass
    report = redact_structure(report)  # type: ignore[assignment]
    return report


def record_analytics_event(event_name: str, properties: dict[str, Any] | None = None) -> None:
    """Track product analytics usage counters locally without external network calls."""
    _ANALYTICS_COUNTERS[event_name] = _ANALYTICS_COUNTERS.get(event_name, 0) + 1
    add_breadcrumb(category="analytics", message=event_name, data=properties)


def get_analytics_summary() -> dict[str, int]:
    """Return aggregated product analytics event counts."""
    return dict(_ANALYTICS_COUNTERS)


@dataclass(frozen=True)
class AlertRule:
    """Threshold alert rule for operational health checks."""

    name: str
    metric: str
    threshold: float
    comparison: str = "gt"  # "gt" | "lt"
    severity: str = "warning"
    runbook_section: str = "docs/RUNBOOKS.md"


DEFAULT_ALERT_RULES: tuple[AlertRule, ...] = (
    AlertRule(
        name="high_search_latency_p95",
        metric="p95_latency_ms",
        threshold=150.0,
        comparison="gt",
        severity="critical",
        runbook_section="docs/RUNBOOKS.md#high-search-latency",
    ),
    AlertRule(
        name="low_retrieval_recall",
        metric="overall_recall_at_5",
        threshold=0.80,
        comparison="lt",
        severity="warning",
        runbook_section="docs/RUNBOOKS.md#fts5-or-vector-index-drift",
    ),
    AlertRule(
        name="excessive_staged_backlog",
        metric="staged_count",
        threshold=25.0,
        comparison="gt",
        severity="warning",
        runbook_section="docs/RUNBOOKS.md#staging-backlog-overflow",
    ),
)


@dataclass
class StructuredFormatter(logging.Formatter):
    """JSON structured log formatter with automatic secret redaction and trace correlation."""

    extra_fields: dict[str, Any] = field(default_factory=dict)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": get_trace_id(),
            "span_id": get_span_id(),
            "message": redact_secrets(record.getMessage()),
        }
        structured = getattr(record, "structured", None)
        if isinstance(structured, dict):
            payload["data"] = structured
        if self.extra_fields:
            payload.update(self.extra_fields)
        return json.dumps(payload, default=str)


def evaluate_alerts(
    metrics: dict[str, float | int],
    rules: tuple[AlertRule, ...] = DEFAULT_ALERT_RULES,
) -> list[dict[str, Any]]:
    """Evaluate operational metrics against alert rules and return triggered alerts."""
    triggered: list[dict[str, Any]] = []
    for rule in rules:
        if rule.metric not in metrics:
            continue
        val = float(metrics[rule.metric])
        fired = (rule.comparison == "gt" and val > rule.threshold) or (
            rule.comparison == "lt" and val < rule.threshold
        )
        if fired:
            triggered.append(
                {
                    "alert": rule.name,
                    "severity": rule.severity,
                    "metric": rule.metric,
                    "value": val,
                    "threshold": rule.threshold,
                    "runbook": rule.runbook_section,
                    "trace_id": get_trace_id(),
                }
            )
    return triggered


def get_logger(name: str = "agent_memory") -> logging.Logger:
    """Return a structured logger configured via AGENT_MEMORY_LOG_LEVEL."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.NullHandler()
        if os.environ.get("AGENT_MEMORY_LOG_JSON", "").lower() in ("1", "true", "yes"):
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(StructuredFormatter())
            logger.addHandler(stream_handler)
        else:
            logger.addHandler(handler)
        level_name = os.environ.get("AGENT_MEMORY_LOG_LEVEL", "WARNING").upper()
        logger.setLevel(getattr(logging, level_name, logging.WARNING))
    return logger
