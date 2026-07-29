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
    build_region_correspondence_prompt,
    build_region_partition_mapping_prompt,
    build_page_name_disambiguation_prompt,
    build_pair_page_identity_prompt,
)
from gui_rewalk.src.core.visual_traversal.prompts.interface_scope import (
    CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
    REGION_PRESENTATION_DEFINITION_ZH,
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


def test_app_focus_uses_source_action_continuity_for_post_action_screen(
        monkeypatch) -> None:
    captured = {}

    def predict(_agent, role, prompt, images, _ledger, **_kwargs):
        captured.update(role=role, prompt=prompt, images=images)
        return '{"on_app":true,"kind":"on_app","reason":"direct destination"}', None

    monkeypatch.setattr(focus, "_img_arr", lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    guard = focus.AppFocusGuard(object(), "Mingle", cache=object())
    verdict = guard.on_app(b"after", context={
        "previous_screenshot": b"before",
        "source_interface": "Contacts",
        "activated_control": "Open Alex Chen",
        "control_purpose": "Open Alex Chen's conversation",
        "expected_immediate_effect": "Show the conversation view",
    })

    assert verdict is True
    assert captured["role"] == "app_focus"
    assert captured["images"] == [b"before", b"after"]
    assert "Source interface: Contacts" in captured["prompt"]
    assert "Activated control: Open Alex Chen" in captured["prompt"]
    assert "Open Alex Chen's conversation" in captured["prompt"]
    assert "Show the conversation view" in captured["prompt"]
    assert "category" not in captured["prompt"].casefold()
    assert "Visual resemblance" in captured["prompt"]
    assert "state_id" not in captured["prompt"]
    assert "page_id" not in captured["prompt"]


def test_page_identity_prompts_expose_only_the_visual_judgment() -> None:
    prompts = (
        build_pair_page_identity_prompt(),
        build_page_name_disambiguation_prompt(
            "Clock", reserved_names=("Alarm", "Timer")
        ),
    )
    for prompt in prompts:
        lowered = prompt.lower()
        assert "output json only" in lowered or "只输出 json" in lowered
        for internal_term in (
            "page_id",
            "state_id",
            "variant_id",
            "persistent id",
            "framework-owned",
        ):
            assert internal_term not in lowered

    pair_prompt = prompts[0]
    assert "图 1" in pair_prompt and "图 2" in pair_prompt
    assert all(value in pair_prompt for value in (
        "same_state", "same_page_variant", "different_page"))
    assert "滚动位置" in pair_prompt
    assert "持久的数据实例、功能区块或可操作结构" in pair_prompt


def test_interface_and_region_definitions_are_shared_across_prompts() -> None:
    from gui_rewalk.src.core.visual_traversal.prompts.block_inventory import (
        PAGE_MAP_PROMPT,
    )

    assert CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH not in PAGE_MAP_PROMPT
    assert "识别截图中当前承载用户下一步操作的界面范围" in PAGE_MAP_PROMPT
    assert "预计在同一界面状态下共同呈现" in PAGE_MAP_PROMPT

    prompts = (
        build_pair_page_identity_prompt(),
        build_region_correspondence_prompt("A", [], "B", []),
        build_region_partition_mapping_prompt("A", [], "B", []),
    )
    for prompt in prompts:
        assert CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH in prompt
    for prompt in prompts[1:]:
        assert REGION_PRESENTATION_DEFINITION_ZH in prompt
        assert "directly interactive" not in prompt.casefold()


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
