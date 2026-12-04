"""Composable filter AST for Agent Memory records.

A filter may be:

* ``None`` (matches everything);
* a JSON string (parsed first);
* a dict describing a logical combination:
  ``{"and": [f1, f2]}``, ``{"or": [...]}``, ``{"not": f}``
  (aliases ``$and``/``$or``/``$not``, ``all``/``any``/``none``);
* a dict mapping field names to conditions (implicit AND);
* a single condition dict ``{"field": ..., "op": ..., "value": ...}``;
* a list of filters (implicit AND).

Field conditions support equality shorthand and operator dicts::

    {"type": "semantic"}
    {"status": {"ne": "archived"}}
    {"categories": {"contains": "auth"}}
    {"metadata.env": "prod"}
    {"metadata": {"env": "prod", "team": "core"}}
    {"created_at": {"gte": "2026-01-01"}}

Supported operators: ``eq``/``==``/``$eq``, ``ne``/``!=``/``$ne``,
``in``/``$in``, ``nin``/``not_in``/``$nin``, ``contains``/``$contains``,
``gt``/``$gt``, ``gte``/``$gte``, ``lt``/``$lt``, ``lte``/``$lte``,
``exists``/``$exists``, ``startswith``, ``endswith``, ``regex``/``$regex``.
Range comparisons do not match missing or incomparable values.
"""

from __future__ import annotations

import json
import operator
import re
from typing import Any

_LOGICAL_KEYS = {"and", "or", "not", "$and", "$or", "$not", "all", "any", "none"}
_OPERATOR_ALIASES: dict[str, str] = {
    "eq": "eq",
    "==": "eq",
    "$eq": "eq",
    "ne": "ne",
    "!=": "ne",
    "$ne": "ne",
    "in": "in",
    "$in": "in",
    "nin": "nin",
    "not_in": "nin",
    "$nin": "nin",
    "contains": "contains",
    "$contains": "contains",
    "gt": "gt",
    "$gt": "gt",
    "gte": "gte",
    "$gte": "gte",
    "lt": "lt",
    "$lt": "lt",
    "lte": "lte",
    "$lte": "lte",
    "exists": "exists",
    "$exists": "exists",
    "startswith": "startswith",
    "endswith": "endswith",
    "regex": "regex",
    "$regex": "regex",
}
_RANGE_OPERATORS = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}


def parse_filter(value: Any) -> Any:
    """Parse a filter value, decoding JSON strings."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            if "=" in text:
                key, _, val = text.partition("=")
                return {key.strip(): val.strip()}
            raise ValueError(f"invalid filter: {text!r}") from None
    return value


def _field_value(record: Any, field: str) -> Any:
    field = str(field)
    if field.startswith("metadata."):
        key = field[len("metadata.") :]
        meta = getattr(record, "metadata", None) or {}
        return meta.get(key) if isinstance(meta, dict) else None
    if field.startswith("metadata:"):
        key = field[len("metadata:") :]
        meta = getattr(record, "metadata", None) or {}
        return meta.get(key) if isinstance(meta, dict) else None
    if field.startswith("metadata[") and field.endswith("]"):
        key = field[len("metadata[") : -1].strip("\"'")
        meta = getattr(record, "metadata", None) or {}
        return meta.get(key) if isinstance(meta, dict) else None
    if field == "metadata":
        return getattr(record, "metadata", None) or {}
    if field == "updated_at":
        value = getattr(record, "updated_at", None)
        if value is not None:
            return value
        return getattr(record, "created_at", None)
    if hasattr(record, field):
        return getattr(record, field)
    # Allow dotted metadata traversal for arbitrary fields.
    if "." in field:
        parts = field.split(".")
        cur: Any = record
        for part in parts:
            if isinstance(cur, dict):
                cur = cur.get(part)
            else:
                cur = getattr(cur, part, None)
            if cur is None:
                break
        return cur
    return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _apply_op(op: str, actual: Any, expected: Any, record: Any, field: str) -> bool:
    op = _OPERATOR_ALIASES.get(str(op).lower(), str(op).lower())
    if op == "eq":
        if isinstance(actual, list) and not isinstance(expected, list):
            return expected in actual
        if isinstance(expected, list) and not isinstance(actual, list):
            return actual in expected
        return bool(actual == expected)
    if op == "ne":
        return not _apply_op("eq", actual, expected, record, field)
    if op == "in":
        if isinstance(actual, list):
            return any(item in actual for item in _as_list(expected))
        return actual in _as_list(expected)
    if op == "nin":
        return not _apply_op("in", actual, expected, record, field)
    if op == "contains":
        if isinstance(actual, list):
            return any(
                (str(item).lower() in str(x).lower())
                if not isinstance(x, str)
                else (str(item).lower() in x.lower())
                for x in actual
                for item in _as_list(expected)
            ) or any(item in actual for item in _as_list(expected))
        if actual is None:
            return False
        text = str(actual)
        return any(str(item).lower() in text.lower() for item in _as_list(expected))
    compare = _RANGE_OPERATORS.get(op)
    if compare is not None:
        if actual is None or expected is None:
            return False
        try:
            result = compare(actual, expected)
        except TypeError:
            return False
        return bool(result)
    if op == "exists":
        truthy = (
            bool(expected)
            if not isinstance(expected, str)
            else expected.lower() in {"1", "true", "yes"}
        )
        return (actual is not None) == truthy
    if op == "startswith":
        return actual is not None and str(actual).startswith(str(expected))
    if op == "endswith":
        return actual is not None and str(actual).endswith(str(expected))
    if op == "regex":
        try:
            return actual is not None and re.search(str(expected), str(actual)) is not None
        except re.error:
            return False
    # Unknown operator: fall back to equality.
    return bool(actual == expected)


def _match_field_condition(record: Any, field: str, condition: Any) -> bool:
    actual = _field_value(record, field)
    if isinstance(condition, dict):
        # Logical filter applied in record context (rare): delegate.
        if _is_logical(condition):
            return matches(record, condition)
        # Operator dict.
        ops: list[str] = [str(k) for k in condition.keys() if str(k).lower() in _OPERATOR_ALIASES]
        if ops:
            return all(_apply_op(op, actual, condition[op], record, field) for op in ops)
        # Metadata equality shorthand: {"metadata": {"env": "prod"}}.
        if field == "metadata" and isinstance(actual, dict):
            return all(actual.get(k) == v for k, v in condition.items())
        # Nested metadata traversal shorthand handled by dotted field; otherwise equality.
        return bool(actual == condition)
    if isinstance(condition, list):
        # Shorthand: membership / any overlap.
        return _apply_op("in", actual, condition, record, field)
    # Scalar shorthand.
    if isinstance(actual, list):
        return condition in actual
    return bool(actual == condition)


def _is_logical(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and set(str(k).lower() for k in value.keys()).issubset(_LOGICAL_KEYS)
    )


def matches(record: Any, filters: Any) -> bool:
    """Return True when ``record`` satisfies ``filters``."""
    filters = parse_filter(filters)
    if filters is None:
        return True
    if isinstance(filters, list):
        return all(matches(record, f) for f in filters)
    if not isinstance(filters, dict):
        return True
    if not filters:
        return True

    # Logical combinators (may be mixed with sibling field conditions).
    lower_keys = {str(k).lower() for k in filters.keys()}
    logical_result: bool | None = None
    if lower_keys & _LOGICAL_KEYS:
        for key in ("and", "$and", "all"):
            if key in filters:
                logical_result = all(matches(record, f) for f in _as_list(filters[key]))
                break
        if logical_result is None:
            for key in ("or", "$or", "any"):
                if key in filters:
                    logical_result = any(matches(record, f) for f in _as_list(filters[key]))
                    break
        if logical_result is None:
            for key in ("not", "$not", "none"):
                if key in filters:
                    val = filters[key]
                    if isinstance(val, list):
                        logical_result = not any(matches(record, f) for f in val)
                    else:
                        logical_result = not matches(record, val)
                    break
    field_conditions = {k: v for k, v in filters.items() if str(k).lower() not in _LOGICAL_KEYS}
    field_result = True
    if field_conditions and not ("field" in filters or "$field" in filters):
        field_result = all(
            _match_field_condition(record, str(f), c) for f, c in field_conditions.items()
        )
    if logical_result is not None:
        if "field" in filters or "$field" in filters:
            return logical_result and _apply_op(
                str(filters.get("op", filters.get("$op", "eq"))),
                _field_value(record, str(filters.get("field", filters.get("$field")))),
                filters.get("value", filters.get("$value")),
                record,
                str(filters.get("field", filters.get("$field"))),
            )
        return logical_result and field_result

    # Single condition form.
    if "field" in filters or "$field" in filters:
        field = filters.get("field", filters.get("$field"))
        op = str(filters.get("op", filters.get("$op", "eq")))
        value = filters.get("value", filters.get("$value"))
        return _apply_op(op, _field_value(record, str(field)), value, record, str(field))

    # Implicit AND over field conditions.
    return all(_match_field_condition(record, str(field), cond) for field, cond in filters.items())
