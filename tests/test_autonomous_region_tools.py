from __future__ import annotations

import pytest

from gui_rewalk.src.core.visual_traversal.prompts.interface_scope import (
    CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
)
from gui_rewalk.src.core.visual_traversal.runtime.autonomous_region_tools import (
    AutonomousRegionRegistry,
    AutonomousRegionState,
    REGION_REVIEW_PROMPT,
    REGION_REVIEW_SCHEMA,
    RegionProtocolError,
    StaleFrameError,
    _region_for_point,
)


def _update(
    state: AutonomousRegionState,
    frame_id: str,
    *,
    name: str = "Main",
    complete: bool,
    survey_memory: str = "",
) -> None:
    state.apply_agent_update([{
        "name": name,
        "summary": "Visible application content",
        "survey_memory": survey_memory,
        "bbox_1000": [0, 0, 1000, 1000],
        "coverage_complete": complete,
    }], frame_id=frame_id)


def test_region_reviewer_uses_shared_surface_and_stable_region_contract() -> None:
    normalized_prompt = " ".join(REGION_REVIEW_PROMPT.split())
    assert CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH in REGION_REVIEW_PROMPT
    assert "passive visual information" in REGION_REVIEW_PROMPT
    assert "也不能登记为 Region" in REGION_REVIEW_PROMPT
    assert "不得为了覆盖遮挡物而创建 Region" in REGION_REVIEW_PROMPT
    assert "短暂出现本身既不能证明、也不能否定 Region" in REGION_REVIEW_PROMPT
    assert "不能单独证明 Region 身份" in REGION_REVIEW_PROMPT
    assert "partition" in REGION_REVIEW_PROMPT
    assert "equivalence" in REGION_REVIEW_PROMPT
    assert "partition_issues" in REGION_REVIEW_PROMPT
    assert "全局去重和入口身份复用" in REGION_REVIEW_PROMPT
    assert "不是页面中的矩形范围" in REGION_REVIEW_PROMPT
    assert "只能要求改变 Region 集合" in REGION_REVIEW_PROMPT
    assert "必须留给 Entry Reviewer" in normalized_prompt
    assert "最小化、最大化/还原和关闭属于窗口管理" in REGION_REVIEW_PROMPT
    assert "入口身份和已验证结果应用到当前 Region" in REGION_REVIEW_PROMPT
    assert "必须判 different" in REGION_REVIEW_PROMPT
    assert "每条 same 的 reason 必须点名候选签名" in REGION_REVIEW_PROMPT
    assert "Dock/任务栏、IME、其他应用内容" in REGION_REVIEW_PROMPT
    assert "每一轮都从最新截图重新审核" in REGION_REVIEW_PROMPT
    assert "Region proposal 不包含矩形几何" in REGION_REVIEW_PROMPT
    assert "不要求主 Agent 补框或裁框" in REGION_REVIEW_PROMPT
    assert "only the outer container or layout slot remains" in (
        REGION_REVIEW_SCHEMA["properties"]["equivalence_checks"]
        ["items"]["properties"]["verdict"]["description"]
    )
    assert "review_conversation" in REGION_REVIEW_PROMPT
    assert "previous_review" not in REGION_REVIEW_PROMPT
    assert "最多进行三次 Reviewer 裁决" in REGION_REVIEW_PROMPT
    assert set(REGION_REVIEW_SCHEMA["required"]) == {
        "decision", "partition_issues", "equivalence_checks", "reason",
    }
    assert "missing_regions" not in REGION_REVIEW_SCHEMA["properties"]
    assert "coverage_complete" not in REGION_REVIEW_SCHEMA["properties"]
    assert "reason_consistent" not in REGION_REVIEW_SCHEMA["properties"]


def test_simple_region_can_finish_from_one_main_agent_update() -> None:
    state = AutonomousRegionState()
    state.observe_frame("frame-a")

    _update(state, "frame-a", complete=True)

    snapshot = state.snapshot()
    assert snapshot["coverage_complete"] is True
    assert snapshot["regions"][0]["acceptance_status"] == "complete"
    assert "scans" not in snapshot
    assert "pending" not in snapshot
    assert snapshot["schema"] == "gui_rewalk.autonomous_regions.v5"


def test_long_region_stays_incomplete_until_main_agent_explicitly_finishes() -> None:
    state = AutonomousRegionState()
    state.observe_frame("frame-top", "state-settings")
    _update(
        state,
        "frame-top",
        complete=False,
        survey_memory=(
            "Started from Clock style; current open frontier continues down."),
    )

    state.observe_frame("frame-lower", "state-settings")
    retained_bbox = state.snapshot()["current_bboxes"]["main"]
    assert retained_bbox["frame_id"] == "frame-lower"
    assert retained_bbox["bbox_1000"] == [0.0, 0.0, 1000.0, 1000.0]
    _update(
        state,
        "frame-lower",
        complete=False,
        survey_memory=(
            "Continuous downward observations now reach Privacy; continue down."),
    )
    assert state.snapshot()["coverage_complete"] is False

    _update(state, "frame-lower", complete=True)

    snapshot = state.snapshot()
    assert snapshot["coverage_complete"] is True
    assert "observations" not in snapshot["regions"][0]
    assert snapshot["regions"][0]["last_incomplete_frame_id"] == ""
    assert snapshot["regions"][0]["survey_memory"] == (
        "Continuous downward observations now reach Privacy; continue down.")


def test_region_update_requires_current_frame_and_explicit_coverage() -> None:
    state = AutonomousRegionState()
    state.observe_frame("frame-a")

    with pytest.raises(StaleFrameError, match="stale frame"):
        _update(state, "frame-b", complete=False)

    with pytest.raises(RegionProtocolError, match="coverage_complete"):
        state.apply_agent_update([{
            "name": "Main",
            "bbox_1000": [0, 0, 1000, 1000],
        }], frame_id="frame-a")


def test_restore_keeps_region_facts_but_drops_old_frame_geometry() -> None:
    state = AutonomousRegionState.from_snapshot({
        "regions": [{
            "name": "Main",
            "summary": "Saved facts",
            "survey_memory": "Reached About; no unresolved survey direction.",
            "coverage_complete": True,
        }],
        "current_bboxes": {
            "main": {"frame_id": "old", "bbox_1000": [0, 0, 1000, 1000]},
        },
    })

    snapshot = state.snapshot()
    assert snapshot["coverage_complete"] is True
    assert snapshot["current_bboxes"] == {}
    assert snapshot["regions"][0]["survey_memory"] == (
        "Reached About; no unresolved survey direction.")
    assert "scroll_survey_memory" not in snapshot
    assert "scroll_frontier_reviewed" not in snapshot


def test_new_incomplete_region_reopens_page_coverage_without_erasing_memory() -> None:
    state = AutonomousRegionState()
    state.observe_frame("frame-a")
    _update(
        state, "frame-a", complete=True,
        survey_memory="Main content was fully observed.",
    )

    _update(state, "frame-a", name="Footer", complete=False)

    snapshot = state.snapshot()
    assert snapshot["coverage_complete"] is False
    assert snapshot["regions"][0]["survey_memory"] == (
        "Main content was fully observed.")


def test_region_registry_merges_only_an_explicit_agent_reference() -> None:
    registry = AutonomousRegionRegistry()
    first_ref, merged = registry.bind(
        page_name="Today overview",
        region_name="Team inbox",
        summary="Questions awaiting review",
    )
    separate_ref, merged_second = registry.bind(
        page_name="Project workspace",
        region_name="Team inbox",
        summary="Same visible title but not yet judged",
    )

    assert first_ref != separate_ref
    assert merged == merged_second == ""

    reused_ref, merged_old = registry.bind(
        page_name="Project workspace",
        region_name="Team inbox",
        equivalent_to_region_ref=first_ref,
        reason="The visible content and function entries are the same.",
    )

    assert reused_ref == first_ref
    assert merged_old == separate_ref
    assert len(registry.snapshot()["groups"]) == 1
    assert registry.region_ref(
        "Project workspace", "Team inbox") == first_ref


def test_region_registry_snapshot_round_trip_keeps_natural_occurrences() -> None:
    registry = AutonomousRegionRegistry()
    region_ref, _ = registry.bind(
        page_name="Today overview", region_name="Team inbox")
    registry.bind(
        page_name="Project workspace",
        region_name="Team inbox",
        equivalent_to_region_ref=region_ref,
        reason="Agent-confirmed shared Region",
    )

    restored = AutonomousRegionRegistry.from_snapshot(registry.snapshot())

    assert restored.region_ref("Today overview", "Team inbox") == region_ref
    assert restored.region_ref(
        "Project workspace", "Team inbox") == region_ref


def test_region_registry_accumulates_exact_state_occurrences_through_merge(
) -> None:
    registry = AutonomousRegionRegistry()
    shared_ref, _ = registry.bind(
        page_name="World",
        region_name="Toolbar",
        state_id="state-empty",
    )
    registry.bind(
        page_name="World",
        region_name="Toolbar",
        state_id="state-populated",
    )
    separate_ref, _ = registry.bind(
        page_name="Dialog",
        region_name="Toolbar",
        state_id="state-dialog",
    )
    assert separate_ref != shared_ref
    registry.bind(
        page_name="Dialog",
        region_name="Toolbar",
        state_id="state-results",
        equivalent_to_region_ref=shared_ref,
    )

    snapshot = registry.snapshot()
    assert snapshot["schema"] == "gui_rewalk.autonomous_region_groups.v2"
    occurrences = snapshot["groups"][0]["occurrences"]
    by_page = {item["page_name"]: item["state_ids"] for item in occurrences}
    assert by_page == {
        "World": ["state-empty", "state-populated"],
        "Dialog": ["state-dialog", "state-results"],
    }

    restored = AutonomousRegionRegistry.from_snapshot(snapshot)
    assert restored.has_state_occurrence("World", "state-empty")
    assert restored.has_state_occurrence("World", "state-populated")
    assert restored.has_state_occurrence("Dialog", "state-results")


def test_region_bbox_is_bound_to_state_even_when_frame_hash_matches() -> None:
    state = AutonomousRegionState()
    state.observe_frame("same-frame", "state-a")
    state.apply_agent_update([{
        "name": "Toolbar",
        "summary": "Stable controls",
        "bbox_1000": [0, 0, 1000, 100],
        "coverage_complete": False,
    }], frame_id="same-frame")
    bbox = state.snapshot()["current_bboxes"]["toolbar"]
    assert bbox["state_id"] == "state-a"

    assert state.observe_frame("same-frame", "state-b") == {"changed": True}
    assert state.snapshot()["current_bboxes"] == {}


def test_region_bbox_survives_passive_pixel_changes_in_same_state() -> None:
    state = AutonomousRegionState()
    state.observe_frame("frame-before-passive-change", "state-search-dialog")
    state.apply_agent_update([{
        "name": "Search Results",
        "summary": "Search field and result surface",
        "bbox_1000": [300, 200, 700, 800],
        "coverage_complete": True,
    }], frame_id="frame-before-passive-change")

    assert state.observe_frame(
        "frame-after-passive-change", "state-search-dialog",
    ) == {"changed": True}

    bbox = state.snapshot()["current_bboxes"]["search results"]
    assert bbox["frame_id"] == "frame-after-passive-change"
    assert bbox["state_id"] == "state-search-dialog"
    assert _region_for_point(state, [500, 300]) == "Search Results"
