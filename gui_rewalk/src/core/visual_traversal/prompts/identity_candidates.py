"""Compact visual comparison prompts."""

from __future__ import annotations

import json


def build_pair_page_identity_prompt() -> str:
    """Compare one registered page with one current full screenshot."""
    return "\n".join([
        "Decide whether two complete GUI screenshots show the same operable interface.",
        "Image 1 is the registered interface. Image 2 is the current live interface.",
        "First identify the frontmost interface that currently owns interaction. Judge that active interface, not an inactive host visible behind it.",
        "Apply that step independently to both screenshots before comparing them.",
        "Two screenshots match only when their active interfaces provide the same functional entry points in the same basic organization.",
        "Different scroll positions of the same page or independently scrolling container are the same operable interface even when each viewport reveals a different subset of its entries. Judge the persistent page/container organization, not equality of the currently visible rows. Apply this only when the difference can be explained by scrolling within that same container.",
        "Opening or closing a foreground interface that provides its own functional entry points creates a different operable interface.",
        "Therefore, if one screenshot has an input-owning foreground container with actionable choices and the other does not, they cannot match even when the background is identical.",
        "Ignore temporary messages, dynamic content, time, data changes, extraction wording, and minor visual differences.",
        'Output JSON only: {"same":true,"reason":"short reason"} or {"same":false,"reason":"short reason"}',
    ])


def build_page_candidate_selection_prompt(current_interface, candidates) -> str:
    """Select one plausible old interface from compact text descriptions."""
    return "\n".join([
        "Select the known interface that is most likely to be the same operable interface as the current observation.",
        "Use the frontmost interface that owns interaction and its functional entry points.",
        "Ignore temporary messages, dynamic content, time, data changes, and wording variation.",
        "Treat different viewport positions within the same scrolling page or container as the same interface; visible entry subsets need not be equal.",
        "This is only a shortlist for later visual verification. Choose NEW when none is plausibly the same interface.",
        f"Current observation: {json.dumps(dict(current_interface or {}), ensure_ascii=False)}",
        f"Known interfaces: {json.dumps(list(candidates or []), ensure_ascii=False)}",
        'Output JSON only: {"candidate":"C1","reason":"short reason"} or {"candidate":"NEW","reason":"short reason"}',
    ])


def build_page_name_disambiguation_prompt(
    shared_name: str, *, reserved_names=(),
) -> str:
    """Ask for distinct functional labels for two different interfaces."""
    reserved = [str(name) for name in reserved_names if str(name).strip()]
    return "\n".join([
        "The two complete GUI screenshots show different operable interfaces, but both were given the same insufficiently specific name.",
        "Name each screenshot by the frontmost interface that owns interaction and the function it exposes.",
        "Return two concise, reusable names that clearly distinguish the interfaces. Do not use changing data, time, or image numbers.",
        f"Previous shared name: {json.dumps(str(shared_name or ''), ensure_ascii=False)}",
        f"Already used names that must not be reused: {json.dumps(reserved, ensure_ascii=False)}",
        'Output JSON only: {"image1_name":"...","image2_name":"..."}',
    ])


def build_region_correspondence_prompt(
    interface_a: str, regions_a, interface_b: str, regions_b,
) -> str:
    """Compare the already recorded region tables of two interfaces."""
    return "\n".join([
        "Compare the regions contained in the two interfaces and decide which regions are the same region.",
        "A region here is a functional area that is directly interactive in that interface's current state: the user's next action can be applied directly to one of the region's own targets. Visible background areas that cannot currently receive direct interaction are not regions.",
        "Two regions are the same only when the functional area as a whole and the full directly contained target set correspond. Partial overlap in words or targets is not enough.",
        "Exact correspondence of the full target set is sufficient even when a region contains only one target.",
        f"Interface A: {json.dumps(str(interface_a or ''), ensure_ascii=False)}",
        f"Regions in interface A: {json.dumps(list(regions_a or []), ensure_ascii=False)}",
        f"Interface B: {json.dumps(str(interface_b or ''), ensure_ascii=False)}",
        f"Regions in interface B: {json.dumps(list(regions_b or []), ensure_ascii=False)}",
        "For every pair judged to be the same region, assign one request-local label such as S1. Unmatched regions keep their input labels.",
        "Return the same-region correspondences and the final region list for each interface. Every input region must occur exactly once in its interface's final list.",
        'Output JSON only: {"same_regions":[{"same_region":"S1","interface_a_region":"A1","interface_b_region":"B2"}],"interface_a_final_regions":["A2","S1"],"interface_b_final_regions":["B1","S1"]}',
    ])


__all__ = [
    "build_region_correspondence_prompt",
    "build_page_candidate_selection_prompt",
    "build_page_name_disambiguation_prompt",
    "build_pair_page_identity_prompt",
]
