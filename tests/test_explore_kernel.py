import io
import json

import pytest
from PIL import Image, ImageDraw

from gui_rewalk import run_visual_traversal

from gui_rewalk.src.core.explore.agent import (
    CodexExplorerAgent,
    QwenExplorerAgent,
    REGION_IDENTITY_PROMPT,
)
from gui_rewalk.src.core.explore.anchors import (
    capture_click_anchor,
    compare_action_effects,
    relocate_click_anchor,
    visible_change_ratio,
)
from gui_rewalk.src.core.explore.artifacts import ArtifactStore
from gui_rewalk.src.core.explore.bundle import (
    _build_graph,
    _entry_snapshot,
    _projected_region_names,
    _region_route_snapshot,
    _region_snapshot,
    compile_modular_bundle,
)
from gui_rewalk.src.core.explore.contracts import (
    ActionRequest,
    ElementReport,
    OperationReport,
    PageReport,
    RegionReport,
    parse_turn,
)
from gui_rewalk.src.core.explore.inventory import apply_page_report
from gui_rewalk.src.core.explore.ledger import ExplorationLedger
from gui_rewalk.src.core.explore.location import bind_screen
from gui_rewalk.src.core.explore.models import (
    ActionAttempt, CanonicalOperation, Element, Operation, Page, Region,
    PageState,
    RegionOccurrence,
    RegionVariant,
    Task,
    Transition,
)
from gui_rewalk.src.core.explore.prompts import MAIN_SYSTEM_PROMPT, RESPONSE_SCHEMA
from gui_rewalk.src.core.explore.region_routes import (
    page_region_refs,
    plan_region_route,
    region_relations,
    refresh_transition_region_effects,
)
from gui_rewalk.src.core.explore.regions import (
    merge_region_identity,
    neighboring_region_candidates,
    region_card_similarity,
    shortlist_region_candidate_occurrences,
)
from gui_rewalk.src.core.explore.resume import prepare_resume_region_rediscovery
from gui_rewalk.src.core.explore.runtime import (
    ExplorationRuntime,
    _build_explorer_agent,
    run as run_exploration,
)
from gui_rewalk.src.core.explore.scope import ScopeGuard
from gui_rewalk.src.core.explore.settlement import settle_completed_actions
from gui_rewalk.src.core.explore.status import (
    current_page_record,
    known_graph,
    pending_action_record,
    render_status_bar,
)
from gui_rewalk.src.core.explore.tasks import (
    TaskScheduler,
    directed_state_distances,
    logical_task_count,
)


def _png(color):
    stream = io.BytesIO()
    Image.new("RGB", (120, 80), color).save(stream, format="PNG")
    return stream.getvalue()


def _image_png(image):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _anchor_scene(*, x=90, duplicate=False):
    image = Image.new("RGB", (360, 240), "#e8e8e8")
    draw = ImageDraw.Draw(image)
    positions = [x, 260] if duplicate else [x]
    for left in positions:
        draw.rounded_rectangle(
            (left - 34, 86, left + 34, 154),
            radius=12,
            fill="#26364a",
            outline="#d87a2c",
            width=4,
        )
        draw.line((left - 17, 103, left + 18, 137), fill="white", width=5)
        draw.line((left + 18, 103, left - 17, 137), fill="#7cc9ff", width=3)
    return image


def test_click_anchor_relocates_uniquely_and_rejects_duplicates():
    source = _anchor_scene(x=90)
    source_point = [90 * 1000 / 359, 120 * 1000 / 239]
    captured = capture_click_anchor(_image_png(source), source_point)
    assert captured is not None

    relocated_scene = _anchor_scene(x=210)
    match = relocate_click_anchor(
        captured.png,
        captured.click_offset_px,
        _image_png(relocated_scene),
    )
    assert match is not None
    assert abs(match.point_px[0] - 210) <= 1
    assert abs(match.point_px[1] - 120) <= 1

    repeated = _anchor_scene(x=90, duplicate=True)
    assert relocate_click_anchor(
        captured.png,
        captured.click_offset_px,
        _image_png(repeated),
    ) is None
    assert capture_click_anchor(_png("white"), [500, 500]) is None


def _effect_frames(background, *, different=False):
    before = Image.new("RGB", (420, 280), background)
    draw = ImageDraw.Draw(before)
    draw.text((20, 20), "page-specific content", fill="#202020")
    after = before.copy()
    popup = ImageDraw.Draw(after)
    right = 375 if not different else 330
    popup.rounded_rectangle(
        (190, 55, right, 235), radius=10,
        fill="#26364a" if not different else "#8a3152",
        outline="white", width=3,
    )
    popup.line((215, 95, right - 20, 95), fill="#7cc9ff", width=4)
    popup.line((215, 145, right - 35, 145), fill="#d87a2c", width=4)
    popup.line((215, 195, right - 15, 195), fill="white", width=4)
    return _image_png(before), _image_png(after)


def test_action_effect_comparison_requires_same_visible_change():
    first_before, first_after = _effect_frames("#e8e8e8")
    second_before, second_after = _effect_frames("#d8e4ee")
    different_before, different_after = _effect_frames(
        "#e8e8e8", different=True)

    same = compare_action_effects(
        first_before, first_after, second_before, second_after)
    different = compare_action_effects(
        first_before, first_after, different_before, different_after)

    assert same.accepted is True
    assert same.score >= 0.94
    assert same.edge_score >= 0.80
    assert different.accepted is False


def test_artifact_store_continues_frame_numbers_without_overwrite(tmp_path):
    screenshots = tmp_path / "screenshots"
    screenshots.mkdir()
    (screenshots / "frame_00001.png").write_bytes(b"first")
    (screenshots / "frame_00003.png").write_bytes(b"third")

    store = ArtifactStore(str(tmp_path))
    saved = store.save_frame(b"fourth")

    assert saved == "screenshots/frame_00004.png"
    assert (screenshots / "frame_00001.png").read_bytes() == b"first"
    assert (screenshots / "frame_00003.png").read_bytes() == b"third"
    assert (screenshots / "frame_00004.png").read_bytes() == b"fourth"


def test_prepare_resume_preserves_pending_attempt_as_failed_gap():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    operation = ledger.operations[task.operation_id]
    operation.status = "active"
    task.attempt_count = 1
    ledger.attempts["a1"] = ActionAttempt(
        "a1", task.task_id, "s1", "execute",
        {"kind": "click", "purpose": "execute", "operation_ref": "o1"},
        "action_attempts/a1/before.png",
    )
    another = Task(
        "t-extra", "explore_operation", "active", "s1", "o-extra",
        created_seq=99)
    ledger.tasks[another.task_id] = another
    ledger.operations["o-extra"] = Operation(
        "o-extra", "r1", "click", "Extra", "active",
        source_occurrence_ids=["ro1"])

    prepare_resume_region_rediscovery(ledger)

    assert ledger.attempts["a1"].outcome == "uncertain"
    assert task.status == "failed"
    assert operation.status == "failed"
    assert another.status == "pending"
    assert ledger.operations["o-extra"].status == "pending"
    assert ledger.current_task_id == ""
    assert (ledger.current_page_id, ledger.current_state_id) == ("", "")
    assert any(
        item["kind"] == "resume_pending_attempt_abandoned"
        and item["payload"]["attempt_id"] == "a1"
        for item in ledger.events)


def test_prepare_resume_reopens_interrupted_auxiliary_task():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    operation = ledger.operations[task.operation_id]
    operation.status = "active"
    task.attempt_count = 1
    ledger.attempts["a1"] = ActionAttempt(
        "a1", task.task_id, "s1", "recover",
        {"kind": "click", "purpose": "recover", "operation_ref": ""},
        "action_attempts/a1/before.png",
    )

    prepare_resume_region_rediscovery(ledger)

    assert ledger.attempts["a1"].outcome == "uncertain"
    assert task.status == "pending"
    assert operation.status == "pending"
    assert ledger.current_task_id == ""


def test_prepare_resume_leaves_position_unbound_for_region_discovery():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)

    prepare_resume_region_rediscovery(ledger)

    assert (ledger.current_page_id, ledger.current_state_id) == ("", "")
    assert ledger.current_task_id == ""
    assert task.status == "pending"
    assert any(
        item["kind"] == "resume_region_rediscovery_required"
        for item in ledger.events)


def test_visible_change_ratio_distinguishes_local_noise_from_large_change():
    before = Image.new("RGB", (200, 200), "white")
    local = before.copy()
    ImageDraw.Draw(local).rectangle((80, 80, 99, 99), fill="black")
    large = before.copy()
    ImageDraw.Draw(large).rectangle((20, 30, 179, 169), fill="black")

    local_ratio = visible_change_ratio(
        _image_png(before), _image_png(local))
    large_ratio = visible_change_ratio(
        _image_png(before), _image_png(large))

    assert local_ratio is not None and local_ratio < 0.08
    assert large_ratio is not None and large_ratio > 0.50


def test_verified_operation_reuse_waits_for_both_visual_results(tmp_path):
    first_before, first_after = _effect_frames("#e8e8e8")
    second_before, second_after = _effect_frames("#d8e4ee")
    store = ArtifactStore(str(tmp_path))
    ledger = ExplorationLedger()
    ledger.regions["r1"] = Region(
        "r1", "全局应用栏", "跨页面复用的应用栏",
        ["o1", "o2"], ["ro1", "ro2"], ["rv1", "rv2"],
        ["co1", "co2"],
    )
    ledger.region_variants["rv1"] = RegionVariant(
        "rv1", "r1", ["ro1"], ["o1"])
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r1", ["ro2"], ["o2"])
    ledger.occurrences["ro1"] = RegionOccurrence(
        "ro1", "r1", "s-o1", "全局应用栏", "第一页", "rv1")
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r1", "s-o2", "全局应用栏", "第二页", "rv2")
    ledger.canonical_operations["co1"] = CanonicalOperation(
        "co1", "r1", "click", "更多选项", ["o1"])
    ledger.canonical_operations["co2"] = CanonicalOperation(
        "co2", "r1", "click", "更多选项", ["o2"])
    ledger.operations["o1"] = Operation(
        "o1", "r1", "click", "更多选项", "verified",
        source_occurrence_ids=["ro1"], variant_id="rv1",
        canonical_operation_id="co1",
    )
    ledger.operations["o2"] = Operation(
        "o2", "r1", "click", "更多选项", "verified",
        source_occurrence_ids=["ro2"],
        reuse_candidate_operation_id="o1",
        variant_id="rv2", canonical_operation_id="co2",
    )
    for attempt_id, operation_id, before, after in (
        ("a1", "o1", first_before, first_after),
        ("a2", "o2", second_before, second_after),
    ):
        before_ref = store.save_attempt_before(attempt_id, before)
        after_ref = store.save_attempt_after(attempt_id, after)
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id,
            "t-" + operation_id,
            "s-" + operation_id,
            "execute",
            {"kind": "click", "operation_ref": operation_id},
            before_ref,
            after_ref=after_ref,
            outcome="success",
            visible_result="弹出了相同的更多选项菜单。",
            target_state_id="target-" + operation_id,
        )
    ledger.save(tmp_path / "ledger.json")
    ledger = ExplorationLedger.load(tmp_path / "ledger.json")
    assert ledger.operations["o2"].reuse_candidate_operation_id == "o1"
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.artifacts = store

    runtime._reconcile_verified_operation_reuse("o2")

    assert list(runtime.ledger.operations) == ["o1", "o2"]
    assert list(runtime.ledger.canonical_operations) == ["co1"]
    assert runtime.ledger.operations["o1"].canonical_operation_id == "co1"
    assert runtime.ledger.operations["o2"].canonical_operation_id == "co1"
    assert any(
        item["kind"] == "verified_operations_reused"
        for item in runtime.ledger.events
    )


def _turn(
        *, screen, page_report=None, previous=None, action=None,
        current_task_result=None, finish=False):
    if page_report is not None:
        def parameterized(operation):
            return {
                "operation_ref": "",
                "parameter_status": "none",
                "parameter_summary": "无参数",
                **operation,
            }

        normalized_regions = []
        for region in page_report["regions"]:
            if "operations" not in region:
                normalized_regions.append({
                    **region,
                    "region_ref": region.get("region_ref", ""),
                    "elements": [{
                        **element,
                        "element_ref": element.get("element_ref", ""),
                        "operations": [
                            parameterized(operation)
                            for operation in element["operations"]
                        ],
                    } for element in region.get("elements", [])],
                    "region_operations": [
                        parameterized(operation)
                        for operation in region.get("region_operations", [])
                    ],
                })
                continue
            element_operations = []
            region_operations = []
            for operation in region["operations"]:
                operation = parameterized(operation)
                if operation["action"] == "scroll":
                    region_operations.append({
                        **operation,
                        "direction": operation.get("direction", "down"),
                    })
                else:
                    element_operations.append(operation)
            elements = ([{
                "element_ref": "",
                "name": region["name"] + "交互控件",
                "operations": element_operations,
            }] if len(element_operations) == 1 else [{
                "element_ref": "",
                "name": operation["target"],
                "operations": [operation],
            } for operation in element_operations])
            normalized_regions.append({
                "region_ref": region.get("region_ref", ""),
                "name": region["name"],
                "summary": region["summary"],
                "memory": region.get("memory", region["summary"]),
                "elements": elements,
                "region_operations": region_operations,
            })
        page_report = {**page_report, "regions": normalized_regions}
    return {
        "app_scope": "target_app",
        "strategy": "完成当前任务后再选择下一项。",
        "screen": screen,
        "previous_action": previous,
        "page_report": page_report,
        "action": action,
        "current_task_result": current_task_result,
        "finish": finish,
        "reason": "依据当前截图中的稳定功能组件和可见结果。",
    }


def _new_screen():
    return {
        "identity": "new_page",
        "page_ref": "",
        "page_name": "Stopwatch",
        "page_summary": "秒表功能页面",
        "state_ref": "",
        "state_name": "初始状态",
        "state_summary": "秒表尚未启动",
    }


def _known_screen():
    return {
        "identity": "known",
        "page_ref": "p1",
        "page_name": "Stopwatch",
        "page_summary": "秒表功能页面",
        "state_ref": "s1",
        "state_name": "初始状态",
        "state_summary": "秒表尚未启动",
    }


def _report(*, include_start=True):
    operations = []
    if include_start:
        operations.append({
            "action": "click",
            "target": "开始按钮",
            "handling": "explore",
            "reason": "会改变秒表状态并显露后续操作。",
        })
    return {
        "regions": [{
            "name": "秒表显示与控制",
            "summary": "显示计时并提供主要控制",
            "operations": operations,
        }],
        "survey_complete": True,
        "coverage_note": "当前页面无需滚动，全部稳定区块已清点。",
    }


def _survey_scroll_report(*, complete=False, known=False):
    return {
        "regions": [{
            "region_ref": "r1" if known else "",
            "name": "连续内容",
            "summary": "可上下滚动的内容区域",
            "memory": "截图中有连续内容和滚动条。",
            "elements": [],
            "region_operations": [{
                "operation_ref": f"co{index}" if known else "",
                "action": "scroll", "direction": direction,
                "target": "查看连续内容", "handling": "record",
                "reason": "最新截图存在滚动证据。",
                "parameter_status": "none", "parameter_summary": "无参数",
            } for index, direction in enumerate(("up", "down"), 1)],
        }],
        "survey_complete": complete,
        "coverage_note": "调查连续内容。",
    }


def test_operation_report_requires_parameter_confirmation_fields():
    raw = _turn(screen=_new_screen(), page_report=_report())
    operation = raw["page_report"]["regions"][0]["elements"][0]["operations"][0]
    operation.pop("parameter_status")
    operation.pop("parameter_summary")

    with pytest.raises(ValueError, match="parameter_status"):
        parse_turn(raw, has_pending_action=False)


def test_operation_report_requires_and_parses_stable_operation_ref():
    raw = _turn(screen=_new_screen(), page_report=_report())
    operation = raw["page_report"]["regions"][0]["elements"][0][
        "operations"][0]
    operation["operation_ref"] = "co7"

    parsed = parse_turn(raw, has_pending_action=False)
    assert parsed.page_report.regions[0].elements[0].operations[
        0].operation_ref == "co7"

    operation.pop("operation_ref")
    with pytest.raises(ValueError, match="operation_ref"):
        parse_turn(raw, has_pending_action=False)


def test_operation_report_parses_observed_parameter_summary():
    raw = _turn(screen=_new_screen(), page_report=_report())
    operation = raw["page_report"]["regions"][0]["elements"][0]["operations"][0]
    operation.update(
        parameter_status="observed",
        parameter_summary="可选 Digital、Analog；未逐项执行",
    )

    parsed = parse_turn(raw, has_pending_action=False)
    report = parsed.page_report.regions[0].elements[0].operations[0]

    assert report.parameter_status == "observed"
    assert report.parameter_summary == "可选 Digital、Analog；未逐项执行"


def test_incremental_element_can_bind_an_existing_region_operation():
    ledger = _seed_ledger()
    report = parse_turn(
        _turn(
            screen=_known_screen(),
            page_report={
                "regions": [{
                    "region_ref": "r1",
                    "name": "秒表显示与控制",
                    "summary": "显示计时并提供主要控制",
                    "memory": "当前又看见同一开始功能的本地入口。",
                    "elements": [{
                        "element_ref": "",
                        "name": "当前可见开始入口",
                        "operations": [{
                            "operation_ref": "co1",
                            "action": "click", "target": "开始当前秒表",
                            "handling": "explore", "reason": "绑定已有功能。",
                            "parameter_status": "none",
                            "parameter_summary": "无参数",
                        }],
                    }],
                    "region_operations": [],
                }],
                "survey_complete": True,
                "coverage_note": "补充当前可见入口。",
            },
        ),
        has_pending_action=False,
    ).page_report

    applied = apply_page_report(ledger, state_id="s1", report=report)

    assert applied.ok is True
    added = next(
        item for item in applied.ledger.operations.values()
        if item.operation_id != "o1")
    assert added.canonical_operation_id == "co1"
    assert applied.ledger.canonical_operations["co1"].operation_ids == [
        "o1", added.operation_id]
    assert len(applied.ledger.canonical_operations) == 1


def test_previous_action_parses_owner_bound_parameter_info():
    parsed = parse_turn(_turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "element_actions": [{
                "element_ref": "el1",
                "action": "click",
                "completed": True,
            }],
            "region_actions": [],
            "function_info": [],
            "parameter_info": {
                "status": "observed",
                "summary": "可选 Control volume、Snooze、Dismiss",
            },
            "reason": "选择器已经打开并显示完整值域。",
        },
    ), has_pending_action=True)

    assert parsed.previous_action.parameter_info.status == "observed"
    assert parsed.previous_action.parameter_info.summary == (
        "可选 Control volume、Snooze、Dismiss")


def _parameter_ledger(parameter_status, *, handling="record"):
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen(), page_report={
            "regions": [],
            "survey_complete": True,
            "coverage_note": "位置夹具。",
        }),
        has_pending_action=False,
    ).screen
    bound = bind_screen(
        ledger, screen, screenshot_ref="screenshots/parameter-source.png")
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "name": "参数设置",
            "summary": "包含一个参数化设置。",
            "memory": "当前值可见，完整值域待确认。",
            "elements": [{
                "name": "Volume buttons",
                "operations": [{
                    "action": "click",
                    "target": "选择音量按钮行为",
                    "handling": handling,
                    "reason": "打开选择器确认完整参数域。",
                    "parameter_status": parameter_status,
                    "parameter_summary": (
                        "完整值域尚未观察"
                        if parameter_status == "unknown" else "无参数"
                    ),
                }],
            }],
            "region_operations": [],
        }],
        "survey_complete": True,
        "coverage_note": "参数设置已登记。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report
    applied = apply_page_report(bound.ledger, state_id="s1", report=report)
    assert applied.ok
    return applied.ledger


def test_unknown_record_operation_remains_non_executable_parameter_gap():
    ledger = _parameter_ledger("unknown", handling="record")
    operation = next(iter(ledger.operations.values()))

    assert operation.status == "recorded"
    assert operation.parameter_status == "unknown"
    assert operation.parameter_evidence_refs == []
    assert ledger.operation_task(operation.operation_id) is None
    assert TaskScheduler.gaps(ledger) == [
        f"{operation.canonical_operation_id} parameter_unknown: "
        "完整值域尚未观察"
    ]


def test_unknown_explore_operation_is_pending_for_one_parameter_probe():
    ledger = _parameter_ledger("unknown", handling="explore")
    operation = next(iter(ledger.operations.values()))

    assert operation.status == "pending"
    assert ledger.operation_task(operation.operation_id).status == "pending"


def test_direct_none_confirmation_is_recorded_with_inventory_screenshot():
    ledger = _parameter_ledger("none", handling="record")
    operation = next(iter(ledger.operations.values()))

    assert operation.status == "recorded"
    assert operation.parameter_status == "none"
    assert operation.parameter_evidence_refs == [
        "screenshots/parameter-source.png"]
    assert ledger.operation_task(operation.operation_id) is None


def test_incremental_parameter_confirmation_uses_current_inventory_frame():
    ledger = _parameter_ledger("unknown", handling="record")
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "name": "参数设置",
            "summary": "包含一个参数化设置。",
            "memory": "已经观察完整参数域。",
            "elements": [{
                "name": "Volume buttons",
                "operations": [{
                    "action": "click",
                    "target": "选择音量按钮行为",
                    "handling": "record",
                    "reason": "参数已经从当前截图确认。",
                    "parameter_status": "observed",
                    "parameter_summary": "Control volume、Snooze、Dismiss",
                }],
            }],
            "region_operations": [],
        }],
        "survey_complete": True,
        "coverage_note": "参数设置已补充。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report

    applied = apply_page_report(
        ledger,
        state_id="s1",
        report=report,
        screenshot_ref="screenshots/current-inventory.png",
    )

    assert applied.ok
    operation = next(iter(applied.ledger.operations.values()))
    assert operation.parameter_status == "observed"
    assert operation.parameter_evidence_refs == [
        "screenshots/current-inventory.png"]


def test_inventory_returns_exact_parameter_conflict_for_agent_correction():
    ledger = _parameter_ledger("none", handling="record")
    operation = next(iter(ledger.operations.values()))
    element = ledger.elements[operation.element_id]
    region = ledger.regions[operation.region_id]
    operation_report = OperationReport(
        action=operation.action,
        target=operation.target,
        handling="record",
        reason="当前截图把可见值补充为参数。",
        parameter_status="observed",
        parameter_summary="当前值为 Control volume。",
        operation_ref=operation.canonical_operation_id,
    )
    element_report = ElementReport(
        name=element.name,
        element_ref=element.element_id,
        operations=(operation_report,),
    )
    region_report = RegionReport(
        name=region.name,
        summary=region.summary,
        memory=region.memory,
        region_ref=region.region_id,
        elements=(element_report,),
        region_operations=(),
    )
    report = PageReport(
        regions=(region_report,),
        survey_complete=True,
        coverage_note="补充当前可见参数。",
    )

    result = apply_page_report(ledger, state_id="s1", report=report)

    assert result.ok is False
    assert operation.operation_id in result.issue
    assert region.region_id in result.issue
    assert element.element_id in result.issue
    assert "saved none" in result.issue
    assert "reported observed" in result.issue


def _pending_parameter_attempt(ledger):
    operation = next(iter(ledger.operations.values()))
    task = ledger.operation_task(operation.operation_id)
    attempt = ActionAttempt(
        attempt_id="a1",
        task_id=task.task_id,
        source_state_id="s1",
        purpose="execute",
        action={
            "kind": "click",
            "owner_ref": operation.element_id,
            "operation_ref": operation.operation_id,
        },
        before_ref="action_attempts/a1/before.png",
        after_ref="action_attempts/a1/after.png",
    )
    ledger.attempts[attempt.attempt_id] = attempt
    return operation, attempt


def _owner_previous(parameter_info, *, function_info=None):
    return parse_turn(_turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "element_actions": [{
                "element_ref": "el1",
                "action": "click",
                "completed": True,
            }],
            "region_actions": [],
            "function_info": function_info or [],
            "parameter_info": parameter_info,
            "reason": "真实点击已打开参数选择器。",
        },
    ), has_pending_action=True).previous_action


def test_unknown_operation_rejects_settlement_without_parameter_info():
    ledger = _parameter_ledger("unknown", handling="explore")
    operation, attempt = _pending_parameter_attempt(ledger)

    with pytest.raises(ValueError, match="parameter confirmation"):
        settle_completed_actions(
            ledger, attempt, _owner_previous(None))

    assert operation.status == "pending"
    assert operation.parameter_status == "unknown"


def test_settlement_binds_observed_parameters_to_completed_owner():
    ledger = _parameter_ledger("unknown", handling="explore")
    operation, attempt = _pending_parameter_attempt(ledger)

    settlement = settle_completed_actions(
        ledger,
        attempt,
        _owner_previous({
            "status": "observed",
            "summary": "可选 Control volume、Snooze、Dismiss；未逐项执行",
        }),
    )

    assert settlement.operation_refs == (operation.operation_id,)
    assert operation.status == "verified"
    assert operation.parameter_status == "observed"
    assert operation.parameter_summary == (
        "可选 Control volume、Snooze、Dismiss；未逐项执行")
    assert operation.parameter_evidence_refs == [
        "action_attempts/a1/after.png"]


def test_conflicting_parameter_confirmation_is_rejected():
    ledger = _parameter_ledger("none", handling="explore")
    operation, attempt = _pending_parameter_attempt(ledger)
    region = next(iter(ledger.regions.values()))
    old_memory = region.memory

    with pytest.raises(ValueError, match="conflicts"):
        settle_completed_actions(
            ledger,
            attempt,
            _owner_previous({
                "status": "observed",
                "summary": "出现了一个参数列表",
            }, function_info=[{
                "region_ref": region.region_id,
                "memory": "不应在冲突结算中写入。",
            }]),
        )

    assert operation.parameter_status == "none"
    assert region.memory == old_memory


def test_v5_completion_reports_one_canonical_parameter_gap():
    ledger = _parameter_ledger("unknown")
    operation = next(iter(ledger.operations.values()))

    gaps = TaskScheduler.gaps(ledger)

    assert gaps == [
        f"{operation.canonical_operation_id} parameter_unknown: "
        "完整值域尚未观察"
    ]


def test_v5_completion_keeps_parameter_conflict_as_nonblocking_audit():
    ledger = _parameter_ledger("none")
    first = next(iter(ledger.operations.values()))
    identity = ledger.canonical_operations[first.canonical_operation_id]
    second = Operation(
        operation_id="o-conflict",
        region_id=first.region_id,
        action=first.action,
        target=first.target,
        status="verified",
        canonical_operation_id=identity.canonical_operation_id,
        parameter_status="observed",
        parameter_summary="可选 Control volume、Snooze、Dismiss",
        parameter_evidence_refs=["screenshots/selector.png"],
        source_occurrence_ids=list(first.source_occurrence_ids),
        variant_id=first.variant_id,
    )
    ledger.operations[second.operation_id] = second
    identity.operation_ids.append(second.operation_id)

    assert TaskScheduler.gaps(ledger) == []


def test_legacy_v4_load_does_not_retroactively_create_parameter_gap(tmp_path):
    ledger = _parameter_ledger("unknown")
    path = tmp_path / "legacy.json"
    payload = ledger.snapshot()
    payload["schema"] = "modular_exploration.v4"
    for operation in payload["operations"]:
        operation.pop("parameter_status", None)
        operation.pop("parameter_summary", None)
        operation.pop("parameter_evidence_refs", None)
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = ExplorationLedger.load(path)

    assert loaded.schema == "modular_exploration.v4"
    assert next(iter(loaded.operations.values())).parameter_status == "unknown"
    assert not any("parameter_unknown" in gap
                   for gap in TaskScheduler.gaps(loaded))


def test_parameter_confirmation_is_projected_to_canonical_entry():
    ledger = _parameter_ledger("unknown")
    operation = next(iter(ledger.operations.values()))
    operation.parameter_status = "observed"
    operation.parameter_summary = "可选 Control volume、Snooze、Dismiss"
    operation.parameter_evidence_refs = ["screenshots/selector.png"]

    entries, _ = _entry_snapshot(ledger, _projected_region_names(ledger))
    entry = entries["entries"][0]

    assert entry["parameter_status"] == "observed"
    assert entry["parameter_summaries"] == [
        "可选 Control volume、Snooze、Dismiss"]
    assert entry["parameter_evidence_refs"] == ["screenshots/selector.png"]
    assert entry["parameter_conflict"] is False


def test_conflicting_parameter_bindings_are_visible_in_bundle_projection():
    ledger = _parameter_ledger("none")
    first = next(iter(ledger.operations.values()))
    identity = ledger.canonical_operations[first.canonical_operation_id]
    second = Operation(
        operation_id="o-conflict",
        region_id=first.region_id,
        action=first.action,
        target=first.target,
        status="verified",
        canonical_operation_id=identity.canonical_operation_id,
        parameter_status="observed",
        parameter_summary="可选 Control volume、Snooze、Dismiss",
        parameter_evidence_refs=["screenshots/selector.png"],
        source_occurrence_ids=list(first.source_occurrence_ids),
        variant_id=first.variant_id,
    )
    ledger.operations[second.operation_id] = second
    identity.operation_ids.append(second.operation_id)

    entries, _ = _entry_snapshot(ledger, _projected_region_names(ledger))

    assert entries["entries"][0]["parameter_conflict"] is True


def test_parameter_status_is_visible_in_page_and_pending_cards():
    ledger = _parameter_ledger("unknown", handling="explore")
    operation, attempt = _pending_parameter_attempt(ledger)

    page_operation = current_page_record(ledger)["regions"][0][
        "elements"][0]["operations"][0]
    pending = pending_action_record(ledger, attempt.attempt_id)

    assert page_operation["parameter_status"] == "unknown"
    assert page_operation["parameter_summary"] == "完整值域尚未观察"
    assert pending["parameter_confirmation_required"] is True
    assert pending["parameter_status"] == "unknown"


def test_response_schema_requires_operation_and_pending_parameter_fields():
    page_report = RESPONSE_SCHEMA["properties"]["page_report"]["anyOf"][0]
    region = page_report["properties"]["regions"]["items"]
    element_operation = region["properties"]["elements"]["items"][
        "properties"]["operations"]["items"]
    region_operation = region["properties"]["region_operations"]["items"]
    previous = RESPONSE_SCHEMA["properties"]["previous_action"]["anyOf"][0]

    assert "parameter_status" in element_operation["required"]
    assert "parameter_summary" in element_operation["required"]
    assert "operation_ref" in element_operation["required"]
    assert "parameter_status" in region_operation["required"]
    assert "parameter_summary" in region_operation["required"]
    assert "operation_ref" in region_operation["required"]
    assert "parameter_info" in previous["required"]
    assert previous["properties"]["parameter_info"]["anyOf"][0][
        "properties"]["status"]["enum"] == ["none", "observed"]


def test_page_report_requires_region_and_element_refs():
    page_report = RESPONSE_SCHEMA["properties"]["page_report"]["anyOf"][0]
    region_schema = page_report["properties"]["regions"]["items"]
    element_schema = region_schema["properties"]["elements"]["items"]
    raw = _turn(screen=_new_screen(), page_report=_report())
    region = raw["page_report"]["regions"][0]
    element = region["elements"][0]

    assert "region_ref" in region_schema["required"]
    assert "element_ref" in element_schema["required"]
    region["region_ref"] = "r1"
    element["element_ref"] = "el1"
    parsed = parse_turn(raw, has_pending_action=False).page_report
    assert parsed.regions[0].region_ref == "r1"
    assert parsed.regions[0].elements[0].element_ref == "el1"

    region.pop("region_ref")
    with pytest.raises(ValueError, match="region_ref"):
        parse_turn(raw, has_pending_action=False)


def test_unknown_parameter_task_view_requires_one_confirmation_action():
    ledger = _parameter_ledger("unknown", handling="explore")
    operation = next(iter(ledger.operations.values()))
    task = ledger.operation_task(operation.operation_id)
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    view = runtime._task_view(task)

    assert view["parameter_status"] == "unknown"
    assert view["parameter_summary"] == "完整值域尚未观察"
    assert view["parameter_confirmation_required"] is True


def _seed_ledger():
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen(), page_report=_report()),
        has_pending_action=False,
    ).screen
    bound = bind_screen(ledger, screen, screenshot_ref="screenshots/first.png")
    assert bound.ok
    report = parse_turn(
        _turn(screen=_known_screen(), page_report=_report()),
        has_pending_action=False,
    ).page_report
    applied = apply_page_report(bound.ledger, state_id="s1", report=report)
    assert applied.ok
    assert applied.ledger.states["s1"].survey_complete is True
    return applied.ledger


def _directed_route_ledger():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page(
        page_id="p1", name="Test Page", summary="Directed route fixture",
        state_ids=["s1", "s2", "s3"],
    )
    for state_id in ("s1", "s2", "s3"):
        ledger.states[state_id] = PageState(
            state_id=state_id,
            page_id="p1",
            name=state_id,
            summary=f"State {state_id}",
            screenshot_ref=f"screenshots/{state_id}.png",
            survey_complete=True,
            inventory_passes=1,
        )
    ledger.transitions.extend([
        Transition(
            transition_id="e12", source_state_id="s1",
            target_state_id="s2", attempt_id="a12",
            action={"kind": "click", "target": "Next"},
            visible_result="Reached s2",
        ),
        Transition(
            transition_id="e23", source_state_id="s2",
            target_state_id="s3", attempt_id="a23",
            action={"kind": "click", "target": "Next"},
            visible_result="Reached s3",
        ),
    ])
    ledger.current_page_id = "p1"
    ledger.current_state_id = "s3"
    return ledger


def test_directed_state_distance_does_not_infer_reverse_reachability():
    ledger = _directed_route_ledger()

    assert directed_state_distances(
        ledger, "s1") == {"s1": 0, "s2": 1, "s3": 2}
    assert directed_state_distances(ledger, "s3") == {"s3": 0}

    states = {
        item["state_ref"]: item
        for item in known_graph(ledger)["states"]
    }
    assert states["s1"]["distance"] is None


def test_scheduler_returns_to_earlier_ancestor_frontier_before_deeper_work():
    ledger = _directed_route_ledger()
    ledger.pages["p1"].state_ids.extend(["s4", "s5"])
    for state_id in ("s4", "s5"):
        ledger.states[state_id] = PageState(
            state_id=state_id,
            page_id="p1",
            name=state_id,
            summary=f"State {state_id}",
            screenshot_ref=f"screenshots/{state_id}.png",
            survey_complete=True,
            inventory_passes=1,
        )
    ledger.transitions.extend([
        Transition(
            transition_id="e34", source_state_id="s3",
            target_state_id="s4", attempt_id="a34",
            action={"kind": "click", "target": "Next"},
            visible_result="Reached s4",
        ),
        Transition(
            transition_id="e45", source_state_id="s4",
            target_state_id="s5", attempt_id="a45",
            action={"kind": "click", "target": "Next"},
            visible_result="Reached s5",
        ),
    ])
    ledger.tasks["t-unreachable"] = Task(
        task_id="t-unreachable", kind="survey_page", status="pending",
        state_id="s1", created_seq=1,
    )
    ledger.tasks["t-reachable"] = Task(
        task_id="t-reachable", kind="survey_page", status="pending",
        state_id="s5", created_seq=2,
    )

    chosen = TaskScheduler().choose(ledger)

    assert chosen.task_id == "t-unreachable"


def test_scheduler_ignores_unrelated_unreachable_older_state():
    ledger = _directed_route_ledger()
    ledger.states["detached"] = PageState(
        state_id="detached", page_id="p1", name="detached",
        summary="与当前路径无连接", screenshot_ref="screenshots/detached.png",
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.extend(["detached", "s4"])
    ledger.states["s4"] = PageState(
        state_id="s4", page_id="p1", name="s4", summary="可达目标",
        screenshot_ref="screenshots/s4.png", survey_complete=True,
        inventory_passes=1,
    )
    ledger.transitions.append(Transition(
        transition_id="e34", source_state_id="s3", target_state_id="s4",
        attempt_id="a34", action={"kind": "click", "target": "Next"},
        visible_result="Reached s4",
    ))
    ledger.tasks["t-detached"] = Task(
        task_id="t-detached", kind="survey_page", status="pending",
        state_id="detached", created_seq=1,
    )
    ledger.tasks["t-reachable"] = Task(
        task_id="t-reachable", kind="survey_page", status="pending",
        state_id="s4", created_seq=2,
    )

    chosen = TaskScheduler().choose(ledger)

    assert chosen.task_id == "t-reachable"


def test_ledger_persists_thin_structure_and_rebuilds_runtime_indexes(tmp_path):
    ledger = _seed_ledger()
    ledger.canonical_operations["co1"].representative_goal = (
        "确认两个同类控件的交互关系")
    ledger.canonical_operations["co1"].representative_member_operation_ids = [
        "o1"]
    ledger.canonical_operations["co1"].representative_operation_ids = ["o1"]
    ledger.canonical_operations["co1"].representative_result = "same"
    before_region = _region_snapshot(
        ledger, _projected_region_names(ledger))
    before_entries, _ = _entry_snapshot(
        ledger, _projected_region_names(ledger))

    path = tmp_path / "exploration_ledger.json"
    ledger.save(path)
    saved = json.loads(path.read_text(encoding="utf-8"))

    assert saved["schema"] == "modular_exploration.v6"
    assert set(saved["region_variants"][0]) == {"variant_id", "region_id"}
    assert not ({
        "operation_ids", "occurrence_ids", "variant_ids",
        "canonical_operation_ids", "element_ids",
    } & set(saved["regions"][0]))
    assert "operation_ids" not in saved["canonical_operations"][0]
    assert "operation_ids" not in saved["elements"][0]

    restored = ExplorationLedger.load(path)

    assert restored.regions["r1"].variant_ids == ["rv1"]
    assert restored.regions["r1"].occurrence_ids == ["ro1"]
    assert restored.regions["r1"].element_ids == ["el1"]
    assert restored.regions["r1"].operation_ids == ["o1"]
    assert restored.regions["r1"].canonical_operation_ids == ["co1"]
    assert restored.region_variants["rv1"].occurrence_ids == ["ro1"]
    assert restored.region_variants["rv1"].element_ids == ["el1"]
    assert restored.region_variants["rv1"].operation_ids == ["o1"]
    assert restored.elements["el1"].operation_ids == ["o1"]
    assert restored.canonical_operations["co1"].operation_ids == ["o1"]
    assert restored.canonical_operations[
        "co1"].representative_operation_ids == ["o1"]
    assert restored.canonical_operations[
        "co1"].representative_member_operation_ids == ["o1"]
    assert restored.canonical_operations["co1"].representative_result == "same"
    assert _region_snapshot(
        restored, _projected_region_names(restored)) == before_region
    restored_entries, _ = _entry_snapshot(
        restored, _projected_region_names(restored))
    assert restored_entries == before_entries


def test_v3_load_ignores_legacy_reverse_indexes_and_rebuilds_them(tmp_path):
    ledger = _seed_ledger()
    saved = ledger.snapshot()
    saved["schema"] = "modular_exploration.v3"
    saved["regions"][0]["operation_ids"] = ["stale-operation"]
    saved["region_variants"][0]["occurrence_ids"] = ["stale-occurrence"]
    saved["canonical_operations"][0]["operation_ids"] = ["stale-operation"]
    saved["elements"][0]["operation_ids"] = ["stale-operation"]
    path = tmp_path / "legacy_v3_ledger.json"
    path.write_text(json.dumps(saved), encoding="utf-8")

    restored = ExplorationLedger.load(path)

    assert restored.regions["r1"].operation_ids == ["o1"]
    assert restored.region_variants["rv1"].occurrence_ids == ["ro1"]
    assert restored.canonical_operations["co1"].operation_ids == ["o1"]
    assert restored.elements["el1"].operation_ids == ["o1"]


def test_scheduler_prefers_new_current_region_at_same_distance():
    ledger = _seed_ledger()
    ledger.current_task_id = ""
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="菜单打开",
        summary="当前状态新显露一个菜单区块",
        screenshot_ref="screenshots/menu.png",
        region_occurrence_ids=["ro2", "ro3"],
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append("s2")
    ledger.current_state_id = "s2"
    ledger.occurrences["ro2"] = RegionOccurrence(
        occurrence_id="ro2", region_id="r1", state_id="s2",
        name="秒表显示与控制", summary="旧背景区块仍可见",
    )
    ledger.regions["r1"].occurrence_ids.append("ro2")
    ledger.operations["o1"].source_occurrence_ids.append("ro2")
    ledger.regions["r2"] = Region(
        region_id="r2", name="新显露菜单", summary="当前状态新增的前景区块",
        operation_ids=["o2"], occurrence_ids=["ro3"],
    )
    ledger.occurrences["ro3"] = RegionOccurrence(
        occurrence_id="ro3", region_id="r2", state_id="s2",
        name="新显露菜单", summary="当前状态新增的前景区块",
    )
    ledger.operations["o2"] = Operation(
        operation_id="o2", region_id="r2", action="click",
        target="菜单项", status="pending", source_occurrence_ids=["ro3"],
    )
    ledger.tasks["t3"] = Task(
        task_id="t3", kind="explore_operation", status="pending",
        state_id="s2", operation_id="o2", created_seq=99,
    )

    chosen = TaskScheduler().choose(ledger)

    assert chosen.operation_id == "o2"


def test_scheduler_suppresses_verified_canonical_sibling_without_result_reuse():
    ledger = _seed_ledger()
    known = ledger.operations["o1"]
    known.status = "verified"
    known.result = "搜索框显示 Beijing 结果。"
    ledger.operation_task("o1").status = "done"
    duplicate = Operation(
        operation_id="o2",
        region_id=known.region_id,
        action=known.action,
        target=known.target,
        status="pending",
        source_occurrence_ids=["ro1"],
        canonical_operation_id=known.canonical_operation_id,
        scope=known.scope,
        element_id=known.element_id,
    )
    ledger.operations["o2"] = duplicate
    ledger.canonical_operations[
        known.canonical_operation_id].operation_ids.append("o2")
    ledger.tasks["t-duplicate"] = Task(
        task_id="t-duplicate",
        kind="explore_operation",
        status="pending",
        state_id="s1",
        operation_id="o2",
        created_seq=99,
    )

    chosen = TaskScheduler().choose(ledger)

    assert chosen is None
    assert ledger.tasks["t-duplicate"].status == "done"
    assert duplicate.status == "recorded"
    assert duplicate.result == ""
    assert any(
        item["kind"] == "canonical_operation_task_suppressed"
        and item["payload"].get("operation_id") == "o2"
        and item["payload"].get("verified_operation_id") == "o1"
        for item in ledger.events
    )


def test_logical_tasks_group_same_canonical_operation_across_states():
    ledger = ExplorationLedger()
    ledger.regions["r1"] = Region(
        region_id="r1", name="应用导航", summary="跨状态共享导航")
    ledger.canonical_operations["co1"] = CanonicalOperation(
        canonical_operation_id="co1", region_id="r1", action="click",
        target="Stopwatch 页签", operation_ids=["o1", "o2"])
    ledger.operations["o1"] = Operation(
        operation_id="o1", region_id="r1", action="click",
        target="Stopwatch 页签", status="deferred",
        canonical_operation_id="co1",
        parameter_status="none", parameter_summary="无参数")
    ledger.operations["o2"] = Operation(
        operation_id="o2", region_id="r1", action="click",
        target="Stopwatch 页签", status="pending",
        canonical_operation_id="co1",
        parameter_status="none", parameter_summary="无参数")
    ledger.tasks["survey-s1"] = Task(
        task_id="survey-s1", kind="survey_page", status="done",
        state_id="s1", created_seq=1)
    ledger.tasks["t1"] = Task(
        task_id="t1", kind="explore_operation", status="deferred",
        state_id="s1", operation_id="o1", created_seq=2)
    ledger.tasks["t2"] = Task(
        task_id="t2", kind="explore_operation", status="pending",
        state_id="s2", operation_id="o2", created_seq=3)

    assert logical_task_count(ledger) == 2
    assert TaskScheduler.gaps(ledger) == [
        "co1 explore_operation bindings=o1,o2: pending"]


def test_verified_binding_closes_logical_gap_but_keeps_failed_evidence():
    ledger = ExplorationLedger()
    ledger.regions["r1"] = Region(
        region_id="r1", name="应用导航", summary="跨状态共享导航")
    ledger.canonical_operations["co1"] = CanonicalOperation(
        canonical_operation_id="co1", region_id="r1", action="click",
        target="Stopwatch 页签", operation_ids=["o1", "o2"])
    ledger.operations["o1"] = Operation(
        operation_id="o1", region_id="r1", action="click",
        target="Stopwatch 页签", status="failed",
        canonical_operation_id="co1", result="旧 Stage 执行失败",
        parameter_status="none", parameter_summary="无参数")
    ledger.operations["o2"] = Operation(
        operation_id="o2", region_id="r1", action="click",
        target="Stopwatch 页签", status="verified",
        canonical_operation_id="co1", result="另一 Stage 已验证",
        parameter_status="none", parameter_summary="无参数")
    ledger.tasks["t1"] = Task(
        task_id="t1", kind="explore_operation", status="failed",
        state_id="s1", operation_id="o1", reason="旧 Stage 执行失败",
        created_seq=1)

    assert TaskScheduler.gaps(ledger) == []
    assert ledger.tasks["t1"].status == "failed"
    assert ledger.operations["o1"].result == "旧 Stage 执行失败"


def test_deferred_bindings_remain_one_logical_gap_for_final_recheck():
    ledger = ExplorationLedger()
    ledger.regions["r1"] = Region(
        region_id="r1", name="应用导航", summary="跨状态共享导航")
    ledger.canonical_operations["co1"] = CanonicalOperation(
        canonical_operation_id="co1", region_id="r1", action="click",
        target="World 页签", operation_ids=["o1", "o2"])
    for index in (1, 2):
        operation_id = f"o{index}"
        task_id = f"t{index}"
        ledger.operations[operation_id] = Operation(
            operation_id=operation_id, region_id="r1", action="click",
            target="World 页签", status="deferred",
            canonical_operation_id="co1",
            parameter_status="none", parameter_summary="无参数")
        ledger.tasks[task_id] = Task(
            task_id=task_id, kind="explore_operation", status="deferred",
            state_id=f"s{index}", operation_id=operation_id,
            created_seq=index)

    assert TaskScheduler.gaps(ledger) == [
        "co1 explore_operation bindings=o1,o2: deferred"]
    assert TaskScheduler().choose(ledger).task_id == "t1"


def _opportunistic_world_route_runtime():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page(
        page_id="p1", name="世界时钟", summary="World 页面",
        state_ids=["s1"])
    ledger.pages["p4"] = Page(
        page_id="p4", name="计时器", summary="Timer 页面",
        state_ids=["s16"])
    ledger.states["s1"] = PageState(
        state_id="s1", page_id="p1", name="空世界时钟",
        summary="World 空状态", screenshot_ref="screenshots/world.png",
        survey_complete=True, inventory_passes=1)
    ledger.states["s16"] = PageState(
        state_id="s16", page_id="p4", name="两个计时器",
        summary="Timer 状态", screenshot_ref="screenshots/timer.png",
        survey_complete=True, inventory_passes=1)
    ledger.regions["r-nav"] = Region(
        region_id="r-nav", name="应用主导航栏", summary="共享顶部导航")
    ledger.regions["r-stopwatch"] = Region(
        region_id="r-stopwatch", name="秒表入口", summary="当前主任务")
    ledger.operations["o-world"] = Operation(
        operation_id="o-world", region_id="r-nav", action="click",
        target="World 页签", status="deferred",
        canonical_operation_id="co2")
    ledger.operations["o-stopwatch"] = Operation(
        operation_id="o-stopwatch", region_id="r-stopwatch", action="click",
        target="Stopwatch 页签", status="active",
        canonical_operation_id="co35")
    ledger.canonical_operations["co2"] = CanonicalOperation(
        canonical_operation_id="co2", region_id="r-nav", action="click",
        target="World 页签", operation_ids=["o-world"])
    ledger.canonical_operations["co35"] = CanonicalOperation(
        canonical_operation_id="co35", region_id="r-stopwatch",
        action="click", target="Stopwatch 页签",
        operation_ids=["o-stopwatch"])
    ledger.tasks["t-world"] = Task(
        task_id="t-world", kind="explore_operation", status="deferred",
        state_id="s16", operation_id="o-world",
        reason="点击 World 后进入世界时钟页面。", created_seq=1)
    ledger.tasks["t35"] = Task(
        task_id="t35", kind="explore_operation", status="active",
        state_id="s16", operation_id="o-stopwatch",
        reason="进入秒表页面。", attempt_count=1, created_seq=2)
    ledger.current_page_id = "p1"
    ledger.current_state_id = "s1"
    ledger.current_task_id = "t35"
    ledger.attempts["a21"] = ActionAttempt(
        attempt_id="a21", task_id="t35", source_state_id="s16",
        purpose="route", action={
            "kind": "click", "purpose": "route", "target": "World 页签",
            "point_1000": [375.0, 62.0], "text": "", "direction": "",
            "amount": 650, "operation_ref": "",
        }, before_ref="action_attempts/a21/before.png")

    class _Artifacts:
        @staticmethod
        def save_attempt_after(attempt_id, _screenshot):
            return f"action_attempts/{attempt_id}/after.png"

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.artifacts = _Artifacts()
    runtime.pending_attempt_id = "a21"
    runtime.pending_before = _png("white")
    runtime.state_identity_rechecks = set()
    runtime.app_name = "clocks"
    runtime.platform = "Linux"
    runtime.correction = ""
    runtime.last_context_task_id = None
    runtime.rejection_streak = 0
    runtime.rejection_task_id = ""
    return runtime


def test_context_uses_focus_instead_of_model_facing_opportunistic_tasks():
    runtime = _opportunistic_world_route_runtime()

    candidates = [{
        "canonical_operation_ref": "co2",
        "action": "click",
        "target": "World 页签",
    }]
    assert runtime._opportunistic_operation_candidates() == candidates
    context = runtime._context(runtime.ledger.tasks["t35"], "target")
    assert "可能顺路完成的任务" not in context
    assert context["探索焦点"]["goal"]


def test_route_attempt_can_satisfy_other_operation_without_settling_primary_task():
    runtime = _opportunistic_world_route_runtime()
    turn = parse_turn(
        _turn(
            screen={
                **_known_screen(), "page_ref": "p1", "page_name": "世界时钟",
                "state_ref": "s1", "state_name": "空世界时钟",
            },
            previous={
                "attempt_ref": "a21", "outcome": "success",
                "task_result": "completed",
                "visible_result": "点击 World 后进入世界时钟页面。",
                "reason": "前后图确认顶部 World 页签成功进入 p1。",
                "satisfied_operation_refs": ["co2"],
            },
        ),
        has_pending_action=True,
        pending_attempt_id="a21",
    )

    assert runtime._validate_opportunistic_satisfaction(
        turn.previous_action) == ""
    runtime._settle_pending(
        turn, screenshot=_png("blue"), frame_ref="screenshots/world.png")

    assert runtime.ledger.tasks["t35"].status == "active"
    assert runtime.ledger.tasks["t-world"].status == "done"
    assert runtime.ledger.operations["o-world"].status == "recorded"
    assert runtime.ledger.current_task_id == "t35"
    assert runtime.ledger.transitions[-1].attempt_id == "a21"
    assert any(
        item["kind"] == "canonical_operation_task_satisfied"
        and item["payload"]["canonical_operation_ref"] == "co2"
        and item["payload"]["attempt_ref"] == "a21"
        and item["payload"]["primary_task_ref"] == "t35"
        for item in runtime.ledger.events)


def test_opportunistic_satisfaction_rejects_unoffered_operation_ref():
    runtime = _opportunistic_world_route_runtime()
    report = parse_turn(
        _turn(
            screen={
                **_known_screen(), "page_ref": "p1", "page_name": "世界时钟",
                "state_ref": "s1", "state_name": "空世界时钟",
            },
            previous={
                "attempt_ref": "a21", "outcome": "success",
                "task_result": "completed",
                "visible_result": "点击 World 后进入世界时钟页面。",
                "reason": "不能借此完成无关任务。",
                "satisfied_operation_refs": ["co999"],
            },
        ),
        has_pending_action=True,
        pending_attempt_id="a21",
    ).previous_action

    issue = runtime._validate_opportunistic_satisfaction(report)

    assert "co999" in issue
    assert "候选" in issue
    assert runtime.ledger.tasks["t-world"].status == "deferred"


def test_codex_response_schema_omits_unsupported_unique_items_keyword():
    completed_actions = RESPONSE_SCHEMA["properties"]["previous_action"][
        "anyOf"][0]["properties"]["element_actions"]

    assert "uniqueItems" not in completed_actions


def test_previous_action_rejects_duplicate_satisfied_operation_refs():
    with pytest.raises(ValueError, match="contains duplicates"):
        parse_turn(
            _turn(
                screen=_known_screen(),
                previous={
                    "attempt_ref": "a21",
                    "outcome": "success",
                    "task_result": "completed",
                    "visible_result": "同一候选被重复列出。",
                    "reason": "重复引用不能通过确定性合同。",
                    "satisfied_operation_refs": ["co2", "co2"],
                },
            ),
            has_pending_action=True,
            pending_attempt_id="a21",
        )


@pytest.mark.parametrize(
    ("outcome", "corrected_target", "expected_issue"),
    [
        ("no_effect", "", "outcome=success"),
        ("success", "World 导航按钮", "更正了实际 target"),
    ],
)
def test_opportunistic_satisfaction_requires_successful_uncorrected_action(
    outcome,
    corrected_target,
    expected_issue,
):
    runtime = _opportunistic_world_route_runtime()
    report = parse_turn(
        _turn(
            screen={
                **_known_screen(), "page_ref": "p1", "page_name": "世界时钟",
                "state_ref": "s1", "state_name": "空世界时钟",
            },
            previous={
                "attempt_ref": "a21", "outcome": outcome,
                "task_result": "retry",
                "visible_result": "检查本次 World 导航结果。",
                "corrected_target": corrected_target,
                "reason": "只有成功且目标未更正的动作才能顺路记功。",
                "satisfied_operation_refs": ["co2"],
            },
        ),
        has_pending_action=True,
        pending_attempt_id="a21",
    ).previous_action

    assert expected_issue in runtime._validate_opportunistic_satisfaction(report)


def test_region_candidates_include_earlier_regions_from_same_page():
    ledger = _seed_ledger()
    for state_id, region_id, occurrence_id, name in [
        ("s2", "r2", "ro2", "中间状态区块"),
        ("s3", "r3", "ro3", "当前状态区块"),
    ]:
        ledger.states[state_id] = PageState(
            state_id=state_id,
            page_id="p1",
            name=state_id,
            summary=name,
            screenshot_ref=f"screenshots/{state_id}.png",
            region_occurrence_ids=[occurrence_id],
            survey_complete=True,
            inventory_passes=1,
        )
        ledger.pages["p1"].state_ids.append(state_id)
        ledger.regions[region_id] = Region(
            region_id=region_id,
            name=name,
            summary=name,
            occurrence_ids=[occurrence_id],
        )
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id=occurrence_id,
            region_id=region_id,
            state_id=state_id,
            name=name,
            summary=name,
        )
    ledger.transitions.append(Transition(
        transition_id="e1",
        source_state_id="s2",
        target_state_id="s3",
        action={"kind": "click", "target": "进入当前状态"},
        attempt_id="a1",
        visible_result="当前状态已显示。",
    ))
    ledger.pages["p2"] = Page(
        page_id="p2", name="另一页面", summary="包含跨页共享候选",
        state_ids=["s4"],
    )
    ledger.states["s4"] = PageState(
        state_id="s4", page_id="p2", name="另一状态",
        summary="跨页候选状态", screenshot_ref="screenshots/s4.png",
        region_occurrence_ids=["ro4"], survey_complete=True,
        inventory_passes=1,
    )
    ledger.regions["r4"] = Region(
        region_id="r4", name="跨页共享区块", summary="较远的规范区块",
        occurrence_ids=["ro4"],
    )
    ledger.occurrences["ro4"] = RegionOccurrence(
        occurrence_id="ro4", region_id="r4", state_id="s4",
        name="跨页共享区块", summary="较远的规范区块",
    )

    assert neighboring_region_candidates(ledger, "s3") == ["r2", "r1", "r4"]


def test_region_text_shortlist_prefers_neighbor_and_filters_unmatched_catalog():
    ledger = _seed_ledger()
    ledger.states["s2"] = PageState(
        "s2", "p1", "邻居状态", "显示共享导航",
        "screenshots/s2.png", ["ro2", "ro5"], True, 1)
    ledger.pages["p1"].state_ids.append("s2")
    ledger.regions["r2"] = Region(
        "r2", "全局导航", "切换主要页面", occurrence_ids=["ro2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r2", "s2", "全局导航", "切换主要页面")
    ledger.regions["r5"] = Region(
        "r5", "邻居辅助区块", "同一候选截图中的完整目录",
        occurrence_ids=["ro5"])
    ledger.occurrences["ro5"] = RegionOccurrence(
        "ro5", "r5", "s2", "邻居辅助区块", "候选页辅助内容")
    ledger.states["s3"] = PageState(
        "s3", "p1", "当前状态", "再次显示共享导航",
        "screenshots/s3.png", ["ro3"], True, 1)
    ledger.pages["p1"].state_ids.append("s3")
    ledger.regions["r3"] = Region(
        "r3", "全局导航", "切换主要页面", occurrence_ids=["ro3"])
    ledger.occurrences["ro3"] = RegionOccurrence(
        "ro3", "r3", "s3", "全局导航", "切换主要页面")
    ledger.pages["p2"] = Page("p2", "远端页", "远端候选", ["s4"])
    ledger.states["s4"] = PageState(
        "s4", "p2", "远端状态", "同名导航",
        "screenshots/s4.png", ["ro4"], True, 1)
    ledger.regions["r4"] = Region(
        "r4", "全局导航", "切换主要页面", occurrence_ids=["ro4"])
    ledger.occurrences["ro4"] = RegionOccurrence(
        "ro4", "r4", "s4", "全局导航", "切换主要页面")
    ledger.transitions.append(Transition(
        "e1", "s2", "s3", "a1", {"kind": "click"}, "进入当前状态"))

    shortlisted = shortlist_region_candidate_occurrences(
        ledger,
        state_id="s3",
        current_region_ids=["r3"],
        max_candidate_states=1,
    )

    assert shortlisted == [("r2", "ro2")]


def test_region_shortlist_prefers_same_page_variant_of_shared_region():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page("p1", "World", "世界时钟", ["s1"])
    ledger.pages["p2"] = Page(
        "p2", "Alarms", "闹钟", ["s2", "s3"])
    for state_id, page_id, occurrence_id, region_id, variant_id in (
        ("s1", "p1", "ro1", "r1", "rv1"),
        ("s2", "p2", "ro2", "r1", "rv2"),
        ("s3", "p2", "ro3", "r2", "rv3"),
    ):
        ledger.states[state_id] = PageState(
            state_id, page_id, state_id, "显示应用工具栏",
            f"screenshots/{state_id}.png", [occurrence_id], True, 1)
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id,
            "应用工具栏", "提供应用菜单", variant_id)
        operation_id = "o" + state_id[1:]
        ledger.region_variants[variant_id] = RegionVariant(
            variant_id, region_id, [occurrence_id], [operation_id])
        ledger.operations[operation_id] = Operation(
            operation_id, region_id, "click", "应用菜单按钮", "pending",
            source_occurrence_ids=[occurrence_id], variant_id=variant_id)
    ledger.regions["r1"] = Region(
        "r1", "应用工具栏", "提供应用菜单",
        operation_ids=["o1", "o2"], occurrence_ids=["ro1", "ro2"],
        variant_ids=["rv1", "rv2"])
    ledger.regions["r2"] = Region(
        "r2", "应用工具栏", "提供应用菜单",
        operation_ids=["o3"], occurrence_ids=["ro3"],
        variant_ids=["rv3"])

    shortlisted = shortlist_region_candidate_occurrences(
        ledger,
        state_id="s3",
        current_region_ids=["r2"],
        max_candidate_states=2,
    )
    resume_shortlisted = shortlist_region_candidate_occurrences(
        ledger,
        state_id="s3",
        current_region_ids=["r2"],
        max_candidate_states=1,
        prefer_same_page=False,
    )

    assert shortlisted == [("r1", "ro2")]
    assert resume_shortlisted == [("r1", "ro1")]


def test_region_shortlist_does_not_offer_generic_main_with_different_actions():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page("p1", "Workspace", "工作区", ["s1", "s2"])
    for state_id, region_id, occurrence_id, target in (
        ("s1", "r1", "ro1", "Open records"),
        ("s2", "r2", "ro2", "Open analytics"),
    ):
        ledger.states[state_id] = PageState(
            state_id, "p1", state_id, "主内容状态",
            f"screenshots/{state_id}.png", [occurrence_id], True, 1)
        ledger.regions[region_id] = Region(
            region_id, "Main Content Area", "主要内容区",
            operation_ids=["o" + state_id[1:]],
            occurrence_ids=[occurrence_id])
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id,
            "Main Content Area", "主要内容区")
        ledger.operations["o" + state_id[1:]] = Operation(
            "o" + state_id[1:], region_id, "click", target, "pending",
            source_occurrence_ids=[occurrence_id])
    ledger.transitions.append(Transition(
        "e1", "s1", "s2", "a1", {"kind": "click"}, "进入分析页"))

    assert shortlist_region_candidate_occurrences(
        ledger, state_id="s2", current_region_ids=["r2"]) == []


def test_region_shortlist_does_not_filter_candidates_by_operation_word():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page("p1", "Workspace", "工作区", ["s1", "s2"])
    for state_id, region_id, occurrence_id in (
        ("s1", "r1", "ro1"),
        ("s2", "r2", "ro2"),
    ):
        operation_id = "o" + state_id[1:]
        ledger.states[state_id] = PageState(
            state_id, "p1", state_id, "主内容状态",
            f"screenshots/{state_id}.png", [occurrence_id], True, 1)
        ledger.regions[region_id] = Region(
            region_id, "Main Content Area", "主内容区",
            operation_ids=[operation_id], occurrence_ids=[occurrence_id])
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id,
            "Main Content Area", "主内容区")
        ledger.operations[operation_id] = Operation(
            operation_id, region_id, "click", "Add", "pending",
            source_occurrence_ids=[occurrence_id])

    assert shortlist_region_candidate_occurrences(
        ledger, state_id="s2", current_region_ids=["r2"]
    ) == [("r1", "ro1")]


def test_confirmed_region_does_not_infer_unreviewed_operation_identity():
    ledger = ExplorationLedger()
    ledger.regions["r1"] = Region(
        "r1", "Workspace Navigation", "共享导航",
        operation_ids=["o1", "o3"], occurrence_ids=["ro1"])
    ledger.regions["r2"] = Region(
        "r2", "Workspace Navigation", "共享导航",
        operation_ids=["o2", "o4"], occurrence_ids=["ro2"])
    ledger.occurrences["ro1"] = RegionOccurrence(
        "ro1", "r1", "s1", "Workspace Navigation", "共享导航")
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r2", "s2", "Workspace Navigation", "共享导航")
    for operation_id, region_id, target, canonical_id in (
        ("o1", "r1", "Home", "co1"),
        ("o2", "r2", "Home", "co2"),
        ("o3", "r1", "Add", "co3"),
        ("o4", "r2", "Add", "co4"),
    ):
        occurrence_id = "ro1" if region_id == "r1" else "ro2"
        ledger.operations[operation_id] = Operation(
            operation_id, region_id, "click", target, "recorded",
            source_occurrence_ids=[occurrence_id],
            canonical_operation_id=canonical_id)
        ledger.canonical_operations[canonical_id] = CanonicalOperation(
            canonical_id, region_id, "click", target, [operation_id])
        ledger.regions[region_id].canonical_operation_ids.append(canonical_id)

    merged = merge_region_identity(
        ledger,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={},
        reason="完整截图确认是同一共享导航。",
    )

    assert merged.operations["o2"].canonical_operation_id == "co2"
    assert merged.operations["o4"].canonical_operation_id == "co4"
    assert not any(
        item["kind"] == "exact_operation_identity_inferred"
        for item in merged.events)


def test_region_card_similarity_keeps_inverse_operations_distinct():
    shared = {
        "left_name": "Workspace toolbar",
        "left_summary": "共享工具栏",
        "right_name": "Workspace toolbar",
        "right_summary": "共享工具栏",
    }
    same = region_card_similarity(
        **shared,
        left_operations=[{
            "action": "click", "scope": "element", "direction": "",
            "target": "Show library",
        }],
        right_operations=[{
            "action": "click", "scope": "element", "direction": "",
            "target": "Show library",
        }],
    )
    inverse = region_card_similarity(
        **shared,
        left_operations=[{
            "action": "click", "scope": "element", "direction": "",
            "target": "Hide library",
        }],
        right_operations=[{
            "action": "click", "scope": "element", "direction": "",
            "target": "Show library",
        }],
    )

    assert same == pytest.approx(1.0)
    assert inverse < 0.72


def test_agent_unwraps_valid_schema_envelope_without_retry():
    agent = object.__new__(QwenExplorerAgent)
    prompts = []
    replies = [{
        "type": "object", "properties": _turn(screen=_new_screen()),
    }]

    def _call(**kwargs):
        prompts.append(kwargs["user_prompt"])
        return replies.pop(0)

    agent._call = _call
    turn = agent.decide(
        context={}, screenshots=[], has_pending_action=False)

    assert turn.screen.page_name == "Stopwatch"
    assert len(prompts) == 1


def test_agent_still_rejects_incomplete_schema_envelope():
    agent = object.__new__(QwenExplorerAgent)
    prompts = []
    replies = [
        {"type": "object", "properties": {"app_scope": "target_app"}},
        _turn(screen=_new_screen()),
    ]

    def _call(**kwargs):
        prompts.append(kwargs["user_prompt"])
        return replies.pop(0)

    agent._call = _call
    turn = agent.decide(
        context={}, screenshots=[], has_pending_action=False)

    assert turn.screen.page_name == "Stopwatch"
    assert len(prompts) == 2
    assert "只修正这个具体问题" in prompts[1]


def test_region_identity_rules_use_static_system_prompt():
    agent = object.__new__(QwenExplorerAgent)
    captured = {}

    def _call(**kwargs):
        captured.update(kwargs)
        return {"decisions": [], "reason": "没有当前区块。"}

    agent._call = _call
    agent.correspond_regions(
        payload={"current_regions": [], "known_region_candidates": []},
        screenshots=[],
    )

    assert "共享局部上下文和变化边界" in captured["system_prompt"]
    assert "单个按钮的功能表面仍可是完整 Region" in (
        captured["system_prompt"])
    assert "“单成员”不是否决条件" in captured["system_prompt"]
    assert "重复列表项共同组成一个列表 Region" in (
        captured["system_prompt"])
    assert "toast、tooltip 和装饰" in captured["system_prompt"]
    assert "causal_relation" in captured["system_prompt"]
    assert "known_operation_reveals_current" in captured["system_prompt"]
    assert "reuse_level" in captured["system_prompt"]
    assert "只共享 canonical 身份" in captured["system_prompt"]
    assert "owner scope + 动作 + direction" in captured["system_prompt"]
    assert "动作 + 作用对象 + 直接效果" in captured["system_prompt"]
    assert "provisional canonical_operation_ref" in captured["system_prompt"]
    assert "任何操作若依赖来源状态或导航栈" in captured["system_prompt"]
    assert "不能按操作名称建立例外" in captured["system_prompt"]
    assert "即使名称和图标完全相同" in captured["system_prompt"]
    assert "跨 Page 不能单独证明相同或不同" in (
        captured["system_prompt"])
    assert "不要比较 target 的措辞是否完全相同" in (
        captured["system_prompt"])
    assert "有怀疑时不要配对" in captured["system_prompt"]
    assert "shared_operations 只作为候选" in captured["system_prompt"]
    assert "完整 canonical Operation 目录" in captured["system_prompt"]
    assert "source_transition 只说明进入当前 State 的真实动作" in (
        captured["system_prompt"])
    assert "新内容与来源组件可以同时存在" in captured["system_prompt"]
    assert "不按屏幕位置或控件类型决定" in captured["system_prompt"]
    assert captured["user_prompt"].startswith("输入：")
    assert "共享局部上下文和变化边界" not in (
        captured["user_prompt"])


def test_region_identity_unwraps_only_a_valid_result_envelope():
    agent = object.__new__(QwenExplorerAgent)
    decision = {
        "current_region_ref": "r2", "decision": "separate",
        "component_relation": "different_component",
        "causal_relation": "none", "known_region_ref": "",
        "shared_operations": [], "reason": "不同功能表面。",
    }
    agent._call = lambda **_kwargs: {
        "type": "object",
        "properties": {"decisions": [decision], "reason": "判断完成。"},
    }

    result = agent.correspond_regions(
        payload={"current_regions": [], "known_region_candidates": []},
        screenshots=[],
    )

    assert result == {"decisions": [decision], "reason": "判断完成。"}


def test_operation_identity_rules_use_one_batch_static_prompt():
    agent = object.__new__(QwenExplorerAgent)
    captured = {}

    def _call(**kwargs):
        captured.update(kwargs)
        return {"decisions": [], "reason": "没有候选操作。"}

    agent._call = _call
    result = agent.review_operation_identities(
        payload={"candidate_pairs": []}, screenshots=[b"current", b"known"])

    assert result["decisions"] == []
    assert captured["role"] == "modular_operation_identity"
    assert captured["screenshots"] == [b"current", b"known"]
    assert "不判断 Region 身份" in captured["system_prompt"]
    assert "完整截图" in captured["system_prompt"]
    assert "hint" in captured["system_prompt"]
    assert "不能按操作名称建立例外" in captured["system_prompt"]
    assert "每个候选必须恰好返回一次" in captured["system_prompt"]


def test_element_identity_rules_use_current_variant_refs():
    agent = object.__new__(QwenExplorerAgent)
    captured = {}

    def _call(**kwargs):
        captured.update(kwargs)
        return {"decisions": [], "reason": "没有新Element候选。"}

    agent._call = _call
    result = agent.review_element_identities(
        payload={"candidate_elements": []}, screenshots=[b"current"])

    assert result["decisions"] == []
    assert captured["role"] == "modular_element_identity"
    assert "当前已知 RegionVariant" in captured["system_prompt"]
    assert "known_element_ref" in captured["system_prompt"]
    assert "可独立接收该操作的新控件" in captured["system_prompt"]
    assert "每个候选必须恰好返回一次" in captured["system_prompt"]


def test_main_prompt_distinguishes_functions_data_and_parameters():
    assert "共享局部上下文和变化边界" in MAIN_SYSTEM_PROMPT
    assert "一个 Region 可以只有一个 Element" in MAIN_SYSTEM_PROMPT
    assert "单按钮的主要 Region" in MAIN_SYSTEM_PROMPT
    assert "ElementOperation 保留在 Element 上" in MAIN_SYSTEM_PROMPT
    assert "不要为了概括 Region 功能而复制" in MAIN_SYSTEM_PROMPT
    assert "region_operations 只登记直接作用于整个 Region" in MAIN_SYSTEM_PROMPT
    assert "普通纵向列表的 up/down scroll 登记为 record" in MAIN_SYSTEM_PROMPT
    assert "横向翻卡或分页若会改变功能结构" in MAIN_SYSTEM_PROMPT
    assert "完整、静态且没有这些滚动证据的视图" in MAIN_SYSTEM_PROMPT
    assert "不得为了测试可能存在的隐藏交互而虚构 scroll" in MAIN_SYSTEM_PROMPT
    assert "page_report.survey_complete=true 时 action 必须为 null" in MAIN_SYSTEM_PROMPT
    assert "toast、tooltip、装饰" in MAIN_SYSTEM_PROMPT
    assert "触发按钮仍是来源 Region 的 Element" in MAIN_SYSTEM_PROMPT
    assert "独立功能入口" in MAIN_SYSTEM_PROMPT
    assert "重复数据实例" in MAIN_SYSTEM_PROMPT
    assert "参数选项" in MAIN_SYSTEM_PROMPT
    assert "不能把多个功能入口概括为" in MAIN_SYSTEM_PROMPT
    assert "完整任务上下文" in MAIN_SYSTEM_PROMPT
    assert "即使内联显示在列表成员内部" in REGION_IDENTITY_PROMPT
    assert "控件名称 + 必要功能对象" in MAIN_SYSTEM_PROMPT
    assert "所有图标和文字控件都必须结合整屏上下文" \
        in MAIN_SYSTEM_PROMPT
    assert "没有当前截图证据时保持功能对象未知" in MAIN_SYSTEM_PROMPT
    assert "不能借用其他 Page 的对象" in MAIN_SYSTEM_PROMPT
    assert "当前最新截图（有 pending 时为图2，无 pending 时为图1）" \
        in MAIN_SYSTEM_PROMPT
    assert "其他 Page/State/Variant 的已登记按钮不能证明图2中存在" \
        in MAIN_SYSTEM_PROMPT
    assert "不发送动作前页面的详细控件清单" in MAIN_SYSTEM_PROMPT


def test_main_prompt_stays_within_the_stable_input_budget():
    assert len(MAIN_SYSTEM_PROMPT) <= 8500


def test_survey_task_card_does_not_repeat_the_full_static_contract():
    ledger = _seed_ledger()
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    instruction = runtime._task_view(
        ledger.survey_task("s1"))["instruction"]

    assert len(instruction) <= 260


def test_pending_context_marks_source_inventory_as_before_only():
    ledger, held = _ledger_with_current_canonical_binding()
    held.status = "done"
    task = ledger.tasks["t-current"]
    task.status = "active"
    ledger.current_task_id = task.task_id
    ledger.attempts["a-new-page"] = ActionAttempt(
        "a-new-page", task.task_id, "s2", "execute",
        {
            "kind": "click", "purpose": "execute",
            "target": "打开新页面", "point_1000": [500.0, 500.0],
            "text": "", "direction": "", "amount": 650,
            "operation_ref": "o2", "owner_ref": "el2",
        },
        "action_attempts/a-new-page/before.png",
    )
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "example"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = "a-new-page"
    runtime.state_identity_rechecks = set()
    runtime.correction = ""
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    runtime.last_context_task_id = task.task_id

    context = runtime._context(task, "target")

    assert "page_report 只根据图2" in context["状态栏"]
    assert "动作前页面的详细控件清单已省略" in context["状态栏"]
    assert context["当前页面已登记内容"] == {}


def test_main_prompt_inventory_is_active_surface_only():
    assert "只清点当前最前景且能直接接收用户交互的目标应用 surface" \
        in MAIN_SYSTEM_PROMPT
    assert "被该 surface 接管的背景只作为截图上下文" \
        in MAIN_SYSTEM_PROMPT
    assert "不登记为当前 State 的 Region、Element 或 Operation" \
        in MAIN_SYSTEM_PROMPT
    assert "仍可直接交互的持久导航栏、工具栏或侧栏继续登记" \
        in MAIN_SYSTEM_PROMPT


def test_main_prompt_separates_scroll_settlement_from_retry_evidence():
    assert "scroll 的 completed=true 必须由内容位移" in MAIN_SYSTEM_PROMPT
    assert "仍有截断或滚动条只能支持下一次 bounded retry" \
        in MAIN_SYSTEM_PROMPT
    assert "不能把未来重试的理由写成本次 success" in MAIN_SYSTEM_PROMPT
    assert "系统键盘或输入法可见时不得执行 scroll" in MAIN_SYSTEM_PROMPT


def test_main_prompt_requires_visible_effect_for_completed_owner_action():
    assert "动作已投递或鼠标落在控件上不等于 completed=true" \
        in MAIN_SYSTEM_PROMPT
    assert "没有证明该操作的直接可见效果时必须 completed=false" \
        in MAIN_SYSTEM_PROMPT


def test_main_prompt_leaves_parameter_info_null_after_no_effect():
    assert "completed=false 时 parameter_info=null" in MAIN_SYSTEM_PROMPT
    assert "参数状态保持 unknown" in MAIN_SYSTEM_PROMPT


def test_main_prompt_makes_contract_correction_report_only():
    assert "输入含“合同纠正卡”时只修正 previous_action" \
        in MAIN_SYSTEM_PROMPT
    assert "action=null、page_report=null" in MAIN_SYSTEM_PROMPT
    assert "不得重复已经执行的 GUI 动作" in MAIN_SYSTEM_PROMPT


def test_agent_drops_action_attached_to_complete_page_report(tmp_path):
    payload = _turn(
        screen=_new_screen(),
        page_report=_report(include_start=False),
        action={
            "kind": "click",
            "purpose": "explore",
            "target": "猜测存在的隐藏控件",
            "point_1000": [500, 500],
            "text": None,
            "direction": None,
            "amount": None,
            "operation_ref": None,
        },
    )

    class _Transport:
        model_version = ""
        last_prompt_tokens_details = {}

        def __init__(self):
            self.calls = 0

        def predict_mm_with_policy(self, *_args, **_kwargs):
            self.calls += 1
            return json.dumps(payload, ensure_ascii=False), 10, 2, 1

        @staticmethod
        def parse_json(raw):
            return json.loads(raw)

    transport = _Transport()
    agent = QwenExplorerAgent(
        transport=transport,
        model="qwen3.7-plus",
        output_root=str(tmp_path),
    )

    turn = agent.decide(
        context={}, screenshots=[], has_pending_action=False)

    assert turn.page_report is not None
    assert turn.page_report.survey_complete is True
    assert turn.action is None
    assert transport.calls == 1
    debug = json.loads(
        (tmp_path / "_modular_debug.jsonl").read_text(
            encoding="utf-8").splitlines()[-1])
    assert '"purpose": "explore"' in debug["raw_response"]


def test_codex_explorer_agent_uses_main_schema_and_parses_turn(
    tmp_path, monkeypatch,
):
    payload = _turn(
        screen=_new_screen(),
        page_report=_report(include_start=False),
    )
    captured = {}

    def _invoke_specialist(_self, **kwargs):
        captured.update(kwargs)
        return payload

    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.agent."
        "CodexAutonomousAgent.invoke_specialist",
        _invoke_specialist,
    )
    screenshot = _png("navy")
    agent = CodexExplorerAgent(
        model="gpt-5.6-luna",
        output_root=str(tmp_path),
    )

    turn = agent.decide(
        context={"目标应用": "clocks"},
        screenshots=[screenshot],
        has_pending_action=False,
    )

    assert turn.screen.page_name == "Stopwatch"
    assert turn.page_report is not None
    assert captured["tool_name"] == "modular_main_agent"
    assert captured["screenshots"] == [screenshot]
    strict_previous = captured["response_schema"]["properties"][
        "previous_action"]["anyOf"][0]
    source_previous = RESPONSE_SCHEMA["properties"][
        "previous_action"]["anyOf"][0]
    assert strict_previous == source_previous
    assert "task_result" not in strict_previous["properties"]
    debug = json.loads(
        (tmp_path / "_modular_debug.jsonl").read_text(
            encoding="utf-8").splitlines()[-1])
    assert debug["role"] == "modular_main_agent"
    assert debug["backend"] == "codex_cli"


def test_modular_runtime_selects_model_backend(tmp_path):
    qwen_transport = object()

    qwen = _build_explorer_agent(
        backend="qwen_api",
        transport_agent=qwen_transport,
        model="qwen3.7-plus",
        output_root=str(tmp_path / "qwen"),
    )
    codex = _build_explorer_agent(
        backend="codex_cli",
        transport_agent=None,
        model="gpt-5.6-luna",
        output_root=str(tmp_path / "codex"),
    )

    assert isinstance(qwen, QwenExplorerAgent)
    assert qwen.transport is qwen_transport
    assert isinstance(codex, CodexExplorerAgent)
    with pytest.raises(ValueError, match="unknown modular explore backend"):
        _build_explorer_agent(
            backend="other",
            transport_agent=None,
            model="unused",
            output_root=str(tmp_path / "other"),
        )


def _region_relation_payload():
    return {
        "current_regions": [{
            "current_region_ref": "r2", "name": "当前表面",
            "summary": "测试表面", "operations": [],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1", "name": "候选表面",
            "summary": "测试候选", "operations": [],
        }],
    }


@pytest.mark.parametrize(("decision", "message"), [
    ({
        "current_region_ref": "r2", "decision": "reuse",
        "component_relation": "same_complete_component",
        "causal_relation": "known_operation_reveals_current",
        "known_region_ref": "r1", "shared_operations": [],
        "reason": "候选操作显露当前表面。",
    }, "reuse requires causal_relation=none"),
    ({
        "current_region_ref": "r2", "decision": "separate",
        "component_relation": "trigger_or_result",
        "causal_relation": "none",
        "known_region_ref": "", "shared_operations": [],
        "reason": "遗漏因果方向。",
    }, "explicit causal direction"),
    ({
        "current_region_ref": "r2", "decision": "uncertain",
        "component_relation": "uncertain", "causal_relation": "none",
        "known_region_ref": "", "shared_operations": [],
        "reason": "证据不足。",
    }, "both relation fields=uncertain"),
])
def test_region_identity_runtime_rejects_relation_contradictions(
        decision, message):
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = _seed_ledger()

    with pytest.raises(ValueError, match=message):
        runtime._apply_region_identity_result(
            result={"decisions": [decision]},
            payload=_region_relation_payload(),
            allowed_known={"r1"},
            current_region_ids=["r2"],
        )


def test_region_identity_accepts_trigger_result_as_separate_surface(tmp_path):
    runtime, payload = _region_reveal_runtime()

    runtime._apply_region_identity_result(
        result={"decisions": [{
            "current_region_ref": "r2", "decision": "separate",
            "component_relation": "trigger_or_result",
            "causal_relation": "known_operation_reveals_current",
            "known_region_ref": "", "shared_operations": [],
            "reason": "候选操作显露当前独立表面。",
        }]},
        payload=payload,
        allowed_known={"r1"},
        current_region_ids=["r2"],
    )

    assert runtime.ledger.transitions[0].revealed_region_ids == ["r2"]
    assert runtime.ledger.transitions[0].hidden_region_ids == ["r1"]
    runtime.ledger.save(tmp_path / "ledger.json")
    restored = ExplorationLedger.load(tmp_path / "ledger.json")
    assert restored.transitions[0].revealed_region_ids == ["r2"]
    assert restored.transitions[0].hidden_region_ids == ["r1"]


def _region_reveal_runtime(*, target_region_id="r2"):
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = _seed_ledger()
    source_operation = runtime.ledger.operations["o1"]
    runtime.ledger.pages["p2"] = Page("p2", "Result", "结果页", ["s2"])
    runtime.ledger.states["s2"] = PageState(
        "s2", "p2", "结果状态", "显示动作后的前景区块",
        "screenshots/result.png", ["ro-result"], True, 1)
    runtime.ledger.regions["r2"] = Region(
        "r2", "待判断区块", "Luna 报告的目标 Region")
    if target_region_id != "r2":
        runtime.ledger.regions[target_region_id] = Region(
            target_region_id, "真实结果区块", "动作后的前景内容")
    runtime.ledger.regions[target_region_id].occurrence_ids.append("ro-result")
    runtime.ledger.occurrences["ro-result"] = RegionOccurrence(
        "ro-result", target_region_id, "s2", "结果区块", "动作后出现")
    action = {
        "kind": "click", "operation_ref": source_operation.operation_id,
        "target": source_operation.target,
    }
    runtime.ledger.attempts["a1"] = ActionAttempt(
        "a1", "t1", "s1", "execute", action, "before.png",
        after_ref="after.png", outcome="success",
        visible_result="结果区块已显示。", target_state_id="s2")
    runtime.ledger.transitions.append(Transition(
        "e1", "s1", "s2", "a1", action, "结果区块已显示。"))
    payload = {
        **_region_relation_payload(),
        "source_transition": {
            "attempt_ref": "a1",
            "source_state_ref": "s1",
            "target_state_ref": "s2",
            "source_region_ref": source_operation.region_id,
            "operation_ref": source_operation.operation_id,
            "action": "click",
            "target": source_operation.target,
            "visible_result": "结果区块已显示。",
        },
    }
    return runtime, payload


def test_transition_region_effects_record_revealed_and_hidden_regions(tmp_path):
    runtime, _payload = _region_reveal_runtime()
    transition = runtime.ledger.transitions[0]
    transition.revealed_region_ids = ["r2"]

    assert refresh_transition_region_effects(
        runtime.ledger, transition) is True

    assert transition.revealed_region_ids == ["r2"]
    assert transition.hidden_region_ids == ["r1"]
    runtime.ledger.save(tmp_path / "ledger.json")
    restored = ExplorationLedger.load(tmp_path / "ledger.json")
    assert restored.transitions[0].revealed_region_ids == ["r2"]
    assert restored.transitions[0].hidden_region_ids == ["r1"]


def test_transition_region_effects_wait_for_complete_target_inventory():
    runtime, _payload = _region_reveal_runtime()
    transition = runtime.ledger.transitions[0]
    runtime.ledger.states["s2"].survey_complete = False

    assert refresh_transition_region_effects(
        runtime.ledger, transition) is False
    assert transition.revealed_region_ids == []
    assert transition.hidden_region_ids == []


def _contextual_region_route_ledger():
    ledger = ExplorationLedger()
    ledger.pages["p-world"] = Page(
        "p-world", "World", "世界时钟", ["s-world", "s-world-dialog"])
    ledger.pages["p-alarm"] = Page(
        "p-alarm", "Alarms", "闹钟",
        ["s-alarm", "s-alarm-editor", "s-duration"])
    ledger.pages["p-unseen"] = Page(
        "p-unseen", "Unknown", "此前未探索页面", ["s-unseen"])
    for state_id, page_id, occurrence_ids in (
        ("s-world", "p-world", ["ro-nav-world", "ro-world-body"]),
        ("s-world-dialog", "p-world", ["ro-world-dialog"]),
        ("s-alarm", "p-alarm", ["ro-nav-alarm"]),
        ("s-alarm-editor", "p-alarm", ["ro-alarm-editor"]),
        ("s-duration", "p-alarm", ["ro-duration"]),
        ("s-unseen", "p-unseen", ["ro-nav-unseen"]),
    ):
        ledger.states[state_id] = PageState(
            state_id, page_id, state_id, state_id,
            f"screenshots/{state_id}.png", occurrence_ids, True, 1)
    for region_id, name in (
        ("r-nav", "主导航"),
        ("r-world-body", "世界时钟空状态"),
        ("r-world-dialog", "添加世界时钟"),
        ("r-alarm-editor", "新建闹钟"),
        ("r-duration", "响铃时长选择器"),
    ):
        ledger.regions[region_id] = Region(region_id, name, name)

    def occurrence(occurrence_id, region_id, state_id, variant_id):
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id, region_id, region_id,
            variant_id)
        ledger.region_variants[variant_id] = RegionVariant(
            variant_id, region_id, [occurrence_id])
        ledger.regions[region_id].occurrence_ids.append(occurrence_id)
        ledger.regions[region_id].variant_ids.append(variant_id)

    occurrence("ro-nav-world", "r-nav", "s-world", "rv-nav-world")
    occurrence("ro-world-body", "r-world-body", "s-world", "rv-world-body")
    occurrence(
        "ro-world-dialog", "r-world-dialog", "s-world-dialog",
        "rv-world-dialog")
    occurrence("ro-nav-alarm", "r-nav", "s-alarm", "rv-nav-alarm")
    occurrence(
        "ro-alarm-editor", "r-alarm-editor", "s-alarm-editor",
        "rv-alarm-editor")
    occurrence(
        "ro-duration", "r-duration", "s-duration", "rv-duration")
    occurrence("ro-nav-unseen", "r-nav", "s-unseen", "rv-nav-unseen")

    def operation(
        operation_id, canonical_id, variant_id, occurrence_id, element_id,
        target,
    ):
        ledger.elements[element_id] = Element(
            element_id, "r-nav", variant_id, target,
            [operation_id], [occurrence_id])
        ledger.operations[operation_id] = Operation(
            operation_id, "r-nav", "click", target, "verified",
            source_occurrence_ids=[occurrence_id], variant_id=variant_id,
            canonical_operation_id=canonical_id, element_id=element_id,
            parameter_status="none", parameter_summary="无参数")
        ledger.region_variants[variant_id].element_ids.append(element_id)
        ledger.region_variants[variant_id].operation_ids.append(operation_id)
        ledger.regions["r-nav"].element_ids.append(element_id)
        ledger.regions["r-nav"].operation_ids.append(operation_id)
        return ledger.operations[operation_id]

    world = operation(
        "o-world", "co-world", "rv-nav-world", "ro-nav-world",
        "el-world", "Add World Clock")
    alarm = operation(
        "o-alarm", "co-alarm", "rv-nav-alarm", "ro-nav-alarm",
        "el-alarm", "Add Alarm")
    operation(
        "o-unseen", "co-alarm", "rv-nav-unseen", "ro-nav-unseen",
        "el-unseen", "Add Alarm")
    ledger.canonical_operations["co-world"] = CanonicalOperation(
        "co-world", "r-nav", "click", "Add World Clock", ["o-world"])
    ledger.canonical_operations["co-alarm"] = CanonicalOperation(
        "co-alarm", "r-nav", "click", "Add Alarm",
        ["o-alarm", "o-unseen"])
    ledger.regions["r-nav"].canonical_operation_ids = [
        "co-world", "co-alarm"]

    def transition(
        transition_id, attempt_id, operation_record, source_state,
        target_state, revealed, hidden,
    ):
        action = {
            "kind": "click",
            "operation_ref": operation_record.operation_id,
            "owner_ref": operation_record.element_id,
            "target": operation_record.target,
        }
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id, f"task-{attempt_id}", source_state, "execute",
            action, f"{attempt_id}-before.png", after_ref=f"{attempt_id}-after.png",
            outcome="success", target_state_id=target_state)
        ledger.transitions.append(Transition(
            transition_id, source_state, target_state, attempt_id, action,
            f"{operation_record.target} 生效",
            revealed_region_ids=list(revealed),
            hidden_region_ids=list(hidden)))

    transition(
        "e-world", "a-world", world, "s-world", "s-world-dialog",
        ["r-world-dialog"], ["r-nav", "r-world-body"])
    transition(
        "e-alarm", "a-alarm", alarm, "s-alarm", "s-alarm-editor",
        ["r-alarm-editor"], ["r-nav"])
    ledger.elements["el-duration"] = Element(
        "el-duration", "r-alarm-editor", "rv-alarm-editor",
        "Ring Duration", ["o-duration"], ["ro-alarm-editor"])
    ledger.operations["o-duration"] = Operation(
        "o-duration", "r-alarm-editor", "click", "Ring Duration",
        "verified", source_occurrence_ids=["ro-alarm-editor"],
        variant_id="rv-alarm-editor", canonical_operation_id="co-duration",
        element_id="el-duration", parameter_status="unknown",
        parameter_summary="完整值域尚未观察")
    ledger.canonical_operations["co-duration"] = CanonicalOperation(
        "co-duration", "r-alarm-editor", "click", "Ring Duration",
        ["o-duration"])
    ledger.region_variants["rv-alarm-editor"].element_ids.append(
        "el-duration")
    ledger.region_variants["rv-alarm-editor"].operation_ids.append(
        "o-duration")
    ledger.regions["r-alarm-editor"].element_ids.append("el-duration")
    ledger.regions["r-alarm-editor"].operation_ids.append("o-duration")
    ledger.regions["r-alarm-editor"].canonical_operation_ids.append(
        "co-duration")
    transition(
        "e-duration", "a-duration", ledger.operations["o-duration"],
        "s-alarm-editor", "s-duration", ["r-duration"],
        ["r-alarm-editor"])
    ledger.current_page_id = "p-unseen"
    ledger.current_state_id = "s-unseen"
    return ledger


def test_page_region_group_is_union_of_page_state_regions():
    ledger = _contextual_region_route_ledger()

    assert page_region_refs(ledger, "p-world") == [
        "r-nav", "r-world-body", "r-world-dialog"]


def test_region_route_uses_context_specific_add_operation():
    ledger = _contextual_region_route_ledger()

    alarm_plan = plan_region_route(
        ledger, current_state_id="s-alarm",
        target_region_id="r-alarm-editor")
    wrong_plan = plan_region_route(
        ledger, current_state_id="s-alarm",
        target_region_id="r-world-dialog")

    assert alarm_plan["status"] == "ready"
    assert alarm_plan["steps"][0]["operation_ref"] == "o-alarm"
    assert alarm_plan["steps"][0]["source_variant_ref"] == "rv-nav-alarm"
    assert alarm_plan["steps"][0]["expected_revealed_region_refs"] == [
        "r-alarm-editor"]
    assert wrong_plan["status"] == "unreachable"


def test_unseen_state_reuses_only_stable_canonical_region_effect():
    ledger = _contextual_region_route_ledger()

    plan = plan_region_route(
        ledger, current_state_id="s-unseen",
        target_region_id="r-alarm-editor")

    assert plan["status"] == "ready"
    assert plan["steps"][0]["operation_ref"] == "o-unseen"
    assert plan["steps"][0]["evidence_transition_ref"] == "e-alarm"
    assert plan["steps"][0]["evidence_source_variant_ref"] == "rv-nav-alarm"


def test_region_route_plans_multiple_region_hops_to_target():
    ledger = _contextual_region_route_ledger()

    plan = plan_region_route(
        ledger, current_state_id="s-alarm",
        target_region_id="r-duration")

    assert plan["status"] == "ready"
    assert [item["operation_ref"] for item in plan["steps"]] == [
        "o-alarm", "o-duration"]
    assert plan["steps"][-1]["expected_revealed_region_refs"] == [
        "r-duration"]


def test_shared_region_is_not_arrived_without_target_operation_context():
    ledger = _contextual_region_route_ledger()

    plan = plan_region_route(
        ledger, current_state_id="s-unseen", target_region_id="r-nav",
        target_operation_id="o-world")

    assert plan["status"] == "unreachable"
    assert plan["steps"] == []


def test_exact_task_card_projects_region_route_to_required_binding():
    ledger = _contextual_region_route_ledger()
    task = Task(
        "t-duration", "explore_operation", "active",
        "s-alarm-editor", "o-duration")
    ledger.tasks[task.task_id] = task
    ledger.current_page_id = "p-alarm"
    ledger.current_state_id = "s-alarm"
    ledger.current_task_id = task.task_id
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    card = runtime._task_view(task)

    assert card["required_region_ref"] == "r-alarm-editor"
    assert "required_variant_ref" not in card
    assert "required_occurrence_refs" not in card
    assert card["region_route"]["status"] == "ready"
    assert card["region_route"]["target_canonical_operation_ref"] == (
        "co-duration")
    assert card["region_route"]["steps"][0]["operation_ref"] == "co-alarm"
    assert "canonical_operation_ref" not in card["region_route"]["steps"][0]
    assert "source_variant_ref" not in card["region_route"]["steps"][0]
    assert "Region 路线第一跳" in card["instruction"]


def test_unseen_variant_does_not_reuse_conflicting_canonical_effects():
    ledger = _contextual_region_route_ledger()
    other = Region("r-other", "另一个添加结果", "另一个业务对象")
    ledger.regions[other.region_id] = other
    ledger.pages["p-alarm"].state_ids.append("s-other")
    ledger.states["s-other"] = PageState(
        "s-other", "p-alarm", "其他添加结果", "其他添加结果",
        "screenshots/s-other.png", ["ro-other"], True, 1)
    ledger.occurrences["ro-other"] = RegionOccurrence(
        "ro-other", "r-other", "s-other", "其他添加结果",
        "其他添加结果", "rv-other")
    ledger.region_variants["rv-other"] = RegionVariant(
        "rv-other", "r-other", ["ro-other"])
    other.occurrence_ids = ["ro-other"]
    other.variant_ids = ["rv-other"]
    action = {
        "kind": "click", "operation_ref": "o-alarm",
        "owner_ref": "el-alarm", "target": "Add Alarm",
    }
    ledger.attempts["a-conflict"] = ActionAttempt(
        "a-conflict", "task-conflict", "s-alarm", "execute", action,
        "before.png", after_ref="after.png", outcome="success",
        target_state_id="s-other")
    ledger.transitions.append(Transition(
        "e-conflict", "s-alarm", "s-other", "a-conflict", action,
        "出现另一个业务对象", revealed_region_ids=["r-other"]))

    plan = plan_region_route(
        ledger, current_state_id="s-unseen",
        target_region_id="r-alarm-editor")

    assert plan["status"] == "ambiguous"
    assert plan["steps"] == []
    relations = region_relations(ledger)
    assert {item["evidence_transition_ref"] for item in relations} >= {
        "e-alarm", "e-conflict"}


def test_region_review_collapses_duplicate_levels_for_same_operation_pair():
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page("p1", "Clock", "测试页面", ["s1", "s2"])
    for state_id, region_id, occurrence_id, variant_id in (
            ("s1", "r1", "ro1", "rv1"),
            ("s2", "r2", "ro2", "rv2")):
        ledger.states[state_id] = PageState(
            state_id, "p1", state_id, "搜索对话框",
            f"screenshots/{state_id}.png", [occurrence_id], True, 1)
        ledger.regions[region_id] = Region(
            region_id, "城市搜索框", "搜索城市",
            occurrence_ids=[occurrence_id], variant_ids=[variant_id])
        ledger.region_variants[variant_id] = RegionVariant(
            variant_id, region_id, [occurrence_id])
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id,
            "城市搜索框", "搜索城市", variant_id)
    ledger.operations["o1"] = Operation(
        "o1", "r1", "input_text", "搜索城市", "verified",
        source_occurrence_ids=["ro1"], result="显示城市结果",
        variant_id="rv1", canonical_operation_id="co1")
    ledger.operations["o2"] = Operation(
        "o2", "r2", "input_text", "搜索城市", "pending",
        source_occurrence_ids=["ro2"], variant_id="rv2",
        canonical_operation_id="co2")
    ledger.canonical_operations["co1"] = CanonicalOperation(
        "co1", "r1", "input_text", "搜索城市", ["o1"])
    ledger.canonical_operations["co2"] = CanonicalOperation(
        "co2", "r2", "input_text", "搜索城市", ["o2"])
    ledger.regions["r1"].operation_ids = ["o1"]
    ledger.regions["r1"].canonical_operation_ids = ["co1"]
    ledger.region_variants["rv1"].operation_ids = ["o1"]
    ledger.regions["r2"].operation_ids = ["o2"]
    ledger.regions["r2"].canonical_operation_ids = ["co2"]
    ledger.region_variants["rv2"].operation_ids = ["o2"]
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    payload = {
        "current_regions": [{
            "current_region_ref": "r2",
            "operations": [{"operation_ref": "o2"}],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1",
            "operations": [{
                "operation_ref": "o1",
                "verified_result": "显示城市结果",
            }],
        }],
        "source_transition": None,
    }

    runtime._apply_region_identity_result(
        result={"decisions": [{
            "current_region_ref": "r2",
            "decision": "reuse",
            "component_relation": "same_complete_component",
            "causal_relation": "none",
            "known_region_ref": "r1",
            "shared_operations": [
                {
                    "current_operation_ref": "o2",
                    "known_operation_ref": "o1",
                    "reuse_level": "identity",
                },
                {
                    "current_operation_ref": "o2",
                    "known_operation_ref": "o1",
                    "reuse_level": "result",
                },
            ],
            "reason": "同一搜索操作，结果可以复用。",
        }]},
        payload=payload,
        allowed_known={"r1"},
        current_region_ids=["r2"],
    )

    assert "r2" not in runtime.ledger.regions
    assert runtime.ledger.operations["o2"].canonical_operation_id == "co1"
    assert runtime.ledger.operations["o2"].status == "verified"
    assert runtime.ledger.operations["o2"].result == "显示城市结果"
    assert any(
        item["kind"] == "duplicate_shared_operation_pair_collapsed"
        and item["payload"]["kept_reuse_level"] == "result"
        for item in runtime.ledger.events)


def test_region_identity_rejects_revealed_region_without_exact_transition():
    runtime, payload = _region_reveal_runtime()
    payload["source_transition"]["attempt_ref"] = "missing"

    with pytest.raises(ValueError, match="exact incoming Transition"):
        runtime._apply_region_identity_result(
            result={"decisions": [{
                "current_region_ref": "r2", "decision": "separate",
                "component_relation": "trigger_or_result",
                "causal_relation": "known_operation_reveals_current",
                "known_region_ref": "", "shared_operations": [],
                "reason": "候选操作显露当前独立表面。",
            }]},
            payload=payload,
            allowed_known={"r1"},
            current_region_ids=["r2"],
        )


def test_region_identity_rejects_background_region_as_revealed():
    runtime, payload = _region_reveal_runtime(target_region_id="r3")

    with pytest.raises(ValueError, match="incoming target State"):
        runtime._apply_region_identity_result(
            result={"decisions": [{
                "current_region_ref": "r2", "decision": "separate",
                "component_relation": "trigger_or_result",
                "causal_relation": "known_operation_reveals_current",
                "known_region_ref": "", "shared_operations": [],
                "reason": "错误地把背景区块当成动作结果。",
            }]},
            payload=payload,
            allowed_known={"r1"},
            current_region_ids=["r2"],
        )


def test_bundle_projects_revealed_regions_on_the_existing_action_edge(tmp_path):
    runtime, _payload = _region_reveal_runtime()
    ledger = runtime.ledger
    ledger.transitions[0].revealed_region_ids = ["r2"]
    ledger.transitions[0].hidden_region_ids = ["r1"]

    graph = _build_graph(
        ledger,
        output_root=tmp_path,
        app_name="test-app",
        entry_lookup={},
        stop_reason="complete",
    )

    edge = graph.action_edges[0]
    assert edge["region"] == "r1"
    assert edge["attempts"][0]["evidence"]["revealed_region_refs"] == ["r2"]
    assert edge["attempts"][0]["evidence"]["hidden_region_refs"] == ["r1"]


def test_region_route_bundle_groups_pages_and_preserves_context_evidence():
    ledger = _contextual_region_route_ledger()
    world_transition = next(
        item for item in ledger.transitions if item.transition_id == "e-world")
    world_transition.revealed_region_ids = []
    world_transition.hidden_region_ids = []

    snapshot = _region_route_snapshot(ledger)

    assert snapshot["schema"] == "modular_region_routes.v1"
    world = next(
        item for item in snapshot["page_region_groups"]
        if item["page_ref"] == "p-world")
    assert world["region_refs"] == [
        "r-nav", "r-world-body", "r-world-dialog"]
    relation = next(
        item for item in snapshot["relations"]
        if item["evidence_transition_ref"] == "e-world")
    assert relation["source_region_ref"] == "r-nav"
    assert relation["source_variant_ref"] == "rv-nav-world"
    assert relation["canonical_operation_ref"] == "co-world"
    assert relation["revealed_region_refs"] == ["r-world-dialog"]
    assert relation["hidden_region_refs"] == ["r-nav", "r-world-body"]
    assert relation["evidence_attempt_ref"] == "a-world"
    assert world_transition.revealed_region_ids == []
    assert world_transition.hidden_region_ids == []


def test_compile_modular_bundle_writes_region_route_artifact(
    tmp_path, monkeypatch,
):
    ledger = _contextual_region_route_ledger()
    monkeypatch.setattr(
        "gui_rewalk.src.core.scenario.capability_induction."
        "compile_collection_bundle",
        lambda *_args, **_kwargs: {
            "annotated_graph_path": "annotated.json",
            "capability_graph_path": "capabilities.json",
        },
    )

    result = compile_modular_bundle(
        ledger,
        output_root=str(tmp_path),
        app_name="clock",
        stop_reason="complete",
    )

    path = tmp_path / "modular_region_routes.json"
    assert result["region_routes_path"] == str(path)
    assert json.loads(path.read_text(encoding="utf-8"))["relations"]


def test_region_merge_rewrites_revealed_region_reference():
    ledger = _seed_ledger()
    ledger.regions["r2"] = Region(
        "r2", "结果区块副本", "稍后确认与 r1 相同",
        occurrence_ids=["ro2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r2", "s1", "结果区块副本", "稍后确认与 r1 相同")
    ledger.states["s1"].region_occurrence_ids.append("ro2")
    ledger.attempts["a1"] = ActionAttempt(
        "a1", "t1", "s1", "survey",
        {"kind": "scroll", "owner_ref": "r2", "direction": "down"},
        "before.png", outcome="success", target_state_id="s1")
    ledger.transitions.append(Transition(
        "e1", "s1", "s1", "a1",
        {"kind": "scroll", "owner_ref": "r2", "direction": "down"},
        "结果区块已显示。", revealed_region_ids=["r2"],
        hidden_region_ids=["r2"]))
    ledger.add_history(
        task_id="t1", purpose="survey", action="scroll",
        target="结果区块副本", parameters={"owner_ref": "r2"},
        result="结果区块已显示。", source_state_id="s1",
        target_state_id="s1",
    )

    merged = merge_region_identity(
        ledger,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={},
        reason="完整截图确认是同一个稳定 Region。",
    )

    assert merged.transitions[0].revealed_region_ids == ["r1"]
    assert merged.transitions[0].hidden_region_ids == ["r1"]
    assert merged.attempts["a1"].action["owner_ref"] == "r1"
    assert merged.transitions[0].action["owner_ref"] == "r1"
    assert merged.history[0].parameters["owner_ref"] == "r1"


def test_exact_operation_at_source_cannot_be_mislabeled_as_route():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    action = parse_turn(_turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "route", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    ), has_pending_action=False).action
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger

    issue = runtime._validate_action(task, action)

    assert "请使用 purpose=execute" in issue
    assert "route 只用于尚未到达来源状态" in issue
    task_view = runtime._task_view(task)
    assert task_view["source_page_ref"] == "p1"
    assert task_view["source_page_name"] == "Stopwatch"
    assert "不要再等待下一轮派发" in task_view["instruction"]
    wrong_operation = parse_turn(_turn(
        screen=_known_screen(), action={
            "kind": "click", "purpose": "execute", "target": "前置按钮",
            "point_1000": [400, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o2",
        }), has_pending_action=False).action
    assert "前置动作，请改用 purpose=route" in runtime._validate_action(
        task, wrong_operation)
    wrong_issue = runtime._validate_action(task, wrong_operation)
    assert "当前任务 o1（click 开始按钮）仍未结束" in wrong_issue
    assert "action=null" in wrong_issue
    assert "current_task_result=deferred/failed" in wrong_issue

    repeated_action = parse_turn(_turn(
        screen=_known_screen(), action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        }), has_pending_action=False).action
    repeated_dict = {
        "kind": "click", "purpose": "execute", "target": "开始按钮",
        "point_1000": [500.0, 700.0], "text": "", "direction": "",
        "amount": 650, "operation_ref": "o1",
    }
    for number in range(1, 4):
        ledger.attempts[f"a{number}"] = ActionAttempt(
            attempt_id=f"a{number}", task_id=task.task_id,
            source_state_id="s1", purpose="execute", action=repeated_dict,
            before_ref=f"action_attempts/a{number}/before.png",
            after_ref=f"action_attempts/a{number}/after.png",
            outcome="no_effect", target_state_id="s1",
        )
    repeated_issue = runtime._validate_action(task, repeated_action)
    assert "连续 3 次以完全相同参数执行且均无可见效果" in repeated_issue
    assert "框架会自动保留 failed gap" in repeated_issue
    for attempt in ledger.attempts.values():
        attempt.purpose = "route"
        attempt.action["purpose"] = "route"
    repeated_route = parse_turn(_turn(
        screen=_known_screen(), action={
            "kind": "click", "purpose": "route", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        }), has_pending_action=False).action
    assert "连续 3 次" in runtime._validate_action(task, repeated_route)


def test_survey_task_routes_back_to_its_source_state():
    ledger = _seed_ledger()
    survey = ledger.survey_task("s1")
    survey.status = "active"
    ledger.current_task_id = survey.task_id
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="菜单已关闭",
        summary="当前不在待调查菜单", screenshot_ref="screenshots/s2.png",
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append("s2")
    ledger.current_state_id = "s2"
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger

    task_view = runtime._task_view(survey)
    status = render_status_bar(ledger, survey, system_scope="target")
    assert "不要重复提交当前位置的 page_report" in task_view["instruction"]
    assert "screen 仍须按最新截图报告" in task_view["instruction"]
    assert "purpose=route 返回 source_state_ref" in task_view["instruction"]
    assert "先导航回待清点状态" in status

    route = parse_turn(_turn(
        screen={**_known_screen(), "state_ref": "s2", "state_name": "菜单已关闭"},
        action={
            "kind": "click", "purpose": "route", "target": "更多选项",
            "point_1000": [900, 100], "text": "", "direction": "",
            "amount": 650, "operation_ref": "",
        },
    ), has_pending_action=False).action
    assert runtime._validate_action(survey, route) == ""

    wrong_survey = parse_turn(_turn(
        screen={**_known_screen(), "state_ref": "s2", "state_name": "菜单已关闭"},
        action={
            "kind": "scroll", "purpose": "survey", "target": "当前内容",
            "point_1000": [500, 500], "text": "", "direction": "up",
            "amount": 300, "operation_ref": "",
        },
    ), has_pending_action=False).action
    issue = runtime._validate_action(survey, wrong_survey)
    assert "scroll 必须绑定当前可见 Region" in issue
    assert "不允许空 owner 滚动" in issue


def test_page_state_mismatch_names_the_correct_owner():
    ledger = _seed_ledger()
    ledger.pages["p2"] = ledger.pages["p1"].__class__(
        page_id="p2", name="Timer", summary="计时器功能页面")
    wrong = parse_turn(_turn(screen={
        **_known_screen(),
        "page_ref": "p2",
        "page_name": "Timer",
    }), has_pending_action=False).screen

    result = bind_screen(
        ledger, wrong, screenshot_ref="screenshots/current.png")

    assert result.ok is False
    assert "状态 s1 属于页面 p1（Stopwatch），不是 p2" in result.issue


def test_operation_attempt_budget_records_failure_and_releases_task():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    task.attempt_count = 12
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()

    assert runtime._fail_exhausted_task(task) is True
    assert task.status == "failed"
    assert ledger.operations[task.operation_id].status == "failed"
    assert ledger.current_task_id == ""
    assert ledger.events[-1]["kind"] == "operation_attempt_budget_exhausted"


def test_two_no_effect_recoveries_fail_current_task_and_leave_gap():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    operation = ledger.operations[task.operation_id]
    operation.status = "active"

    class _Artifacts:
        @staticmethod
        def save_attempt_after(attempt_id, _screenshot):
            return f"action_attempts/{attempt_id}/after.png"

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.artifacts = _Artifacts()
    runtime.pending_attempt_id = ""
    runtime.pending_before = b""
    runtime.state_identity_rechecks = set()

    def settle_recovery(attempt_id, target, point):
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id=attempt_id,
            task_id=task.task_id,
            source_state_id="s1",
            purpose="recover",
            action={
                "kind": "click", "purpose": "recover", "target": target,
                "point_1000": point, "text": "", "direction": "",
                "amount": 650, "operation_ref": "",
            },
            before_ref=f"action_attempts/{attempt_id}/before.png",
        )
        task.attempt_count += 1
        runtime.pending_attempt_id = attempt_id
        runtime.pending_before = _png("white")
        turn = parse_turn(
            _turn(
                screen=_known_screen(),
                previous={
                    "attempt_ref": attempt_id,
                    "outcome": "no_effect",
                    "task_result": "retry",
                    "visible_result": "前景菜单没有关闭。",
                    "reason": "恢复动作没有产生可见结果。",
                },
            ),
            has_pending_action=True,
            pending_attempt_id=attempt_id,
        )
        runtime._settle_pending(
            turn, screenshot=_png("white"),
            frame_ref=f"screenshots/{attempt_id}.png")

    settle_recovery("a1", "关闭菜单", [574, 606])
    assert task.status == "active"

    settle_recovery("a2", "点击菜单外部", [430, 700])

    assert task.status == "failed"
    assert operation.status == "failed"
    assert ledger.current_task_id == ""
    assert any(
        item["kind"] == "recovery_no_effect_budget_exhausted"
        and item["payload"]["task_id"] == task.task_id
        and item["payload"]["attempt_count"] == 2
        for item in ledger.events)
    assert TaskScheduler.gaps(ledger) == [
        f"{task.task_id} explore_operation {task.operation_id}: failed"]


def test_alternating_action_rejections_release_current_task_for_other_work():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    another = Task(
        "t-extra", "explore_operation", "pending", "s1", "o-extra",
        created_seq=99)
    ledger.tasks[another.task_id] = another
    ledger.operations["o-extra"] = Operation(
        "o-extra", "r1", "click", "Extra", "pending",
        source_occurrence_ids=["ro1"])
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.correction = ""
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    issues = [
        "当前 State 没有该任务可执行的本地 Operation binding。",
        "当前任务 o1 仍未结束，本轮却提交 o2。",
    ]

    for count in range(1, 4):
        issue = issues[(count - 1) % len(issues)]
        assert runtime._record_action_rejection(task, issue) is False
        assert task.status == "active"
        assert runtime.rejection_streak == count
    status = render_status_bar(
        ledger, task, system_scope="target", correction=issues[0],
        rejection_count=runtime.rejection_streak, rejection_limit=4,
    )
    assert "当前任务动作拒绝：3/4 次" in status

    assert runtime._record_action_rejection(task, issues[1]) is True
    assert task.status == "failed"
    assert ledger.operations[task.operation_id].status == "failed"
    assert ledger.current_task_id == ""
    assert runtime.rejection_streak == 0
    assert runtime.correction == ""
    assert ledger.events[-1]["kind"] == "operation_rejection_budget_exhausted"
    assert runtime.scheduler.choose(ledger).task_id == another.task_id


def test_page_survey_attempt_budget_records_failure_and_releases_task():
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen()), has_pending_action=False).screen
    bound = bind_screen(
        ledger, screen, screenshot_ref="screenshots/first.png")
    task = TaskScheduler().choose(bound.ledger)
    task.attempt_count = 12
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = bound.ledger
    runtime.scheduler = TaskScheduler()

    assert task.kind == "survey_page"
    assert runtime._fail_exhausted_task(task) is True
    assert task.status == "failed"
    assert bound.ledger.current_task_id == ""
    assert bound.ledger.events[-1]["kind"] == "survey_attempt_budget_exhausted"


def test_page_survey_rejects_navigation_with_completion_instruction():
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen()), has_pending_action=False).screen
    bound = bind_screen(
        ledger, screen, screenshot_ref="screenshots/first.png")
    task = TaskScheduler().choose(bound.ledger)
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = bound.ledger
    runtime.platform = "desktop"
    action = parse_turn(_turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "route", "target": "其他页面",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o2",
        },
    ), has_pending_action=False).action

    issue = runtime._validate_action(task, action)

    assert "page_report.survey_complete=true" in issue
    assert "action=null" in issue

    stale_operation = parse_turn(_turn(
        screen=_known_screen(),
        action={
            "kind": "scroll", "purpose": "survey", "target": "当前列表",
            "point_1000": [500, 800], "text": "", "direction": "down",
            "amount": 300, "operation_ref": "o16",
        },
    ), has_pending_action=False).action
    stale_issue = runtime._validate_action(task, stale_operation)
    assert "scroll 必须绑定当前可见 Region" in stale_issue


def test_bundle_projects_shared_operation_once_per_page():
    ledger = _seed_ledger()
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="运行状态", summary="秒表运行中",
        screenshot_ref="screenshots/second.png", region_occurrence_ids=["ro2"],
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append("s2")
    ledger.occurrences["ro2"] = RegionOccurrence(
        occurrence_id="ro2", region_id="r1", state_id="s2",
        name="运行时控制区", summary="同一秒表控制组件的运行状态",
        variant_id="rv2",
    )
    ledger.regions["r1"].occurrence_ids.append("ro2")
    ledger.regions["r1"].variant_ids.append("rv2")
    ledger.regions["r1"].operation_ids.append("o2")
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r1", ["ro2"], ["o2"])
    ledger.operations["o2"] = Operation(
        "o2", "r1", "click", "开始按钮", "pending",
        source_occurrence_ids=["ro2"], variant_id="rv2",
        canonical_operation_id="co1",
    )
    ledger.canonical_operations["co1"].operation_ids.append("o2")

    projected_names = _projected_region_names(ledger)
    snapshot, lookup = _entry_snapshot(ledger, projected_names)

    assert projected_names["ro1"] == projected_names["ro2"]
    assert len(snapshot["entries"]) == 1
    assert snapshot["entries"][0]["source_state_ids"] == ["s1", "s2"]
    assert lookup["o1", "s1"] == lookup["o2", "s2"] == "co1"


def _ledger_with_current_canonical_binding(*, executable=True):
    ledger = _seed_ledger()
    held = TaskScheduler().choose(ledger)
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="运行状态", summary="控制区仍可见",
        screenshot_ref="screenshots/second.png", region_occurrence_ids=["ro2"],
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append("s2")
    ledger.occurrences["ro2"] = RegionOccurrence(
        occurrence_id="ro2", region_id="r1", state_id="s2",
        name="秒表显示与控制", summary="同一控制区的运行状态", variant_id="rv2",
    )
    ledger.regions["r1"].occurrence_ids.append("ro2")
    ledger.regions["r1"].variant_ids.append("rv2")
    ledger.regions["r1"].operation_ids.append("o2")
    ledger.regions["r1"].element_ids.append("el2")
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r1", ["ro2"], ["o2"], ["el2"])
    ledger.elements["el2"] = Element(
        "el2", "r1", "rv2", "开始按钮", ["o2"], ["ro2"])
    status = "pending" if executable else "deferred"
    ledger.operations["o2"] = Operation(
        "o2", "r1", "click", "开始按钮", status,
        source_occurrence_ids=["ro2"], variant_id="rv2",
        canonical_operation_id="co1", element_id="el2")
    ledger.canonical_operations["co1"].operation_ids.append("o2")
    ledger.tasks["t-current"] = Task(
        "t-current", "explore_operation", status, "s2", "o2",
        created_seq=99)
    ledger.current_state_id = "s2"
    return ledger, held


def _agent_context_for_task(ledger, task):
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "clocks"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = ""
    runtime.state_identity_rechecks = set()
    runtime.correction = ""
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    runtime.last_context_task_id = task.task_id
    return runtime._context(task, "target")


def test_active_task_uses_current_canonical_binding_without_route():
    ledger, held = _ledger_with_current_canonical_binding()
    scheduler = TaskScheduler()

    task = scheduler.choose(ledger)

    assert task.operation_id == "o2"
    assert held.status == "pending"
    assert ledger.current_task_id == "t-current"
    action = parse_turn(_turn(
        screen={**_known_screen(), "state_ref": "s2", "state_name": "运行状态"},
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o2",
        },
    ), has_pending_action=False).action

    class _Artifacts:
        @staticmethod
        def save_attempt_before(attempt_id, _screenshot):
            return f"action_attempts/{attempt_id}/before.png"

        @staticmethod
        def save_attempt_after(attempt_id, _screenshot):
            return f"action_attempts/{attempt_id}/after.png"

    class _Env:
        @staticmethod
        def step(_primitive, pause):
            assert pause == 2.0
            return {"screenshot": _png("white")}

    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger
    runtime.scheduler = scheduler
    runtime.artifacts = _Artifacts()
    runtime.env = _Env()
    runtime.actions_used = 0
    runtime.pending_attempt_id = ""
    runtime.pending_before = b""
    runtime.confirmed_state_id = "s2"
    runtime.confirmed_screenshot = _png("white")
    runtime.state_identity_rechecks = set()

    assert runtime._validate_action(task, action) == ""
    runtime._execute(task=task, action=action, screenshot=_png("white"))
    attempt = runtime.ledger.attempts[runtime.pending_attempt_id]
    assert attempt.task_id == "t-current"
    assert attempt.source_state_id == "s2"
    assert attempt.action["operation_ref"] == "o2"

    settled_turn = parse_turn(
        _turn(
            screen={
                **_known_screen(), "state_ref": "s2", "state_name": "运行状态",
            },
            previous={
                "attempt_ref": attempt.attempt_id,
                "outcome": "success",
                "task_result": "completed",
                "visible_result": "菜单已打开。",
                "corrected_target": "",
                "reason": "前后图确认当前本地菜单按钮已执行。",
            },
        ),
        has_pending_action=True,
        pending_attempt_id=attempt.attempt_id,
    )
    runtime._settle_pending(
        settled_turn, screenshot=_png("blue"), frame_ref="screenshots/after.png")
    assert attempt.after_ref == "action_attempts/a1/after.png"
    assert attempt.action["operation_ref"] == "o2"
    assert runtime.ledger.operations["o2"].result == (
        "前后图确认当前本地菜单按钮已执行。")
    assert scheduler.choose(runtime.ledger) is None
    assert runtime.ledger.operations["o2"].status == "verified"
    assert runtime.ledger.operations["o1"].status == "recorded"
    assert held.status == "done"


def test_agent_context_exposes_region_operation_with_current_element_binding():
    ledger, focus = _ledger_with_current_canonical_binding()
    ledger.tasks["t-current"].status = "done"
    focus.status = "active"
    ledger.operations[focus.operation_id].status = "active"
    ledger.current_task_id = focus.task_id
    ledger.attempts["a-current"] = ActionAttempt(
        "a-current", focus.task_id, "s2", "execute",
        {
            "kind": "click", "purpose": "execute",
            "target": "开始按钮", "point_1000": [500.0, 700.0],
            "text": "", "direction": "", "amount": 650,
            "operation_ref": "o2", "owner_ref": "el2",
        },
        "action_attempts/a-current/before.png",
        after_ref="action_attempts/a-current/after.png",
        outcome="success", visible_result="当前按钮已生效",
        target_state_id="s2",
    )
    context = _agent_context_for_task(ledger, focus)
    card = context["当前任务精确卡"]
    current_operation = context["当前页面已登记内容"]["regions"][0][
        "elements"][0]["operations"][0]
    receipt = context["当前焦点动作回执"][-1]

    assert card["region_ref"] == "r1"
    assert card["operation_ref"] == "co1"
    assert card["element_ref"] == "el2"
    assert "当前 State 已有同一稳定 Operation" in card["instruction"]
    assert "参数形式或代表值尚未确认" in card["instruction"]
    assert "required_variant_ref" not in card
    assert "required_occurrence_refs" not in card
    assert current_operation["operation_ref"] == "co1"
    assert "canonical_operation_ref" not in current_operation
    assert receipt["focus_operation_ref"] == "co1"
    assert receipt["actual_operation_ref"] == "co1"
    assert receipt["actual_element_ref"] == "el2"
    assert receipt["completed_focus"] is True


def test_recorded_current_binding_cannot_replace_task_source():
    ledger, focus = _ledger_with_current_canonical_binding()
    ledger.operations["o2"].status = "recorded"
    ledger.tasks["t-current"].status = "done"
    focus.status = "active"
    ledger.operations[focus.operation_id].status = "active"
    ledger.current_task_id = focus.task_id

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.platform = "desktop"
    card = runtime._task_view(focus)
    requested = ActionRequest(
        kind="click", purpose="", operation_ref="", owner_ref="el2",
        target="Alarms 页面",
        point_1000=(500.0, 100.0), text="", direction="", amount=650,
    )
    bound = runtime._bind_action(focus, requested)

    assert card["required_source_state_ref"] == "s1"
    assert card["element_ref"] == ""
    assert "当前 State 不能完成这个操作任务" in card["instruction"]
    assert "不能完成当前焦点" in runtime._validate_action(focus, bound)


def test_agent_context_keeps_context_specific_region_operations_separate():
    ledger, focus = _ledger_with_current_canonical_binding()
    ledger.canonical_operations["co1"].operation_ids.remove("o2")
    ledger.canonical_operations["co2"] = CanonicalOperation(
        "co2", "r1", "click", "打开当前页面专属功能", ["o2"])
    ledger.operations["o2"].canonical_operation_id = "co2"
    ledger.tasks["t-current"].status = "done"
    focus.status = "active"
    ledger.operations[focus.operation_id].status = "active"
    ledger.current_task_id = focus.task_id
    context = _agent_context_for_task(ledger, focus)
    card = context["当前任务精确卡"]
    current_operation = context["当前页面已登记内容"]["regions"][0][
        "elements"][0]["operations"][0]

    assert card["operation_ref"] == "co1"
    assert card["element_ref"] == ""
    assert current_operation["operation_ref"] == "co2"


def test_current_binding_context_drops_any_previous_task_correction():
    ledger, held = _ledger_with_current_canonical_binding()
    held.strategy = "上一任务要求返回旧状态。"
    ledger.attempts["a-old"] = ActionAttempt(
        "a-old", held.task_id, "s1", "recover",
        {"kind": "click", "purpose": "recover", "target": "旧任务恢复按钮"},
        "action_attempts/a-old/before.png",
        after_ref="action_attempts/a-old/after.png",
        outcome="no_effect", visible_result="上一任务恢复没有效果。",
        target_state_id="s1",
    )
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "clocks"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = ""
    runtime.state_identity_rechecks = set()
    runtime.correction = "上一任务的 page_report 不符合当前 State。"
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    runtime.last_context_task_id = held.task_id

    task = TaskScheduler().choose(ledger)
    context = runtime._context(task, "target")
    serialized = json.dumps(context, ensure_ascii=False)

    assert task.task_id == "t-current"
    assert "必须修正" not in context["状态栏"]
    assert "上一任务" not in serialized
    assert "旧任务恢复按钮" not in serialized
    assert context["当前页面已登记内容"]["state_ref"] == "s2"
    assert any(
        item["state_ref"] == "s1"
        for item in context["已知页面图"]["states"])


def test_same_task_context_keeps_its_correction():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "clocks"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = ""
    runtime.state_identity_rechecks = set()
    runtime.correction = "当前任务必须修正 page_report。"
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    runtime.last_context_task_id = task.task_id

    context = runtime._context(task, "target")

    assert "必须修正" in context["状态栏"]
    assert "page_report" in context["状态栏"]


def _focus_with_successful_nonfocus_attempt():
    ledger = _seed_ledger()
    focus = ledger.operation_task("o1")
    focus.status = "active"
    ledger.current_task_id = focus.task_id
    ledger.regions["r2"] = Region(
        "r2", "替代区块", "当前可见但不是焦点来源",
        operation_ids=["o2"], occurrence_ids=["ro2"],
        variant_ids=["rv2"], element_ids=["el2"])
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r2", ["ro2"], ["o2"], ["el2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r2", "s1", "替代区块", "当前可见但不是焦点来源",
        "rv2")
    ledger.states["s1"].region_occurrence_ids.append("ro2")
    ledger.elements["el2"] = Element(
        "el2", "r2", "rv2", "替代按钮", ["o2"], ["ro2"])
    ledger.operations["o2"] = Operation(
        "o2", "r2", "click", "替代按钮", "verified",
        source_occurrence_ids=["ro2"], result="替代入口已打开",
        variant_id="rv2", element_id="el2")
    ledger.attempts["a-nonfocus"] = ActionAttempt(
        "a-nonfocus", focus.task_id, "s1", "execute",
        {
            "kind": "click", "purpose": "execute",
            "target": "替代按钮", "point_1000": [100.0, 100.0],
            "text": "", "direction": "", "amount": 650,
            "operation_ref": "o2", "owner_ref": "el2",
        },
        "action_attempts/a-nonfocus/before.png",
        after_ref="action_attempts/a-nonfocus/after.png",
        outcome="success", visible_result="替代入口已打开",
        target_state_id="s1",
    )
    return ledger, focus


def test_no_effect_status_names_settled_attempt_and_actual_owner():
    ledger, focus = _focus_with_successful_nonfocus_attempt()
    attempt = ledger.attempts["a-nonfocus"]
    attempt.outcome = "no_effect"
    attempt.visible_result = "点击后界面没有变化"

    status = render_status_bar(
        ledger, focus, system_scope="target",
        pending_attempt_id="",
    )

    assert "a-nonfocus 已结算为 no_effect" in status
    assert "previous_action 必须为 null" in status
    assert "上次实际 owner_ref=el2" in status


def test_no_effect_budget_counts_current_canonical_binding_per_source_state():
    ledger, focus = _ledger_with_current_canonical_binding()
    ledger.tasks["t-current"].status = "done"
    focus.status = "active"
    ledger.operations[focus.operation_id].status = "active"
    ledger.current_task_id = focus.task_id
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()

    def add_no_effect(attempt_id, source_state_id, operation_id, owner_ref):
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id, focus.task_id, source_state_id, "execute",
            {
                "kind": "click", "purpose": "execute",
                "target": "开始按钮", "point_1000": [500.0, 700.0],
                "text": "", "direction": "", "amount": 650,
                "operation_ref": operation_id, "owner_ref": owner_ref,
            },
            f"action_attempts/{attempt_id}/before.png",
            after_ref=f"action_attempts/{attempt_id}/after.png",
            outcome="no_effect", visible_result="点击后界面没有变化",
            target_state_id=source_state_id,
        )

    add_no_effect("a-old", "s1", "o1", "el1")
    add_no_effect("a-current-1", "s2", "o2", "el2")

    assert runtime._fail_repeated_no_effect_operation(focus) is False
    assert focus.status == "active"

    add_no_effect("a-current-2", "s2", "o2", "el2")

    assert runtime._fail_repeated_no_effect_operation(focus) is True
    assert focus.status == "failed"
    event = ledger.events[-1]
    assert event["kind"] == "operation_no_effect_retry_exhausted"
    assert event["payload"]["canonical_operation_id"] == "co1"
    assert event["payload"]["actual_operation_id"] == "o2"
    assert event["payload"]["source_state_id"] == "s2"
    assert event["payload"]["attempt_count"] == 2


def test_context_exposes_exact_focus_refs_and_actual_action_receipt():
    ledger, focus = _focus_with_successful_nonfocus_attempt()
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "clocks"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = ""
    runtime.state_identity_rechecks = set()
    runtime.correction = ""
    runtime.rejection_task_id = ""
    runtime.rejection_issue = ""
    runtime.rejection_streak = 0
    runtime.last_context_task_id = focus.task_id

    context = runtime._context(focus, "target")
    card = context["当前任务精确卡"]
    receipt = context["当前焦点动作回执"][-1]

    assert card["operation_ref"] == "co1"
    assert card["region_ref"] == "r1"
    assert card["element_ref"] == "el1"
    assert card["required_region_ref"] == "r1"
    assert "required_variant_ref" not in card
    assert "required_occurrence_refs" not in card
    assert card["current_state_ref"] == "s1"
    assert card["source_state_refs"] == ["s1"]
    assert "at_source_state" not in card
    assert receipt == {
        "attempt_ref": "a-nonfocus",
        "focus_operation_ref": "co1",
        "actual_operation_ref": "o2",
        "actual_region_ref": "r2",
        "actual_element_ref": "el2",
        "source_state_ref": "s1",
        "target_state_ref": "s1",
        "outcome": "success",
        "visible_result": "替代入口已打开",
        "completed_focus": False,
    }


def test_successful_nonfocus_operation_cannot_repeat_within_focus():
    ledger, focus = _focus_with_successful_nonfocus_attempt()
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.platform = "desktop"
    repeated = ActionRequest(
        kind="click", purpose="execute", target="替代按钮",
        point_1000=[800.0, 700.0], text="", direction="", amount=650,
        operation_ref="o2", owner_ref="el2",
    )

    issue = runtime._validate_action(focus, repeated)

    assert "实际 Operation o2 已在当前焦点中成功执行" in issue
    assert "焦点 Operation o1" in issue
    assert "返回来源 State s1" in issue


def test_task_target_at_source_state_cannot_be_mislabeled_as_route():
    ledger, _held = _ledger_with_current_canonical_binding()
    task = TaskScheduler().choose(ledger)
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger
    action = parse_turn(_turn(
        screen={**_known_screen(), "state_ref": "s2", "state_name": "运行状态"},
        action={
            "kind": "click", "purpose": "route", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "",
        },
    ), has_pending_action=False).action

    issue = runtime._validate_action(task, action)

    assert "purpose=execute" in issue
    assert "operation_ref=o2" in issue


def test_active_task_routes_when_current_canonical_binding_is_deferred():
    ledger, held = _ledger_with_current_canonical_binding(executable=False)
    task = TaskScheduler().choose(ledger)
    action = parse_turn(_turn(
        screen={**_known_screen(), "state_ref": "s2", "state_name": "运行状态"},
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    ), has_pending_action=False).action
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger

    assert task is held
    assert "请先用 route" in runtime._validate_action(task, action)


@pytest.mark.parametrize("boundary", ["cross_region", "unconfirmed_canonical"])
def test_active_task_does_not_switch_without_same_region_confirmed_canonical(
    boundary,
):
    ledger, held = _ledger_with_current_canonical_binding()
    if boundary == "cross_region":
        ledger.regions["r2"] = Region(
            "r2", "Other Region", "不同规范区块",
            operation_ids=["o2"], occurrence_ids=["ro2"],
            variant_ids=["rv2"], element_ids=["el2"])
        ledger.regions["r1"].operation_ids.remove("o2")
        ledger.regions["r1"].occurrence_ids.remove("ro2")
        ledger.regions["r1"].variant_ids.remove("rv2")
        ledger.regions["r1"].element_ids.remove("el2")
        ledger.operations["o2"].region_id = "r2"
        ledger.occurrences["ro2"].region_id = "r2"
        ledger.region_variants["rv2"].region_id = "r2"
        ledger.elements["el2"].region_id = "r2"
    else:
        ledger.canonical_operations["co1"].operation_ids.remove("o2")
        ledger.canonical_operations["co2"] = CanonicalOperation(
            "co2", "r1", "click", "开始按钮", ["o2"])
        ledger.operations["o2"].canonical_operation_id = "co2"

    assert TaskScheduler().choose(ledger) is held
    assert ledger.current_task_id == held.task_id


def test_operation_kind_mismatch_names_the_only_valid_choices():
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = ledger
    action = parse_turn(_turn(
        screen=_known_screen(),
        action={
            "kind": "input_text", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "test", "direction": "",
            "amount": 650, "operation_ref": task.operation_id,
        },
    ), has_pending_action=False).action

    issue = runtime._validate_action(task, action)

    assert "kind=click、purpose=execute" in issue
    assert f"operation_ref={task.operation_id}" in issue
    assert "current_task_result=failed" in issue
    assert "准备动作请用 route" not in issue


def test_main_prompt_limits_explore_to_task_capability_surfaces():
    assert "出现新的视觉结构本身不足以设为 explore" in MAIN_SYSTEM_PROMPT
    assert "不能因为入口会打开新对话框或页面就全部 explore" in MAIN_SYSTEM_PROMPT
    assert "设置、偏好、账户、权限、同步" in MAIN_SYSTEM_PROMPT
    assert "只展示说明、参考、帮助、快捷键文档" in MAIN_SYSTEM_PROMPT
    assert "搜索或筛选若只改变同质数据项的可见范围" in MAIN_SYSTEM_PROMPT


def test_contract_allows_empty_input_text():
    assert "“已知”只指输入的已知页面图" in MAIN_SYSTEM_PROMPT
    assert "目标 Page 尚未在图中，必须 explore" in MAIN_SYSTEM_PROMPT
    assert "“日历”和“联系人”主导航必须 explore" in MAIN_SYSTEM_PROMPT
    assert "当前“收件箱”才可 record" in MAIN_SYSTEM_PROMPT
    assert "打开菜单后先把菜单及全部稳定菜单项清点为新 State" in MAIN_SYSTEM_PROMPT
    assert "首个 page_report 覆盖首帧中当前 active surface 的全部稳定结构" \
        in MAIN_SYSTEM_PROMPT
    assert "之后的 survey 帧只补报新发现或变化" in MAIN_SYSTEM_PROMPT
    assert "会解锁后续核心操作的前置输入仅标为 record" in MAIN_SYSTEM_PROMPT
    assert "当前截图中不存在、只在旧截图出现过的目标" in MAIN_SYSTEM_PROMPT
    assert "仅翻页、切换显示方式、选择同质值" in MAIN_SYSTEM_PROMPT
    assert "只有最新截图出现内容截断、滚动条" in MAIN_SYSTEM_PROMPT
    assert "普通选项本身仍应 record" in MAIN_SYSTEM_PROMPT
    assert "任何 scroll 都必须填可见且已登记的 region_ref" \
        in MAIN_SYSTEM_PROMPT
    assert "action 不输出 Operation/Task 编号或动作 purpose" in MAIN_SYSTEM_PROMPT
    assert "即使控件未被几何遮挡" in MAIN_SYSTEM_PROMPT
    assert "hover 和 scroll 都必须填写当前截图中的 point_1000" in MAIN_SYSTEM_PROMPT
    assert "只有 back/wait 可为 null" in MAIN_SYSTEM_PROMPT
    pending_status = render_status_bar(
        ExplorationLedger(), None, system_scope="target",
        pending_attempt_id="a1",
    )
    assert "app_scope=target_app 时 screen 必须非空" in pending_status
    assert "previous_action 必须结算 a1" in pending_status
    assert "a1 已由框架真实执行" in pending_status
    assert "previous_action.attempt_ref 必须原样填 a1" in pending_status
    assert "无可见变化也填 no_effect" in pending_status

    idle_status = render_status_bar(
        ExplorationLedger(), None, system_scope="target")
    assert "没有待结算动作，previous_action 必须为 null" in idle_status

    active_ledger = _seed_ledger()
    active_task = TaskScheduler().choose(active_ledger)
    active_task.attempt_count = 1
    active_ledger.attempts["a1"] = ActionAttempt(
        attempt_id="a1", task_id=active_task.task_id,
        source_state_id="s1", purpose="execute", action={},
        before_ref="before.png", after_ref="after.png",
        outcome="no_effect", target_state_id="s1",
    )
    active_status = render_status_bar(
        active_ledger, active_task, system_scope="target")
    assert "a1 已结算为 no_effect" in active_status
    assert "当前操作任务仍未结束" in active_status
    assert "达到确定性上限后框架会保留 failed gap" in active_status

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = active_ledger
    operation_view = runtime._task_view(active_task)
    assert "可见且能直接接收交互" in operation_view["instruction"]
    assert "即使控件未被几何遮挡" in operation_view["instruction"]

    runtime.ledger = ExplorationLedger()
    runtime.ledger.current_state_id = "s1"
    completion_view = runtime._task_view(None)
    assert completion_view["kind"] == "completion_check"
    assert "任务队列为空只表示已登记账本闭合" in completion_view["instruction"]

    stale = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a3",
            "outcome": "success",
            "task_result": "completed",
            "visible_result": "关闭了上一轮菜单。",
            "reason": "这是上一动作的结果。",
        },
    )
    with pytest.raises(ValueError, match="pending a4, got a3"):
        parse_turn(
            stale,
            has_pending_action=True,
            pending_attempt_id="a4",
        )

    with pytest.raises(ValueError, match="purpose=execute"):
        parse_turn(_turn(
            screen=_known_screen(), current_task_result="completed"),
            has_pending_action=False,
        )

    conclusive_no_effect = parse_turn(_turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "outcome": "no_effect",
            "task_result": "completed",
            "visible_result": "列表没有位移，底部边界仍完整可见。",
            "reason": "无变化本身证明当前视口没有更多可滚动内容。",
        },
    ), has_pending_action=True, pending_attempt_id="a1")
    assert conclusive_no_effect.previous_action.task_result == "completed"

    with pytest.raises(ValueError, match="conclusive no_effect"):
        parse_turn(_turn(
            screen=_known_screen(),
            previous={
                "attempt_ref": "a1",
                "outcome": "failed",
                "task_result": "completed",
                "visible_result": "动作执行失败。",
                "reason": "没有取得可判断结果。",
            },
        ), has_pending_action=True, pending_attempt_id="a1")

    redundant_terminal = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "outcome": "no_effect",
            "task_result": "failed",
            "visible_result": "多次尝试后仍无可见变化。",
            "reason": "当前动作已经由本次前后图结算为失败。",
        },
        current_task_result="failed",
    )
    normalized = parse_turn(
        redundant_terminal,
        has_pending_action=True,
        pending_attempt_id="a1",
    )
    assert normalized.previous_action.task_result == "failed"
    assert normalized.current_task_result == ""

    conflicting_terminal = {
        **redundant_terminal,
        "current_task_result": "deferred",
    }
    with pytest.raises(ValueError, match="requires no pending action"):
        parse_turn(
            conflicting_terminal,
            has_pending_action=True,
            pending_attempt_id="a1",
        )

    raw = _turn(
        screen=_new_screen(),
        page_report=_report(),
        action={
            "kind": "input_text",
            "purpose": "survey",
            "target": "搜索框",
            "point_1000": [500, 300],
            "text": "",
            "direction": "",
            "amount": None,
            "operation_ref": "",
        },
    )
    action = parse_turn(raw, has_pending_action=False).action
    assert action.text == ""
    assert action.amount == 650

    invented = parse_turn(_turn(screen={
        **_new_screen(), "page_ref": "model_page", "state_ref": "model_state",
    }), has_pending_action=False).screen
    assert invented.page_ref == "model_page"
    assert invented.state_ref == "model_state"

    new_state = parse_turn(_turn(screen={
        **_known_screen(), "identity": "new_state", "state_ref": "model_state",
    }), has_pending_action=False).screen
    assert new_state.page_ref == "p1"
    assert new_state.state_ref == "model_state"

    invalid_report = _report()
    invalid_report["regions"][0]["operations"][0]["action"] = "打开"
    with pytest.raises(ValueError, match="operation.action is invalid"):
        parse_turn(
            _turn(screen=_new_screen(), page_report=invalid_report),
            has_pending_action=False,
        )


def test_page_inventory_creates_tasks_and_preserves_offscreen_facts():
    ledger = _seed_ledger()
    repeated = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_known_screen(), "identity": "new_page",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/repeated.png",
    )
    assert repeated.ok
    assert repeated.created_state is False
    assert repeated.page_id == "p1"
    assert repeated.state_id == "s1"
    assert len(repeated.ledger.pages) == 1
    assert len(repeated.ledger.states) == 1

    same_name_new_page = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(),
            "page_ref": "",
            "state_ref": "",
            "state_name": "另一个状态",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/same-name.png",
    )
    assert not same_name_new_page.ok
    assert "p1（Stopwatch）" in same_name_new_page.issue
    assert "identity=known" in same_name_new_page.issue
    assert len(same_name_new_page.ledger.pages) == 1
    assert len(same_name_new_page.ledger.states) == 1

    assert ledger.states["s1"].survey_complete is True
    assert ledger.operations["o1"].status == "pending"
    assert ledger.operation_task("o1").status == "pending"

    downgrade = _report()
    downgrade["regions"][0]["operations"][0]["handling"] = "record"
    downgrade_report = parse_turn(
        _turn(screen=_known_screen(), page_report=downgrade),
        has_pending_action=False,
    ).page_report
    preserved = apply_page_report(
        ledger, state_id="s1", report=downgrade_report)
    assert preserved.ok
    assert preserved.ledger.operations["o1"].status == "pending"
    assert preserved.ledger.operation_task("o1").status == "pending"

    deferred = ledger.clone()
    deferred.operations["o1"].status = "deferred"
    deferred.operation_task("o1").status = "deferred"
    deferred.current_task_id = ""
    revisited = TaskScheduler().choose(deferred)
    assert revisited.operation_id == "o1"
    assert revisited.status == "active"
    task_view_runtime = object.__new__(ExplorationRuntime)
    task_view_runtime.ledger = deferred
    assert "不能再次 deferred" in task_view_runtime._task_view(
        revisited)["instruction"]

    routed = ledger.clone()
    routed.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="运行中",
        summary="秒表运行后的状态", screenshot_ref="screenshots/running.png",
        survey_complete=True, inventory_passes=2,
    )
    routed.pages["p1"].state_ids.append("s2")
    routed.transitions.append(Transition(
        transition_id="e1", source_state_id="s1", target_state_id="s2",
        attempt_id="a1", action={"kind": "click", "target": "开始按钮"},
        visible_result="秒表开始运行",
    ))
    routed.current_state_id = "s2"
    routed.current_task_id = ""
    chosen = TaskScheduler().choose(routed)
    assert chosen.operation_id == "o1"
    assert chosen.status == "active"

    representative = parse_turn(
        _turn(screen=_known_screen(), page_report={
            "regions": [{
                "name": "秒表显示与控制",
                "summary": "同质列表使用了另一条可见样本",
                "operations": [{
                    "action": "click", "target": "任一同质运行项",
                    "handling": "explore", "reason": "代表同一种列表操作。",
                }],
            }],
            "survey_complete": True,
            "coverage_note": "同质样本变化，但操作角色未变化。",
        }),
        has_pending_action=False,
    ).page_report
    rebound = apply_page_report(ledger, state_id="s1", report=representative)
    assert rebound.ok
    assert len(rebound.ledger.operations) == 1
    assert rebound.ledger.operations["o1"].target == "任一同质运行项"
    assert rebound.ledger.canonical_operations["co1"].target == (
        "任一同质运行项")

    incomplete_report = parse_turn(
        _turn(screen=_known_screen(), page_report=_report(include_start=False)),
        has_pending_action=False,
    ).page_report
    incremental = apply_page_report(
        ledger, state_id="s1", report=incomplete_report)

    assert incremental.ok is True
    assert incremental.ledger.operations["o1"].status == "pending"


def test_single_element_region_and_region_operation_stay_distinct():
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen()), has_pending_action=False).screen
    bound = bind_screen(
        ledger, screen, screenshot_ref="screenshots/single-button.png")
    report = parse_turn(_turn(screen=_known_screen(), page_report={
        "regions": [{
            "name": "横向计时卡片",
            "summary": "一个可横向滑动的计时功能区块",
            "elements": [{
                "name": "开始按钮",
                "operations": [{
                    "action": "click", "target": "开始计时按钮",
                    "handling": "explore", "reason": "会改变计时状态。",
                }],
            }],
            "region_operations": [{
                "action": "scroll", "direction": "left",
                "target": "横向计时卡片",
                "handling": "explore", "reason": "可查看下一张卡片。",
            }],
        }],
        "survey_complete": True,
        "coverage_note": "单按钮 Region 及其横向滑动均已登记。",
    }), has_pending_action=False).page_report

    applied = apply_page_report(bound.ledger, state_id="s1", report=report)

    assert applied.ok
    assert len(applied.ledger.regions) == 1
    assert len(applied.ledger.elements) == 1
    element = next(iter(applied.ledger.elements.values()))
    element_operation = applied.ledger.operations[element.operation_ids[0]]
    region_operation = next(
        item for item in applied.ledger.operations.values()
        if item.scope == "region")
    assert element_operation.scope == "element"
    assert element_operation.element_id == element.element_id
    assert region_operation.element_id == ""
    assert region_operation.direction == "left"
    assert set(applied.ledger.regions["r1"].operation_ids) == {
        element_operation.operation_id, region_operation.operation_id}
    projected_names = _projected_region_names(applied.ledger)
    entries, _lookup = _entry_snapshot(applied.ledger, projected_names)
    entry_by_scope = {
        item["operation_scope"]: item for item in entries["entries"]}
    assert entry_by_scope["element"]["subject"] == "开始按钮"
    assert entry_by_scope["region"]["subject"] == "横向计时卡片"
    assert entry_by_scope["region"]["direction"] == "left"
    region_group = _region_snapshot(
        applied.ledger, projected_names)["region_groups"]["groups"][0]
    assert region_group["element_refs"] == [element.element_id]
    assert region_group["region_operation_refs"] == [
        region_operation.operation_id]
    assert set(region_group["capability_operation_refs"]) == {
        element_operation.operation_id, region_operation.operation_id}

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = applied.ledger
    runtime.platform = "mobile"
    task = applied.ledger.operation_task(region_operation.operation_id)
    task.status = "active"
    runtime.ledger.current_task_id = task.task_id
    issue = runtime._validate_action(task, ActionRequest(
        kind="scroll", purpose="execute", target="横向计时卡片",
        point_1000=None, text="", direction="right", amount=650,
        operation_ref=region_operation.operation_id, owner_ref="r1",
    ))
    assert "RegionOperation 方向不一致" in issue

    incremental_report = parse_turn(_turn(
        screen=_known_screen(), page_report={
            "regions": [{
                "name": "横向计时卡片",
                "summary": "滑动后显示了另一个控件",
                "elements": [{
                    "name": "重置按钮",
                    "operations": [{
                        "action": "click", "target": "重置计时按钮",
                        "handling": "record", "reason": "直接效果清楚。",
                    }],
                }],
                "region_operations": [],
            }],
            "survey_complete": True,
            "coverage_note": "只补报新显露的 Element。",
        }), has_pending_action=False).page_report
    incremental = apply_page_report(
        applied.ledger, state_id="s1", report=incremental_report)
    assert incremental.ok
    assert len(incremental.ledger.elements) == 2
    assert element_operation.operation_id in incremental.ledger.operations


def test_known_variant_refs_prevent_element_name_drift():
    ledger = _seed_ledger()
    existing_element = next(iter(ledger.elements.values()))
    existing_operation = next(iter(ledger.operations.values()))
    existing_canonical = existing_operation.canonical_operation_id
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "region_ref": "r1",
            "name": "改写后的秒表控制区名称",
            "summary": "同一已知区块",
            "elements": [{
                "element_ref": existing_element.element_id,
                "name": "改写后的开始控件名称",
                "operations": [{
                    "action": "click", "target": "开始秒表计时",
                    "handling": "explore", "reason": "同一个已知按钮。",
                }],
            }],
            "region_operations": [],
        }],
        "survey_complete": True,
        "coverage_note": "使用已有ref更新已知对象。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report

    applied = apply_page_report(ledger, state_id="s1", report=report)

    assert applied.ok
    assert list(applied.ledger.elements) == [existing_element.element_id]
    assert list(applied.ledger.operations) == [existing_operation.operation_id]
    assert applied.ledger.operations[
        existing_operation.operation_id].canonical_operation_id == (
            existing_canonical)


def test_known_variant_rejects_element_ref_from_another_variant():
    ledger = _seed_ledger()
    ledger.region_variants["rv-other"] = RegionVariant("rv-other", "r1")
    ledger.elements["el-other"] = Element(
        "el-other", "r1", "rv-other", "其他状态按钮")
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "region_ref": "r1", "name": "秒表显示与控制",
            "summary": "当前状态", "elements": [{
                "element_ref": "el-other", "name": "错误按钮",
                "operations": [{
                    "action": "click", "target": "错误按钮",
                    "handling": "record", "reason": "错误跨Variant引用。",
                }],
            }], "region_operations": [],
        }],
        "survey_complete": True, "coverage_note": "错误引用。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report

    applied = apply_page_report(ledger, state_id="s1", report=report)

    assert applied.ok is False
    assert "element_ref" in applied.issue
    assert "el-other" in applied.issue


@pytest.mark.parametrize(("decision", "expected_new_elements"), [
    ("reuse", 0),
    ("new", 1),
])
def test_known_variant_blank_element_is_reviewed_before_write(
        decision, expected_new_elements):
    ledger = _seed_ledger()
    existing_element = next(iter(ledger.elements.values()))
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "region_ref": "r1", "name": "秒表显示与控制",
            "summary": "同一已知区块", "elements": [{
                "element_ref": "", "name": "重新描述的开始控件组",
                "operations": [{
                    "action": "click", "target": "开始秒表计时",
                    "handling": "explore", "reason": "候选按钮。",
                }],
            }], "region_operations": [],
        }],
        "survey_complete": True, "coverage_note": "增量候选。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    class _ElementAgent:
        def __init__(self):
            self.calls = []

        def review_element_identities(self, **kwargs):
            self.calls.append(kwargs)
            return {"decisions": [{
                "candidate_index": 0,
                "decision": decision,
                "known_element_ref": (
                    existing_element.element_id if decision == "reuse" else ""),
                "reason": "当前Variant内的Element判断。",
            }], "reason": "批量判断完成。"}

    runtime.agent = _ElementAgent()
    resolved = runtime._review_page_report_element_candidates(
        report=report, state_id="s1", screenshot=b"current")
    applied = apply_page_report(
        ledger, state_id="s1", report=resolved,
        screenshot_ref="screenshots/current.png")

    assert len(runtime.agent.calls) == 1
    assert len(runtime.agent.calls[0]["payload"]["candidate_elements"]) == 1
    assert applied.ok
    assert len(applied.ledger.elements) == 1 + expected_new_elements
    if decision == "reuse":
        assert resolved.regions[0].elements[0].element_ref == (
            existing_element.element_id)


def test_known_variant_uncertain_element_candidate_fails_closed():
    ledger = _seed_ledger()
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "region_ref": "r1", "name": "秒表显示与控制",
            "summary": "同一已知区块", "elements": [{
                "element_ref": "", "name": "歧义候选",
                "operations": [{
                    "action": "click", "target": "开始秒表计时",
                    "handling": "record", "reason": "尚不确定。",
                }],
            }], "region_operations": [],
        }],
        "survey_complete": True, "coverage_note": "歧义候选。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    class _UncertainAgent:
        @staticmethod
        def review_element_identities(**_kwargs):
            return {"decisions": [{
                "candidate_index": 0, "decision": "uncertain",
                "known_element_ref": "", "reason": "无法确定。",
            }], "reason": "存在歧义。"}

    runtime.agent = _UncertainAgent()
    with pytest.raises(ValueError, match="Element candidate remains uncertain"):
        runtime._review_page_report_element_candidates(
            report=report, state_id="s1", screenshot=b"current")


def test_new_state_old_refs_become_reviewed_candidates():
    ledger = _seed_ledger()
    ledger.pages["p1"].state_ids.append("s2")
    ledger.states["s2"] = PageState(
        "s2", "p1", "新状态", "同页新状态", "screenshots/s2.png")
    raw = _turn(screen={
        **_known_screen(), "state_ref": "s2", "state_name": "新状态",
    }, page_report={
        "regions": [{
            "region_ref": "r1", "name": "秒表显示与控制",
            "summary": "延续的已知Region", "elements": [{
                "element_ref": "el1", "name": "开始按钮",
                "operations": [{
                    "action": "click", "target": "开始按钮",
                    "handling": "record", "reason": "旧Variant提示。",
                }],
            }], "region_operations": [],
        }],
        "survey_complete": True, "coverage_note": "新State首帧。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    normalized = runtime._normalize_page_report_refs_for_state(
        report=report, state_id="s2", screen_identity="new_state")

    assert normalized.regions[0].region_ref == ""
    assert normalized.regions[0].elements[0].element_ref == ""
    assert any(
        item["kind"] == "new_state_inventory_refs_deferred"
        and item["payload"]["suggested_region_ref"] == "r1"
        for item in ledger.events)


def test_known_state_wrong_refs_are_not_normalized_away():
    ledger = _seed_ledger()
    raw = _turn(screen=_known_screen(), page_report={
        "regions": [{
            "region_ref": "r-missing", "name": "错误Region",
            "summary": "错误引用", "elements": [{
                "element_ref": "el1", "name": "开始按钮",
                "operations": [],
            }], "region_operations": [],
        }],
        "survey_complete": True, "coverage_note": "错误引用。",
    })
    report = parse_turn(raw, has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger

    normalized = runtime._normalize_page_report_refs_for_state(
        report=report, state_id="s1", screen_identity="known")
    applied = apply_page_report(ledger, state_id="s1", report=normalized)

    assert normalized.regions[0].region_ref == "r-missing"
    assert applied.ok is False


def test_vertical_region_scroll_is_recorded_without_duplicate_operation_task():
    ledger = ExplorationLedger()
    screen = parse_turn(
        _turn(screen=_new_screen()), has_pending_action=False).screen
    bound = bind_screen(
        ledger, screen, screenshot_ref="screenshots/vertical-list.png")
    report = parse_turn(_turn(screen=_known_screen(), page_report={
        "regions": [{
            "name": "声音列表",
            "summary": "可纵向调查的连续声音列表",
            "elements": [],
            "region_operations": [{
                "action": "scroll", "direction": "down",
                "target": "声音列表",
                "handling": "explore", "reason": "调查视口下方的内容。",
            }],
        }],
        "survey_complete": False,
        "coverage_note": "仍需向下调查。",
    }), has_pending_action=False).page_report

    applied = apply_page_report(bound.ledger, state_id="s1", report=report)

    assert applied.ok
    operation = next(iter(applied.ledger.operations.values()))
    assert operation.scope == "region"
    assert operation.direction == "down"
    assert operation.status == "recorded"
    assert applied.ledger.operation_task(operation.operation_id) is None
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = applied.ledger
    task = applied.ledger.survey_task("s1")
    assert "普通纵向 Region scroll 用 handling=record" in runtime._task_view(
        task)["instruction"]
    assert "完整静态视图直接 survey_complete=true" in runtime._task_view(
        task)["instruction"]
    assert "survey_complete=true 时 action 必须为 null" in runtime._task_view(
        task)["instruction"]


def test_vertical_region_survey_handling_is_normalized_but_horizontal_is_not():
    report = {
        "regions": [{
            "name": "设置列表",
            "summary": "包含被底部截断的连续设置项。",
            "operations": [{
                "action": "scroll", "direction": "down",
                "target": "设置列表内容",
                "handling": "survey", "reason": "继续清点下方内容。",
            }],
        }],
        "survey_complete": False,
        "coverage_note": "底部仍有截断内容。",
    }
    parsed = parse_turn(
        _turn(screen=_new_screen(), page_report=report),
        has_pending_action=False,
    )

    operation = parsed.page_report.regions[0].region_operations[0]
    assert operation.direction == "down"
    assert operation.handling == "record"

    report["regions"][0]["operations"][0]["direction"] = "left"
    with pytest.raises(ValueError, match="operation.handling is invalid"):
        parse_turn(
            _turn(screen=_new_screen(), page_report=report),
            has_pending_action=False,
        )


def test_incremental_report_cannot_reopen_completed_state_survey():
    ledger = _seed_ledger()
    report = _report(include_start=False)
    report["survey_complete"] = False
    report["coverage_note"] = "回访时补报新事实，不重新调查已完成页面。"
    incremental = parse_turn(
        _turn(screen=_known_screen(), page_report=report),
        has_pending_action=False,
    ).page_report

    applied = apply_page_report(
        ledger, state_id="s1", report=incremental)

    assert applied.ok
    assert applied.ledger.states["s1"].survey_complete is True
    assert applied.ledger.states["s1"].inventory_passes >= 1
    assert applied.ledger.survey_task("s1").status == "done"
    assert any(
        event["kind"] == "survey_completion_preserved"
        for event in applied.ledger.events
    )

def test_main_context_sends_routes_only_when_current_task_needs_navigation():
    ledger = _seed_ledger()
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p1", name="运行中",
        summary="另一状态", screenshot_ref="screenshots/running.png",
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append("s2")
    ledger.transitions.append(Transition(
        transition_id="e1", source_state_id="s1", target_state_id="s2",
        attempt_id="a1", action={"kind": "click", "target": "开始按钮"},
        visible_result="进入运行中状态",
    ))
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.app_name = "clocks"
    runtime.platform = "desktop"
    runtime.pending_attempt_id = ""
    runtime.correction = ""
    runtime.rejection_streak = 0
    runtime.rejection_task_id = ""
    task = ledger.operation_task("o1")

    ledger.current_state_id = "s1"
    at_source = runtime._context(task, "target")
    assert at_source["已知页面图"]["connections"] == []

    ledger.current_state_id = "s2"
    away = runtime._context(task, "target")
    assert away["已知页面图"]["connections"] == [{
        "from": "s1", "to": "s2", "action": "开始按钮"}]


def test_region_merge_reuses_only_reviewed_same_action_operations():
    ledger = _seed_ledger()
    ledger.operations["o1"].status = "deferred"
    ledger.operation_task("o1").status = "deferred"
    second = bind_screen(
        ledger,
        parse_turn(
            _turn(screen={
                **_new_screen(),
                "page_name": "Alarms",
                "page_summary": "闹钟页面",
                "state_name": "空列表",
                "state_summary": "尚无闹钟",
            }, page_report=_report()),
            has_pending_action=False,
        ).screen,
        screenshot_ref="screenshots/second.png",
    )
    second_report = parse_turn(
        _turn(screen={
            **_known_screen(), "page_ref": "p2", "page_name": "Alarms",
            "page_summary": "闹钟页面", "state_ref": "s2",
            "state_name": "空列表", "state_summary": "尚无闹钟",
        }, page_report={
            "regions": [{
                "name": "秒表显示与控制的另一次划分",
                "summary": "测试共享区块",
                "operations": [
                    {"action": "click", "target": "开始按钮", "handling": "record",
                     "reason": "与已有操作精确一致，当前只需记录。"},
                    {"action": "long_press", "target": "开始按钮", "handling": "explore",
                     "reason": "动作不同，不能自动复用。"},
                ],
            }],
            "survey_complete": True,
            "coverage_note": "测试清单完整。",
        }),
        has_pending_action=False,
    ).page_report
    applied = apply_page_report(second.ledger, state_id="s2", report=second_report)
    with pytest.raises(ValueError, match="exact action"):
        merge_region_identity(
            applied.ledger,
            current_region_ids=["r2"],
            known_region_id="r1",
            shared_operations={"o3": "o1"},
            reason="动作不同，不能复用。",
        )
    merged = merge_region_identity(
        applied.ledger,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={"o2": "o1"},
        reason="模型确认是同一完整功能组件。",
    )

    operations = merged.region_operations("r1")
    assert [(item.action, item.target) for item in operations] == [
        ("click", "开始按钮"), ("click", "开始按钮"),
        ("long_press", "开始按钮")]
    assert operations[0].status == "deferred"
    assert merged.operation_task("o1").status == "deferred"
    assert operations[1].status == "recorded"
    assert operations[0].canonical_operation_id == (
        operations[1].canonical_operation_id)
    assert operations[2].canonical_operation_id != (
        operations[0].canonical_operation_id)
    assert len(merged.regions["r1"].variant_ids) == 2


def test_region_merge_coalesces_reconstructed_fragments_into_state_variant():
    ledger = _seed_ledger()
    ledger.regions["r1"].name = "Alarm List"
    ledger.regions["r1"].summary = "完整闹钟列表"
    ledger.operations["o1"].target = "任一闹钟开关"
    ledger.canonical_operations["co1"].target = "任一闹钟开关"
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(), "identity": "new_state", "page_ref": "p1",
            "state_name": "一个条目已展开",
            "state_summary": "同一列表包含展开条目和折叠条目",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/expanded.png",
    )
    assert second.ok, second.issue
    report = parse_turn(_turn(
        screen=_known_screen(),
        page_report={
            "regions": [
                {
                    "name": "展开条目片段",
                    "summary": "完整列表中的展开条目",
                    "operations": [
                        {"action": "click", "target": "Work 闹钟开关",
                         "handling": "explore", "reason": "切换闹钟。"},
                        {"action": "click", "target": "暂停闹钟",
                         "handling": "explore", "reason": "打开暂停设置。"},
                    ],
                },
                {
                    "name": "折叠条目片段",
                    "summary": "完整列表中的其余折叠条目",
                    "operations": [{
                        "action": "click", "target": "9:00 闹钟开关",
                        "handling": "explore", "reason": "切换闹钟。",
                    }],
                },
            ],
            "survey_complete": True,
            "coverage_note": "两个片段共同覆盖完整列表。",
        },
    ), has_pending_action=False).page_report
    applied_result = apply_page_report(
        second.ledger, state_id=second.state_id, report=report)
    assert applied_result.ok, applied_result.issue
    applied = applied_result.ledger
    expanded_region = next(
        item for item in applied.regions.values()
        if item.name == "展开条目片段")
    collapsed_region = next(
        item for item in applied.regions.values()
        if item.name == "折叠条目片段")
    expanded_toggle, pause_operation = expanded_region.operation_ids
    collapsed_toggle = collapsed_region.operation_ids[0]

    merged = merge_region_identity(
        applied,
        current_region_ids=[
            expanded_region.region_id, collapsed_region.region_id],
        known_region_id="r1",
        shared_operations={
            expanded_toggle: "o1",
            collapsed_toggle: "o1",
        },
        reason="两个当前片段共同重构同一完整列表。",
    )

    assert list(merged.regions) == ["r1"]
    assert len(merged.regions["r1"].variant_ids) == 2
    current_occurrences = merged.state_occurrences(second.state_id)
    assert len(current_occurrences) == 2
    current_variant_ids = {
        item.variant_id for item in current_occurrences}
    assert len(current_variant_ids) == 1
    current_variant = merged.region_variants[current_variant_ids.pop()]
    assert len(current_variant.operation_ids) == 2
    assert expanded_toggle in current_variant.operation_ids
    assert pause_operation in current_variant.operation_ids
    assert collapsed_toggle not in merged.operations
    assert len(merged.operations) == 3
    assert len(merged.canonical_operations) == 2
    assert merged.operations[expanded_toggle].canonical_operation_id == "co1"
    assert any(
        item["kind"] == "region_variants_coalesced"
        for item in merged.events)
    assert any(
        item["kind"] == "variant_operations_merged"
        for item in merged.events)


def test_cross_page_navigation_variants_share_canonical_operations_selectively():
    ledger = ExplorationLedger()

    def _navigation_report(plus_target):
        targets = [
            plus_target, "World tab", "Alarms tab", "Stopwatch tab",
            "Timer tab", "Menu button (hamburger icon)",
        ]
        return parse_turn(_turn(
            screen=_known_screen(),
            page_report={
                "regions": [{
                    "name": "Top Navigation Bar",
                    "summary": "Global navigation and page-context controls.",
                    "operations": [{
                        "action": "click", "target": target,
                        "handling": "explore", "reason": "测试导航变体。",
                    } for target in targets],
                }],
                "survey_complete": True,
                "coverage_note": "顶部栏完整。",
            },
        ), has_pending_action=False).page_report

    world = bind_screen(
        ledger,
        parse_turn(_turn(screen=_new_screen()),
                   has_pending_action=False).screen,
        screenshot_ref="screenshots/world.png",
    )
    world_ledger = apply_page_report(
        world.ledger, state_id="s1",
        report=_navigation_report("Add World Clock button (+)"),
    ).ledger
    for operation_id in ("o3", "o4", "o6"):
        world_ledger.operations[operation_id].status = "verified"
        world_ledger.operations[operation_id].result = "已验证直接结果"
        world_ledger.operation_task(operation_id).status = "done"

    timer_screen = {
        **_new_screen(),
        "page_name": "Timer",
        "page_summary": "计时器页面",
        "state_name": "Running",
        "state_summary": "计时器正在运行",
    }
    timer = bind_screen(
        world_ledger,
        parse_turn(_turn(screen=timer_screen),
                   has_pending_action=False).screen,
        screenshot_ref="screenshots/timer.png",
    )
    timer_report = _navigation_report("Add new timer button (+)")
    merged_input = apply_page_report(
        timer.ledger, state_id="s2", report=timer_report).ledger

    merged = merge_region_identity(
        merged_input,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={
            "o8": "o2",
            "o9": "o3",
            "o10": "o4",
            "o11": "o5",
            "o12": "o6",
        },
        shared_operation_levels={
            "o8": "identity",
            "o9": "result",
            "o10": "result",
            "o11": "identity",
            "o12": "result",
        },
        shared_result_texts={
            "o9": "进入 Alarms 页面。",
            "o10": "进入 Stopwatch 页面。",
            "o12": "打开全局菜单。",
        },
        reason="完整截图确认稳定导航，已选标签只共享身份。",
    )

    assert len(merged.regions) == 1
    assert len(merged.regions["r1"].variant_ids) == 2
    assert len(merged.operations) == 12
    assert len(merged.canonical_operations) == 7
    assert merged.operations["o1"].canonical_operation_id != (
        merged.operations["o7"].canonical_operation_id)
    for current_id, known_id in {
            "o8": "o2", "o9": "o3", "o10": "o4",
            "o11": "o5", "o12": "o6"}.items():
        assert merged.operations[current_id].canonical_operation_id == (
            merged.operations[known_id].canonical_operation_id)
    assert merged.operations["o8"].status == "pending"
    assert merged.operations["o11"].status == "pending"
    assert merged.operations["o9"].status == "verified"
    assert merged.operations["o10"].status == "verified"
    assert merged.operations["o12"].status == "verified"


@pytest.mark.parametrize(("known_target", "current_target"), [
    ("Timer 标签", "Timer 功能页"),
    ("顶部新增按钮", "Add button"),
])
def test_cross_page_operation_identity_honors_reviewer_not_target_wording(
        known_target, current_target):
    ledger = ExplorationLedger()
    ledger.pages["p1"] = Page("p1", "World", "世界时钟", ["s1"])
    ledger.pages["p2"] = Page("p2", "Alarms", "闹钟", ["s2"])
    ledger.states["s1"] = PageState(
        "s1", "p1", "World", "世界时钟", "screenshots/s1.png", ["ro1"],
        True, 1)
    ledger.states["s2"] = PageState(
        "s2", "p2", "Current", "当前页面", "screenshots/s2.png",
        ["ro2"], True, 1)
    for index in (1, 2):
        region_id = f"r{index}"
        variant_id = f"rv{index}"
        occurrence_id = f"ro{index}"
        element_id = f"el{index}"
        operation_id = f"o{index}"
        canonical_id = f"co{index}"
        state_id = f"s{index}"
        target = known_target if index == 1 else current_target
        ledger.regions[region_id] = Region(
            region_id, "顶部导航栏", "共享导航",
            [operation_id], [occurrence_id], [variant_id], [canonical_id],
            [element_id])
        ledger.region_variants[variant_id] = RegionVariant(
            variant_id, region_id, [occurrence_id], [operation_id],
            [element_id])
        ledger.occurrences[occurrence_id] = RegionOccurrence(
            occurrence_id, region_id, state_id, "顶部导航栏", "共享导航",
            variant_id)
        ledger.elements[element_id] = Element(
            element_id, region_id, variant_id, "新增按钮", [operation_id],
            [occurrence_id])
        ledger.operations[operation_id] = Operation(
            operation_id, region_id, "click", target, "pending",
            source_occurrence_ids=[occurrence_id], variant_id=variant_id,
            canonical_operation_id=canonical_id, element_id=element_id)
        ledger.canonical_operations[canonical_id] = CanonicalOperation(
            canonical_id, region_id, "click", target, [operation_id])

    merged = merge_region_identity(
        ledger,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={"o2": "o1"},
        reason="Reviewer从完整截图判断两边是同一功能。",
    )

    assert (
        merged.operations["o2"].canonical_operation_id
        == merged.operations["o1"].canonical_operation_id)


def test_region_merge_keeps_unreviewed_same_named_operations_local():
    ledger = _seed_ledger()
    ledger.operations["o1"].target = "更多选项"
    ledger.operations["o1"].reason = "当前页面的专属菜单。"
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(),
            "page_name": "Alarms",
            "page_summary": "闹钟页面",
            "state_name": "空列表",
            "state_summary": "尚无闹钟",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/second.png",
    )
    report = parse_turn(_turn(screen={
        **_known_screen(), "page_ref": "p2", "page_name": "Alarms",
        "page_summary": "闹钟页面", "state_ref": "s2",
        "state_name": "空列表", "state_summary": "尚无闹钟",
    }, page_report={
        "regions": [{
            "name": "顶部应用栏",
            "summary": "包含当前页面的更多选项。",
            "operations": [{
                "action": "click", "target": "更多选项",
                "handling": "explore",
                "reason": "同名控件在当前页面打开页面专属菜单。",
            }],
        }],
        "survey_complete": True,
        "coverage_note": "当前页面清点完整。",
    }), has_pending_action=False).page_report
    applied = apply_page_report(second.ledger, state_id="s2", report=report)

    merged = merge_region_identity(
        applied.ledger,
        current_region_ids=["r2"],
        known_region_id="r1",
        shared_operations={},
        reason="应用栏是同一区块，但页面专属操作没有配对。",
    )

    operations = merged.region_operations("r1")
    assert len(operations) == 2
    assert [item.operation_id for item in operations] == ["o1", "o2"]
    assert operations[0].source_occurrence_ids == ["ro1"]
    assert operations[1].source_occurrence_ids == ["ro2"]
    assert operations[0].canonical_operation_id != (
        operations[1].canonical_operation_id)


def test_region_review_reuses_explicit_operation_target_alias():
    ledger = _seed_ledger()
    ledger.operations["o1"].target = "任一闹钟的展开箭头"
    ledger.canonical_operations["co1"].target = "任一闹钟的展开箭头"
    ledger.operations["o1"].status = "verified"
    ledger.operations["o1"].result = "点击后显示该闹钟的详细操作。"
    ledger.operation_task("o1").status = "done"
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(),
            "page_name": "Alarms",
            "page_summary": "闹钟页面",
            "state_name": "空列表",
            "state_summary": "尚无闹钟",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/second.png",
    )
    report = parse_turn(_turn(screen={
        **_known_screen(), "page_ref": "p2", "page_name": "Alarms",
        "page_summary": "闹钟页面", "state_ref": "s2",
        "state_name": "空列表", "state_summary": "尚无闹钟",
    }, page_report={
        "regions": [{
            "name": "秒表显示与控制的另一次划分",
            "summary": "测试共享区块",
            "operations": [{
                "action": "click", "target": "5:00 PM 闹钟的展开箭头",
                "handling": "explore", "reason": "测试无结果证据的同名操作。",
            }],
        }],
        "survey_complete": True,
        "coverage_note": "测试清单完整。",
    }), has_pending_action=False).page_report
    applied = apply_page_report(second.ledger, state_id="s2", report=report)
    base_ledger = applied.ledger.clone()
    current_result = {"value": ""}
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = base_ledger.clone()
    runtime._region_identity_payload = lambda **_kwargs: ({
        "current_regions": [{
            "current_region_ref": "r2",
            "name": "秒表显示与控制的另一次划分",
            "summary": "测试共享区块",
            "operations": [{
                "operation_ref": "o2", "action": "click",
                "target": "5:00 PM 闹钟的展开箭头",
                "verified_result": current_result["value"],
            }],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1", "name": "秒表显示与控制",
            "summary": "显示计时并提供主要控制", "image": "图2",
            "page": "Stopwatch", "state": "初始状态",
            "operations": [{
                "operation_ref": "o1", "action": "click",
                "target": "任一闹钟的展开箭头",
                "verified_result": "点击后显示该闹钟的详细操作。",
            }],
        }],
    }, [b"current", b"known"], {"r1"})

    class _ReuseAgent:
        @staticmethod
        def correspond_regions(**_kwargs):
            return {"decisions": [{
                "current_region_ref": "r2",
                "decision": "reuse",
                "component_relation": "same_complete_component",
                "causal_relation": "none",
                "known_region_ref": "r1",
                "shared_operations": [{
                    "current_operation_ref": "o2",
                    "known_operation_ref": "o1",
                    "reuse_level": (
                        "result" if current_result["value"] else "identity"),
                }],
                "reason": "完整组件相同，具体样本与代表操作的语义相同。",
            }]}

    runtime.agent = _ReuseAgent()
    runtime._review_region_identity(
        state_id="s2", current_region_ids=["r2"], screenshot=b"current")

    assert [item.operation_id for item in runtime.ledger.region_operations("r1")] == [
        "o1", "o2"]
    assert runtime.ledger.operations["o1"].canonical_operation_id == (
        runtime.ledger.operations["o2"].canonical_operation_id)
    assert runtime.ledger.operations["o2"].status == "pending"

    runtime.ledger = base_ledger.clone()
    current_result["value"] = "点击后显示该闹钟的详细操作。"
    runtime._review_region_identity(
        state_id="s2", current_region_ids=["r2"], screenshot=b"current")

    assert "r2" not in runtime.ledger.regions
    assert [item.operation_id for item in runtime.ledger.region_operations("r1")] == [
        "o1", "o2"]
    assert runtime.ledger.operations["o2"].status == "verified"
    assert runtime.ledger.operations["o2"].result == (
        "点击后显示该闹钟的详细操作。")
    assert runtime.ledger.operations["o1"].canonical_operation_id == (
        runtime.ledger.operations["o2"].canonical_operation_id)
    assert runtime.ledger.operations["o1"].target == "任一闹钟的展开箭头"
    assert any(
        item["kind"] == "variant_operation_result_reused"
        for item in runtime.ledger.events)
    assert not any(
        item["kind"] == "shared_operation_pair_ignored"
        for item in runtime.ledger.events)
    assert not any(
        item["kind"] == "region_identity_unresolved"
        for item in runtime.ledger.events)


def test_region_review_keeps_operation_local_without_verified_result():
    ledger = _seed_ledger()
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(), "page_name": "Alarms", "page_summary": "闹钟页面",
            "state_name": "空列表", "state_summary": "尚无闹钟",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/second.png",
    )
    report = parse_turn(_turn(screen={
        **_known_screen(), "page_ref": "p2", "page_name": "Alarms",
        "page_summary": "闹钟页面", "state_ref": "s2",
        "state_name": "空列表", "state_summary": "尚无闹钟",
    }, page_report={
        "regions": [{
            "name": "秒表显示与控制的另一次划分",
            "summary": "测试共享区块",
            "operations": [{
                "action": "click", "target": "另一次展开箭头",
                "handling": "explore", "reason": "尚未执行。",
            }],
        }],
        "survey_complete": True, "coverage_note": "当前页面清点完整。",
    }), has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = apply_page_report(
        second.ledger, state_id="s2", report=report).ledger
    runtime._region_identity_payload = lambda **_kwargs: ({
        "current_regions": [{
            "current_region_ref": "r2", "name": "另一划分",
            "summary": "测试共享区块", "operations": [{
                "operation_ref": "o2", "action": "click",
                "target": "另一次展开箭头",
                "verified_result": "当前点击后显示了另一次展开操作。",
            }],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1", "name": "秒表显示与控制",
            "summary": "显示计时并提供主要控制", "image": "图2",
            "page": "Stopwatch", "state": "初始状态", "operations": [{
                "operation_ref": "o1", "action": "click",
                "target": "开始按钮", "verified_result": "",
            }],
        }],
    }, [b"current", b"known"], {"r1"})

    class _ReuseAgent:
        @staticmethod
        def correspond_regions(**_kwargs):
            return {"decisions": [{
                "current_region_ref": "r2", "decision": "reuse",
                "component_relation": "same_complete_component",
                "causal_relation": "none",
                "known_region_ref": "r1", "shared_operations": [{
                    "current_operation_ref": "o2",
                    "known_operation_ref": "o1",
                    "reuse_level": "result",
                }],
                "reason": "完整组件相同，但候选操作尚未验证。",
            }]}

    runtime.agent = _ReuseAgent()
    runtime._review_region_identity(
        state_id="s2", current_region_ids=["r2"], screenshot=b"current")

    assert "r2" not in runtime.ledger.regions
    assert [item.operation_id for item in runtime.ledger.region_operations("r1")] == [
        "o1", "o2"]
    assert runtime.ledger.operations["o2"].reuse_candidate_operation_id == ""
    assert any(
        item["kind"] == "shared_operation_result_downgraded"
        for item in runtime.ledger.events)
    assert runtime.ledger.operations["o1"].canonical_operation_id == (
        runtime.ledger.operations["o2"].canonical_operation_id)


@pytest.mark.parametrize((
    "proposes_pair", "operation_decision", "expected_review_calls",
    "expected_shared",
), [
    (False, "", 0, False),
    (True, "different", 1, False),
    (True, "same", 1, True),
])
def test_region_identity_uses_one_conditional_batch_operation_review(
        proposes_pair, operation_decision, expected_review_calls,
        expected_shared):
    ledger = _seed_ledger()
    ledger.pages["p2"] = Page("p2", "Other", "另一页面", ["s2"])
    ledger.states["s2"] = PageState(
        "s2", "p2", "Other state", "另一状态", "screenshots/s2.png",
        ["ro2"], True, 1)
    ledger.regions["r2"] = Region(
        "r2", "秒表显示与控制", "同一完整组件", ["o2"], ["ro2"],
        ["rv2"], ["co2"], ["el2"])
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r2", ["ro2"], ["o2"], ["el2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r2", "s2", "秒表显示与控制", "同一完整组件",
        "rv2")
    ledger.elements["el2"] = Element(
        "el2", "r2", "rv2", "开始图标", ["o2"], ["ro2"])
    ledger.operations["o2"] = Operation(
        "o2", "r2", "click", "当前页面开始图标", "pending",
        source_occurrence_ids=["ro2"], variant_id="rv2",
        canonical_operation_id="co2", element_id="el2")
    ledger.canonical_operations["co2"] = CanonicalOperation(
        "co2", "r2", "click", "当前页面开始图标", ["o2"])
    ledger.current_page_id = "p2"
    ledger.current_state_id = "s2"

    payload = {
        "current_regions": [{
            "current_region_ref": "r2", "current_variant_ref": "rv2",
            "name": "秒表显示与控制", "summary": "同一完整组件",
            "operations": [{
                "operation_ref": "o2", "action": "click",
                "target": "当前页面开始图标", "scope": "element",
                "element": "开始图标", "direction": "",
                "verified_result": "",
            }],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1", "known_variant_ref": "rv1",
            "image": "图2", "page": "Stopwatch", "state": "初始状态",
            "name": "秒表显示与控制", "summary": "同一完整组件",
            "operations": [{
                "operation_ref": "o1", "action": "click",
                "target": "候选页面开始图标", "scope": "element",
                "element": "开始按钮", "direction": "",
                "verified_result": "",
            }],
        }],
    }
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime._region_identity_payload = lambda **_kwargs: (
        payload, [b"current", b"known"], {"r1"})

    class _BatchAgent:
        def __init__(self):
            self.operation_reviews = []

        @staticmethod
        def correspond_regions(**_kwargs):
            shared = ([{
                "current_operation_ref": "o2",
                "known_operation_ref": "o1",
                "reuse_level": "identity",
            }] if proposes_pair else [])
            return {"decisions": [{
                "current_region_ref": "r2", "decision": "reuse",
                "component_relation": "same_complete_component",
                "causal_relation": "none", "known_region_ref": "r1",
                "shared_operations": shared,
                "reason": "完整组件相同。",
            }], "reason": "Region 审核完成。"}

        def review_operation_identities(self, **kwargs):
            self.operation_reviews.append(kwargs)
            return {"decisions": [{
                "current_operation_ref": "o2",
                "known_operation_ref": "o1",
                "decision": operation_decision,
                "reuse_level": (
                    "identity" if operation_decision == "same" else "none"),
                "reason": "独立 Operation 审核。",
            }], "reason": "批量审核完成。"}

    runtime.agent = _BatchAgent()
    runtime._review_region_identity(
        state_id="s2", current_region_ids=["r2"], screenshot=b"current")

    assert len(runtime.agent.operation_reviews) == expected_review_calls
    if expected_review_calls:
        review = runtime.agent.operation_reviews[0]
        assert review["screenshots"] == [b"current", b"known"]
        assert len(review["payload"]["candidate_pairs"]) == 1
    assert "r2" not in runtime.ledger.regions
    assert (
        runtime.ledger.operations["o2"].canonical_operation_id
        == runtime.ledger.operations["o1"].canonical_operation_id
    ) is expected_shared


def test_region_review_retries_trigger_overlay_false_merge():
    ledger = _seed_ledger()
    ledger.regions["r1"].name = "Top App Bar"
    ledger.regions["r1"].summary = "页面标题和菜单触发器"
    ledger.operations["o1"].target = "Overflow menu"
    ledger.operations["o1"].status = "verified"
    ledger.operations["o1"].result = "打开了包含 Settings 的菜单弹层。"
    ledger.canonical_operations["co1"].target = "Overflow menu"
    ledger.operation_task("o1").status = "done"
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(), "identity": "new_state", "page_ref": "p1",
            "state_name": "菜单已打开",
            "state_summary": "顶部菜单弹层位于前景",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/menu.png",
    )
    assert second.ok, second.issue
    report = parse_turn(_turn(
        screen=_known_screen(),
        page_report={
            "regions": [
                {
                    "name": "Overflow Menu",
                    "summary": "由应用栏按钮打开的独立菜单弹层",
                    "operations": [
                        {"action": "click", "target": "Screen saver",
                         "handling": "explore", "reason": "打开屏保。"},
                        {"action": "click", "target": "Settings",
                         "handling": "explore", "reason": "打开设置。"},
                    ],
                },
                {
                    "name": "Top App Bar",
                    "summary": "页面标题和菜单触发器",
                    "operations": [{
                        "action": "click", "target": "Overflow menu",
                        "handling": "explore", "reason": "打开菜单。",
                    }],
                },
            ],
            "survey_complete": True,
            "coverage_note": "菜单状态已完整清点。",
        },
    ), has_pending_action=False).page_report
    applied_result = apply_page_report(
        second.ledger, state_id=second.state_id, report=report)
    assert applied_result.ok, applied_result.issue
    applied = applied_result.ledger
    applied.attempts["a1"] = ActionAttempt(
        "a1", "t1", "s1", "execute",
        {"kind": "click", "operation_ref": "o1"},
        "before.png", after_ref="after.png", outcome="success",
        visible_result="打开了包含 Settings 的菜单弹层。",
        target_state_id=second.state_id,
    )
    applied.transitions.append(Transition(
        "e1", "s1", second.state_id, "a1",
        {"kind": "click", "operation_ref": "o1"},
        "打开了包含 Settings 的菜单弹层。",
    ))
    menu_region_id = next(
        region.region_id for region in applied.regions.values()
        if region.name == "Overflow Menu")
    bar_region_id = next(
        region.region_id for region in applied.regions.values()
        if region.name == "Top App Bar" and region.region_id != "r1")
    screen_saver_op, settings_op = applied.regions[
        menu_region_id].operation_ids
    bar_op = applied.regions[bar_region_id].operation_ids[0]

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = applied
    runtime._region_identity_payload = lambda **_kwargs: ({
        "current_regions": [
            {
                "current_region_ref": menu_region_id, "name": "Overflow Menu",
                "summary": "独立菜单弹层", "operations": [
                    {"operation_ref": screen_saver_op, "action": "click",
                     "target": "Screen saver", "verified_result": ""},
                    {"operation_ref": settings_op, "action": "click",
                     "target": "Settings", "verified_result": ""},
                ],
            },
            {
                "current_region_ref": bar_region_id, "name": "Top App Bar",
                "summary": "页面标题和菜单触发器", "operations": [{
                    "operation_ref": bar_op, "action": "click",
                    "target": "Overflow menu", "verified_result": "",
                }],
            },
        ],
        "known_region_candidates": [{
            "known_region_ref": "r1", "name": "Top App Bar",
            "summary": "页面标题和菜单触发器", "image": "图2",
            "page": "Alarm", "state": "默认状态", "operations": [{
                "operation_ref": "o1", "action": "click",
                "target": "Overflow menu",
                "verified_result": "打开了包含 Settings 的菜单弹层。",
            }],
        }],
        "source_transition": {
            "attempt_ref": "a1",
            "source_state_ref": "s1",
            "target_state_ref": second.state_id,
            "source_region_ref": "r1",
            "operation_ref": "o1",
            "action": "click",
            "target": "Overflow menu",
            "visible_result": "打开了包含 Settings 的菜单弹层。",
        },
    }, [b"current", b"known"], {"r1"})

    class _CorrectingAgent:
        def __init__(self):
            self.corrections = []

        def correspond_regions(self, **kwargs):
            self.corrections.append(kwargs.get("correction", ""))
            if len(self.corrections) == 1:
                return {"decisions": [
                    {
                        "current_region_ref": menu_region_id,
                        "decision": "reuse",
                        "component_relation": "trigger_or_result",
                        "causal_relation": "known_operation_reveals_current",
                        "known_region_ref": "r1", "shared_operations": [
                            {"current_operation_ref": screen_saver_op,
                             "known_operation_ref": "o1",
                             "reuse_level": "result"},
                            {"current_operation_ref": settings_op,
                             "known_operation_ref": "o1",
                             "reuse_level": "identity"},
                        ],
                        "reason": "错误地把操作结果当成了组件身份。",
                    },
                    {
                        "current_region_ref": bar_region_id,
                        "decision": "reuse",
                        "component_relation": "same_complete_component",
                        "causal_relation": "none",
                        "known_region_ref": "r1", "shared_operations": [{
                            "current_operation_ref": bar_op,
                            "known_operation_ref": "o1",
                            "reuse_level": "result",
                        }],
                        "reason": "应用栏是同一组件。",
                    },
                ]}
            return {"decisions": [
                {
                    "current_region_ref": menu_region_id,
                    "decision": "separate",
                    "component_relation": "trigger_or_result",
                    "causal_relation": "known_operation_reveals_current",
                    "known_region_ref": "", "shared_operations": [],
                    "reason": "菜单弹层是触发操作显露的独立组件。",
                },
                {
                    "current_region_ref": bar_region_id,
                    "decision": "reuse",
                    "component_relation": "same_complete_component",
                    "causal_relation": "none",
                    "known_region_ref": "r1", "shared_operations": [{
                        "current_operation_ref": bar_op,
                        "known_operation_ref": "o1",
                        "reuse_level": "result",
                    }],
                    "reason": "应用栏本身是同一组件。",
                },
            ]}

    runtime.agent = _CorrectingAgent()
    runtime._review_region_identity(
        state_id=second.state_id,
        current_region_ids=[menu_region_id, bar_region_id],
        screenshot=b"current")

    assert len(runtime.agent.corrections) == 2
    assert runtime.agent.corrections[0] == ""
    assert "reuse requires component_relation" in runtime.agent.corrections[1]
    assert menu_region_id in runtime.ledger.regions
    assert bar_region_id not in runtime.ledger.regions
    assert runtime.ledger.operations[bar_op].canonical_operation_id == "co1"
    assert runtime.ledger.operations[bar_op].status == "verified"
    assert runtime.ledger.operations[screen_saver_op].canonical_operation_id != "co1"
    assert runtime.ledger.operations[settings_op].canonical_operation_id != "co1"
    assert any(
        item["kind"] == "region_identity_response_rejected"
        for item in runtime.ledger.events)
    assert not any(
        item["kind"] == "region_identity_unresolved"
        for item in runtime.ledger.events)


def test_region_identity_payload_exposes_state_specific_verified_result():
    ledger = _seed_ledger()
    ledger.pages["p1"].state_ids.append("s-history")
    ledger.states["s-history"] = PageState(
        state_id="s-history", page_id="p1", name="搜索结果",
        summary="显示城市候选", screenshot_ref="screenshots/history.png",
        region_occurrence_ids=["ro-history"], survey_complete=True,
        inventory_passes=1,
    )
    ledger.regions["r1"].occurrence_ids.append("ro-history")
    ledger.regions["r1"].variant_ids.append("rv-history")
    ledger.regions["r1"].element_ids.append("el-history")
    ledger.regions["r1"].operation_ids.append("o-history")
    ledger.regions["r1"].canonical_operation_ids.append("co-history")
    ledger.region_variants["rv-history"] = RegionVariant(
        "rv-history", "r1", ["ro-history"], ["o-history"], ["el-history"])
    ledger.occurrences["ro-history"] = RegionOccurrence(
        "ro-history", "r1", "s-history", "秒表显示与控制",
        "同一区块的城市候选状态", "rv-history")
    ledger.elements["el-history"] = Element(
        "el-history", "r1", "rv-history", "城市结果",
        ["o-history"], ["ro-history"])
    ledger.operations["o-history"] = Operation(
        "o-history", "r1", "click", "选择一个城市", "failed",
        source_occurrence_ids=["ro-history"], variant_id="rv-history",
        canonical_operation_id="co-history", element_id="el-history",
        parameter_status="observed", parameter_summary="London 等代表城市")
    ledger.canonical_operations["co-history"] = CanonicalOperation(
        "co-history", "r1", "click", "选择一个城市", ["o-history"])
    ledger.pages["p2"] = Page(
        page_id="p2", name="Alarms", summary="闹钟页面", state_ids=["s2"])
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p2", name="空列表", summary="尚无闹钟",
        screenshot_ref="screenshots/second.png", region_occurrence_ids=["ro2"],
        survey_complete=True, inventory_passes=1,
    )
    ledger.regions["r2"] = Region(
        region_id="r2", name="秒表显示与控制", summary="测试当前区块",
        operation_ids=["o2"], occurrence_ids=["ro2"],
        variant_ids=["rv2"], canonical_operation_ids=["co2"],
    )
    ledger.region_variants["rv2"] = RegionVariant(
        "rv2", "r2", ["ro2"], ["o2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        occurrence_id="ro2", region_id="r2", state_id="s2",
        name="秒表显示与控制", summary="测试当前区块",
        variant_id="rv2",
    )
    ledger.canonical_operations["co2"] = CanonicalOperation(
        "co2", "r2", "click", "开始按钮", ["o2"])
    ledger.operations["o2"] = Operation(
        operation_id="o2", region_id="r2", action="click",
        target="开始按钮", status="pending", source_occurrence_ids=["ro2"],
        variant_id="rv2", canonical_operation_id="co2",
    )
    ledger.attempts["a1"] = ActionAttempt(
        attempt_id="a1", task_id="t1", source_state_id="s1", purpose="execute",
        action={"operation_ref": "o1"}, before_ref="before.png", after_ref="after.png",
        outcome="success", visible_result="点击后显示相同的菜单。", target_state_id="s1",
    )

    class _Artifacts:
        @staticmethod
        def read(_relative_path):
            return b"known"

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.artifacts = _Artifacts()
    payload, screenshots, allowed = runtime._region_identity_payload(
        state_id="s2", current_region_ids=["r2"], current_screenshot=b"current")

    assert screenshots == [b"current", b"known"]
    assert allowed == {"r1"}
    assert payload["known_region_candidates"][0]["operations"] == [{
        "operation_ref": "o1", "canonical_operation_ref": "co1",
        "action": "click", "target": "开始按钮",
        "scope": "element", "element": "秒表显示与控制交互控件",
        "direction": "",
        "parameter_status": "none", "parameter_summary": "无参数",
        "verified_result": "点击后显示相同的菜单。",
        "visible_in_candidate_state": True,
    }, {
        "operation_ref": "o-history",
        "canonical_operation_ref": "co-history",
        "action": "click", "target": "选择一个城市",
        "scope": "element", "element": "城市结果", "direction": "",
        "parameter_status": "observed",
        "parameter_summary": "London 等代表城市",
        "verified_result": "",
        "visible_in_candidate_state": False,
    }]
    assert payload["current_regions"][0]["operations"] == [{
        "operation_ref": "o2", "canonical_operation_ref": "co2",
        "images": ["图1"],
        "action": "click", "target": "开始按钮",
        "scope": "element", "element": "",
        "direction": "",
        "parameter_status": "unknown", "parameter_summary": "",
        "verified_result": "",
    }]


def test_region_identity_payload_always_includes_incoming_source_region():
    ledger = _seed_ledger()
    source_operation = next(iter(ledger.operations.values()))
    source_operation.status = "verified"
    source_operation.result = "展开代表项后显露独立编辑功能。"
    ledger.pages["p2"] = Page(
        page_id="p2", name="Editor", summary="独立编辑页面", state_ids=["s2"])
    ledger.states["s2"] = PageState(
        state_id="s2", page_id="p2", name="编辑状态", summary="完整编辑功能",
        screenshot_ref="screenshots/current.png", region_occurrence_ids=["ro2"],
        survey_complete=True, inventory_passes=1,
    )
    ledger.regions["r2"] = Region(
        region_id="r2", name="对象编辑功能", summary="一组独立编辑操作",
        occurrence_ids=["ro2"], variant_ids=["rv2"],
    )
    ledger.region_variants["rv2"] = RegionVariant(
        variant_id="rv2", region_id="r2", occurrence_ids=["ro2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        occurrence_id="ro2", region_id="r2", state_id="s2",
        name="对象编辑功能", summary="一组独立编辑操作",
        variant_id="rv2",
    )
    ledger.attempts["a1"] = ActionAttempt(
        attempt_id="a1", task_id="t1", source_state_id="s1",
        purpose="execute", action={
            "kind": "click", "operation_ref": source_operation.operation_id,
        }, before_ref="before.png", after_ref="after.png",
        outcome="success", visible_result="展开代表项后显露独立编辑功能。",
        target_state_id="s2",
    )
    ledger.transitions.append(Transition(
        transition_id="e1", source_state_id="s1", target_state_id="s2",
        attempt_id="a1", action={
            "kind": "click", "operation_ref": source_operation.operation_id,
        }, visible_result="展开代表项后显露独立编辑功能。",
    ))

    class _Artifacts:
        @staticmethod
        def read(relative_path):
            return str(relative_path).encode("utf-8")

    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.artifacts = _Artifacts()

    payload, screenshots, allowed = runtime._region_identity_payload(
        state_id="s2", current_region_ids=["r2"],
        current_screenshot=b"current")

    assert allowed == {source_operation.region_id}
    assert payload["known_region_candidates"][0]["known_region_ref"] == (
        source_operation.region_id)
    assert payload["source_transition"] == {
        "attempt_ref": "a1",
        "source_state_ref": "s1",
        "target_state_ref": "s2",
        "source_region_ref": source_operation.region_id,
        "operation_ref": source_operation.operation_id,
        "action": "click",
        "target": source_operation.target,
        "visible_result": "展开代表项后显露独立编辑功能。",
    }
    assert screenshots == [b"current", b"screenshots/first.png"]


def test_region_review_ignores_comparison_ref_for_separate_decision():
    ledger = _seed_ledger()
    second = bind_screen(
        ledger,
        parse_turn(_turn(screen={
            **_new_screen(), "page_name": "Clock", "page_summary": "时钟页面",
            "state_name": "时钟状态", "state_summary": "显示当前时间",
        }), has_pending_action=False).screen,
        screenshot_ref="screenshots/second.png",
    )
    report = parse_turn(_turn(screen={
        **_known_screen(), "page_ref": "p2", "page_name": "Clock",
        "page_summary": "时钟页面", "state_ref": "s2",
        "state_name": "时钟状态", "state_summary": "显示当前时间",
    }, page_report={
        "regions": [{
            "name": "添加按钮", "summary": "添加时钟",
            "operations": [{
                "action": "click", "target": "添加时钟",
                "handling": "explore", "reason": "打开时钟添加界面。",
            }],
        }],
        "survey_complete": True, "coverage_note": "当前页面清点完整。",
    }), has_pending_action=False).page_report
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = apply_page_report(
        second.ledger, state_id="s2", report=report).ledger
    runtime._region_identity_payload = lambda **_kwargs: ({
        "current_regions": [{
            "current_region_ref": "r2", "name": "添加按钮",
            "summary": "添加时钟", "operations": [{
                "operation_ref": "o2", "action": "click",
                "target": "添加时钟",
            }],
        }],
        "known_region_candidates": [{
            "known_region_ref": "r1", "name": "秒表显示与控制",
            "summary": "显示计时并提供主要控制", "image": "图2",
            "page": "Stopwatch", "state": "初始状态",
            "operations": [{
                "operation_ref": "o1", "action": "click",
                "target": "开始按钮",
            }],
        }],
    }, [b"current", b"known"], {"r1"})

    class _SeparateAgent:
        @staticmethod
        def correspond_regions(**_kwargs):
            return {"decisions": [{
                "current_region_ref": "r2", "decision": "separate",
                "component_relation": "different_component",
                "causal_relation": "none",
                "known_region_ref": "r1", "shared_operations": [],
                "reason": "比较过 r1，但当前是不同功能区块。",
            }]}

    runtime.agent = _SeparateAgent()
    runtime._review_region_identity(
        state_id="s2", current_region_ids=["r2"], screenshot=b"current")

    assert "r2" in runtime.ledger.regions
    assert any(
        item["kind"] == "region_identity_comparison_ref_ignored"
        for item in runtime.ledger.events)
    assert not any(
        item["kind"] == "region_identity_unresolved"
        for item in runtime.ledger.events)


class _Agent:
    def __init__(self, turns):
        self.turns = list(turns)
        self.contexts = []

    def decide(self, **_kwargs):
        self.contexts.append(_kwargs.get("context", {}))
        raw, pending = self.turns.pop(0)
        return parse_turn(
            raw,
            has_pending_action=pending,
            pending_attempt_id=_kwargs.get("pending_attempt_id", ""),
        )

    def correspond_regions(self, **_kwargs):
        return {"decisions": [
            {
                "current_region_ref": item["current_region_ref"],
                "decision": "separate",
                "component_relation": "different_component",
                "causal_relation": "none",
                "known_region_ref": "",
                "shared_operations": [],
                "reason": "测试中保留不同状态的区块身份。",
            }
            for item in _kwargs["payload"]["current_regions"]
        ]}

class _Env:
    vm_platform = "desktop"

    def __init__(self, before, after):
        self.observation = {"screenshot": before}
        self.after = after
        self.actions = []

    def _get_obs(self):
        return self.observation

    def step(self, action, pause=0):
        self.actions.append(action)
        self.observation = {"screenshot": self.after}
        return self.observation


def test_runtime_preserves_action_reason_across_taskless_recovery(tmp_path):
    execute = _turn(screen=_known_screen(), action={
        "kind": "click", "owner_ref": "el1", "target": "开始按钮",
        "point_1000": [500, 700],
    })
    execute["reason"] = "预计控制区保留，运行内容出现。"
    recover = _turn(screen=_known_screen(), previous={
        "attempt_ref": "a1", "element_actions": [
            {"element_ref": "el1", "action": "click", "completed": True}],
        "region_actions": [], "function_info": [], "parameter_info": None,
        "reason": "运行内容出现，原操作完成。",
    }, action={"kind": "back", "owner_ref": "", "target": "关闭干扰"})
    recover["reason"] = "预计应用区块保留，无关干扰消失。"
    settled = _turn(screen=_known_screen(), previous={
        "attempt_ref": "a2", "element_actions": [], "region_actions": [],
        "function_info": [], "parameter_info": None,
        "reason": "干扰已消失，应用区块保留。",
    }, finish=True)

    class SequenceEnv(_Env):
        def step(self, action, pause=0):
            self.after = _png("gray" if not self.actions else "black")
            return super().step(action, pause)

    agent = _Agent([(execute, False), (recover, True), (settled, True)])
    runtime = ExplorationRuntime(
        env=SequenceEnv(_png("white"), _png("gray")), app_name="test",
        platform="desktop", output_root=str(tmp_path), agent=agent,
        max_actions=3)
    runtime.ledger = _seed_ledger()
    original_task_count = len(runtime.ledger.tasks)

    result = runtime.run(runtime.env._get_obs())

    assert result.status == "complete"
    assert len(runtime.env.actions) == 2
    assert len(runtime.ledger.tasks) == original_task_count
    assert runtime.ledger.operation_task("o1").attempt_count == 1
    assert runtime.ledger.operations["o1"].status == "verified"
    assert runtime.ledger.attempts["a2"].task_id == ""
    assert runtime.ledger.attempts["a2"].purpose == "recover"
    assert runtime.ledger.attempts["a2"].outcome == "success"
    assert runtime.ledger.attempts["a2"].after_ref
    key = "动作前说明（含预测，不是已验证事实）"
    assert agent.contexts[1][key] == "预计控制区保留，运行内容出现。"
    assert agent.contexts[2][key] == "预计应用区块保留，无关干扰消失。"
    restored = ExplorationLedger.load(tmp_path / "exploration_ledger.json")
    assert restored.attempts["a1"].agent_reason == execute["reason"]
    assert restored.attempts["a2"].agent_reason == recover["reason"]

    old = restored.snapshot()
    for attempt in old["attempts"]:
        attempt.pop("agent_reason")
    (tmp_path / "old_ledger.json").write_text(json.dumps(old), encoding="utf-8")
    assert ExplorationLedger.load(tmp_path / "old_ledger.json").attempts[
        "a1"].agent_reason == ""


def test_taskless_recovery_stops_after_two_no_effect_attempts(tmp_path):
    action = {"kind": "back", "owner_ref": "", "target": "关闭干扰"}
    turns = [(_turn(screen=_known_screen(), action=action), False)]
    for attempt_ref in ("a1", "a2"):
        turns.append((_turn(screen=_known_screen(), previous={
            "attempt_ref": attempt_ref, "element_actions": [],
            "region_actions": [], "function_info": [], "parameter_info": None,
            "reason": "干扰仍在，没有变化。",
        }, action=action, finish=True), True))
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("white")), app_name="test",
        platform="desktop", output_root=str(tmp_path), agent=_Agent(turns),
        max_actions=5)
    runtime.max_turns = 3
    runtime.ledger = _seed_ledger()
    runtime.scheduler.settle(
        runtime.ledger, runtime.ledger.operation_task("o1"),
        result="completed", reason="功能已完成")
    task_count = len(runtime.ledger.tasks)

    result = runtime.run(runtime.env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "recovery_no_effect_budget_exhausted"
    assert len(runtime.env.actions) == 2
    assert len(runtime.ledger.tasks) == task_count
    assert runtime.pending_attempt_id == ""
    assert all(a.outcome == "no_effect" for a in runtime.ledger.attempts.values())
    assert result.gaps and "恢复" in result.gaps[-1]
    assert any(event["kind"] == "taskless_recovery_exhausted"
               for event in runtime.ledger.events)


@pytest.mark.parametrize("kind,owner,operation", [
    ("scroll", "", ""), ("click", "el1", "o1"),
])
def test_taskless_recovery_keeps_owner_and_scroll_guards(
        tmp_path, kind, owner, operation):
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("gray")), app_name="test",
        platform="desktop", output_root=str(tmp_path), agent=_Agent([]),
        max_actions=3)
    action = ActionRequest(
        kind=kind, purpose="recover", target="目标", point_1000=[500, 500],
        text="", direction="down" if kind == "scroll" else "", amount=650,
        operation_ref=operation, owner_ref=owner)
    assert runtime._validate_action(None, action)
    assert not runtime.env.actions


def test_runtime_settles_pending_report_without_page_resolver(tmp_path):
    first = _turn(screen=_new_screen(), page_report=_report())
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    settle = _turn(
        screen=_known_screen(),
        page_report=_report(),
        previous={
            "attempt_ref": "a1", "outcome": "success",
            "task_result": "completed", "visible_result": "秒表已开始计时。",
            "corrected_target": "", "reason": "前后图显示开始操作生效。",
        },
        finish=True,
    )

    class _NoPageResolverAgent(_Agent):
        @staticmethod
        def resolve_page(*, payload):
            pytest.fail(f"Page Resolver must not be called: {payload}")

    env = _Env(_png("white"), _png("gray"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=_NoPageResolverAgent([
            (first, False), (execute, False), (settle, True),
        ]),
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert runtime.ledger.attempts["a1"].outcome == "success"


def test_runtime_finishes_partial_when_only_failed_gaps_remain(tmp_path):
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    TaskScheduler.settle(
        ledger, task, result="failed", reason="恢复尝试已耗尽。")
    agent = _Agent([(_turn(screen=_known_screen(), finish=True), False)])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=1,
    )
    runtime.ledger = ledger

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "terminal_gaps"
    assert result.gaps == (
        f"{task.task_id} explore_operation {task.operation_id}: failed",)
    completion = json.loads(
        (tmp_path / "modular_completion.json").read_text(encoding="utf-8"))
    assert completion["status"] == "partial"
    assert completion["stop_reason"] == "terminal_gaps"
    assert completion["gaps"] == list(result.gaps)
    assert completion["tasks"] == 2
    assert completion["task_bindings"] == 2
    graph = json.loads(
        (tmp_path / "modular_graph.json").read_text(encoding="utf-8"))
    assert graph["stop_reason"] == "terminal_gaps"


def test_runtime_resume_always_requires_fresh_region_discovery(tmp_path):
    ledger = _seed_ledger()
    task = ledger.operation_task("o1")
    task.status = "done"
    ledger.operations["o1"].status = "recorded"
    ledger.current_task_id = ""
    ledger.attempts["a1"] = ActionAttempt(
        "a1", task.task_id, "s1", "execute",
        {"kind": "click", "purpose": "execute", "operation_ref": "o1"},
        "action_attempts/a1/before.png", after_ref="action_attempts/a1/after.png",
        outcome="success", visible_result="Already explored", target_state_id="s1")
    ledger.save(tmp_path / "exploration_ledger.json")
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    live = _png("white")
    (tmp_path / "screenshots" / "first.png").write_bytes(live)
    (tmp_path / "modular_completion.json").write_text(
        '{"status":"partial"}', encoding="utf-8")
    rediscovered_screen = {
        **_known_screen(),
        "identity": "new_state",
        "state_ref": "",
        "state_name": "恢复后的当前状态",
        "state_summary": "从最新截图重新清点 Region",
    }
    agent = _Agent([
        (_turn(screen=_known_screen(), finish=True), False),
        (_turn(
            screen=rediscovered_screen,
            page_report=_report(include_start=False),
        ), False),
        (_turn(screen={
            **rediscovered_screen,
            "identity": "known",
            "state_ref": "s2",
        }, finish=True), False),
    ])
    runtime = ExplorationRuntime(
        env=_Env(live, live), app_name="clocks", platform="desktop",
        output_root=str(tmp_path), agent=agent, max_actions=10)

    restored = runtime.restore(str(tmp_path / "exploration_ledger.json"))
    assert not (tmp_path / "modular_completion.json").exists()
    assert (tmp_path / "modular_completion.pre_resume_001.json").read_text(
        encoding="utf-8") == '{"status":"partial"}'
    result = runtime.run({"screenshot": live})

    assert restored is True
    assert runtime.actions_used == 1
    assert runtime.ledger.current_state_id == "s2"
    assert result.status == "complete"
    assert agent.contexts[0]["当前任务精确卡"]["kind"] == (
        "resume_region_rediscovery")
    assert "不要求完整清点" in (
        agent.contexts[1]["状态栏"])
    assert any(
        item["kind"] == "resume_started" for item in runtime.ledger.events)


def test_runtime_changed_resume_frame_loads_ledger_for_region_rediscovery(
        tmp_path):
    ledger = _seed_ledger()
    path = tmp_path / "exploration_ledger.json"
    ledger.save(path)
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    (tmp_path / "screenshots" / "first.png").write_bytes(b"known")
    agent = object()
    runtime = ExplorationRuntime(
        env=_Env(b"live", b"live"), app_name="clocks", platform="desktop",
        output_root=str(tmp_path), agent=agent, max_actions=10)

    restored = runtime.restore(str(path))

    assert restored is True
    assert runtime.resume_error == ""
    assert runtime.ledger.current_page_id == ""
    assert runtime.ledger.current_state_id == ""
    task = TaskScheduler().choose(runtime.ledger)
    card = runtime._task_view(task)
    assert card["kind"] == "resume_region_rediscovery"
    assert card["target_region_ref"] == "r1"
    assert card["target_operation_ref"] == "co1"
    assert any(
        item["kind"] == "resume_region_rediscovery_required"
        for item in runtime.ledger.events)


def test_runtime_resume_does_not_require_saved_state_screenshots(tmp_path):
    ledger = _seed_ledger()
    path = tmp_path / "exploration_ledger.json"
    ledger.save(path)
    runtime = ExplorationRuntime(
        env=_Env(b"live", b"live"), app_name="clocks", platform="desktop",
        output_root=str(tmp_path), agent=object(), max_actions=10)

    restored = runtime.restore(str(path))

    assert restored is True
    assert runtime.ledger.current_page_id == ""
    assert runtime.ledger.current_state_id == ""
    assert runtime.resume_region_rediscovery_required is True


def test_top_level_modular_run_restores_before_exploring(tmp_path, monkeypatch):
    ledger = _seed_ledger()
    task = ledger.operation_task("o1")
    task.status = "done"
    ledger.operations["o1"].status = "recorded"
    ledger.current_task_id = ""
    ledger.save(tmp_path / "exploration_ledger.json")
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    live = _png("white")
    (tmp_path / "screenshots" / "first.png").write_bytes(live)
    rediscovered_screen = {
        **_known_screen(), "identity": "new_state", "state_ref": "",
        "state_name": "恢复状态", "state_summary": "最新 Region 清点",
    }
    agent = _Agent([
        (_turn(
            screen=rediscovered_screen,
            page_report=_report(include_start=False),
        ), False),
        (_turn(screen={
            **rediscovered_screen, "identity": "known", "state_ref": "s2",
        }, finish=True), False),
    ])
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime._build_explorer_agent",
        lambda **_kwargs: agent)

    result = run_exploration(
        env=_Env(live, live), app_name="clocks", output_root=str(tmp_path),
        initial_obs={"screenshot": live}, model="fixture", transport_agent=None,
        max_actions=10, backend="codex_cli",
        resume_path=str(tmp_path / "exploration_ledger.json"),
    )

    assert result.status == "complete"
    assert agent.contexts[0]["当前任务精确卡"]["kind"] == (
        "resume_region_rediscovery")
    assert agent.contexts[1]["当前页面已登记内容"]["state_ref"] == "s2"


def test_top_level_resume_recovers_target_scope_before_location(
    tmp_path, monkeypatch,
):
    ledger = _seed_ledger()
    task = ledger.operation_task("o1")
    task.status = "done"
    ledger.operations["o1"].status = "recorded"
    ledger.current_task_id = ""
    ledger.save(tmp_path / "exploration_ledger.json")
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    target = _png("white")
    (tmp_path / "screenshots" / "first.png").write_bytes(target)
    external = _png("black")
    rediscovered_screen = {
        **_known_screen(), "identity": "new_state", "state_ref": "",
        "state_name": "恢复状态", "state_summary": "最新 Region 清点",
    }
    agent = _Agent([
        (_turn(
            screen=rediscovered_screen,
            page_report=_report(include_start=False),
        ), False),
        (_turn(screen={
            **rediscovered_screen, "identity": "known", "state_ref": "s2",
        }, finish=True), False),
    ])
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime._build_explorer_agent",
        lambda **_kwargs: agent)
    checks = iter(["external", "target", "target", "target"])
    recoveries = []
    monkeypatch.setattr(ScopeGuard, "check", lambda _self: next(checks))
    monkeypatch.setattr(
        ScopeGuard, "recover",
        lambda _self: recoveries.append(True) or {"screenshot": target})

    result = run_exploration(
        env=_Env(external, external), app_name="clocks", output_root=str(tmp_path),
        initial_obs={"screenshot": external}, model="fixture", transport_agent=None,
        max_actions=10, backend="codex_cli",
        resume_path=str(tmp_path / "exploration_ledger.json"),
    )

    assert result.status == "complete"
    assert recoveries == [True]
    assert agent.contexts[0]["当前任务精确卡"]["kind"] == (
        "resume_region_rediscovery")
    assert agent.contexts[1]["当前页面已登记内容"]["state_ref"] == "s2"


def test_top_level_resume_scope_failure_does_not_read_or_mutate_ledger(
    tmp_path, monkeypatch,
):
    ledger = _seed_ledger()
    path = tmp_path / "exploration_ledger.json"
    ledger.save(path)
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    (tmp_path / "screenshots" / "first.png").write_bytes(_png("white"))
    before = path.read_bytes()
    agent = object()
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime._build_explorer_agent",
        lambda **_kwargs: agent)
    monkeypatch.setattr(ScopeGuard, "check", lambda _self: "external")
    monkeypatch.setattr(
        ScopeGuard, "recover", lambda _self: {"screenshot": _png("black")})

    result = run_exploration(
        env=_Env(_png("black"), _png("black")), app_name="clocks",
        output_root=str(tmp_path), initial_obs={"screenshot": _png("black")},
        model="fixture", transport_agent=None, max_actions=10,
        backend="codex_cli", resume_path=str(path),
    )

    assert result.status == "partial"
    assert result.stop_reason == "resume_scope_unresolved"
    assert path.read_bytes() == before


def test_modular_cli_accepts_exploration_ledger_resume(tmp_path, monkeypatch):
    ledger_path = tmp_path / "exploration_ledger.json"
    ledger_path.write_text("{}", encoding="utf-8")
    captured = {}
    monkeypatch.setattr(
        run_visual_traversal, "run_full",
        lambda args: captured.update(vars(args)) or 0)
    monkeypatch.setattr("sys.argv", [
        "run_visual_traversal.py", "--modular-explore",
        "--explore-backend", "codex_cli", "--explore-model", "gpt-5.6-luna",
        "--resume", str(ledger_path),
    ])

    assert run_visual_traversal.main() == 0
    assert captured["resume"] == str(ledger_path)


def test_modular_cli_rejects_legacy_graph_resume_path(tmp_path, monkeypatch):
    graph_path = tmp_path / "graph.json"
    graph_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        run_visual_traversal, "run_full",
        lambda _args: pytest.fail("invalid modular resume reached run_full"))
    monkeypatch.setattr("sys.argv", [
        "run_visual_traversal.py", "--modular-explore",
        "--explore-backend", "codex_cli", "--explore-model", "gpt-5.6-luna",
        "--resume", str(graph_path),
    ])

    assert run_visual_traversal.main() == 2


def test_runtime_replays_verified_route_anchor_before_calling_agent(tmp_path):
    before = _image_png(_anchor_scene(x=90))
    after = _image_png(_anchor_scene(x=210))
    point = [90 * 1000 / 359, 120 * 1000 / 239]
    captured = capture_click_anchor(before, point)
    assert captured is not None
    settle_route = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a2",
            "outcome": "success",
            "task_result": "unchanged",
            "visible_result": "已到达目标状态。",
            "corrected_target": "",
            "reason": "前后图显示路线入口生效。",
        },
    )
    release_task = _turn(
        screen=_known_screen(),
        current_task_result="failed",
    )
    finish = _turn(screen=_known_screen(), finish=True)

    class _TrackingAgent(_Agent):
        def __init__(self, turns):
            super().__init__(turns)
            self.pending_flags = []

        def decide(self, **kwargs):
            self.pending_flags.append(bool(kwargs.get("has_pending_action")))
            return super().decide(**kwargs)

    agent = _TrackingAgent([
        (settle_route, True),
        (release_task, False),
        (finish, False),
    ])
    env = _Env(before, after)
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=2,
    )
    ledger = _seed_ledger()
    source_state_id = ledger.mint("state")
    source_occurrence_id = "ro-route-source"
    source_variant_id = "rv-route-source"
    ledger.states[source_state_id] = PageState(
        source_state_id, "p1", "路线来源状态", "等待返回秒表",
        "screenshots/source.png", [source_occurrence_id],
        survey_complete=True, inventory_passes=1,
    )
    ledger.pages["p1"].state_ids.append(source_state_id)
    ledger.occurrences[source_occurrence_id] = RegionOccurrence(
        source_occurrence_id, "r1", source_state_id,
        "秒表显示与控制", "同一 Region 的另一个状态", source_variant_id)
    ledger.region_variants[source_variant_id] = RegionVariant(
        source_variant_id, "r1", [source_occurrence_id])
    ledger.regions["r1"].occurrence_ids.append(source_occurrence_id)
    ledger.regions["r1"].variant_ids.append(source_variant_id)
    task = ledger.operation_task("o1")
    task.status = "active"
    historical_attempt_id = ledger.mint("attempt")
    transition_id = ledger.mint("transition")
    anchor_ref = runtime.artifacts.save_attempt_anchor(
        historical_attempt_id, captured.png)
    historical_action = {
        "kind": "click",
        "purpose": "execute",
        "target": "打开目标状态",
        "point_1000": point,
        "text": "",
        "direction": "",
        "amount": 650,
        "operation_ref": "old-operation",
    }
    ledger.attempts[historical_attempt_id] = ActionAttempt(
        historical_attempt_id,
        "historical-task",
        source_state_id,
        "execute",
        historical_action,
        "action_attempts/a1/before.png",
        outcome="success",
        visible_result="已到达目标状态。",
        target_state_id="s1",
        anchor_ref=anchor_ref,
        anchor_offset_px=list(captured.click_offset_px),
    )
    ledger.transitions.append(Transition(
        transition_id,
        source_state_id,
        "s1",
        historical_attempt_id,
        historical_action,
        "已到达目标状态。",
    ))
    ledger.current_page_id = "p1"
    ledger.current_state_id = source_state_id
    ledger.current_task_id = task.task_id
    runtime.ledger = ledger
    runtime.confirmed_state_id = source_state_id
    runtime.confirmed_screenshot = before
    assert runtime._visual_anchor_route_action(
        task=task,
        screenshot=_image_png(_anchor_scene(x=91)),
    ) is None

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "terminal_gaps"
    assert len(env.actions) == 1
    assert agent.pending_flags == [True, False, False]
    assert runtime.model_turns == 3
    assert any(
        item["kind"] == "visual_anchor_route_replayed"
        for item in runtime.ledger.events
    )
    replay = runtime.ledger.attempts["a2"]
    assert replay.anchor_ref.endswith("/anchor.png")
    assert replay.action["purpose"] == "route"
    restored = ExplorationLedger.load(tmp_path / "exploration_ledger.json")
    assert restored.attempts["a2"].anchor_ref == replay.anchor_ref
    assert restored.attempts["a2"].anchor_offset_px == replay.anchor_offset_px


def test_runtime_completes_one_survey_then_one_operation(tmp_path):
    first = _turn(
        screen=_new_screen(),
        page_report=_report(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "invented",
        },
    )
    second = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    third = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "outcome": "success",
            "task_result": "completed",
            "visible_result": "计时数字开始增加，暂停按钮出现。",
            "corrected_target": "启动秒表（播放图标）",
            "reason": "变化属于开始按钮的预期直接效果。",
        },
        finish=True,
    )
    env = _Env(_png("white"), _png("gray"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (second, False), (third, True),
        ]),
        max_actions=3,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert len(env.actions) == 1
    saved = json.loads(
        (tmp_path / "exploration_ledger.json").read_text(encoding="utf-8"))
    assert saved["operations"][0]["status"] == "verified"
    assert saved["operations"][0]["target"] == "启动秒表（播放图标）"
    assert saved["history"][0]["target"] == "启动秒表（播放图标）"
    assert len(saved["states"]) == 1
    assert sum(item["kind"] == "page_inventory_recorded"
               for item in saved["events"]) == 1
    completion = json.loads(
        (tmp_path / "modular_completion.json").read_text(encoding="utf-8"))
    assert completion["bundle_status"] == "compiled"
    graph = json.loads(
        (tmp_path / "modular_graph.json").read_text(encoding="utf-8"))
    assert graph["stop_reason"] == "frontier_empty"
    assert {
        node["page_identity_version"] for node in graph["nodes"]
    } == {"semantic_page_variant_v1"}
    assert completion["bundle"]["projected_elements"] == 1
    assert (tmp_path / "annotated_graph.json").exists()
    assert (tmp_path / "capability_graph.json").exists()
    wrong_kind = parse_turn(_turn(
        screen=_known_screen(),
        action={
            "kind": "input_text", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "test", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    ), has_pending_action=False).action
    assert "kind=click、purpose=execute" in runtime._validate_action(
        runtime.ledger.operation_task("o1"), wrong_kind)


def test_action_limit_stops_before_an_extra_model_turn_after_settlement(
    tmp_path,
):
    report = _report()
    report["regions"][0]["operations"].append({
        "action": "click",
        "target": "重置按钮",
        "handling": "explore",
        "reason": "会重置当前秒表状态。",
    })
    first = _turn(screen=_new_screen(), page_report=report)
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    settle = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "outcome": "success",
            "task_result": "completed",
            "visible_result": "计时数字开始增加。",
            "corrected_target": "",
            "reason": "开始操作已生效。",
        },
    )
    over_budget = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "重置按钮",
            "point_1000": [600, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o2",
        },
    )
    agent = _Agent([
        (first, False),
        (execute, False),
        (settle, True),
        (over_budget, False),
    ])
    env = _Env(_png("white"), _png("gray"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=1,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "action_limit"
    assert len(env.actions) == 1
    assert runtime.ledger.attempts["a1"].outcome == "success"
    assert runtime.model_turns == 3
    assert len(agent.contexts) == 3


def test_zero_action_budget_still_records_initial_inventory(tmp_path):
    first = _turn(screen=_new_screen(), page_report=_report())
    blocked_action = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    agent = _Agent([(first, False), (blocked_action, False)])
    env = _Env(_png("white"), _png("gray"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=0,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "action_limit"
    assert runtime.model_turns == 1
    assert len(runtime.ledger.pages) == 1
    assert len(runtime.ledger.states) == 1
    assert env.actions == []


def test_pending_landing_accepts_new_regions_without_state_text_recheck(
        tmp_path):
    material_report = {
        "regions": [
            {
                "name": "秒表显示与控制",
                "summary": "显示运行中的计时数字",
                "operations": [],
            },
            {
                "name": "检查器面板",
                "summary": "新出现的独立右侧面板",
                "operations": [{
                    "action": "click",
                    "target": "关闭检查器",
                    "handling": "record",
                    "reason": "直接关闭当前面板。",
                }],
            },
        ],
        "survey_complete": True,
        "coverage_note": "当前布局已完整清点。",
    }
    previous = {
        "attempt_ref": "a1",
        "outcome": "success",
        "task_result": "completed",
        "visible_result": "秒表开始运行并出现检查器面板。",
        "corrected_target": "",
        "reason": "前后图显示开始操作生效。",
    }
    first = _turn(screen=_new_screen(), page_report=_report())
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    wrong_known = _turn(
        screen=_known_screen(), page_report=material_report,
        previous=previous)
    finish = _turn(screen=_known_screen(), finish=True)
    env = _Env(_png("white"), _png("gray"))
    agent = _Agent([
        (first, False), (execute, False), (wrong_known, True),
        (finish, False),
    ])
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert len(env.actions) == 1
    assert len(runtime.ledger.states) == 1
    assert runtime.ledger.attempts["a1"].target_state_id == "s1"
    assert len(runtime.ledger.states["s1"].region_occurrence_ids) == 2
    assert len(agent.contexts) == 4
    assert not any(
        item["kind"] in {
            "known_state_material_structure_rejected",
            "redundant_page_report_ignored",
        } for item in runtime.ledger.events)


@pytest.mark.parametrize("reload_checkpoint", [False, True])
def test_region_review_batches_scroll_inventory(tmp_path, reload_checkpoint):
    partial = {
        "regions": [{
            "name": "可滚动内容", "summary": "顶部内容仍向下延伸",
            "elements": [{
                "name": "打开记录", "operations": [{
                    "action": "click", "target": "打开记录",
                    "handling": "record", "reason": "已知作用",
                }],
            }],
            "region_operations": [{
                "action": "scroll", "direction": "down", "target": "查看下方内容",
                "handling": "record", "reason": "截图底部存在截断内容",
            }],
        }], "survey_complete": False, "coverage_note": "下方仍有截断内容",
    }
    bottom = {
        "regions": [{
            "name": "底部工具区", "summary": "滚动后出现的独立功能区",
            "operations": [{
                "action": "click", "target": "导出记录", "handling": "record",
                "reason": "已知作用",
            }],
        }], "survey_complete": True, "coverage_note": "已到达底部",
    }
    extra = {
        "regions": [{
            "region_ref": "r2", "name": "可滚动内容", "summary": "补充遗漏的元素",
            "elements": [{
                "name": "附加控件", "operations": [{
                    "action": "click", "target": "附加控件", "handling": "record",
                    "reason": "已知作用",
                }],
            }], "region_operations": [],
        }], "survey_complete": True, "coverage_note": "只补充元素",
    }
    new_screen = {
        **_known_screen(), "identity": "new_state", "state_ref": "",
        "state_name": "长内容列表",
    }
    known = {**new_screen, "identity": "known", "state_ref": "s2"}

    class BatchAgent(_Agent):
        def __init__(self, turns):
            super().__init__(turns)
            self.reviews = []

        def correspond_regions(self, **kwargs):
            self.reviews.append(kwargs)
            return {"decisions": [{
                "current_region_ref": item["current_region_ref"],
                "decision": "separate",
                "component_relation": ("trigger_or_result"
                                       if item["current_region_ref"] == "r2"
                                       else "different_component"),
                "causal_relation": ("known_operation_reveals_current"
                                    if item["current_region_ref"] == "r2" else "none"),
                "known_region_ref": "", "shared_operations": [],
                "reason": "对应动作显露了该独立区块",
            } for item in kwargs["payload"]["current_regions"]]}

    class ScrollEnv(_Env):
        def step(self, action, pause=0):
            self.after = _png("gray" if not self.actions else "black")
            return super().step(action, pause)

    agent = BatchAgent([
        (_turn(screen=_known_screen(), action={
            "kind": "click", "owner_ref": "el1", "point_1000": [500, 500],
        }), False),
        (_turn(screen=new_screen, page_report=partial, previous={
            "attempt_ref": "a1", "outcome": "success", "task_result": "completed",
            "visible_result": "长列表出现", "corrected_target": "", "reason": "页面已打开",
        }), True),
        (_turn(screen=known, action={
            "kind": "scroll", "owner_ref": "r2", "direction": "down",
            "amount": 400, "point_1000": [500, 700],
        }), False),
        (_turn(screen=known, page_report=bottom, previous={
            "attempt_ref": "a2", "element_actions": [],
            "region_actions": [{"region_ref": "r2", "action": "scroll",
                                "direction": "down", "completed": True}],
            "function_info": [], "parameter_info": None, "reason": "下方工具区出现",
        }), True),
        (_turn(screen=known, page_report=extra), False),
        (_turn(screen=known, finish=True), False),
    ])
    runtime = ExplorationRuntime(
        env=ScrollEnv(_png("white"), _png("gray")), app_name="test-app",
        platform="desktop", output_root=str(tmp_path), agent=agent, max_actions=5)
    runtime.ledger = _seed_ledger()
    (tmp_path / "screenshots").mkdir(exist_ok=True)
    (tmp_path / "screenshots" / "first.png").write_bytes(_png("white"))
    runtime.max_turns = 2
    runtime.run(runtime.env._get_obs())
    assert agent.reviews == []
    if reload_checkpoint:
        runtime.ledger = ExplorationLedger.load(tmp_path / "exploration_ledger.json")
    runtime.max_turns = 6

    runtime.run(runtime.env._get_obs())

    assert len(agent.reviews) == 1
    review = agent.reviews[0]
    assert len(review["screenshots"]) == 3  # Latest, earlier content, shared source image.
    regions = {item["current_region_ref"]: item
               for item in review["payload"]["current_regions"]}
    assert set(regions) == {"r2", "r3"}
    for region_id, color in (("r2", "gray"), ("r3", "black")):
        images = regions[region_id]["images"]
        assert _png(color) in [review["screenshots"][int(label[1:]) - 1]
                               for label in images]
    assert regions["r2"]["source_transition"]["attempt_ref"] == "a1"
    assert regions["r3"]["source_transition"] is None
    by_attempt = {item.attempt_id: item for item in runtime.ledger.transitions}
    assert "r2" in by_attempt["a1"].revealed_region_ids
    assert "a2" not in by_attempt  # Survey scroll keeps its Attempt, not a State edge.
    assert runtime.ledger.attempts["a2"].outcome == "success"
    assert len(runtime.env.actions) == 2
    assert len(agent.contexts) == 6


def test_explicit_hint_keeps_the_selected_candidate_variant(tmp_path, monkeypatch):
    ledger = _seed_ledger()
    ledger.states["s2"] = PageState(
        "s2", "p1", "preferred", "同功能上下文", "preferred.png", ["ro2"])
    ledger.occurrences["ro2"] = RegionOccurrence(
        "ro2", "r1", "s2", "已知区块", "同功能上下文", "rv2")
    ledger.region_variants["rv2"] = RegionVariant("rv2", "r1", ["ro2"])
    ledger.regions["r1"].occurrence_ids.append("ro2")
    ledger.pages["p1"].state_ids.append("s2")
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime.shortlist_region_candidate_occurrences",
        lambda *args, **kwargs: [("r1", "ro2")])
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.artifacts = ArtifactStore(str(tmp_path))
    (tmp_path / "preferred.png").write_bytes(_png("gray"))
    (tmp_path / "screenshots" / "first.png").write_bytes(_png("white"))

    payload, _images, _allowed = runtime._region_identity_payload(
        state_id="s-missing", current_region_ids=[],
        current_screenshot=_png("black"), suggested_region_ids=["r1"])

    assert payload["known_region_candidates"][0]["state"] == "preferred"
    assert payload["known_region_candidates"][0]["known_variant_ref"] == "rv2"


def test_region_batch_missing_frame_keeps_records_without_guessing(tmp_path):
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("white")), app_name="test-app",
        platform="desktop", output_root=str(tmp_path), agent=object(), max_actions=1)
    runtime.ledger = _seed_ledger()

    runtime._review_region_identity(
        state_id="s1", current_region_ids=["r1"], screenshot=_png("white"),
        review_records={"r1": {
            "source_attempt_ref": "", "suggested_region_ids": [],
            "observations": [{"screenshot_ref": "missing.png", "operation_ids": ["o1"]}],
        }})

    assert set(runtime.ledger.regions) == {"r1"}
    assert runtime.ledger.events[-1]["kind"] == "region_identity_unresolved"


def test_explicit_region_hint_reaches_reviewer_without_text_match(
        tmp_path, monkeypatch):
    ledger = _seed_ledger()
    ledger.save(tmp_path / "exploration_ledger.json")
    (tmp_path / "screenshots").mkdir()
    (tmp_path / "screenshots" / "first.png").write_bytes(_png("white"))
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime.shortlist_region_candidate_occurrences",
        lambda *args, **kwargs: [])
    report = {
        "regions": [{
            "region_ref": "r1", "name": "完全不同的说法",
            "summary": "不通过文字筛选，但模型明确指出了旧编号",
            "operations": [],
        }],
        "survey_complete": False, "coverage_note": "只确认当前路线区块",
    }

    class Reviewer(_Agent):
        def correspond_regions(self, **kwargs):
            self.payload = kwargs["payload"]
            return super().correspond_regions(**kwargs)

    agent = Reviewer([(_turn(screen={
        **_known_screen(), "identity": "new_state", "state_ref": "",
        "state_name": "新窗口组合",
    }, page_report=report), False)])
    runtime = ExplorationRuntime(
        env=_Env(_png("gray"), _png("gray")), app_name="clocks",
        platform="desktop", output_root=str(tmp_path), agent=agent,
        max_actions=10)
    runtime.max_turns = 1
    assert runtime.restore(str(tmp_path / "exploration_ledger.json"))

    runtime.run(runtime.env._get_obs())

    assert [item["known_region_ref"]
            for item in agent.payload["known_region_candidates"]] == ["r1"]
    assert set(runtime.ledger.regions) == {"r1", "r2"}
    assert runtime.ledger.states["s2"].survey_complete is False
    assert runtime.ledger.occurrences["ro2"].region_id == "r2"
    assert runtime.resume_region_rediscovery_required is True


def test_resume_partial_region_can_execute_before_full_inventory(tmp_path):
    ledger = _seed_ledger()
    ledger.save(tmp_path / "exploration_ledger.json")
    (tmp_path / "screenshots").mkdir()
    (tmp_path / "screenshots" / "first.png").write_bytes(_png("white"))
    partial = _report()
    partial["survey_complete"] = False
    partial["coverage_note"] = "找到目标区块，其余区域尚未清点"
    partial["regions"][0]["region_ref"] = "r1"
    new_screen = {
        **_known_screen(), "identity": "new_state", "state_ref": "",
        "state_name": "恢复后的新窗口组合",
    }
    known = {**new_screen, "identity": "known", "state_ref": "s2"}

    class ReuseAgent(_Agent):
        def correspond_regions(self, **kwargs):
            current = kwargs["payload"]["current_regions"][0]
            return {"decisions": [{
                "current_region_ref": current["current_region_ref"],
                "decision": "reuse",
                "component_relation": "same_complete_component",
                "causal_relation": "none", "known_region_ref": "r1",
                "shared_operations": [{
                    "current_operation_ref": current["operations"][0]["operation_ref"],
                    "known_operation_ref": "o1", "reuse_level": "identity",
                }], "reason": "完整截图确认同一目标区块",
            }]}

        def review_operation_identities(self, **kwargs):
            return {"decisions": [{
                "current_operation_ref": item["current_operation_ref"],
                "known_operation_ref": item["known_operation_ref"],
                "decision": "same", "reuse_level": "identity",
                "reason": "当前操作的作用对象和效果相同",
            } for item in kwargs["payload"]["candidate_pairs"]]}

    agent = ReuseAgent([
        (_turn(screen=new_screen, page_report=partial), False),
        (_turn(screen=known, action={
            "kind": "click", "owner_ref": "el2",
            "point_1000": [500, 700],
        }), False),
        (_turn(screen=known, previous={
            "attempt_ref": "a1", "outcome": "success",
            "task_result": "completed", "visible_result": "目标操作生效",
            "corrected_target": "", "reason": "前后截图证明操作完成",
        }), True),
    ])
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("gray")), app_name="clocks",
        platform="desktop", output_root=str(tmp_path), agent=agent,
        max_actions=1)
    runtime.max_turns = 3
    assert runtime.restore(str(tmp_path / "exploration_ledger.json"))

    result = runtime.run(runtime.env._get_obs())

    assert len(runtime.env.actions) == 1
    assert runtime.ledger.attempts["a1"].outcome == "success"
    assert runtime.ledger.operations["o2"].canonical_operation_id == "co1"
    assert runtime.ledger.states["s2"].survey_complete is False
    assert runtime.ledger.survey_task("s2").status in {"pending", "active"}
    assert runtime.resume_region_rediscovery_required is False
    assert agent.contexts[1]["当前任务精确卡"]["kind"] == "explore_operation"
    assert result.status == "partial"


def test_resume_can_recover_before_finding_a_route_region(tmp_path):
    ledger = _seed_ledger()
    ledger.save(tmp_path / "exploration_ledger.json")
    agent = _Agent([
        (_turn(screen=_known_screen(), action={
            "kind": "back", "owner_ref": "", "target": "关闭遮挡",
        }), False),
        (_turn(screen=_known_screen(), previous={
            "attempt_ref": "a1", "outcome": "success",
            "task_result": "retry", "visible_result": "遮挡已关闭",
            "corrected_target": "", "reason": "可以继续识别目标区块",
        }), True),
    ])
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("gray")), app_name="clocks",
        platform="desktop", output_root=str(tmp_path), agent=agent,
        max_actions=1)
    runtime.max_turns = 2
    assert runtime.restore(str(tmp_path / "exploration_ledger.json"))

    runtime.run(runtime.env._get_obs())

    assert len(runtime.env.actions) == 1
    assert runtime.ledger.attempts["a1"].outcome == "success"
    assert runtime.pending_attempt_id == ""
    assert runtime.resume_region_rediscovery_required is True


def test_resume_can_route_from_partial_inventory(tmp_path):
    ledger = _contextual_region_route_ledger()
    ledger.states["s-unseen"].survey_complete = False
    ledger.operations["o-duration"].status = "pending"
    ledger.tasks["t-target"] = Task(
        "t-target", "explore_operation", "active",
        "s-alarm-editor", "o-duration", created_seq=1)
    ledger.tasks["t-survey"] = Task(
        "t-survey", "survey_page", "pending", "s-unseen", created_seq=2)
    ledger.current_task_id = "t-target"
    ledger.save(tmp_path / "exploration_ledger.json")
    screen = {
        **_known_screen(), "page_ref": "p-unseen", "state_ref": "s-unseen",
    }
    partial = {
        "regions": [{
            "region_ref": "r-nav", "name": "主导航", "summary": "当前路线起点",
            "elements": [{
                "element_ref": "el-unseen", "name": "Add Alarm",
                "operations": [{
                    "operation_ref": "co-alarm", "action": "click",
                    "target": "Add Alarm", "handling": "record",
                    "reason": "可从当前导航进入目标区块",
                }],
            }], "region_operations": [],
        }], "survey_complete": False, "coverage_note": "其余内容仍未清点",
    }
    agent = _Agent([
        (_turn(screen=screen, page_report=partial), False),
        (_turn(screen=screen, action={
            "kind": "click", "owner_ref": "el-unseen",
            "point_1000": [200, 100],
        }), False),
    ])
    runtime = ExplorationRuntime(
        env=_Env(_png("white"), _png("gray")), app_name="clocks",
        platform="desktop", output_root=str(tmp_path), agent=agent,
        max_actions=10)
    runtime.max_turns = 2
    assert runtime.restore(str(tmp_path / "exploration_ledger.json"))

    runtime.run(runtime.env._get_obs())

    assert len(runtime.env.actions) == 1
    assert runtime.resume_region_rediscovery_required is False
    assert runtime.ledger.states["s-unseen"].survey_complete is False
    assert runtime.ledger.tasks["t-survey"].status in {"pending", "active"}
    assert agent.contexts[1]["当前任务精确卡"]["region_route"]["status"] == "ready"
    assert runtime.ledger.attempts["a1"].action["operation_ref"] == "o-unseen"


def test_redundant_known_report_without_action_requires_immediate_progress(
        tmp_path):
    first = _turn(screen=_new_screen(), page_report=_report())
    waits_again = _turn(screen=_known_screen(), page_report=_report())
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    settle = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1", "outcome": "success",
            "task_result": "completed", "visible_result": "秒表开始计时。",
            "corrected_target": "", "reason": "前后图显示开始操作生效。",
        },
        finish=True,
    )
    env = _Env(_png("white"), _png("gray"))
    agent = _Agent([
        (first, False), (waits_again, False),
        (execute, False), (settle, True),
    ])
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=3,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert len(env.actions) == 1
    assert "不能再用 action=null 等待下一轮派发" in agent.contexts[2]["状态栏"]
    assert any(
        item["kind"] == "redundant_page_report_without_progress_rejected"
        for item in runtime.ledger.events
    )


def test_active_operation_turn_without_any_progress_is_rejected(tmp_path):
    first = _turn(screen=_new_screen(), page_report=_report())
    no_progress = _turn(screen=_known_screen())
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    settle = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1", "outcome": "success",
            "task_result": "completed", "visible_result": "秒表开始计时。",
            "corrected_target": "", "reason": "前后图显示开始操作生效。",
        },
        finish=True,
    )
    env = _Env(_png("white"), _png("gray"))
    agent = _Agent([
        (first, False), (no_progress, False),
        (execute, False), (settle, True),
    ])
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=3,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert len(env.actions) == 1
    assert "没有产生任何探索进展" in agent.contexts[2]["状态栏"]
    assert any(
        item["kind"] == "operation_turn_without_progress_rejected"
        for item in runtime.ledger.events
    )


def test_runtime_can_release_current_operation_without_another_action(tmp_path):
    report = _report()
    report["regions"][0]["operations"].append({
        "action": "click",
        "target": "重置按钮",
        "handling": "explore",
        "reason": "会重置当前计时状态。",
    })
    first = _turn(screen=_new_screen(), page_report=report)
    defer_first = _turn(
        screen=_known_screen(), current_task_result="deferred")
    fail_second = _turn(
        screen=_known_screen(), current_task_result="failed")
    fail_first = _turn(
        screen=_known_screen(), current_task_result="failed")
    finish = _turn(screen=_known_screen(), finish=True)
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (defer_first, False), (fail_second, False),
            (fail_first, False), (finish, False),
        ]),
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "terminal_gaps"
    assert len(result.gaps) == 2
    assert result.actions_used == 0
    assert [runtime.ledger.operations[item].status for item in ("o1", "o2")] == [
        "failed", "failed"]
    settled = [
        item for item in runtime.ledger.events
        if item["kind"] == "current_task_settled"
    ]
    assert [item["payload"]["result"] for item in settled] == [
        "deferred", "failed", "failed"]


def test_runtime_accepts_natural_same_page_state_after_survey(tmp_path):
    empty_report = _report(include_start=False)
    first = _turn(screen=_new_screen(), page_report=empty_report)
    confirmed_initial = _turn(
        screen=_known_screen(), page_report=empty_report)
    result_screen = {
        **_known_screen(),
        "identity": "new_state",
        "state_ref": "",
        "state_name": "异步结果已显示",
        "state_summary": "无需新动作，页面自然显示了结果列表",
    }
    third = _turn(screen=result_screen, page_report=empty_report)
    fourth = _turn(
        screen={
            **result_screen,
            "identity": "known",
            "state_ref": "s2",
        },
        page_report=empty_report,
        finish=True,
    )
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (confirmed_initial, False),
            (third, False), (fourth, False),
        ]),
        max_actions=1,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 0
    assert len(runtime.ledger.pages) == 1
    assert len(runtime.ledger.states) == 2
    assert runtime.ledger.survey_task("s1").status == "done"
    assert runtime.ledger.states["s2"].survey_complete is True
    completion = json.loads(
        (tmp_path / "modular_completion.json").read_text(encoding="utf-8"))
    assert completion["bundle_status"] == "compiled"


def test_runtime_allows_repeated_survey_actions_before_complete_report(tmp_path):
    scroll = {
        "kind": "scroll", "purpose": "", "owner_ref": "r1",
        "target": "页面内容区", "point_1000": [500, 700],
        "text": "", "direction": "up", "amount": 300, "operation_ref": "",
    }
    first = _turn(screen=_new_screen(), page_report=_survey_scroll_report())
    second = _turn(screen=_known_screen(), action=scroll)
    third = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1", "outcome": "no_effect", "task_result": "retry",
            "visible_result": "页面没有滚动。", "reason": "换一个位置继续观察。",
        },
        action={**scroll, "point_1000": [500, 500]},
    )
    fourth = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a2", "outcome": "no_effect", "task_result": "retry",
            "visible_result": "页面仍没有滚动。", "reason": "已确认当前方向到达边界。",
        },
        page_report=_survey_scroll_report(complete=True, known=True),
    )
    fifth = _turn(screen=_known_screen(), finish=True)
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env, app_name="clocks", platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (second, False), (third, True),
            (fourth, True), (fifth, False),
        ]),
        max_actions=3,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 2
    assert len(env.actions) == 2
    assert runtime.ledger.states["s1"].survey_complete is True


def test_runtime_does_not_override_no_effect_from_global_pixel_change(tmp_path):
    complete_report = _survey_scroll_report(complete=True, known=True)
    incomplete_report = _survey_scroll_report()
    scroll = {
        "kind": "scroll", "purpose": "", "owner_ref": "r1",
        "target": "页面内容区",
        "point_1000": [500, 700], "text": "", "direction": "down",
        "amount": 300, "operation_ref": "",
    }
    first = _turn(screen=_new_screen(), page_report=incomplete_report)
    execute = _turn(screen=_known_screen(), action=scroll)
    no_effect = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "outcome": "no_effect", "task_result": "retry",
            "visible_result": "页面异步更新，但目标 Region 没有滚动。",
            "reason": "全局像素变化不是该 Region 滚动成功的证据。",
        },
        page_report=complete_report,
    )
    finish = _turn(
        screen=_known_screen(), page_report=complete_report, finish=True)
    agent = _Agent([
        (first, False), (execute, False), (no_effect, True), (finish, False),
    ])
    env = _Env(_png("white"), _png("black"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 1
    assert runtime.ledger.attempts["a1"].outcome == "no_effect"
    rejected = [
        item for item in runtime.ledger.events
        if item["kind"] == "no_effect_visual_change_rejected"
    ]
    assert rejected == []


def test_unbound_route_ignores_reported_operation_completion(
        tmp_path, monkeypatch):
    ledger = _seed_ledger()
    task = TaskScheduler().choose(ledger)
    attempt = ActionAttempt(
        attempt_id="a-route", task_id=task.task_id, source_state_id="s1",
        purpose="route", action={
            "kind": "scroll", "purpose": "route", "owner_ref": "",
            "operation_ref": "", "target": "查看上方分类",
            "point_1000": [180.0, 400.0], "text": "", "direction": "up",
            "amount": 500,
        }, before_ref="action_attempts/a-route/before.png",
    )
    ledger.attempts[attempt.attempt_id] = attempt
    runtime = object.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.artifacts = ArtifactStore(str(tmp_path))
    runtime.pending_attempt_id = attempt.attempt_id
    runtime.pending_before = b"before"
    runtime.pending_action_error = ""
    runtime.state_identity_rechecks = set()
    runtime.pending_report_rejection_counts = {}
    runtime.pending_report_correction = {}
    monkeypatch.setattr(
        "gui_rewalk.src.core.explore.runtime.visible_change_ratio",
        lambda *_args: 0.05,
    )
    turn = parse_turn(
        _turn(
            screen=_known_screen(),
            previous={
                "attempt_ref": attempt.attempt_id,
                "element_actions": [],
                "region_actions": [{
                    "region_ref": "r1", "action": "scroll",
                    "direction": "up", "completed": True,
                }],
                "function_info": [], "parameter_info": None,
                "reason": "列表已经向上移动。",
            },
        ),
        has_pending_action=True,
        pending_attempt_id=attempt.attempt_id,
    )

    runtime._settle_pending(
        turn, screenshot=b"after", frame_ref="screenshots/after.png")

    assert attempt.outcome == "success"
    assert ledger.operations[task.operation_id].status == "pending"
    assert task.status == "active"
    assert runtime.pending_attempt_id == ""
    assert any(
        item["kind"] == "unbound_action_completed_owners_ignored"
        for item in ledger.events)


def test_runtime_rejects_android_scroll_while_soft_keyboard_visible():
    class _KeyboardEnv:
        keyboard_visible = True

        def is_soft_keyboard_visible(self):
            return self.keyboard_visible

    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "android"
    runtime.env = _KeyboardEnv()
    runtime.ledger = _seed_ledger()
    runtime.ledger.operations["o-scroll"] = Operation(
        "o-scroll", "r1", "scroll", "搜索结果列表", "recorded",
        source_occurrence_ids=["ro1"], variant_id="rv1",
        canonical_operation_id="co-scroll", scope="region",
        direction="down", parameter_status="none", parameter_summary="无参数",
    )
    runtime.ledger.regions["r1"].operation_ids.append("o-scroll")
    runtime.ledger.region_variants["rv1"].operation_ids.append("o-scroll")
    task = Task("t-keyboard", "survey_page", "active", "s1")
    action = ActionRequest(
        kind="scroll", purpose="survey", target="搜索结果列表",
        point_1000=[500, 500], text="", direction="down", amount=500,
        operation_ref="o-scroll", owner_ref="r1",
    )

    issue = runtime._validate_action(task, action)

    assert "软键盘" in issue
    runtime.env.keyboard_visible = False
    assert runtime._validate_action(task, action) == ""


def test_runtime_keeps_main_agent_observation_after_incomplete_region_scroll(
    tmp_path,
):
    complete_report = _survey_scroll_report(complete=True, known=True)
    complete_report["regions"][0]["memory"] = "滚动未成功，当前显示异步更新后的内容。"
    first = _turn(screen=_new_screen(), page_report=_survey_scroll_report())
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "scroll", "purpose": "", "owner_ref": "r1",
            "target": "连续内容", "point_1000": [500, 600],
            "text": "", "direction": "down", "amount": 500, "operation_ref": "",
        },
    )
    observed = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1", "element_actions": [],
            "region_actions": [{
                "region_ref": "r1", "action": "scroll",
                "direction": "down", "completed": False,
            }],
            "function_info": [], "parameter_info": None,
            "reason": "列表没有位移，但当前画面内容已异步更新。",
        },
        page_report=complete_report,
    )
    finish = _turn(screen=_known_screen(), finish=True)
    env = _Env(_png("white"), _png("black"))
    runtime = ExplorationRuntime(
        env=env, app_name="clocks", platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (execute, False), (observed, True), (finish, False),
        ]),
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 1
    assert runtime.ledger.attempts["a1"].outcome == "uncertain"
    assert "异步更新" in runtime.ledger.regions["r1"].memory
    assert not any(
        item["kind"] == "scroll_visual_mismatch_quarantined"
        for item in runtime.ledger.events)


def test_runtime_rejects_scroll_without_region_owner_before_dispatch():
    runtime = object.__new__(ExplorationRuntime)
    runtime.platform = "desktop"
    runtime.ledger = _seed_ledger()
    task = Task("t-survey", "survey_page", "active", "s1")
    action = ActionRequest(
        kind="scroll", purpose="survey", target="页面内容",
        point_1000=[500, 600], text="", direction="down", amount=500,
        operation_ref="", owner_ref="",
    )

    assert "不允许空 owner 滚动" in runtime._validate_action(task, action)


def test_runtime_quarantines_delivery_error_landing_before_state_binding(
    tmp_path,
):
    input_report = {
        "regions": [{
            "name": "搜索工具栏",
            "summary": "提供搜索输入",
            "memory": "搜索输入框尚未填写。",
            "operations": [{
                "action": "input_text",
                "target": "Search 输入框",
                "handling": "explore",
                "reason": "代表输入会显示搜索结果。",
            }],
        }],
        "survey_complete": True,
        "coverage_note": "搜索页清点完成。",
    }
    first = _turn(screen=_new_screen(), page_report=input_report)
    execute = _turn(
        screen=_known_screen(),
        action={
            "kind": "input_text", "purpose": "execute",
            "owner_ref": "el1", "target": "Search 输入框",
            "point_1000": [500, 200], "text": "GUITRAV",
            "direction": "", "amount": 650, "operation_ref": "o1",
        },
    )
    selector_report = {
        "regions": [{
            "name": "月份年份选择器",
            "summary": "错误点位打开的选择器",
            "memory": "不应进入目标输入 Operation 的图。",
            "operations": [],
        }],
        "survey_complete": True,
        "coverage_note": "错误 landing。",
    }
    wrong_landing = _turn(
        screen={
            **_known_screen(),
            "identity": "new_state",
            "state_ref": "",
            "state_name": "月份年份选择器",
            "state_summary": "错误 input_text 点位打开了选择器。",
        },
        previous={
            "attempt_ref": "a1",
            "element_actions": [{
                "element_ref": "el1", "action": "input_text",
                "completed": True,
            }],
            "region_actions": [],
            "function_info": [{
                "region_ref": "r1",
                "memory": "错误 landing 不应写入。",
            }],
            "parameter_info": None,
            "reason": "错误点位没有聚焦输入框。",
        },
        page_report=selector_report,
    )
    release = _turn(
        screen=_known_screen(), current_task_result="failed")
    finish = _turn(screen=_known_screen(), finish=True)

    class _DeliveryErrorEnv(_Env):
        def step(self, action, pause=0):
            observation = super().step(action, pause=pause)
            observation["action_error"] = "input_text_target_not_focused"
            return observation

    agent = _Agent([
        (first, False), (execute, False), (wrong_landing, True),
        (release, False), (finish, False),
    ])
    env = _DeliveryErrorEnv(_png("white"), _png("black"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="android",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert len(runtime.ledger.states) == 1
    assert not any(
        region.name == "月份年份选择器"
        for region in runtime.ledger.regions.values())
    assert runtime.ledger.attempts["a1"].outcome == "no_effect"
    assert any(
        item["kind"] == "action_delivery_error_landing_quarantined"
        for item in runtime.ledger.events)
    assert "异常 landing" in agent.contexts[3]["状态栏"]


def test_runtime_rejects_fourth_no_effect_survey_in_same_direction(tmp_path):
    incomplete = _survey_scroll_report()
    complete_report = _survey_scroll_report(complete=True, known=True)
    scroll_up = {
        "kind": "scroll", "purpose": "", "owner_ref": "r1",
        "target": "页面内容区",
        "point_1000": [500, 700], "text": "", "direction": "up",
        "amount": 300, "operation_ref": "",
    }
    no_effect = lambda attempt_ref: {
        "attempt_ref": attempt_ref,
        "outcome": "no_effect", "task_result": "retry",
        "visible_result": "页面没有滚动。",
        "reason": "需要改变调查参数。",
    }
    first = _turn(screen=_new_screen(), page_report=incomplete)
    execute = _turn(screen=_known_screen(), action=scroll_up)
    second = _turn(
        screen=_known_screen(), previous=no_effect("a1"),
        action={**scroll_up, "point_1000": [500, 650]})
    third = _turn(
        screen=_known_screen(), previous=no_effect("a2"),
        action={**scroll_up, "point_1000": [500, 800]})
    rejected = _turn(
        screen=_known_screen(), previous=no_effect("a3"),
        action={**scroll_up, "point_1000": [500, 850]})
    corrected = _turn(
        screen=_known_screen(),
        action={**scroll_up, "direction": "down"})
    complete = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a4",
            "outcome": "success", "task_result": "retry",
            "visible_result": "已显示视口下方的同质内容。",
            "reason": "已有足够证据完成清点。",
        },
        page_report=complete_report,
    )
    finish = _turn(screen=_known_screen(), finish=True)
    agent = _Agent([
        (first, False), (execute, False), (second, True),
        (third, True), (rejected, True),
        (corrected, False), (complete, True), (finish, False),
    ])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=6,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 4
    assert len(env.actions) == 4
    assert [
        action["parameters"]["dy"] for action in env.actions
    ] == [2, 2, 2, -2]
    assert "查看视口下方用 down" in agent.contexts[5]["状态栏"]
    rejected_events = [
        item for item in runtime.ledger.events
        if item["kind"] == "action_rejected"
    ]
    assert len(rejected_events) == 1
    assert rejected_events[0]["payload"]["task_id"] == "t1"


def test_runtime_registers_region_before_region_owned_survey_scroll(tmp_path):
    region = {
        "region_ref": "",
        "name": "可滚动内容",
        "summary": "包含被截断的连续内容",
        "memory": "当前只看到顶部，需要向下调查。",
        "elements": [],
        "region_operations": [{
            "operation_ref": "",
            "action": "scroll",
            "target": "查看下方内容",
            "direction": "down",
            "handling": "record",
            "reason": "截图显示下方还有连续内容。",
            "parameter_status": "none",
            "parameter_summary": "无参数",
        }],
    }
    incomplete = {
        "regions": [region],
        "survey_complete": False,
        "coverage_note": "先登记 Region，再执行调查滚动。",
    }
    complete = {
        "regions": [{
            **region,
            "region_ref": "r1",
            "region_operations": [{
                **region["region_operations"][0],
                "operation_ref": "co1",
            }],
        }],
        "survey_complete": True,
        "coverage_note": "已看到下方代表内容。",
    }
    first = _turn(screen=_new_screen(), page_report=incomplete)
    second = _turn(
        screen=_known_screen(),
        action={
            "kind": "scroll", "purpose": "", "owner_ref": "r1",
            "target": "查看下方内容", "point_1000": [500, 700],
            "text": "", "direction": "down", "amount": 300,
            "operation_ref": "",
        },
    )
    third = _turn(
        screen=_known_screen(),
        previous={
            "attempt_ref": "a1",
            "element_actions": [],
            "region_actions": [{
                "region_ref": "r1", "action": "scroll",
                "direction": "down", "completed": True,
            }],
            "function_info": [], "parameter_info": None,
            "reason": "内容已向上移动，并显示下方代表内容。",
        },
        page_report=complete,
        finish=True,
    )
    agent = _Agent([(first, False), (second, False), (third, True)])
    env = _Env(_png("white"), _png("black"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=2,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert result.actions_used == 1
    assert len(env.actions) == 1
    assert runtime.ledger.states["s1"].survey_complete is True
    attempt = runtime.ledger.attempts["a1"]
    assert attempt.action["owner_ref"] == "r1"
    assert attempt.action["operation_ref"] == "o1"
    assert attempt.purpose == "survey"
    assert runtime.ledger.operations["o1"].status == "verified"


def test_incomplete_report_correction_does_not_promise_operation_dispatch(tmp_path):
    report = _report()
    incomplete = {**report, "survey_complete": False}
    first = _turn(
        screen=_new_screen(),
        page_report=incomplete,
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    complete = _turn(screen=_known_screen(), page_report=report)
    fail_operation = _turn(
        screen=_known_screen(), current_task_result="failed")
    finish = _turn(screen=_known_screen(), finish=True)
    agent = _Agent([
        (first, False), (complete, False),
        (fail_operation, False), (finish, False),
    ])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=1,
    )

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "terminal_gaps"
    assert len(result.gaps) == 1
    correction = agent.contexts[1]["状态栏"]
    assert "survey_complete=false" in correction
    assert "框架不会派发功能操作" in correction
    assert "清点完成只表示可见区块和操作已经列全" in correction
    assert "不要求先点击已列操作" in correction
    assert "下一轮使用框架派发" not in correction


def test_runtime_settles_external_result_before_recovery(tmp_path):
    first = _turn(screen=_new_screen(), page_report=_report())
    second = _turn(screen=_known_screen(), page_report=_report())
    third = _turn(
        screen=_known_screen(),
        action={
            "kind": "click", "purpose": "execute", "target": "开始按钮",
            "point_1000": [500, 700], "text": "", "direction": "",
            "amount": 650, "operation_ref": "o1",
        },
    )
    external = {
        "app_scope": "target_app",
        "strategy": "误把外部选择器识别成目标应用页面。",
        "screen": {
            "identity": "new_page",
            "page_ref": "",
            "page_name": "系统选择器",
            "page_summary": "外部系统选择器。",
            "state_ref": "",
            "state_name": "默认",
            "state_summary": "外部系统选择器默认状态。",
        },
        "previous_action": {
            "attempt_ref": "a1",
            "outcome": "success",
            "task_result": "completed",
            "visible_result": "打开了系统选择器。",
            "reason": "目标入口的外部效果已经可见。",
        },
        "page_report": None,
        "action": None,
        "finish": False,
        "reason": "外部界面不写入目标应用地图。",
    }
    fifth = _turn(screen=_known_screen(), finish=True)
    before = _png("white")
    env = _Env(before, _png("gray"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="clocks",
        platform="desktop",
        output_root=str(tmp_path),
        agent=_Agent([
            (first, False), (second, False), (third, False),
            (external, True), (fifth, False),
        ]),
        max_actions=2,
    )

    class _RecoverScope:
        last_reason = "测试中的委托外部界面"

        def __init__(self):
            self.calls = 0
            self.checks = 0

        def check(self):
            self.checks += 1
            return "external" if self.checks == 4 else "target"

        def recover(self):
            self.calls += 1
            env.observation = {"screenshot": before}
            return env.observation

    recovery = _RecoverScope()
    runtime.scope = recovery

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert recovery.calls == 1
    assert runtime.ledger.operation_task("o1").status == "done"
    assert runtime.ledger.operations["o1"].status == "verified"
    assert len(runtime.ledger.transitions) == 0
    assert all(page.name != "系统选择器" for page in runtime.ledger.pages.values())


def test_runtime_stops_after_repeated_external_recovery_without_model_calls(
    tmp_path,
):
    finish = _turn(
        screen=_new_screen(),
        page_report=_report(include_start=False),
        finish=True,
    )
    agent = _Agent([(finish, False)])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="unlaunchable-app",
        platform="android",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=0,
    )

    class _AlwaysExternalThenTarget:
        last_reason = "目标 App 无法进入前景"

        def __init__(self):
            self.checks = 0
            self.recoveries = 0

        def check(self):
            self.checks += 1
            return "external" if self.checks <= 4 else "target"

        def recover(self):
            self.recoveries += 1
            return env._get_obs()

    scope = _AlwaysExternalThenTarget()
    runtime.scope = scope

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "scope_recovery_exhausted"
    assert scope.recoveries == 3
    assert runtime.model_turns == 0
    assert agent.contexts == []
    assert any(
        item["kind"] == "external_surface_recovery_exhausted"
        for item in runtime.ledger.events
    )


def test_system_target_scope_rejects_model_external_label_without_recovery(
    tmp_path,
):
    external = _turn(screen=None)
    external["app_scope"] = "external_app"
    external["strategy"] = "把全屏提示误判为外部界面。"
    target = _turn(
        screen=_new_screen(),
        page_report=_report(include_start=False),
        finish=True,
    )
    agent = _Agent([(external, False), (target, False)])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env,
        app_name="android_clock",
        platform="android",
        output_root=str(tmp_path),
        agent=agent,
        max_actions=0,
    )

    class _TargetScope:
        last_reason = "Android 前景包：com.google.android.deskclock"

        def __init__(self):
            self.recoveries = 0

        @staticmethod
        def check():
            return "target"

        def recover(self):
            self.recoveries += 1
            return env._get_obs()

    scope = _TargetScope()
    runtime.scope = scope

    result = runtime.run(env._get_obs())

    assert result.status == "complete"
    assert scope.recoveries == 0
    assert env.actions == []
    assert "系统前景已确认属于目标应用" in agent.contexts[1]["状态栏"]
    assert any(
        item["kind"] == "model_external_scope_conflict_rejected"
        for item in runtime.ledger.events
    )


def test_prompt_follows_framework_target_scope_for_system_style_surfaces():
    assert "框架确认目标应用在前台" in MAIN_SYSTEM_PROMPT
    assert "系统风格的应用内引导仍按目标应用处理" in MAIN_SYSTEM_PROMPT


def test_repeated_model_external_label_on_target_scope_stops_bounded(
    tmp_path,
):
    external = _turn(screen=None)
    external["app_scope"] = "external_app"
    target = _turn(
        screen=_new_screen(), page_report=_report(include_start=False),
        finish=True)
    agent = _Agent([
        (external, False), (external, False), (external, False),
        (target, False),
    ])
    env = _Env(_png("white"), _png("white"))
    runtime = ExplorationRuntime(
        env=env, app_name="android_clock", platform="android",
        output_root=str(tmp_path), agent=agent, max_actions=0)

    class _TargetScope:
        last_reason = "Android 前景包：com.google.android.deskclock"

        @staticmethod
        def check():
            return "target"

        @staticmethod
        def recover():
            raise AssertionError("target-owned surface must not recover as external")

    runtime.scope = _TargetScope()

    result = runtime.run(env._get_obs())

    assert result.status == "partial"
    assert result.stop_reason == "model_scope_conflict_exhausted"
    assert runtime.model_turns == 3


def test_android_scope_uses_actual_foreground_package():
    class _Controller:
        def foreground_package(self):
            return "com.google.android.apps.wellbeing"

    env = type("AndroidEnv", (), {
        "platform": "android",
        "controller": _Controller(),
    })()
    guard = ScopeGuard(
        env=env,
        app_name="android_clock",
        platform="Android",
    )

    assert guard.check() == "external"
    assert guard.last_reason == (
        "Android 前景包：com.google.android.apps.wellbeing")


def test_android_recovery_uses_back_before_relaunch():
    class _Controller:
        def current_activity(self):
            return "com.google.android.deskclock/.DeskClock"

    class _AndroidEnv:
        platform = "android"
        controller = _Controller()

        def __init__(self):
            self.actions = []

        def step(self, action, pause=0):
            self.actions.append((action, pause))
            return {"screenshot": b"target"}

        def _get_obs(self):
            return {"screenshot": b"fallback"}

    env = _AndroidEnv()
    relaunches = []
    guard = ScopeGuard(
        env=env,
        app_name="android_clock",
        platform="Android",
        relaunch_fn=lambda: relaunches.append(True),
    )

    observation = guard.recover()

    assert observation == {"screenshot": b"target"}
    assert env.actions == [({"action_type": "navigate_back"}, 1.0)]
    assert relaunches == []


def test_android_recovery_relaunches_when_back_stays_external():
    class _Controller:
        def foreground_package(self):
            return "com.google.android.apps.wellbeing"

    class _AndroidEnv:
        platform = "android"
        controller = _Controller()

        def step(self, action, pause=0):
            return {"screenshot": b"still-external"}

        def _get_obs(self):
            return {"screenshot": b"fallback"}

    relaunches = []
    guard = ScopeGuard(
        env=_AndroidEnv(),
        app_name="android_clock",
        platform="Android",
        relaunch_fn=lambda: relaunches.append(True) or {
            "screenshot": b"target"},
    )

    assert guard.recover() == {"screenshot": b"target"}
    assert relaunches == [True]


def test_android_process_restart_uses_data_preserving_relaunch_directly():
    class _AndroidEnv:
        platform = "android"

        @staticmethod
        def _get_obs():
            return {"screenshot": b"fallback"}

    relaunches = []
    guard = ScopeGuard(
        env=_AndroidEnv(),
        app_name="android_clock",
        platform="Android",
        relaunch_fn=lambda: relaunches.append("force-stop+launch") or {
            "screenshot": b"fresh-entry",
        },
    )

    assert guard.restart_preserving_data() == {
        "screenshot": b"fresh-entry",
    }
    assert relaunches == ["force-stop+launch"]


def test_repeated_recover_no_effect_requests_one_restart_before_failed_gap():
    ledger = ExplorationLedger()
    ledger.tasks["t1"] = Task(
        "t1", "survey_page", "active", state_id="s1")
    ledger.current_task_id = "t1"
    for attempt_id in ("a1", "a2"):
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id,
            "t1",
            "s1",
            "recover",
            {"kind": "back"},
            f"action_attempts/{attempt_id}/before.png",
            outcome="no_effect",
        )

    runtime = ExplorationRuntime.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.platform = "Android"
    runtime.restart_recovery_task_id = ""
    runtime.restarted_recovery_task_ids = set()

    first_exhaustion = runtime._fail_repeated_no_effect_recovery(
        ledger.tasks["t1"])

    assert first_exhaustion is False
    assert ledger.tasks["t1"].status == "active"
    assert runtime.restart_recovery_task_id == "t1"

    runtime.restart_recovery_task_id = ""
    runtime.restarted_recovery_task_ids.add("t1")
    second_exhaustion = runtime._fail_repeated_no_effect_recovery(
        ledger.tasks["t1"])

    assert second_exhaustion is True
    assert ledger.tasks["t1"].status == "failed"


def test_desktop_recover_no_effect_keeps_existing_failed_gap_behavior():
    ledger = ExplorationLedger()
    ledger.tasks["t1"] = Task(
        "t1", "survey_page", "active", state_id="s1")
    ledger.current_task_id = "t1"
    for attempt_id in ("a1", "a2"):
        ledger.attempts[attempt_id] = ActionAttempt(
            attempt_id,
            "t1",
            "s1",
            "recover",
            {"kind": "back"},
            f"action_attempts/{attempt_id}/before.png",
            outcome="no_effect",
        )
    runtime = ExplorationRuntime.__new__(ExplorationRuntime)
    runtime.ledger = ledger
    runtime.scheduler = TaskScheduler()
    runtime.platform = "desktop"
    runtime.restart_recovery_task_id = ""
    runtime.restarted_recovery_task_ids = set()

    exhausted = runtime._fail_repeated_no_effect_recovery(
        ledger.tasks["t1"])

    assert exhausted is True
    assert ledger.tasks["t1"].status == "failed"
    assert runtime.restart_recovery_task_id == ""


def test_interruption_prompt_never_selects_login():
    assert "明确显示加载、倒计时、扫描或异步进度" in MAIN_SYSTEM_PROMPT
    assert "外部登录、添加账号、账号选择或身份授权入口绝不执行" in MAIN_SYSTEM_PROMPT
    assert "external_auth_required" in MAIN_SYSTEM_PROMPT
