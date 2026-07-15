"""Offline contracts for the canonical visual-traversal prompt catalog."""

from __future__ import annotations

import re
from pathlib import Path

from gui_rewalk.src.core.visual_traversal import visual_perception
from gui_rewalk.src.core.visual_traversal.agents import effects, focus, interruption, review
from gui_rewalk.src.core.visual_traversal.prompts.grounding import (
    ANNOTATION_REVIEW_PROMPT,
    ANNOTATION_REVIEW_WITH_REGIONS_PROMPT,
    VLM_GROUNDING_PROMPT,
    VLM_NAMING_PROMPT,
)
from gui_rewalk.src.core.visual_traversal.prompts.navigation import (
    APP_FOCUS_PROMPT,
    CLICK_EFFECT_PROMPT,
    INTERRUPTION_DISMISS_PROMPT,
    PAGE_IDENTITY_PROMPT,
    STATEFUL_RISK_PROMPT,
    build_page_identity_prompt,
)


def test_consumers_use_catalog_objects() -> None:
    assert visual_perception.VLM_NAMING_PROMPT is VLM_NAMING_PROMPT
    assert visual_perception.VLM_GROUNDING_PROMPT is VLM_GROUNDING_PROMPT
    assert focus.APP_FOCUS_PROMPT is APP_FOCUS_PROMPT
    assert interruption.INTERRUPTION_DISMISS_PROMPT is INTERRUPTION_DISMISS_PROMPT
    assert review.ANNOTATION_REVIEW_PROMPT is ANNOTATION_REVIEW_PROMPT
    assert (
        review.ANNOTATION_REVIEW_WITH_REGIONS_PROMPT
        is ANNOTATION_REVIEW_WITH_REGIONS_PROMPT
    )
    assert effects.CLICK_EFFECT_PROMPT is CLICK_EFFECT_PROMPT
    assert effects.STATEFUL_RISK_PROMPT is STATEFUL_RISK_PROMPT


def test_page_identity_builder_preserves_base_and_context_contract() -> None:
    assert build_page_identity_prompt(None) is PAGE_IDENTITY_PROMPT
    prompt = build_page_identity_prompt(
        {"title": "网络", "functions": ["Wi-Fi", "VPN"]}
    )
    assert prompt.endswith(PAGE_IDENTITY_PROMPT)
    assert "页名/标题：网络" in prompt
    assert "功能指纹（可点功能项集合）：Wi-Fi、VPN" in prompt


def test_consumers_do_not_redeclare_prompt_constants() -> None:
    root = Path(__file__).resolve().parents[1]
    for relative in (
        "gui_rewalk/src/core/visual_traversal/agents/focus.py",
        "gui_rewalk/src/core/visual_traversal/agents/interruption.py",
        "gui_rewalk/src/core/visual_traversal/agents/review.py",
        "gui_rewalk/src/core/visual_traversal/agents/effects.py",
        "gui_rewalk/src/core/visual_traversal/visual_perception.py",
        "gui_rewalk/src/core/visual_traversal/visual_engine.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert not re.search(r"(?m)^\s*_[A-Z0-9_]*PROMPT\s*[+]?=", source)
