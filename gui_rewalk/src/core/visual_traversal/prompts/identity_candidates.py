"""Compact candidate-identity prompts with framework-owned stable ids."""

from __future__ import annotations

import json


def build_candidate_page_identity_prompt(
    *, current_page_name, candidates,
    has_candidate_atlas=False,
) -> str:
    """Ask for one prompt-local page candidate or an explicit abstention."""
    visual_context = (
        "Image 1 is the current live screenshot. Image 2 is an atlas of the "
        "registered candidate screenshots labelled p0, p1, and so on."
        if has_candidate_atlas else
        "Image 1 is the current live screenshot. Candidate screenshots are unavailable for this request."
    )
    return "\n".join([
        "Decide which candidate shows the same operable interface as the current screenshot.",
        visual_context,
        "Judge primarily from the overall layout, main functions, and navigation structure.",
        "Ignore temporary messages, dynamic content, time, data changes, and minor visual differences.",
        "Treat the interface as different only when its main operable surface has actually changed.",
        "Candidate choice values are temporary for this request and are not persistent ids.",
        f"Current page name: {json.dumps(current_page_name, ensure_ascii=False)}",
        f"Candidates: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        "Choose exactly one candidate, or choose NO_MATCH if none matches. Do not create a page name or id.",
        'Output JSON only: {"choice":"p0"} or {"choice":"NO_MATCH"}',
    ])


def build_candidate_block_identity_prompt(
    *, current_observation, candidates,
) -> str:
    """Ask for one prompt-local reusable block candidate or abstention."""
    return "\n".join([
        "You decide whether one current interface block matches a registered block identity.",
        "Image 1 is the complete live screenshot. Image 2 is the current block. Image 3 is an atlas of registered candidate blocks.",
        "A block identity is a reusable functional and visual organization unit. Compare its role in the interface, visual container and internal organization, main operable targets, and the relationships among those targets.",
        "Temporary text, concrete data, selection state, and small content-order changes do not by themselves create a new block identity.",
        "The same shared block may produce different destinations on different source pages. Destination history does not determine block identity; each source occurrence is verified separately.",
        "Candidate choice values are temporary for this request and are not persistent ids. The framework has already deduplicated candidates by stable identity.",
        f"Current block observation: {json.dumps(current_observation, ensure_ascii=False, sort_keys=True)}",
        f"Registered candidates: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        "Choose exactly one candidate when the evidence supports the same reusable block identity. Otherwise choose NO_MATCH. Do not create a block name or id.",
        'Output JSON only: {"choice":"b0"} or {"choice":"NO_MATCH"}',
    ])


__all__ = [
    "build_candidate_block_identity_prompt",
    "build_candidate_page_identity_prompt",
]
