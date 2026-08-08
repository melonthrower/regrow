from __future__ import annotations

import pytest

from gui_rewalk.src.core.visual_traversal.runtime.autonomous_region_tools import (
    AutonomousRegionRegistry,
    AutonomousRegionState,
    REGION_REVIEW_PROMPT,
    REGION_REVIEW_SCHEMA,
    RegionProtocolError,
    StaleFrameError,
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


def test_region_reviewer_checks_partition_equivalence_and_agent_reason() -> None:
    assert "partition" in REGION_REVIEW_PROMPT
    assert "equivalence" in REGION_REVIEW_PROMPT
    assert "partition_issues" in REGION_REVIEW_PROMPT
    assert "全局或顶级导航" in REGION_REVIEW_PROMPT
    assert "不能仅因为它属于顶栏" in REGION_REVIEW_PROMPT
    assert "最小化、最大化/还原和关闭属于窗口管理" in REGION_REVIEW_PROMPT
    assert "是否遗漏具体入口仍交给" in REGION_REVIEW_PROMPT
    assert "被通知、弹窗或其他前景层完全遮住" in REGION_REVIEW_PROMPT
    assert "不能根据主 Agent" in REGION_REVIEW_PROMPT
    assert "单个按钮、图标或标签" in REGION_REVIEW_PROMPT
    assert "不能仅因未被登记就独立" in REGION_REVIEW_PROMPT
    assert "不逐按钮审核入口覆盖" in REGION_REVIEW_PROMPT
    assert "不要把入口级遗漏" in REGION_REVIEW_PROMPT
    assert "全局去重和入口身份复用" in REGION_REVIEW_PROMPT
    assert "不是页面中的矩形范围" in REGION_REVIEW_PROMPT
    assert "入口身份和已验证结果应用到当前 Region" in REGION_REVIEW_PROMPT
    assert "同一中心工作区、外层容器或空间槽位" in REGION_REVIEW_PROMPT
    assert "必须判 different" in REGION_REVIEW_PROMPT
    assert "必须越过外层容器比较内部功能组件" in REGION_REVIEW_PROMPT
    assert "外层布局槽位，不是足以合并 Region 的功能角色" in REGION_REVIEW_PROMPT
    assert "每条 same 的 reason 必须点名候选签名" in REGION_REVIEW_PROMPT
    assert "only the outer container or layout slot remains" in (
        REGION_REVIEW_SCHEMA["properties"]["equivalence_checks"]
        ["items"]["properties"]["verdict"]["description"]
    )
    assert "previous_review" in REGION_REVIEW_PROMPT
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
    state.observe_frame("frame-top")
    _update(
        state,
        "frame-top",
        complete=False,
        survey_memory=(
            "Started from Clock style; current open frontier continues down."),
    )

    state.observe_frame("frame-lower")
    assert state.snapshot()["current_bboxes"] == {}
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
