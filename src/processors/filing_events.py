"""Which events an 8-K's item numbers stand for (SIGNAL-SCHEMA §12). Pure code, no model.

``earnings`` and ``guidance`` are not decided here: they depend on extracted facts.
"""

from __future__ import annotations

# In output order.
ITEM_EVENTS = {"1.01": "agreement", "2.01": "acquisition", "5.02": "exec_change"}

# Items under which a release may carry a standalone guidance update.
GUIDANCE_ITEMS = ("7.01", "8.01")

EARNINGS_ITEM = "2.02"


def _item_set(items: str) -> set[str]:
    """The stored comma-separated item string as a set."""
    return {item.strip() for item in items.split(",")}


def event_types(items: str) -> list[str]:
    """Events implied by the item numbers alone: one per mapped item, no duplicates."""
    present = _item_set(items)
    return [event for item, event in ITEM_EVENTS.items() if item in present]


def is_guidance_candidate(items: str) -> bool:
    """True for a 7.01 or 8.01 filing without 2.02 (2.02 stays on the earnings path)."""
    present = _item_set(items)
    return EARNINGS_ITEM not in present and not present.isdisjoint(GUIDANCE_ITEMS)
