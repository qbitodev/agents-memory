"""The behavioral cases every memory implementation is measured against.

The cases are implementation-neutral: they describe what a memory system owes
its caller, not how any particular project stores data. A case that needs an
operation a project does not have declares it in ``requires``; the runner then
reports the case as *unsupported* for that project instead of failing it.

Two groups exist:

*core cases*
    Every implementation under comparison is expected to satisfy them.
*optional cases*
    They depend on a capability the project may or may not have. A missing
    capability is a capability difference, never a lower quality score.

The case body receives the adapter directly — there is no global binding, so
the exact same body runs against every implementation.
"""

from __future__ import annotations

from collections.abc import Callable

from .protocol import MemoryAdapter

#: A case body raises ``AssertionError`` to fail; any other exception is
#: recorded as an error with its type name.
CaseBody = Callable[[MemoryAdapter], None]

#: The record used by the persistence case. The two-process worker uses the
#: same marker and content, so the in-process and the cross-process proof
#: exercise identical input.
PERSISTENCE_MARKER = "lemur"
PERSISTENCE_CONTENT = f"The {PERSISTENCE_MARKER} cache warms up during the nightly build."

#: The name of the case that proves durability.
PERSISTENCE_CASE = "records_survive_restart"


class Case:
    """One named behavioral requirement plus the capabilities it needs."""

    __slots__ = ("name", "description", "requires", "body", "group")

    def __init__(
        self,
        name: str,
        description: str,
        requires: tuple[str, ...],
        body: CaseBody,
        group: str = "core",
    ) -> None:
        self.name = name
        self.description = description
        self.requires = requires
        self.body = body
        self.group = group


def _contains(text: str, needle: str) -> bool:
    return needle.casefold() in text.casefold()


def _find(hits: list, needle: str):
    for hit in hits:
        if _contains(hit.text, needle) or _contains(hit.id, needle):
            return hit
    return None


def _add(adapter: MemoryAdapter, content: str, **kwargs: object) -> str:
    memory_id = adapter.add(content, **kwargs)  # type: ignore[arg-type]
    assert memory_id, "add() returned an empty identifier"
    return memory_id


def _is_documented_not_found(exc: BaseException) -> bool:
    """True when an exception is a documented "no such record" answer.

    A peer is allowed to signal an unknown identifier by raising its native
    not-found error instead of returning ``False``; anything else is a real
    failure.
    """
    if "notfound" in type(exc).__name__.lower().replace("_", ""):
        return True
    text = str(exc).lower()
    return "not found" in text or "no such" in text or "does not exist" in text


# ---------------------------------------------------------------------------
# Core cases
# ---------------------------------------------------------------------------


def case_added_record_is_retrievable(adapter: MemoryAdapter) -> None:
    """A stored record must be findable by a distinctive term in its text."""
    marker = "quokka"
    _add(adapter, f"The deployment runbook mentions a {marker} service in production.")
    hits = adapter.search(marker)
    assert hits, "search returned no hits for a term that was just stored"
    assert _find(hits, marker), (
        f"no hit contained the stored term {marker!r}: {[h.text for h in hits]}"
    )


def case_search_is_case_insensitive(adapter: MemoryAdapter) -> None:
    """Retrieval must not depend on the query's letter case."""
    marker = "axolotl"
    _add(adapter, f"The {marker} subsystem keeps its own rollout schedule.")
    hits = adapter.search(marker.upper())
    assert hits, "search returned no hits"
    assert _find(hits, marker), f"uppercase query missed the record: {[h.text for h in hits]}"


def case_relevant_outranks_unrelated(adapter: MemoryAdapter) -> None:
    """The record about the query must be ranked above records about other things.

    Only the *top* result is constrained: a shared result set may legitimately
    contain other, less relevant records — that is a ranking quality question
    measured by the retrieval benchmark, not a behavioural contract.
    """
    _add(adapter, "The billing service reconciles invoices nightly at 02:00 UTC.")
    _add(adapter, "The bakery sourdough starter is refreshed every Sunday morning.")
    _add(adapter, "The orange bicycle leans against the wooden fence downtown.")
    hits = adapter.search("billing service invoice reconciliation", limit=3)
    assert hits, "search returned no hits"
    assert _contains(hits[0].text, "billing"), (
        f"the matching record was not ranked first: {[h.text for h in hits]}"
    )


def case_limit_is_respected(adapter: MemoryAdapter) -> None:
    """``limit`` must bound the number of returned hits."""
    for index in range(6):
        _add(adapter, f"Deployment note {index} about the widget pipeline rollout.")
    hits = adapter.search("widget pipeline rollout", limit=2)
    assert len(hits) <= 2, f"limit=2 returned {len(hits)} hits"
    assert hits, "the store held six matching records but returned none"


def case_repeated_read_preserves_record(adapter: MemoryAdapter) -> None:
    """Reading twice must return the same record again.

    Access telemetry is a legitimate side effect of a read; the contract is
    that the record stays present and keeps its content.
    """
    marker = "telemetry"
    _add(adapter, f"The {marker} pipeline buffers events for at most 30 seconds.")
    first = adapter.search(marker)
    second = adapter.search(marker)
    assert first, "the record disappeared after a search"
    assert second, "the second search returned nothing"
    hit_first = _find(first, marker)
    hit_second = _find(second, marker)
    assert hit_first is not None and hit_second is not None, (
        f"the record was not returned by both reads: {[h.text for h in first]} / "
        f"{[h.text for h in second]}"
    )
    assert hit_first.id == hit_second.id, (
        f"the two reads returned different records: {hit_first.id!r} vs {hit_second.id!r}"
    )


def case_deleted_record_is_not_returned(adapter: MemoryAdapter) -> None:
    """A deleted record must leave the active result set."""
    marker = "platypus"
    memory_id = _add(adapter, f"The {marker} migration finished without incident.")
    adapter.delete(memory_id)
    hits = adapter.search(marker)
    assert not _find(hits, marker), f"deleted record still returned: {[h.text for h in hits]}"


def case_delete_unknown_id_is_harmless(adapter: MemoryAdapter) -> None:
    """Deleting an unknown identifier must not disturb existing records."""
    marker = "capybara"
    _add(adapter, f"The {marker} index rebuild runs on Sundays.")
    try:
        adapter.delete("does-not-exist-at-all")
    except Exception as exc:  # noqa: BLE001 - only a documented not-found is tolerated
        assert _is_documented_not_found(exc), (
            f"deleting an unknown id raised an undocumented error: {type(exc).__name__}: {exc}"
        )
    hits = adapter.search(marker)
    assert _find(hits, marker), "an unrelated delete removed a live record"


def case_updated_record_replaces_content(adapter: MemoryAdapter) -> None:
    """An applied update replaces the searchable content."""
    old_marker = "wombat"
    new_marker = "numbat"
    memory_id = _add(adapter, f"The {old_marker} lane handles overflow traffic.")
    assert adapter.update(memory_id, f"The {new_marker} lane handles overflow traffic."), (
        "update() reported the record was missing"
    )
    if adapter.pending_updates():
        approved = adapter.approve_updates()
        assert approved >= 1, "a staged update was pending but approval applied nothing"
    hits = adapter.search(new_marker)
    assert _find(hits, new_marker), f"updated content not searchable: {[h.text for h in hits]}"
    stale = adapter.search(old_marker)
    assert not _find(stale, old_marker), (
        f"stale content still searchable: {[h.text for h in stale]}"
    )


def case_records_survive_restart(adapter: MemoryAdapter) -> None:
    """Stored records must outlive the store they were written to."""
    _add(adapter, PERSISTENCE_CONTENT)
    adapter.restart()
    hits = adapter.search(PERSISTENCE_MARKER)
    assert _find(hits, PERSISTENCE_MARKER), f"record lost after restart: {[h.text for h in hits]}"


# ---------------------------------------------------------------------------
# Optional cases (capability differences, not quality differences)
# ---------------------------------------------------------------------------


def case_namespaces_are_isolated(adapter: MemoryAdapter) -> None:
    """Records in one namespace must not appear when searching another."""
    marker = "pangolin"
    adapter.add(f"The {marker} cache belongs to the alpha namespace.", namespace="alpha")
    adapter.add(f"The {marker} cache belongs to the beta namespace.", namespace="beta")
    hits = adapter.search(f"{marker} cache", namespace="alpha")
    assert hits, "no hits in the alpha namespace"
    assert all(_contains(h.text, "alpha") for h in hits), (
        f"beta records leaked into alpha results: {[h.text for h in hits]}"
    )


def case_metadata_filter_narrows_results(adapter: MemoryAdapter) -> None:
    """A metadata predicate must narrow the result set without widening it."""
    marker = "mongoose"
    adapter.add(f"The {marker} worker runs with priority high.", metadata={"priority": "high"})
    adapter.add(f"The {marker} worker runs with priority low.", metadata={"priority": "low"})
    hits = adapter.search(f"{marker} worker", metadata_filter={"priority": "high"})
    assert hits, "metadata filter removed every hit"
    assert all(_contains(h.text, "high") for h in hits), (
        f"metadata filter did not narrow results: {[h.text for h in hits]}"
    )


def case_duplicate_content_is_collapsed(adapter: MemoryAdapter) -> None:
    """Adding the same content twice must not produce two records."""
    marker = "dugong"
    content = f"The {marker} snapshot is regenerated on every release."
    adapter.add(content)
    adapter.add(content)
    hits = adapter.search(marker)
    matching = [h for h in hits if _contains(h.text, marker)]
    assert len(matching) == 1, f"duplicate content produced {len(matching)} records"


def case_reviewed_update_requires_approval(adapter: MemoryAdapter) -> None:
    """An edit to a trusted record waits for approval before it takes effect."""
    old_marker = "wombat"
    new_marker = "numbat"
    memory_id = _add(adapter, f"The {old_marker} lane handles overflow traffic.")
    assert adapter.update(memory_id, f"The {new_marker} lane handles overflow traffic."), (
        "update() reported the record was missing"
    )
    assert adapter.pending_updates() >= 1, "the edit was applied without a review step"

    before = adapter.search(new_marker)
    assert not _find(before, new_marker), (
        f"the pending edit was already searchable: {[h.text for h in before]}"
    )
    previous = adapter.search(old_marker)
    assert _find(previous, old_marker), (
        f"the previous content disappeared before approval: {[h.text for h in previous]}"
    )

    approved = adapter.approve_updates()
    assert approved >= 1, "approval reported that nothing was applied"

    after = adapter.search(new_marker)
    assert _find(after, new_marker), f"approved content not searchable: {[h.text for h in after]}"
    stale = adapter.search(old_marker)
    assert not _find(stale, old_marker), (
        f"stale content still searchable: {[h.text for h in stale]}"
    )


def case_secret_shaped_content_is_redacted(adapter: MemoryAdapter) -> None:
    """A secret-shaped value must not survive a store-and-search round trip."""
    secret = "sk-ant-api03-ZZZZfakeZZZZfakeZZZZfakeZZZZfakeZZZZ"
    adapter.add(f"The deploy script still hardcodes {secret} in the release job.")
    hits = adapter.search("deploy script hardcodes")
    assert hits, "search returned no hits"
    for hit in hits:
        assert secret not in hit.text, "a secret-shaped value was returned verbatim"


def case_record_is_readable_as_markdown(adapter: MemoryAdapter) -> None:
    """The canonical record must be readable as a human-inspectable Markdown file."""
    marker = "serval"
    memory_id = _add(adapter, f"The {marker} service exposes a read-only admin endpoint.")
    path = adapter.canonical_path(memory_id)
    assert path is not None, "no canonical Markdown file backs the record"
    assert path.exists(), f"the canonical path does not exist: {path}"
    text = path.read_text(encoding="utf-8")
    assert marker in text, f"canonical file does not contain the record text: {text[:200]!r}"


def case_compact_view_omits_full_body(adapter: MemoryAdapter) -> None:
    """A compact view must be smaller than the full view of the same record."""
    marker = "markhor"
    body = "\n".join(f"step {index}: rebuild the {marker} shard index" for index in range(40))
    _add(adapter, f"{marker} runbook\n{body}")
    compact = adapter.search(marker, limit=1, tier="compact")
    full = adapter.search(marker, limit=1, tier="full")
    assert compact and full, "search returned no hits"
    assert len(compact[0].text) < len(full[0].text), (
        "compact view was not strictly smaller than the full view"
    )
    assert marker in compact[0].text, "compact view lost the record identity"
    assert body.splitlines()[5] not in compact[0].text, "compact view still carried the full body"


#: The case registry. Order matters: it is the report order.
CASES: tuple[Case, ...] = (
    Case(
        "added_record_is_retrievable",
        "A stored record is findable by a term in its text.",
        ("add", "search"),
        case_added_record_is_retrievable,
    ),
    Case(
        "search_is_case_insensitive",
        "Retrieval ignores query letter case.",
        ("add", "search"),
        case_search_is_case_insensitive,
    ),
    Case(
        "relevant_outranks_unrelated",
        "The matching record outranks unrelated records.",
        ("add", "search"),
        case_relevant_outranks_unrelated,
    ),
    Case(
        "limit_is_respected",
        "The limit argument bounds the result count.",
        ("add", "search"),
        case_limit_is_respected,
    ),
    Case(
        "repeated_read_preserves_record",
        "Repeated reads return the same record again.",
        ("add", "search"),
        case_repeated_read_preserves_record,
    ),
    Case(
        "deleted_record_is_not_returned",
        "A deleted record leaves the active result set.",
        ("add", "search", "delete"),
        case_deleted_record_is_not_returned,
    ),
    Case(
        "delete_unknown_id_is_harmless",
        "Deleting an unknown identifier changes nothing.",
        ("add", "search", "delete"),
        case_delete_unknown_id_is_harmless,
    ),
    Case(
        "updated_record_replaces_content",
        "An applied update replaces the searchable content.",
        ("add", "search", "update"),
        case_updated_record_replaces_content,
    ),
    Case(
        "records_survive_restart",
        "Records survive a store restart.",
        ("add", "search", "persist"),
        case_records_survive_restart,
    ),
    Case(
        "namespaces_are_isolated",
        "Namespaces do not leak into each other.",
        ("add", "search", "namespace"),
        case_namespaces_are_isolated,
        group="optional",
    ),
    Case(
        "metadata_filter_narrows_results",
        "A metadata predicate narrows the result set.",
        ("add", "search", "metadata", "filter"),
        case_metadata_filter_narrows_results,
        group="optional",
    ),
    Case(
        "duplicate_content_is_collapsed",
        "Identical content does not create two records.",
        ("add", "search", "dedupe"),
        case_duplicate_content_is_collapsed,
        group="optional",
    ),
    Case(
        "reviewed_update_requires_approval",
        "An edit to a trusted record waits for approval before it takes effect.",
        ("add", "search", "update", "reviewed_update"),
        case_reviewed_update_requires_approval,
        group="optional",
    ),
    Case(
        "secret_shaped_content_is_redacted",
        "Secret-shaped values do not survive a round trip.",
        ("add", "search", "redaction"),
        case_secret_shaped_content_is_redacted,
        group="optional",
    ),
    Case(
        "record_is_readable_as_markdown",
        "The canonical record exists as a Markdown file.",
        ("add", "search", "markdown_source"),
        case_record_is_readable_as_markdown,
        group="optional",
    ),
    Case(
        "compact_view_omits_full_body",
        "A compact view is strictly smaller than the full view of the same record.",
        ("add", "search", "progressive_disclosure"),
        case_compact_view_omits_full_body,
        group="optional",
    ),
)


def case_names() -> list[str]:
    """Return every registered case name."""
    return [case.name for case in CASES]


def select_cases(names: list[str]) -> tuple[Case, ...]:
    """Return the cases matching ``names``.

    Raises ``KeyError`` for an unknown name so the CLI can reject the request
    instead of silently running a smaller suite.
    """
    wanted = set(names)
    known = {case.name for case in CASES}
    unknown = sorted(wanted - known)
    if unknown:
        raise KeyError(unknown)
    return tuple(case for case in CASES if case.name in wanted)
