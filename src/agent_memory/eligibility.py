"""One eligibility policy shared by retrieval, session injection and skills.

A record participates in active knowledge only when it is not archived, not
staged for explicit review (quarantine, provisional skill, pending patch) and
not superseded by a successor. Historical/as-of reads apply their own temporal
rules on top of this baseline.
"""

from __future__ import annotations

from agent_memory.models import MemoryRecord

__all__ = ["is_eligible"]


def is_eligible(record: MemoryRecord) -> bool:
    """Return True when ``record`` may influence active retrieval or injection."""
    if record.status in ("archived", "staged"):
        return False
    if record.superseded_by:
        return False
    return True
