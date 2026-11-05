"""Category namespace helpers.

Categories are authored labels, but a ``/`` in a label makes it a *path*:
``auth/oauth`` is the ``oauth`` node inside the ``auth`` subtree. The canonical
Markdown keeps exactly what the author typed; only the derived index expands a
path into its ancestor prefixes so a subtree lookup is one exact-match query
instead of a scan.

Nothing in this module touches SQLite or the filesystem. It is the shared
vocabulary for writing a category, deriving its index paths and deciding
whether one path is inside another's subtree.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

SEPARATOR = "/"

__all__ = [
    "SEPARATOR",
    "category_depth",
    "category_key",
    "category_paths",
    "normalize_categories",
    "normalize_category",
    "subtree_matches",
]


def normalize_category(value: Any) -> str:
    """Return one category as it should be stored in canonical frontmatter.

    Whitespace around the whole label and around each ``/``-separated segment
    is trimmed and internal runs of whitespace collapse to one space, so
    ``" Auth / OAuth "`` and ``"auth/oauth"`` describe the same node. Casing is
    *preserved*: the author's label is data, and rewriting it would change
    canonical bytes for no benefit. Case-insensitive comparison happens in
    :func:`category_key`.
    """
    if value is None:
        return ""
    text = " ".join(str(value).split())
    if not text:
        return ""
    segments = [segment.strip() for segment in text.split(SEPARATOR)]
    return SEPARATOR.join(segment for segment in segments if segment)


def normalize_categories(values: Iterable[Any] | None) -> list[str]:
    """Normalize, drop empties and de-duplicate a category list, order-preserving."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in values:
        category = normalize_category(raw)
        if not category:
            continue
        key = category_key(category)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(category)
    return ordered


def category_key(value: Any) -> str:
    """Return the comparison form of one category path (trimmed, lower-cased)."""
    return normalize_category(value).lower()


def category_depth(path: str) -> int:
    """Return how many segments a path has (``""`` is 0, ``"auth"`` is 1)."""
    return len([segment for segment in normalize_category(path).split(SEPARATOR) if segment])


def category_paths(values: Iterable[Any] | None) -> list[str]:
    """Return every index path a category list expands to, ancestors included.

    ``["auth/oauth", "billing"]`` becomes ``["auth", "auth/oauth", "billing"]``,
    so a lookup for the ``auth`` subtree is a single exact match on the
    materialized ancestor rather than a prefix scan. The result is sorted and
    de-duplicated, which makes an index rebuild deterministic for the same
    canonical input.
    """
    paths: set[str] = set()
    for raw in values or []:
        segments = [segment for segment in normalize_category(raw).split(SEPARATOR) if segment]
        for index in range(1, len(segments) + 1):
            paths.add(SEPARATOR.join(segments[:index]).lower())
    return sorted(paths)


def subtree_matches(category: Any, prefix: Any) -> bool:
    """Whether ``category`` is ``prefix`` itself or lives inside its subtree.

    Comparison is on the normalized lower-cased form, so ``Auth/OAuth`` is
    inside the ``auth`` subtree. An empty prefix matches nothing: "no scope"
    is expressed by omitting the argument, not by an empty string.
    """
    wanted = category_key(prefix)
    if not wanted:
        return False
    candidate = category_key(category)
    if not candidate:
        return False
    return candidate == wanted or candidate.startswith(f"{wanted}{SEPARATOR}")
