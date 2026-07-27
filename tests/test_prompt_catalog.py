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
    INTERRUPTION_DISMISS_PROMPT,
    STATEFUL_RISK_PROMPT,
)
from gui_rewalk.src.core.visual_traversal.prompts.identity_candidates import (
    build_page_name_disambiguation_prompt,
    build_pair_page_identity_prompt,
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
    assert effects.STATEFUL_RISK_PROMPT is STATEFUL_RISK_PROMPT


def test_app_focus_kind_uses_only_the_structured_enum() -> None:
    assert focus.AppFocusGuard._normalize_kind("external_app", False) == (
        "external_app")
    assert focus.AppFocusGuard._normalize_kind("", False) == "unknown"
    assert focus.AppFocusGuard._normalize_kind(
        "browser permission desktop", False) == "unknown"
    assert focus.AppFocusGuard._normalize_kind("external_app", True) == "on_app"


def test_page_identity_prompts_expose_only_the_visual_judgment() -> None:
    prompts = (
        build_pair_page_identity_prompt(),
        build_page_name_disambiguation_prompt(
            "Clock", reserved_names=("Alarm", "Timer")
        ),
    )
    for prompt in prompts:
        lowered = prompt.lower()
        assert "output json only" in lowered
        for internal_term in (
            "page_id",
            "state_id",
            "variant_id",
            "persistent id",
            "framework-owned",
        ):
            assert internal_term not in lowered

    pair_prompt = prompts[0]
    assert "Image 1" in pair_prompt and "Image 2" in pair_prompt
    assert '"same":true' in pair_prompt and '"same":false' in pair_prompt
    assert "Different scroll positions of the same page" in pair_prompt
    assert "visible rows" in pair_prompt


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
