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
        "Opening or closing a foreground interface that provides its own functional entry points creates a different operable interface.",
        "Therefore, if one screenshot has an input-owning foreground container with actionable choices and the other does not, they cannot match even when the background is identical.",
        "Ignore temporary messages, dynamic content, time, data changes, extraction wording, and minor visual differences.",
        'Output JSON only: {"same":true,"reason":"short reason"} or {"same":false,"reason":"short reason"}',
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
        f"Current block observation: {json.dumps(current_observation, ensure_ascii=False, sort_keys=True)}",
        f"Registered candidates: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        "Choose exactly one candidate when the evidence supports the same reusable block identity. Otherwise choose NO_MATCH. Do not create a block name or id.",
        'Output JSON only: {"choice":"b0"} or {"choice":"NO_MATCH"}',
    ])


__all__ = [
    "build_candidate_block_identity_prompt",
    "build_page_name_disambiguation_prompt",
    "build_pair_page_identity_prompt",
]
