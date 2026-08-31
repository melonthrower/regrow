"""Derived Page/Region visibility and routing views."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .ledger import ExplorationLedger
    from .models import Transition


def refresh_transition_region_effects(
    ledger: "ExplorationLedger",
    transition: "Transition",
) -> bool:
    """Record canonical Region visibility changes for one settled edge."""
    source = ledger.states.get(transition.source_state_id)
    target = ledger.states.get(transition.target_state_id)
    if (source is None or target is None
            or not source.survey_complete or not target.survey_complete):
        return False
    source_regions = list(dict.fromkeys(
        item.region_id
        for item in ledger.state_occurrences(source.state_id)
    ))
    target_regions = list(dict.fromkeys(
        item.region_id
        for item in ledger.state_occurrences(target.state_id)
    ))
    source_set = set(source_regions)
    target_set = set(target_regions)
    reviewed = [
        item for item in transition.revealed_region_ids
        if item in target_set and item not in source_set
    ]
    transition.revealed_region_ids = list(dict.fromkeys([
        *reviewed,
        *(item for item in target_regions if item not in source_set),
    ]))
    transition.hidden_region_ids = [
        item for item in source_regions if item not in target_set
    ]
    return True


__all__ = ["refresh_transition_region_effects"]
