"""Offline contracts for Luna-led screenshot exploration."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path

from PIL import Image

from gui_rewalk.src.core.visual_traversal.runtime import autonomous_loop as loop


def _png(color: str) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (100, 80), color).save(stream, format="PNG")
    return stream.getvalue()


def _simple_page_update(page_name: str) -> loop.PageUpdate:
    return loop.PageUpdate(
        page_name=page_name,
        regions=[{
            "name": "Main", "summary": "Visible fixture content",
            "bbox_1000": [0, 0, 1000, 1000],
            "coverage_complete": True,
        }],
        new_entries=[],
    )


def _complete_fixture_survey(runtime, page_name: str, screenshot: bytes) -> None:
    state = loop._region_state(runtime, page_name)
    frame_id = loop.screenshot_frame_id(screenshot)
    state.observe_frame(frame_id)
    state.apply_agent_update([{
        "name": "Main", "summary": "Visible fixture content",
        "bbox_1000": [0, 0, 1000, 1000],
        "coverage_complete": True,
    }], frame_id=frame_id)


def _bind_incomplete_page(runtime, page_name: str, screenshot: bytes) -> None:
    canonical, issue = runtime.protocol_map.observe(
        name=page_name,
        summary=f"Visible {page_name}",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=screenshot,
        commit_regions=False,
    )
    assert (canonical, issue) == (page_name, "")
    state = loop._region_state(runtime, page_name)
    frame_id = loop.screenshot_frame_id(screenshot)
    state.observe_frame(frame_id)
    state.apply_agent_update([{
        "name": "Main",
        "coverage_complete": False,
    }], frame_id=frame_id)


def _turn(
    screen: str,
    *,
    action: str,
    target: str = "",
    point=None,
    outcome: str = "not_applicable",
    corrected_target: str = "",
    matches_intent: bool = True,
    safety: str = "safe",
    tool_name: str = "",
    tool_arguments=None,
    identity: str = "new",
    regions=(),
    tool_review=None,
    page_update=None,
    entry_review=None,
    previous_reason: str = "",
    failure_kind: str = "",
):
    return loop.AutonomousTurn(
        screen_name=screen,
        screen_summary=f"Visible {screen}",
        previous=loop.PreviousAssessment(
            outcome=outcome,
            reason=(
                previous_reason
                or ("Previous action assessed"
                    if outcome != "not_applicable" else "No previous action")
            ),
            matches_intent=matches_intent,
            failure_kind=failure_kind,
        ),
        decision=loop.AutonomousDecision(
            action=action,
            target=target,
            point_1000=point,
            direction="down" if action == "SCROLL" else "",
            reason=f"Explore {target or screen}",
            expected_result="Observe the next screen",
            safety=safety,
            tool_name=tool_name,
            tool_arguments=dict(tool_arguments or {}),
        ),
        registration=loop.SurfaceRegistration(
            identity=identity,
            matched_page_name=(screen if identity == "known" else ""),
            surface_kind="page",
            regions=list(regions),
        ),
        previous_tool_review=(
            loop.PreviousToolReview(**tool_review)
            if tool_review else None
        ),
        page_update=page_update,
        entry_review=(
            loop.EntryReview(independent_entries=list(entry_review))
            if entry_review is not None else None
        ),
    )


class _Agent:
    model = "gpt-5.6-luna"

    def __init__(self, turns):
        self.turns = iter(turns)
        self.calls = []
        self.backend_runs = []

    def decide(self, screenshot, history, **values):
        self.calls.append((screenshot, list(history), dict(values)))
        try:
            return next(self.turns)
        except StopIteration:
            return None

    def review_region_proposal(self, request):
        checks = []
        for region in request.get("proposed_regions") or []:
            if not isinstance(region, dict):
                continue
            region_ref = str(
                region.get("equivalent_to_region_ref") or "").strip()
            if region_ref:
                checks.append({
                    "region_name": str(region.get("name") or ""),
                    "region_ref": region_ref,
                    "verdict": "same",
                    "reason": "The fixture proposal matches the candidate.",
                })
        return {
            "decision": "approve",
            "partition_issues": [],
            "equivalence_checks": checks,
            "reason": "The fixture Region proposal is complete and coherent.",
        }

    def review_entry_candidates(self, request):
        candidates = [{
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        } for item in request.get("candidates") or []]
        self.entry_review_calls = getattr(self, "entry_review_calls", [])
        self.entry_review_calls.append(dict(request))
        return {
            "independent_entries": candidates,
            "missed_entries": [],
            "deferred_entries": [],
            "deferred_regions": [],
            "reason_consistent": True,
            "reason": "The fixture candidates represent primary functions.",
        }


class _QwenTransport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
        self.model_version = ""

    def predict_mm_with_policy(
        self, prompt, images, max_attempts, timeout_seconds=None,
    ):
        self.calls.append({
            "prompt": prompt,
            "images": list(images),
            "max_attempts": max_attempts,
            "timeout_seconds": timeout_seconds,
        })
        return next(self.responses), 123, 45, 1

    @staticmethod
    def parse_json(response):
        return json.loads(response)


class _Env:
    vm_platform = "local_html"

    def __init__(self, initial, results=()):
        self.current = initial
        self.results = list(results)
        self.actions = []

    def _get_obs(self):
        return self.current

    def step(self, action, pause=0):
        self.actions.append((action, pause))
        if self.results:
            self.current = self.results.pop(0)
        return self.current


def _runtime(
    tmp_path, initial, turns, results=(), *, max_actions=6,
    identity_resolver=None, target_edge_scope=None,
):
    agent = _Agent(turns)
    env = _Env(initial, results)
    runtime = loop.AutonomousTraversalRuntime(
        env=env,
        decision_agent=agent,
        app_name="fixture",
        output_root=str(tmp_path),
        max_states=20,
        max_actions=max_actions,
        identity_resolver=identity_resolver,
        target_edge_scope=target_edge_scope,
    )
    return runtime, env, agent


def _identity_arguments(name: str) -> dict:
    return {
        "suspected_pages": [],
        "proposed_new_name": name,
        "reason": f"Check whether {name} is a distinct page.",
    }


def test_android_system_surface_never_reaches_agent_or_page_registration(
    tmp_path, monkeypatch,
) -> None:
    for verdicts, expected_stop in (
        ([False, False], "left_target_app"),
        ([None, None], "focus_unknown"),
    ):
        output_root = tmp_path / expected_stop
        screen = {"screenshot": _png("navy")}
        runtime, env, agent = _runtime(output_root, screen, [])
        env.vm_platform = "android"
        runtime.platform = "android"
        results = iter(verdicts)
        monkeypatch.setattr(
            loop, "is_app_foreground",
            lambda _env, _app: next(results),
        )

        graph = loop.run_autonomous_traversal(runtime, screen)

        assert graph.stop_reason == expected_stop
        assert graph.graph.number_of_nodes() == 0
        assert agent.calls == []
        assert env.actions == []
        trace = json.loads(
            (output_root / "autonomous_trace.json").read_text("utf-8"))
        assert trace["history"][-1]["kind"] == "app_scope_violation"
        assert trace["history"][-1]["outcome"] == expected_stop


def test_android_external_entry_is_semantic_terminal_then_app_reopens(
    tmp_path, monkeypatch,
) -> None:
    home = {"screenshot": _png("navy")}
    external = {"screenshot": _png("orange")}
    runtime, env, _agent = _runtime(
        tmp_path,
        home,
        [
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                tool_name="navigate",
                tool_arguments={"operation": "wait"},
                page_update=loop.PageUpdate(
                    page_name="Home",
                    regions=[{
                        "name": "Main", "summary": "Main functions",
                        "bbox_1000": [0, 0, 1000, 1000],
                        "coverage_complete": True,
                    }],
                    new_entries=[{
                        "region_name": "Main",
                        "target": "Open external help",
                        "bbox_1000": [300, 300, 700, 500],
                    }],
                ),
            ),
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                target="Open external help", tool_name="click",
                tool_arguments={
                    "target": "Open external help", "entry_id": "ae1",
                    "point_1000": [500, 400],
                },
            ),
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                tool_name="finish_exploration", tool_arguments={
                    "reason": "All registered function entries are covered.",
                    "unreachable_evidence": [],
                },
            ),
        ],
        [external],
    )
    runtime.protocol_map.observe(
        name="Home", summary="Visible Home", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=home["screenshot"], commit_regions=False,
    )
    env.vm_platform = "android"
    runtime.platform = "android"
    monkeypatch.setattr(
        loop, "is_app_foreground",
        lambda _env, _app: env.current["screenshot"] != external["screenshot"],
    )

    def restart(_env, _app_name):
        env.current = home
        return True

    monkeypatch.setattr(loop, "restart_app_preserving_data", restart)

    graph = loop.run_autonomous_traversal(runtime, home)

    assert graph.stop_reason == "model_finished"
    assert list(runtime.protocol_map.pages) == ["Home"]
    assert runtime.entry_ledger.get("ae1").status.value == "verified"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text("utf-8"))
    external_action = next(
        item for item in trace["history"]
        if item.get("semantic_only_terminal") is True)
    assert external_action["outcome"] == "left_target_app"
    assert any(
        item.get("kind") == "app_scope_recovery"
        and item.get("outcome") == "restarted_target_app"
        for item in trace["history"]
    )


def test_same_natural_page_reuses_one_graph_node_until_agent_finishes(
    tmp_path,
) -> None:
    before = {"screenshot": _png("navy")}
    after = {"screenshot": _png("blue")}
    runtime, env, _agent = _runtime(
        tmp_path, before, [], [after], max_actions=0)
    runtime.max_states = 1
    runtime.protocol_map.observe(
        name="Home", summary="Visible Home", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=before["screenshot"], commit_regions=False,
    )
    _complete_fixture_survey(runtime, "Home", before["screenshot"])
    runtime.decision_agent.turns = iter([
        _turn(
            "Home", action="CALL_TOOL", identity="known", target="Refresh",
            tool_name="click", tool_arguments={
                "frame_id": loop.screenshot_frame_id(before["screenshot"]),
                "target": "Refresh", "point_1000": [500, 500],
                "temporary_bbox_1000": None, "entry_id": "",
                "current_value": "", "expected_new_value": "",
                "restore_required": False,
            },
        ),
        _turn(
            "Home", action="CALL_TOOL", identity="known",
            outcome="changed", corrected_target="Refresh",
            tool_name="finish_exploration", tool_arguments={
                "reason": "The same natural page has been observed.",
                "unreachable_evidence": [],
            },
        ),
    ])

    graph = loop.run_autonomous_traversal(runtime, before)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 1
    assert graph.graph.number_of_nodes() == 1
    assert len(runtime.protocol_map.pages) == 1


def test_main_prompt_requires_before_after_grounded_landing_assessment() -> None:
    assert "所附动作前图与最新图" in loop.AUTONOMOUS_PROMPT
    assert "点击目标由 pending_action 和 Reviewer 固定" in loop.AUTONOMOUS_PROMPT
    assert "不能根据落地页把它改成另一个按钮" in loop.AUTONOMOUS_PROMPT
    assert "不要根据按钮名称预测尚未登记的目的地" in loop.AUTONOMOUS_PROMPT
    assert "另一个入口也到同一页面" in loop.AUTONOMOUS_PROMPT
    settlement = loop.protocol_prompt_for(
        "explore_entry", "locate_entry", has_pending_action=True)
    assert "task.page is its before-action" in settlement
    assert "Settle the result before routing back" in " ".join(settlement.split())
    assert "即使画面已经变化" in loop.AUTONOMOUS_PROMPT
    assert "screen.name 是当前功能页面在全局图中的规范节点名" in loop.AUTONOMOUS_PROMPT
    assert "每轮回复都必须填写一个非空的顶层 reason" in loop.AUTONOMOUS_PROMPT
    assert "控件是否可用可能取决于当前环境" in loop.AUTONOMOUS_PROMPT
    assert "在 reason 中说明最可能的原因" in loop.AUTONOMOUS_PROMPT
    matches_description = loop.RESPONSE_SCHEMA["properties"][
        "previous_action"
    ]["properties"]["matches_intent"]["description"]
    assert "pending entry or action" in matches_description
    previous_schema = loop.RESPONSE_SCHEMA["properties"]["previous_action"]
    assert "reason" in previous_schema["required"]
    assert "target_name" not in previous_schema["properties"]
    assert set(loop.RESPONSE_SCHEMA["properties"]["screen"][
        "properties"]) == {"name", "identity"}


def test_prompt_keeps_current_task_scoped_without_blocking_intermediate_edges() -> None:
    survey = loop.build_prompt(
        [], app_name="fixture", platform="local_html",
        exploration_map={"exploration_task": {
            "task_type": "survey_page", "phase": "survey_region",
        }},
    )
    entry = loop.build_prompt(
        [], app_name="fixture", platform="local_html",
        exploration_map={"exploration_task": {
            "task_type": "explore_entry", "phase": "locate_entry",
        }},
    )
    assert "当前任务是 survey_page" in survey
    assert "不执行已登记入口的功能" in survey
    assert "共享 Region 是入口去重的候选边界" in survey
    assert "框架自动绑定 Page 和 Region" in survey
    assert "当前任务是 explore_entry" in entry
    assert "途中首次出现的新页面或真实跳转边可以" in entry
    assert "完整 Region/page_update 调查留给框架随后派发" in entry
    assert "当前阶段是 survey_region" in survey
    assert "覆盖目标是发现不同质 Region 和功能入口类型" in survey
    assert "不是枚举所有内容实例" in survey
    assert "一次无变化或临时加载停顿" in survey
    assert "当前阶段是 locate_entry" in entry
    assert "完成后令 action=null" in survey and "完成后令 action=null" in entry


def test_stage_transition_defers_tool_until_fresh_stage_prompt(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    runtime, env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Home", action="CALL_TOOL", target="Open details",
                page_update=_simple_page_update("Home"),
                tool_name="click", tool_arguments={
                    "frame_id": frame_id,
                    "target": "Open details",
                    "point_1000": [500, 500],
                    "temporary_bbox_1000": None,
                    "entry_id": "",
                    "current_value": "",
                    "expected_new_value": "",
                    "restore_required": False,
                },
            ),
            _turn(
                "Home", action="NONE", identity="known",
                page_update=_simple_page_update("Home"),
            ),
            _turn(
                "Home", action="NONE", identity="known",
            ),
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                tool_name="finish_exploration", tool_arguments={
                    "reason": "No staged work remains.",
                    "unreachable_evidence": [],
                },
            ),
        ],
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert env.actions == []
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text("utf-8"))
    transition = next(
        item for item in trace["history"]
        if item.get("kind") == "stage_transition"
    )
    assert transition["from_stage"] == "identify_page"
    assert transition["to_stage"] == "record_regions"
    assert transition["deferred_tool"] == "click"
    assert transition["deferred_status"] == "not_executed"
    assert any(
        item.get("kind") == "stage_context_feedback"
        and item.get("outcome") == "page_update_deferred"
        for item in trace["history"]
    )


def test_history_summary_omits_internal_stage_transition_from_agent_context() -> None:
    summary = loop._history_summary([{
        "kind": "stage_transition",
        "outcome": "stage_advanced",
        "from_stage": "locate_entry",
        "to_stage": "route_to_source",
        "deferred_tool": "click",
        "deferred_status": "not_executed",
        "deferred_entry_attempt_created": False,
        "detail": "The requested tool was not executed.",
    }])

    assert summary["recent_results"] == []


def test_prompt_moves_latest_rejection_to_salient_correction_block() -> None:
    history = [{
        "kind": "page_update_result",
        "screen": "Home",
        "status": "rejected",
        "rejected_items": [{
            "kind": "region",
            "error_code": "coverage_same_frame_without_new_evidence",
            "field": "coverage_complete",
            "region_name": "Results",
            "reason": "No new visual evidence was observed before completion was requested.",
        }],
    }]

    summary = loop._history_summary(history)
    assert summary["recent_results"] == []
    feedback = summary["active_rejection"]["feedback"]
    assert "Results" in feedback
    assert "No new visual evidence" in feedback
    assert "coverage_same_frame_without_new_evidence" not in feedback

    prompt = loop.build_prompt(
        history,
        app_name="fixture",
        platform="local_html",
        exploration_map={"task": {
            "type": "survey_page", "phase": "survey_region",
        }},
    )
    assert "coverage_same_frame_without_new_evidence" not in prompt
    assert prompt.count("No new visual evidence") == 1
    assert "本轮必须先处理的最新拒绝" in prompt


def test_prompt_drops_rejection_bound_to_previous_entry_task() -> None:
    history = [
        {
            "kind": "action",
            "screen": "Recipe collection",
            "target": "Ginger vegetable soup card",
            "outcome": "not_executed",
            "exploration_task_id": "explore:ae3",
            "rejection": loop._rejection_feedback(
                "repeat_task_action_on_same_frame",
                "Ginger duplicate click must be corrected.",
            ),
        },
        {
            "kind": "action",
            "screen": "Recipe collection",
            "target": "Roasted sweet potato tacos card",
            "outcome": "not_executed",
            "exploration_task_id": "explore:ae4",
            "rejection": loop._rejection_feedback(
                "invalid_target",
                "Roasted card must be located again on the current screenshot.",
            ),
        },
    ]

    prompt = loop.build_prompt(
        history,
        app_name="fixture",
        platform="local_html",
        exploration_map={"task": {
            "task_id": "explore:ae4",
            "type": "explore_entry",
            "entry_id": "ae4",
            "page": "Recipe collection",
            "region": "Recipe list",
            "target": "Roasted sweet potato tacos card",
            "phase": "locate_entry",
        }},
    )

    assert "Ginger duplicate click" not in prompt
    assert "Roasted card must be located again" in prompt
    assert "explore:ae3" not in prompt
    assert "explore:ae4" not in prompt
    assert "本轮必须先处理的最新拒绝" in prompt


def test_prompt_drops_click_review_superseded_by_later_pointer_action() -> None:
    history = [
        {
            "kind": "click_review",
            "screen": "Notes",
            "action": "CLICK",
            "target": "Open notes",
            "outcome": "not_executed",
            "exploration_task_id": "explore:ae6",
            "rejection": loop._rejection_feedback(
                "click_review_rejected",
                "The point landed on the card background.",
            ),
        },
        {
            "kind": "action",
            "screen": "Notes",
            "action": "CLICK",
            "target": "Open notes",
            "outcome": "awaiting_observation",
            "exploration_task_id": "explore:ae6",
        },
    ]
    exploration_map = {
        "task": {
            "task_id": "explore:ae6",
            "type": "explore_entry",
            "entry_id": "ae6",
            "page": "Notes",
            "region": "Notes card",
            "target": "Open notes",
            "phase": "locate_entry",
        },
        "pending_action": {"operation": "click", "target": "Open notes"},
    }

    pending_prompt = loop.build_prompt(
        history,
        app_name="fixture",
        platform="local_html",
        exploration_map=exploration_map,
    )
    assert "The point landed on the card background" not in pending_prompt
    assert "本轮必须先处理的最新拒绝" not in pending_prompt

    history[-1]["outcome"] = "observed_change"
    exploration_map.pop("pending_action")
    settled_prompt = loop.build_prompt(
        history,
        app_name="fixture",
        platform="local_html",
        exploration_map=exploration_map,
    )
    assert "The point landed on the card background" not in settled_prompt
    assert "本轮必须先处理的最新拒绝" not in settled_prompt


def test_prompt_keeps_four_short_results_for_the_current_task() -> None:
    history = [{
        "kind": "entry_probe",
        "screen": "Recipe collection",
        "target": f"Target {index}",
        "outcome": "observed",
        "detail": f"Current-task result {index}",
        "exploration_task_id": "explore:ae6",
    } for index in range(1, 6)]

    prompt = loop.build_prompt(
        history,
        app_name="fixture",
        platform="local_html",
        exploration_map={"task": {
            "task_id": "explore:ae6",
            "type": "explore_entry",
            "entry_id": "ae6",
            "page": "Recipe collection",
            "region": "Recipe list",
            "target": "Roasted sweet potato tacos card",
            "phase": "locate_entry",
        }},
    )

    assert "Current-task result 1" not in prompt
    for index in range(2, 6):
        assert f"Current-task result {index}" in prompt


def test_history_records_are_bound_to_the_turn_task() -> None:
    records = [{
        "kind": "entry_probe",
        "screen": "Recipe collection",
        "target": "Ginger vegetable soup card",
        "outcome": "no_effect_observed",
    }]
    task = loop.ExplorationTask(
        task_type="explore_entry",
        task_id="explore:ae3",
        entry_id="ae3",
        page_name="Recipe collection",
        region_name="Recipe list",
        phase="locate_entry",
    )

    loop._bind_history_records_to_task(records, task)

    assert records[0]["exploration_task_id"] == "explore:ae3"
    assert records[0]["exploration_task_page"] == "Recipe collection"
    assert records[0]["exploration_task_phase"] == "locate_entry"


def test_entry_task_gets_short_page_and_prioritized_region_memory(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    runtime.protocol_map.connect(
        page_name, "Previous page", "CLICK", "Back button")
    for index in range(1, 5):
        runtime.protocol_map.connect(
            page_name,
            f"Related page {index}",
            "CLICK",
            f"Open related {index}",
        )
    frame_id = loop.screenshot_frame_id(screenshot)
    state = loop._region_state(runtime, page_name)
    state.observe_frame(frame_id)
    state.apply_agent_update([{
        "name": "Recipe list",
        "survey_memory": "The visible recipe-card range was inspected.",
        "coverage_complete": True,
    }], frame_id=frame_id)
    runtime.entry_ledger.record_agent_update(
        page_name=page_name,
        region_name="Recipe list",
        frame_id=frame_id,
        observations=[
            {"target": "Garden bowl card"},
            {"target": "Citrus salad card"},
            {"target": "Lentil stew card"},
            {"target": "Ginger vegetable soup card"},
            {"target": "Tomato soup card"},
            {"target": "Roasted sweet potato tacos card"},
        ],
    )
    for entry_id in ("ae1", "ae2", "ae3", "ae5"):
        action = runtime.entry_ledger.begin_explicit_action(
            entry_id, frame_id=frame_id, page_name=page_name)
        runtime.entry_ledger.finish_action(
            action.action_id,
            action_executed=True,
            outcome_verified=True,
            result="Opened the expected recipe details.",
            destination_page="Recipe details",
        )
    runtime.entry_ledger.mark_no_effect_probe(
        "ae4",
        result="The card stayed visually unchanged and appears static.",
        classification="not_interactive",
    )
    runtime.exploration_task = loop.ExplorationTask(
        task_type="explore_entry",
        task_id="explore:ae6",
        entry_id="ae6",
        page_name=page_name,
        region_name="Recipe list",
        target="Roasted sweet potato tacos card",
        phase="locate_entry",
    )

    view = loop._exploration_map_view(
        runtime, None, current_screenshot=screenshot)
    task = view["task"]

    assert "Back button" in task["page_memory"]
    assert "Ginger vegetable soup card" in task["region_memory"]
    assert "not_interactive" in task["region_memory"]
    assert "Tomato soup card" in task["region_memory"]
    assert "Lentil stew card" in task["region_memory"]
    assert "Citrus salad card" in task["region_memory"]
    assert "Garden bowl card" not in task["region_memory"]
    assert "Open related 3" in task["page_memory"]
    assert "Open related 4" not in task["page_memory"]
    assert len(task["page_memory"]) <= 520
    assert len(task["region_memory"]) <= 760

    prompt = loop.build_prompt(
        [], app_name="fixture", platform="local_html",
        exploration_map=view,
    )
    assert "explore:ae6" not in prompt
    assert '"recent_results"' not in prompt


def test_entry_task_gets_natural_language_history_for_all_page_entries(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World Clock", summary="Clock", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    frame_id = loop.screenshot_frame_id(screenshot)
    runtime.entry_ledger.record_agent_update(
        page_name=page_name,
        region_name="Header Action Bar",
        frame_id=frame_id,
        observations=[{"target": "Application menu button"}],
    )
    runtime.entry_ledger.record_agent_update(
        page_name=page_name,
        region_name="Add World Clock Modal",
        frame_id=frame_id,
        observations=[{"target": "Cancel button"}],
    )
    backfilled = runtime.entry_ledger.begin_direct_action(
        page_name=page_name,
        region_name="full_screen",
        target="Temporary notification close button",
        frame_id=frame_id,
    )
    runtime.entry_ledger.finish_action(
        backfilled.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Notification closed.",
    )
    runtime.exploration_task = loop.ExplorationTask(
        task_type="explore_entry",
        task_id="explore:ae1",
        entry_id="ae1",
        page_name=page_name,
        region_name="Header Action Bar",
        target="Application menu button",
        phase="locate_entry",
    )

    view = loop._exploration_map_view(
        runtime, None, current_screenshot=screenshot)
    page_history = view["task"]["page_history"]

    assert isinstance(page_history, str)
    assert "ae1 是 Header Action Bar 中的“Application menu button”" in page_history
    assert "ae2 是 Add World Clock Modal 中的“Cancel button”" in page_history
    assert "已登记、尚未验证" in page_history
    assert "Temporary notification close button" not in page_history

    prompt = loop.build_prompt(
        [], app_name="Clocks", platform="desktop",
        exploration_map=view,
    )
    assert page_history in prompt
    assert '"page_history"' not in prompt
    assert "无论本次用于入口探索、导航、恢复还是关闭干扰" in prompt
    assert "只有确认没有对应的已登记入口时才留空" in prompt


def test_invalid_turn_correction_does_not_force_a_landing_wait() -> None:
    correction = loop._invalid_turn_correction(
        model_error="CALL_TOOL requires a tool exposed in the current turn",
    )
    assert "factual reason" in correction
    assert "wait" not in correction


def test_finish_remains_visible_after_rejection(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])

    def names():
        return {
            item["name"] for item in loop._dynamic_tool_catalog(
                runtime, screen["screenshot"])
        }

    assert "finish_exploration" in names()


def test_survey_catalog_has_no_region_specialist_and_scroll_uses_current_point(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])

    catalog = loop._dynamic_tool_catalog(runtime, screen["screenshot"])
    names = {item["name"] for item in catalog}
    scroll = next(item for item in catalog if item["name"] == "scroll")

    assert not ({"map_regions", "inspect_region", "reconcile_regions"} & names)
    assert set(scroll["input_schema"]["properties"]) == {
        "container_hint", "point_1000", "direction", "amount",
    }
    assert "region_scan_id" not in scroll["input_schema"]["required"]
    page_update = loop.RESPONSE_SCHEMA["properties"]["page_update"]["anyOf"][0]
    assert set(page_update["properties"]) == {
        "page_name", "regions",
    }
    region = page_update["properties"]["regions"]["items"]
    assert region["required"] == ["name", "coverage_complete"]
    assert set(region["properties"]) == {
        "name", "summary", "survey_memory", "bbox_1000",
        "coverage_complete", "equivalent_to_region_ref",
        "equivalence_reason", "entries",
    }
    assert "generic layout slot" in region[
        "properties"]["name"]["description"]
    assert "outer content container or layout slot is not enough" in region[
        "properties"]["equivalent_to_region_ref"]["description"]
    entry = region["properties"]["entries"]["items"]
    assert "binds them to this Region automatically" in region[
        "properties"]["entries"]["description"]
    assert "static content" in entry["properties"]["target"]["description"]
    assert entry["required"] == ["target"]
    assert set(entry["properties"]) == {
        "target", "bbox_1000", "equivalent_occurrences",
        "equivalent_to_entry_id",
    }
    assert entry["additionalProperties"] is False


def test_page_update_can_register_then_scroll_and_completed_survey_switches_task(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"],
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screen["screenshot"],
        page_name=page_name, summary="Fixture", is_new=True,
    )
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    update = loop.PageUpdate(
        page_name="Home",
        regions=[{
            "name": "Results", "summary": "Scrollable results",
            "survey_memory": (
                "Started from Open result; continue along the visible list."),
            "coverage_complete": False,
        }],
        new_entries=[{
            "region_name": "Results", "target": "Open result",
            "bbox_1000": [200, 200, 500, 300],
        }],
    )
    assert loop._apply_main_agent_page_update(
        runtime, update, scene, screen["screenshot"], []) == ""

    converted, error = loop._convert_action_tool(
        runtime,
        screen["screenshot"],
        "Home",
        loop.AutonomousDecision(
            action="CALL_TOOL", target="Results", point_1000=None,
            direction="", reason="Continue the Region.", expected_result="",
            safety="safe", tool_name="scroll", tool_arguments={
                "frame_id": frame_id,
                "container_hint": "outer results viewport",
                "point_1000": [950, 950],
                "direction": "down",
                "amount": 600,
                "purpose": "Continue the Region.",
            },
        ),
        None,
    )
    assert error == ""
    assert converted is not None
    assert converted.point_1000 == [950.0, 950.0]

    state = loop._region_state(runtime, "Home")
    state.apply_agent_update([{
        "name": "Results", "summary": "Scrollable results",
        "survey_memory": (
            "Reached the final visible result with no unresolved gap."),
        "bbox_1000": [100, 100, 900, 900],
        "coverage_complete": True,
    }], frame_id=frame_id)
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.task_type == "explore_entry"


def test_one_page_update_can_complete_multiple_small_regions(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    history = []

    issue = loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[
                {"name": "Navigation", "coverage_complete": True},
                {"name": "Status", "coverage_complete": True},
                {"name": "Quick actions", "coverage_complete": True},
            ],
        ),
        loop.ObservedScene(
            state_id="state-home", screenshot=screenshot,
            page_name=page_name, summary="Fixture", is_new=True,
        ),
        screenshot,
        history,
    )
    loop._sync_exploration_task(runtime)

    assert issue == ""
    assert history[-1]["accepted_regions"] == [
        "Navigation", "Status", "Quick actions",
    ]
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "completion_ready"


def test_region_reviewer_rejects_bad_partition_and_bad_reason(
    tmp_path,
) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    captured = {}

    def reviewer(request):
        captured.update(request)
        return {
            "decision": "reject",
            "partition_issues": [
                "The visible navigation tabs have no owner component group.",
                "The main-Agent reason wrongly excludes global navigation.",
            ],
            "equivalence_checks": [],
            "reason": "The proposal omits the visible navigation group.",
        }

    runtime.region_reviewer = reviewer
    update = loop.PageUpdate(
        page_name="World",
        regions=[{
            "name": "World Clock List Area",
            "coverage_complete": True,
        }],
        new_entries=[],
    )
    history = []

    reviewed, review_issue = loop._review_region_proposal(
        runtime,
        update,
        loop.ObservedScene(
            state_id="state-world", screenshot=screenshot,
            page_name=page_name, summary="World clocks", is_new=True,
        ),
        screenshot,
        history,
        main_agent_reason=(
            "Top navigation is global switching and will not be recorded."
        ),
    )

    assert reviewed is None
    assert "navigation tabs have no owner component group" in review_issue
    assert "reason wrongly excludes global navigation" in review_issue
    assert captured["main_agent_reason"].startswith("Top navigation")
    assert loop._region_state(runtime, "World").snapshot()["regions"] == []
    assert history[-1]["status"] == "rejected"
    assert history[-1]["rejection"]["code"] == "region_review_rejected"


def test_approved_region_resubmission_clears_old_partition_correction(
    tmp_path,
) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    responses = iter([
        {
            "decision": "reject",
            "partition_issues": [
                "The Add and application-menu controls are fragments of one visible application toolbar, not separate Regions.",
                "Minimize, maximize, and close are window-management controls, not an application function Region.",
            ],
            "equivalence_checks": [],
            "reason": "The proposal is fragmented and includes window chrome.",
        },
        {
            "decision": "approve",
            "partition_issues": [],
            "equivalence_checks": [],
            "reason": "The revision groups controls by functional component.",
        },
    ])
    runtime.region_reviewer = lambda _request: next(responses)
    first = loop.PageUpdate(
        page_name="World",
        regions=[
            {"name": "Title Bar Controls", "coverage_complete": True},
            {"name": "Window Control Buttons", "coverage_complete": True},
            {"name": "Application Menu Button", "coverage_complete": True},
            {"name": "Top Navigation Bar", "coverage_complete": True},
            {"name": "World Clock Management Area", "coverage_complete": True},
        ],
    )
    corrected = loop.PageUpdate(
        page_name="World",
        regions=[
            {"name": "Application Toolbar", "coverage_complete": True},
            {"name": "Top Navigation Bar", "coverage_complete": True},
            {"name": "World Clock Content Area", "coverage_complete": True},
        ],
    )
    history = []

    reviewed, review_issue = loop._review_region_proposal(
        runtime, first, scene, screenshot, history,
        main_agent_reason="Each visible control group is a separate Region.",
    )

    assert reviewed is None
    assert review_issue
    assert runtime.page_update_corrections["world"]["page_update"][
        "error_code"
    ] == "region_review_rejected"

    reviewed, review_issue = loop._review_region_proposal(
        runtime, corrected, scene, screenshot, history,
        main_agent_reason=(
            "I regrouped Add and menu under the application toolbar, excluded "
            "window management, and kept navigation and content separate."
        ),
    )

    assert review_issue == ""
    assert reviewed == corrected
    assert "world" not in runtime.page_update_corrections


def test_region_review_discussion_passes_prior_verdict_and_accepts_revision(
    tmp_path,
) -> None:
    screenshot = _png("white")
    changed_screenshot = _png("yellow")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    requests = []
    responses = iter([
        {
            "decision": "reject",
            "partition_issues": [
                "The visible toolbar has no owner component group."
            ],
            "equivalence_checks": [],
            "reason": "The toolbar is missing.",
        },
        {
            "decision": "approve",
            "partition_issues": [],
            "equivalence_checks": [],
            "reason": "The revised partition now covers the toolbar.",
        },
    ])

    def reviewer(request):
        requests.append(request)
        return next(responses)

    runtime.region_reviewer = reviewer
    history = []
    first = loop.PageUpdate(
        page_name="World",
        regions=[{"name": "Main", "coverage_complete": True}],
    )
    corrected = loop.PageUpdate(
        page_name="World",
        regions=[
            {"name": "Toolbar", "coverage_complete": True},
            {"name": "Main", "coverage_complete": True},
        ],
    )

    reviewed, review_issue = loop._review_region_proposal(
        runtime,
        first,
        scene,
        screenshot,
        history,
        main_agent_reason="Only main content was proposed.",
    )
    assert reviewed is None and review_issue

    reviewed, review_issue = loop._review_region_proposal(
        runtime,
        corrected,
        loop.ObservedScene(
            state_id="state-world", screenshot=changed_screenshot,
            page_name=page_name, summary="World clocks", is_new=False,
        ),
        changed_screenshot,
        history,
        main_agent_reason=(
            "I accepted the missing-toolbar point and added the complete toolbar."
        ),
    )

    assert review_issue == "" and reviewed == corrected
    assert len(requests) == 2
    assert requests[0]["review_attempt"] == 1
    assert requests[0]["previous_review"] == {}
    assert requests[1]["review_attempt"] == 2
    assert requests[1]["previous_review"]["reason"] == (
        "The toolbar is missing.")
    assert history[-1]["status"] == "accepted"
    assert history[-1]["review_attempt"] == 2
    assert "world" not in runtime.page_update_corrections


def test_third_region_review_rejection_is_final(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    requests = []

    def reviewer(request):
        requests.append(request)
        return {
            "decision": "reject",
            "partition_issues": [
                f"Toolbar still has no owner component group in round {len(requests)}."
            ],
            "equivalence_checks": [],
            "reason": f"Round {len(requests)} remains incomplete.",
        }

    runtime.region_reviewer = reviewer
    proposal = loop.PageUpdate(
        page_name="World",
        regions=[{"name": "Main", "coverage_complete": True}],
    )
    history = []

    for expected_attempt in (1, 2, 3):
        reviewed, review_issue = loop._review_region_proposal(
            runtime, proposal, scene, screenshot, history,
            main_agent_reason=f"Main Agent response for round {expected_attempt}.",
        )
        assert reviewed is None and review_issue
        assert requests[-1]["review_attempt"] == expected_attempt
        if expected_attempt > 1:
            assert requests[-1]["previous_review"]["reason"] == (
                f"Round {expected_attempt - 1} remains incomplete."
            )

    pending = runtime.page_update_corrections["world"]["page_update"]
    assert pending["error_code"] == "region_review_exhausted"
    assert pending["review_attempt"] == 3
    assert pending["review_exhausted"] is True
    assert history[-1]["status"] == "final_rejected"

    reviewed, review_issue = loop._review_region_proposal(
        runtime, proposal, scene, screenshot, history,
        main_agent_reason="A fourth attempt must not call Reviewer.",
    )
    assert reviewed is None and review_issue
    assert len(requests) == 3
    assert loop._region_state(runtime, "World").snapshot()["regions"] == []


def test_approved_renamed_region_clears_old_item_correction(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    history = []
    assert loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "equivalent_to_region_ref": None,
                "coverage_complete": True,
            }],
        ),
        scene,
        screenshot,
        history,
    ) == ""
    assert "region:top navigation bar" in (
        runtime.page_update_corrections["world"])
    runtime.region_reviewer = lambda _request: {
        "decision": "approve",
        "partition_issues": [],
        "equivalence_checks": [],
        "reason": "The renamed partition covers all visible Regions.",
    }
    corrected = loop.PageUpdate(
        page_name="World",
        regions=[{
            "name": "Top Navigation Tabs",
            "equivalent_to_region_ref": "",
            "coverage_complete": True,
        }],
    )

    reviewed, review_issue = loop._review_region_proposal(
        runtime, corrected, scene, screenshot, history,
        main_agent_reason="The visible navigation tabs form this Region.",
    )

    assert review_issue == "" and reviewed is not None
    assert loop._apply_main_agent_page_update(
        runtime, reviewed, scene, screenshot, history,
        region_reviewed=True,
    ) == ""
    assert "world" not in runtime.page_update_corrections
    assert loop._region_state(runtime, "World").region(
        "Top Navigation Tabs") is not None


def test_rejected_renamed_region_keeps_old_item_correction(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    history = []
    assert loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "equivalent_to_region_ref": None,
                "coverage_complete": True,
            }],
        ),
        scene,
        screenshot,
        history,
    ) == ""
    runtime.region_reviewer = lambda _request: {
        "decision": "reject",
        "partition_issues": [
            "The visible main content has no owner component group."
        ],
        "equivalence_checks": [],
        "reason": "The renamed proposal is still incomplete.",
    }
    corrected = loop.PageUpdate(
        page_name="World",
        regions=[{
            "name": "Top Navigation Tabs",
            "equivalent_to_region_ref": "",
            "coverage_complete": True,
        }],
    )

    reviewed, review_issue = loop._review_region_proposal(
        runtime, corrected, scene, screenshot, history,
        main_agent_reason="The navigation is fully covered.",
    )

    assert reviewed is None and review_issue
    assert "region:top navigation bar" in (
        runtime.page_update_corrections["world"])


def test_approved_partition_replaces_old_region_error_with_current_error(
    tmp_path,
) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clocks", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clocks", is_new=True,
    )
    history = []
    assert loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "equivalent_to_region_ref": None,
                "coverage_complete": True,
            }],
        ),
        scene,
        screenshot,
        history,
    ) == ""
    runtime.region_reviewer = lambda _request: {
        "decision": "approve",
        "partition_issues": [],
        "equivalence_checks": [],
        "reason": "The proposed partition covers all visible Regions.",
    }
    corrected = loop.PageUpdate(
        page_name="World",
        regions=[
            {"name": "Main content", "coverage_complete": True},
            {
                "name": "Top Navigation Tabs",
                "equivalent_to_region_ref": None,
                "coverage_complete": True,
            },
        ],
    )

    reviewed, review_issue = loop._review_region_proposal(
        runtime, corrected, scene, screenshot, history,
        main_agent_reason="The visible Regions are fully covered.",
    )

    assert review_issue == "" and reviewed is not None
    assert loop._apply_main_agent_page_update(
        runtime, reviewed, scene, screenshot, history,
        region_reviewed=True,
    ) == ""
    corrections = runtime.page_update_corrections["world"]
    assert "region:top navigation bar" not in corrections
    assert corrections["region:top navigation tabs"]["field"] == (
        "equivalent_to_region_ref")


def test_region_reviewer_invalid_shape_fails_closed(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    runtime.region_reviewer = lambda _request: {
        "decision": "approve",
        "partition_issues": "not-an-array",
        "equivalence_checks": [],
        "reason": "Looks complete.",
    }

    reviewed, review_issue = loop._review_region_proposal(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": True}],
        ),
        loop.ObservedScene(
            state_id="state-home", screenshot=screenshot,
            page_name=page_name, summary="Home", is_new=True,
        ),
        screenshot,
        [],
        main_agent_reason="The main content is visible.",
    )

    assert reviewed is None
    assert "invalid result shape" in review_issue
    assert loop._region_state(runtime, "Home").snapshot()["regions"] == []


def test_region_reviewer_resolves_different_without_merging(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Alarms", summary="Alarms", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert (page_name, issue) == ("Alarms", "")
    region_ref, _ = runtime.region_registry.bind(
        page_name="World", region_name="World list",
        summary="World clock empty state",
    )
    runtime.region_reviewer = lambda _request: {
        "decision": "approve",
        "partition_issues": [],
        "equivalence_checks": [{
            "region_name": "New Alarm Modal",
            "region_ref": region_ref,
            "verdict": "different",
            "reason": "Alarm controls differ from the world-clock list.",
        }],
        "reason": "Coverage is complete and the proposed merge is different.",
    }
    update = loop.PageUpdate(
        page_name="Alarms",
        regions=[{
            "name": "New Alarm Modal",
            "equivalent_to_region_ref": region_ref,
            "equivalence_reason": "Both are central content.",
            "coverage_complete": True,
        }],
        new_entries=[],
    )

    history = []
    scene = loop.ObservedScene(
        state_id="state-alarms", screenshot=screenshot,
        page_name=page_name, summary="Alarms", is_new=True,
    )
    reviewed, review_issue = loop._review_region_proposal(
        runtime,
        update,
        scene,
        screenshot,
        history,
        main_agent_reason="The central content looks reusable.",
    )

    assert review_issue == ""
    assert reviewed is not None
    assert reviewed.regions[0]["equivalent_to_region_ref"] == ""
    assert reviewed.regions[0]["equivalence_reason"] == (
        "Alarm controls differ from the world-clock list."
    )
    assert loop._apply_main_agent_page_update(
        runtime,
        reviewed,
        scene,
        screenshot,
        history,
        region_reviewed=True,
    ) == ""
    alarms_ref = runtime.region_registry.region_ref(
        "Alarms", "New Alarm Modal")
    assert alarms_ref and alarms_ref != region_ref


def test_existing_region_update_does_not_call_region_reviewer(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    initial = loop.PageUpdate(
        page_name="Home",
        regions=[{"name": "Main", "coverage_complete": False}],
    )
    assert loop._apply_main_agent_page_update(
        runtime, initial, scene, screenshot, []) == ""
    calls = []
    runtime.region_reviewer = lambda request: calls.append(request)
    ordinary = loop.PageUpdate(
        page_name="Home",
        regions=[{
            "name": "Main",
            "survey_memory": "Observed the remaining content.",
            "coverage_complete": True,
        }],
    )

    reviewed, review_issue = loop._review_region_proposal(
        runtime, ordinary, scene, screenshot, [],
        main_agent_reason="The same Region is now fully observed.",
    )

    assert review_issue == ""
    assert reviewed == ordinary
    assert calls == []


def test_region_reviewer_same_commits_shared_region_binding(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Other", summary="Other", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert (page_name, issue) == ("Other", "")
    region_ref, _ = runtime.region_registry.bind(
        page_name="Home", region_name="Shared navigation",
        summary="Navigation controls shared across pages",
    )
    runtime.region_reviewer = lambda _request: {
        "decision": "approve",
        "partition_issues": [],
        "equivalence_checks": [{
            "region_name": "Page navigation",
            "region_ref": region_ref,
            "verdict": "same",
            "reason": "The same navigation controls and roles are visible.",
        }],
        "reason": "The proposal is complete and the navigation is shared.",
    }
    update = loop.PageUpdate(
        page_name="Other",
        regions=[{
            "name": "Page navigation",
            "equivalent_to_region_ref": region_ref,
            "coverage_complete": True,
        }],
    )
    scene = loop.ObservedScene(
        state_id="state-other", screenshot=screenshot,
        page_name=page_name, summary="Other", is_new=True,
    )
    history = []

    reviewed, review_issue = loop._review_region_proposal(
        runtime, update, scene, screenshot, history,
        main_agent_reason="This is the same shared navigation component.",
    )

    assert review_issue == "" and reviewed is not None
    assert loop._apply_main_agent_page_update(
        runtime, reviewed, scene, screenshot, history,
        region_reviewed=True,
    ) == ""
    assert runtime.region_registry.region_ref(
        "Other", "Page navigation") == region_ref


def test_target_edge_scope_schedules_only_exact_discovered_button(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path,
        {"screenshot": screenshot},
        [],
        target_edge_scope={
            "source_page": "Kitchen notes",
            "target": "Browse recipes",
            "expected_destination": "Recipe collection",
        },
    )
    page_name, issue = runtime.protocol_map.observe(
        name="Kitchen notes", summary="", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    history = []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name=page_name,
            regions=[{"name": "Actions", "coverage_complete": True}],
            new_entries=[
                {"region_name": "Actions", "target": "Browse recipes"},
                {"region_name": "Actions", "target": "Open recipe"},
            ],
        ),
        loop.ObservedScene(
            state_id="state-notes", screenshot=screenshot,
            page_name=page_name, summary="", is_new=True,
        ),
        screenshot,
        history,
    )
    loop._sync_exploration_task(runtime)

    target = runtime.entry_ledger.get("ae1")
    background = runtime.entry_ledger.get("ae2")
    assert target.status.value == background.status.value == "discovered"
    assert target.task_eligible is True
    assert background.task_eligible is False
    assert history[-1]["target_edge_scope"]["newly_excluded_entry_ids"] == [
        "ae2",
    ]
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == "ae1"


def test_target_edge_scope_reports_discovery_failure_after_source_survey(
    tmp_path,
) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path,
        {"screenshot": screenshot},
        [],
        target_edge_scope={
            "source_page": "Kitchen notes",
            "target": "Browse recipes",
            "expected_destination": "Recipe collection",
        },
    )
    runtime.region_states["kitchen notes"] = (
        loop.AutonomousRegionState.from_snapshot({
            "regions": [{
                "name": "Actions",
                "observations": [{"frame_id": "frame-1"}],
                "coverage_complete": True,
            }],
        })
    )

    assert loop._target_edge_terminal_result(runtime) == {
        "status": "failed",
        "stop_reason": "target_edge_not_discovered",
        "source_page": "Kitchen notes",
        "target": "Browse recipes",
        "entry_id": "",
        "destination_page": "",
        "expected_destination": "Recipe collection",
        "attempt_count": 0,
    }


def test_target_edge_scope_passes_only_after_real_verified_action(tmp_path) -> None:
    screenshot = _png("white")
    runtime, _env, _agent = _runtime(
        tmp_path,
        {"screenshot": screenshot},
        [],
        target_edge_scope={
            "source_page": "Kitchen notes",
            "target": "Browse recipes",
            "expected_destination": "Recipe collection",
        },
    )
    delta = runtime.entry_ledger.inspect_region(
        page_name="Kitchen notes",
        region_name="Actions",
        frame_id="frame-1",
        observations=[{
            "target": "Browse recipes",
            "temporary_bbox_1000": [100, 100, 300, 200],
        }],
    )
    assert loop._target_edge_terminal_result(runtime) is None

    pending = runtime.entry_ledger.begin_explicit_action(
        delta.added[0], frame_id="frame-1", page_name="Kitchen notes")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Recipe collection opened",
        destination_page="Recipe collection",
        destination_state_id="state-recipes",
    )

    runtime.entry_ledger.get("ae1").destination_page = "Kitchen notes"
    wrong = loop._target_edge_terminal_result(runtime)
    assert wrong is not None
    assert wrong["stop_reason"] == "target_edge_wrong_destination"
    runtime.entry_ledger.get("ae1").destination_page = "Recipe collection"
    result = loop._target_edge_terminal_result(runtime)
    assert result is not None
    assert result["status"] == "passed"
    assert result["stop_reason"] == "target_edge_verified"
    assert result["entry_id"] == "ae1"
    assert result["destination_page"] == "Recipe collection"
    assert result["expected_destination"] == "Recipe collection"


def test_page_update_commits_good_items_and_defers_completion_for_bad_entry(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    history = []

    issue = loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[
                {"name": "Main", "coverage_complete": True},
                {"name": "Broken", "coverage_complete": "yes"},
            ],
            new_entries=[
                {"region_name": "Main", "target": "Good entry"},
                {
                    "region_name": "Main", "target": "Model ID",
                    "entry_id": "ae13",
                },
                {
                    "region_name": "Main", "target": "Same-turn link",
                    "equivalent_to_entry_id": "ae1",
                },
                {"region_name": "Broken", "target": "Rejected dependency"},
            ],
        ),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    result = history[-1]
    assert result["kind"] == "page_update_result"
    assert result["status"] == "partial"
    assert result["accepted_regions"] == ["Main"]
    assert result["created_entries"] == [{
        "entry_id": "ae1", "target": "Good entry", "region_name": "Main",
    }]
    rejected = {
        (item["kind"], item["index"], item["error_code"], item["field"])
        for item in result["rejected_items"]
    }
    assert ("region", 1, "invalid_type", "coverage_complete") in rejected
    assert ("new_entry", 1, "unsupported_field", "entry_id") in rejected
    assert (
        "new_entry", 2, "invalid_entry_ref",
        "equivalent_to_entry_id",
    ) in rejected
    assert (
        "new_entry", 3, "unknown_region_reference", "region_name",
    ) in rejected
    assert (
        "region", 0, "coverage_completion_deferred", "coverage_complete",
    ) in rejected
    assert loop._region_state(runtime, "Home").region(
        "Main")["coverage_complete"] is False
    assert [entry.entry_id for entry in runtime.entry_ledger.entries] == ["ae1"]


def test_rejected_page_update_item_keeps_region_stage_for_correction(
    tmp_path,
) -> None:
    registered = _png("navy")
    current = _png("blue")
    turns = [
        _turn(
            "Home",
            action="NONE",
            identity="known",
            page_update=loop.PageUpdate(
                page_name="Home",
                regions=[{
                    "name": "Main",
                    "coverage_complete": True,
                }],
                new_entries=[{
                    "region_name": "Delivery journey",
                    "target": "View journey",
                }],
            ),
        ),
        _turn(
            "Home",
            action="NONE",
            identity="known",
            page_update=loop.PageUpdate(
                page_name="Home",
                regions=[{
                    "name": "Delivery journey",
                    "coverage_complete": True,
                }],
                new_entries=[{
                    "region_name": "Delivery journey",
                    "target": "View journey",
                }],
            ),
        ),
    ]
    runtime, _env, agent = _runtime(
        tmp_path, {"screenshot": current}, turns, max_actions=1)
    _bind_incomplete_page(runtime, "Home", registered)

    loop.run_autonomous_traversal(runtime, {"screenshot": current})

    assert len(agent.entry_review_calls) == 2
    second_task = agent.calls[1][2]["exploration_map"]["task"]
    assert second_task["phase"] == "record_regions"
    assert "region" not in second_task
    assert agent.calls[1][2]["exploration_map"]["survey_page_fact"][
        "pending_corrections"]
    assert runtime.entry_ledger.entries[0].target == "View journey"
    assert runtime.entry_ledger.entries[0].task_eligible is True


def test_corrected_entry_region_closes_old_region_binding_rejection(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    _bind_incomplete_page(runtime, "Home", screenshot)
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name="Home", summary="Home", is_new=False,
    )
    history = []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            new_entries=[{
                "region_name": "Top navigation bar",
                "target": "Daily view toggle",
            }],
        ),
        scene,
        screenshot,
        history,
    )

    assert runtime.page_update_corrections["home"] == {
        "entry:top navigation bar:daily view toggle": {
            "kind": "new_entry",
            "region_name": "Top navigation bar",
            "target": "Daily view toggle",
            "field": "region_name",
            "error_code": "unknown_region_reference",
            "reason": "region_name must reference an existing or accepted Region",
        },
    }

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{
                "name": "Page header controls",
                "coverage_complete": False,
            }],
            new_entries=[{
                "region_name": "Page header controls",
                "target": "Daily view toggle",
            }],
        ),
        scene,
        screenshot,
        history,
    )

    assert "home" not in runtime.page_update_corrections
    entry = runtime.entry_ledger.entries[0]
    assert entry.target == "Daily view toggle"
    assert entry.region_name == "Page header controls"


def test_completion_ready_accepts_late_visible_region_and_entry(tmp_path) -> None:
    screenshot = _png("navy")
    turns = [
        _turn(
            "Home", action="NONE", identity="known",
            page_update=loop.PageUpdate(
                page_name="Home",
                regions=[{
                    "name": "Newly revealed section",
                    "coverage_complete": True,
                }],
                new_entries=[{
                    "region_name": "Newly revealed section",
                    "target": "Open details",
                }],
            ),
        ),
    ]
    runtime, _env, agent = _runtime(
        tmp_path, {"screenshot": screenshot}, turns, max_actions=1)
    runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    _complete_fixture_survey(runtime, "Home", screenshot)

    loop.run_autonomous_traversal(runtime, {"screenshot": screenshot})

    assert agent.calls[0][2]["exploration_map"]["task"][
        "phase"] == "completion_ready"
    assert agent.calls[0][2]["exploration_map"]["survey_page_fact"][
        "regions"][0]["name"] == "Main"
    assert runtime.entry_ledger.entries[0].target == "Open details"
    assert loop._region_state(runtime, "Home").region(
        "Newly revealed section")["coverage_complete"] is True


def test_page_identity_arrival_context_includes_latest_semantic_action_only(
    tmp_path,
) -> None:
    screenshot = _png("teal")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    runtime.protocol_map.observe(
        name="Recipe collection",
        summary="Recipes",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=screenshot,
        commit_regions=False,
    )
    history = [{
        "kind": "action",
        "screen": "Recipe collection",
        "landed_screen": "Recipe collection",
        "target": "Recipe list",
        "detail": "The list moved and revealed more recipes.",
        "action_tool_result": {
            "operation": "scroll",
            "before_frame_id": "internal-before",
            "after_frame_id": "internal-after",
        },
    }]

    context = loop._arrival_context_view(runtime, None, history)

    assert context["recent_action"] == {
        "source_page": "Recipe collection",
        "operation": "scroll",
        "target": "Recipe list",
        "landed_page": "Recipe collection",
        "frame_changed": True,
        "result_reason": "The list moved and revealed more recipes.",
    }
    assert not {
        "frame_id", "before_frame_id", "after_frame_id", "hash",
    } & set(context["recent_action"])


def test_region_cannot_flip_incomplete_to_complete_on_same_frame(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    history = []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": False}],
        ),
        scene,
        screenshot,
        history,
    )
    runtime.exploration_task = loop.ExplorationTask(
        task_type="survey_page", task_id="survey:Home",
        page_name="Home", region_name="Main", phase="survey_region",
    )
    view = loop._exploration_map_view(
        runtime, None, current_screenshot=screenshot)
    assert view["survey_page_fact"]["regions"][0][
        "distinct_frame_since_incomplete"] is False

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": True}],
        ),
        scene,
        screenshot,
        history,
    )

    result = history[-1]
    assert result["status"] == "rejected"
    assert result["rejected_items"][0]["error_code"] == (
        "coverage_same_frame_without_new_evidence")
    assert loop._region_state(runtime, "Home").region(
        "Main")["coverage_complete"] is False

    changed_screenshot = _png("green")
    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": True}],
        ),
        scene,
        changed_screenshot,
        history,
    )
    assert history[-1]["status"] == "accepted"
    assert loop._region_state(runtime, "Home").region(
        "Main")["coverage_complete"] is True


def test_no_change_scroll_can_be_agent_evidence_for_same_frame_completion(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    history = []
    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": False}],
        ),
        scene,
        screenshot,
        history,
    )

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            regions=[{"name": "Main", "coverage_complete": True}],
        ),
        scene,
        screenshot,
        history,
        allow_same_frame_completion=True,
    )

    assert history[-1]["status"] == "accepted"
    assert loop._region_state(runtime, "Home").region(
        "Main")["coverage_complete"] is True


def test_task_local_reuse_links_entry_only_after_explicit_region_merge(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    frame_id = loop.screenshot_frame_id(screenshot)
    first_ref, _ = runtime.region_registry.bind(
        page_name="Home", region_name="Main", summary="Shared controls")
    runtime.region_registry.bind(
        page_name="Other", region_name="Main", summary="Shared controls",
        equivalent_to_region_ref=first_ref,
        reason="The Agent judged both Regions to expose the same controls.",
    )
    runtime.entry_ledger.inspect_region(
        page_name="Home", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Representative"}],
    )
    runtime.entry_ledger.inspect_region(
        page_name="Other", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Equivalent occurrence"}],
    )
    pending = runtime.entry_ledger.begin_explicit_action(
        "ae1", frame_id=frame_id, page_name="Home")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Opened shared settings",
        destination_page="Settings",
        destination_state_id="state-settings",
    )
    runtime.exploration_task = loop.ExplorationTask(
        task_type="explore_entry", task_id="entry:ae2", entry_id="ae2",
        page_name="Other", region_name="Main",
        target="Equivalent occurrence",
    )

    evidence = loop._reuse_entry_result(runtime, {
        "entry_id": "ae2",
        "representative_entry_id": "ae1",
        "reason": "The control and the verified outcome are stable across the shared Region.",
    })

    assert evidence.status == "accepted"
    assert runtime.entry_ledger.get("ae2").representative_entry_id == "ae1"
    assert runtime.entry_ledger.get("ae2").destination_page == "Settings"
    assert "ae1" not in evidence.data["feedback"]


def test_region_candidate_uses_representative_component_signature_only(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    frame_id = loop.screenshot_frame_id(screenshot)
    region_ref, _ = runtime.region_registry.bind(
        page_name="Today overview",
        region_name="Team inbox",
        summary="Questions and decisions waiting for review with an item badge.",
    )
    runtime.entry_ledger.inspect_region(
        page_name="Today overview", region_name="Team inbox",
        frame_id=frame_id,
        observations=[{"target": "Open weekly review"}],
    )
    runtime.region_registry.bind(
        page_name="Weekly review",
        region_name="Today's focus",
        summary="Commitments needing attention with a task badge.",
        equivalent_to_region_ref=region_ref,
        reason="An intentionally bad prior merge for regression coverage.",
    )
    runtime.entry_ledger.inspect_region(
        page_name="Weekly review", region_name="Today's focus",
        frame_id=frame_id,
        observations=[{"target": "Open today overview"}],
    )

    candidates = loop._region_group_candidates(runtime)

    assert candidates == [{
        "region_ref": region_ref,
        "canonical_name": "Team inbox",
        "representative_page": "Today overview",
        "component_signature": (
            "主要内容/组件：Questions and decisions waiting for review "
            "with an item badge.；主要入口：Open weekly review"
        ),
    }]
    assert "Open today overview" not in str(candidates)


def test_region_candidate_exposes_verified_entry_for_batch_reuse(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    frame_id = loop.screenshot_frame_id(screenshot)
    region_ref, _ = runtime.region_registry.bind(
        page_name="Today overview",
        region_name="Team inbox",
        summary="Questions and decisions waiting for review.",
    )
    delta = runtime.entry_ledger.inspect_region(
        page_name="Today overview", region_name="Team inbox",
        frame_id=frame_id,
        observations=[{"target": "Open weekly review"}],
    )
    pending = runtime.entry_ledger.begin_explicit_action(
        delta.added[0], frame_id=frame_id, page_name="Today overview")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Opened Weekly review",
        destination_page="Weekly review",
        destination_state_id="state-review",
    )

    candidate = loop._region_group_candidates(runtime)[0]

    assert candidate["region_ref"] == region_ref
    assert candidate["verified_entries"] == [{
        "entry_id": "ae1",
        "target": "Open weekly review",
        "source_page": "Today overview",
        "last_result": "Open weekly review：verified：到达 Weekly review：Opened Weekly review",
        "destination": "Weekly review",
    }]


def test_nested_region_entry_batch_reuse_auto_binds_owner(tmp_path) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    frame_id = loop.screenshot_frame_id(screenshot)
    runtime.protocol_map.observe(
        name="Today overview", summary="Today", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    region_ref, _ = runtime.region_registry.bind(
        page_name="Today overview", region_name="Team inbox",
        summary="Questions and decisions waiting for review.",
    )
    delta = runtime.entry_ledger.inspect_region(
        page_name="Today overview", region_name="Team inbox",
        frame_id=frame_id,
        observations=[{"target": "Open weekly review"}],
    )
    pending = runtime.entry_ledger.begin_explicit_action(
        delta.added[0], frame_id=frame_id, page_name="Today overview")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Opened Weekly review",
        destination_page="Weekly review",
        destination_state_id="state-review",
    )
    page_name, issue = runtime.protocol_map.observe(
        name="Project workspace", summary="Workspace", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    payload = {
        "screen": {"name": page_name, "identity": "known"},
        "reason": "The shared Team inbox card and its entry match the verified candidate.",
        "page_update": {
            "page_name": page_name,
            "regions": [{
                "name": "Team inbox",
                "equivalent_to_region_ref": region_ref,
                "equivalence_reason": "The card components and roles match.",
                "coverage_complete": True,
                "entries": [{
                    "target": "Open weekly review",
                    "equivalent_to_entry_id": "ae1",
                }],
            }],
        },
        "action": None,
    }
    turn, error = loop.parse_turn(payload, has_previous=False)
    assert error == ""
    assert turn is not None and turn.page_update is not None
    assert turn.page_update.new_entries == [{
        "target": "Open weekly review",
        "equivalent_to_entry_id": "ae1",
        "region_name": "Team inbox",
    }]
    history = []
    assert loop._apply_main_agent_page_update(
        runtime,
        turn.page_update,
        loop.ObservedScene(
            state_id="state-workspace", screenshot=screenshot,
            page_name=page_name, summary="Workspace", is_new=True,
        ),
        screenshot,
        history,
    ) == ""
    assert history[-1]["status"] == "rejected"
    assert history[-1]["rejected_items"][0]["error_code"] == (
        "region_equivalence_review_required")
    assert runtime.entry_ledger.entries == (runtime.entry_ledger.get("ae1"),)
    assert loop._page_survey_need(runtime, page_name) == (
        "region_equivalence_review_pending", "",
        "review_region_equivalence",
    )

    assert loop._apply_main_agent_page_update(
        runtime,
        turn.page_update,
        loop.ObservedScene(
            state_id="state-workspace", screenshot=screenshot,
            page_name=page_name, summary="Workspace", is_new=True,
        ),
        screenshot,
        history,
    ) == ""

    linked = runtime.entry_ledger.get("ae2")
    assert linked.page_name == "Project workspace"
    assert linked.region_name == "Team inbox"
    assert linked.representative_entry_id == "ae1"
    assert linked.destination_page == "Weekly review"
    assert linked.status.value == "inferred"
    assert linked.task_eligible is False
    assert history[-1]["status"] == "accepted"
    assert "was confirmed equivalent" in history[-1]["feedback"]
    assert "project workspace" not in runtime.page_update_corrections


def test_region_reference_requires_focused_review_before_binding(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Weekly review", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-review", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    region_ref, _ = runtime.region_registry.bind(
        page_name="Today overview",
        region_name="Team inbox",
        summary="Questions and decisions waiting for review.",
    )
    history = []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Weekly review",
            regions=[{
                "name": "Today's focus",
                "summary": "Commitments needing attention.",
                "equivalent_to_region_ref": region_ref,
                "equivalence_reason": "Both have an item badge.",
                "coverage_complete": True,
            }],
        ),
        scene,
        screenshot,
        history,
    )

    result = history[-1]
    assert result["status"] == "rejected"
    assert result["rejected_items"][0]["error_code"] == (
        "region_equivalence_review_required")
    assert result["rejected_items"][0]["canonical_name"] == "Team inbox"
    assert "has not been committed" in (
        result["rejected_items"][0]["reason"])
    assert loop._page_survey_need(runtime, "Weekly review") == (
        "region_equivalence_review_pending", "",
        "review_region_equivalence",
    )
    assert loop._region_state(runtime, "Weekly review").snapshot()[
        "regions"] == []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Weekly review",
            regions=[{
                "name": "Today's focus",
                "summary": "Commitments needing attention.",
                "equivalent_to_region_ref": "",
                "equivalence_reason": (
                    "The title, content, and primary entry conflict with "
                    "Team inbox."
                ),
                "coverage_complete": True,
            }],
        ),
        scene,
        screenshot,
        history,
    )

    assert history[-1]["status"] == "accepted"
    assert runtime.region_registry.region_ref(
        "Weekly review", "Today's focus") != region_ref
    assert "weekly review" not in runtime.page_update_corrections
    assert "remains distinct" in history[-1]["feedback"]


def test_page_update_reports_exact_entry_replay_as_existing(tmp_path) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Home", summary="Fixture", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-home", screenshot=screenshot,
        page_name=page_name, summary="Fixture", is_new=True,
    )
    frame_id = loop.screenshot_frame_id(screenshot)
    state = loop._region_state(runtime, "Home")
    state.observe_frame(frame_id)
    state.apply_agent_update([{
        "name": "Main", "coverage_complete": False,
    }], frame_id=frame_id)
    runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Open details"}],
    )
    history = []

    loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="Home",
            new_entries=[{
                "region_name": "Main", "target": "Open details",
            }],
        ),
        scene,
        screenshot,
        history,
    )

    assert len(runtime.entry_ledger.entries) == 1
    assert history[-1]["status"] == "accepted"
    assert history[-1]["created_entries"] == []
    assert history[-1]["matched_entries"] == [{
        "entry_id": "ae1",
        "target": "Open details",
        "region_name": "Main",
        "match": "duplicate_entry_exact",
    }]


def test_finish_requires_explicit_main_agent_region_coverage(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    runtime.region_states["setup"] = loop.AutonomousRegionState.from_snapshot({
        "regions": [{
            "name": "Alarm Preferences List",
            "observations": [{"frame_id": "frame-1"}],
            "coverage_complete": False,
        }],
    })

    gaps = loop._completion_gaps(runtime)

    assert gaps == [
        "setup: Region Alarm Preferences List has coverage_complete=false",
    ]


def test_prompt_gives_history_without_candidate_contract() -> None:
    prompt = loop.build_prompt(
        [{
            "kind": "action", "screen": "Home", "action": "CLICK",
            "target": "Settings", "outcome": "no_visible_change",
            "rejection": {
                "status": "rejected",
                "reason_code": "page_identity_unresolved",
                "reason": "The landing page is not registered.",
                "suggested_next_tool": "page_identity",
                "retry_after": "identity_resolved",
                "correction": "Resolve the foreground page first.",
            },
        }],
        app_name="fixture",
        platform="local_html",
    )

    assert "Settings" in prompt
    assert "The landing page is not registered" in prompt
    assert "Resolve the foreground page first" in prompt
    assert "0..1000" in prompt
    assert "tried_actions" not in prompt
    assert "observed_screens" not in prompt
    assert "不执行已登记入口的功能" in prompt
    assert "框架不按字符串、位置或截图哈希合并" in prompt
    assert "有区分度的稳定自然语言名称" in prompt
    assert "仅主题相近、布局相似或到达同一页面不足以合并" in prompt
    assert "function_template" not in prompt
    assert "当前 task" in prompt
    assert "任务为空时" not in prompt
    assert "survey_page" in prompt
    assert "当前任务是 explore_entry" not in prompt
    assert "page_update" in prompt
    assert "不要填写新 entry_id" in prompt
    assert "具体操作页" in prompt
    assert "内部控件不是遍历入口" in prompt
    assert "equivalent_to_entry_id" in prompt
    assert "equivalent_to_region_ref" in prompt
    assert "reuse_entry_result" in prompt
    assert "应用外界面" in prompt
    assert "previous_tool_review 接受后才写账本" in prompt
    assert "所附动作前图与最新图" in prompt
    assert "screen.name 是当前功能页面在全局图中的规范节点名" in prompt
    assert "每轮回复都必须填写一个非空的顶层 reason" in prompt
    assert "外部提交" in prompt
    assert "selected_entry_id" not in prompt
    assert "entry_id" in prompt
    assert "block_id" not in prompt
    assert "route_to" not in prompt and "report_record_error" in prompt
    assert "finish_exploration" in prompt
    assert "page_identity" in prompt
    assert "共同背景" not in prompt
    assert "已检查的相关候选" not in prompt
    assert "自然语言全局地图" in prompt
    tool_arguments = loop.RESPONSE_SCHEMA["properties"]["action"][
        "properties"]["tool_arguments"]
    assert tool_arguments["additionalProperties"] is False
    lean_schema = loop.response_schema_for_tools([{
        "name": "navigate",
        "description": "wait",
        "input_schema": {
            "type": "object", "properties": {}, "required": [],
            "additionalProperties": False,
        },
    }])
    assert lean_schema["required"] == ["screen", "reason", "action"]
    assert "previous_action" not in lean_schema["properties"]
    assert "previous_tool_review" not in lean_schema["properties"]
    assert "task_progress" not in lean_schema["properties"]
    assert "page_identity" in {
        item["name"] for item in loop.available_tool_catalog(
            pending_identity=True)
    }


def test_history_summary_keeps_only_recent_records() -> None:
    history = [{
        "kind": "action",
        "screen": "Home",
        "action": "CLICK",
        "target": f"target-{index}",
        "outcome": "no_visible_change",
    } for index in range(12)]

    summary = loop._history_summary(history)

    assert len(summary["recent_results"]) == 5
    assert summary["recent_results"][0]["target"] == "target-7"
    assert "latest_exploration_memory" not in summary
    assert "observed_screens" not in summary
    assert "tried_actions" not in summary


def test_history_summary_returns_region_comparison_resolution_to_agent() -> None:
    summary = loop._history_summary([{
        "kind": "page_update_result",
        "screen": "Alarms",
        "status": "accepted",
        "accepted_regions": ["New Alarm Modal"],
        "feedback": (
            "Region comparison resolved: 'New Alarm Modal' remains distinct "
            "from rg2 ('Main Content Area')."
        ),
        "rejected_items": [],
    }])

    assert summary["recent_results"][0]["feedback"] == (
        "Region comparison resolved: 'New Alarm Modal' remains distinct "
        "from rg2 ('Main Content Area')."
    )


def test_prompt_preserves_full_entry_reviewer_verdict_and_reason() -> None:
    reviewer_reason = (
        "这些候选项都清晰可见，并且只是同一个持续时间参数的不同取值，"
        "不会打开或切换独立功能表面，因此应当丢弃而不是延后。"
        + "完整理由不能被简短记忆截断。" * 20
    )
    history = [{
        "kind": "entry_review_result",
        "screen": "Alarms",
        "status": "accepted",
        "kept": [{
            "region_name": "New Alarm Modal",
            "target": "Ring Duration dropdown",
        }],
        "added": [],
        "dropped": [{
            "region_name": "New Alarm Modal",
            "target": "Cancel button",
        }],
        "deferred": [{
            "region_name": "Ring Duration menu",
            "target": "1 minute option",
        }, {
            "region_name": "Ring Duration menu",
            "target": "5 minutes option",
        }],
        "deferred_regions": ["Ring Duration menu"],
        "reason_consistent": False,
        "reviewer_reason": reviewer_reason,
        "detail": "Entry Reviewer deferred 2 visually unresolved candidates.",
        "exploration_task_id": "survey:alarms",
    }]

    summary = loop._history_summary(history)
    feedback = summary["recent_results"][0]["entry_review_feedback"]
    assert "New Alarm Modal / Ring Duration dropdown" in feedback
    assert "New Alarm Modal / Cancel button" in feedback
    assert "Ring Duration menu / 1 minute option" in feedback
    assert "Ring Duration menu / 5 minutes option" in feedback
    assert "Reviewer 对主 Agent 理由的一致性判断：不一致" in feedback
    assert reviewer_reason in feedback

    prompt = loop.build_prompt(
        history,
        app_name="Clocks",
        platform="desktop",
        exploration_map={"task": {
            "task_id": "survey:alarms",
            "type": "survey_page",
            "phase": "survey_region",
        }},
    )
    assert reviewer_reason in prompt
    assert "Ring Duration menu / 1 minute option" in prompt
    assert "Entry Reviewer deferred 2 visually unresolved candidates" not in prompt


def test_review_entry_record_reads_and_corrects_only_current_deferred_items(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Alarms", summary="Alarm list", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == "" and page_name == "Alarms"
    frame_id = loop.screenshot_frame_id(screenshot)
    region_key = loop._page_key("New Alarm Modal")
    runtime.entry_review_deferred_frames = {
        loop._page_key("Alarms"): {region_key: frame_id},
    }
    deferred = [{
        "region_name": "New Alarm Modal",
        "target": "1 minute option",
    }, {
        "region_name": "New Alarm Modal",
        "target": "5 minutes option",
    }]
    history = [{
        "kind": "entry_review_result",
        "screen": "Alarms",
        "frame_id": frame_id,
        "status": "accepted",
        "deferred": deferred,
        "deferred_regions": [],
        "reason_consistent": False,
        "reviewer_reason": "These are value selectors and should be dropped.",
    }]

    catalog_names = {
        item["name"] for item in loop._dynamic_tool_catalog(
            runtime, screenshot, history)
    }
    assert "review_entry_record" in catalog_names

    inspected = loop._review_entry_record(
        runtime,
        {"operation": "inspect", "drop_deferred_entries": [],
         "reason": "Check the contradictory review."},
        screenshot,
        history,
    )
    assert inspected.status == "inspected"
    assert inspected.data["deferred_entries"] == deferred
    assert runtime.entry_review_deferred_frames[
        loop._page_key("Alarms")][region_key] == frame_id

    first_turn = _turn(
        "Alarms", action="CALL_TOOL", identity="known",
        tool_name="review_entry_record", tool_arguments={
            "operation": "correct",
            "drop_deferred_entries": [deferred[0]],
            "reason": "This option only sets the existing dropdown value.",
        },
    )
    loop._dispatch_tool_call(
        runtime, first_turn, screenshot, "Alarms", history)
    first = history[-1]["tool_result"]
    assert first["status"] == "corrected"
    assert first["data"]["remaining_deferred_entries"] == [deferred[1]]
    assert runtime.entry_review_deferred_frames[
        loop._page_key("Alarms")][region_key] == frame_id

    second_turn = _turn(
        "Alarms", action="CALL_TOOL", identity="known",
        tool_name="review_entry_record", tool_arguments={
            "operation": "correct",
            "drop_deferred_entries": [deferred[1]],
            "reason": "This option also only sets the existing dropdown value.",
        },
    )
    loop._dispatch_tool_call(
        runtime, second_turn, screenshot, "Alarms", history)
    second = history[-1]["tool_result"]
    assert second["status"] == "corrected"
    assert second["data"]["remaining_deferred_entries"] == []
    assert runtime.entry_review_deferred_frames == {}
    assert "review_entry_record" not in {
        item["name"] for item in loop._dynamic_tool_catalog(
            runtime, screenshot, history)
    }


def test_review_entry_record_rejects_non_deferred_candidate_without_mutation(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    runtime.protocol_map.observe(
        name="Alarms", summary="Alarm list", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    frame_id = loop.screenshot_frame_id(screenshot)
    page_key = loop._page_key("Alarms")
    region_key = loop._page_key("New Alarm Modal")
    runtime.entry_review_deferred_frames = {
        page_key: {region_key: frame_id},
    }
    history = [{
        "kind": "entry_review_result",
        "screen": "Alarms",
        "frame_id": frame_id,
        "status": "accepted",
        "deferred": [{
            "region_name": "New Alarm Modal",
            "target": "1 minute option",
        }],
        "deferred_regions": [],
    }]

    result = loop._review_entry_record(
        runtime,
        {"operation": "correct", "drop_deferred_entries": [{
            "region_name": "New Alarm Modal",
            "target": "Add button",
        }], "reason": "Try to remove another control."},
        screenshot,
        history,
    )

    assert result.status == "invalid_arguments"
    assert runtime.entry_review_deferred_frames == {
        page_key: {region_key: frame_id},
    }


def test_history_summary_returns_finish_gap_items_to_the_agent() -> None:
    summary = loop._history_summary([{
        "kind": "finish_gap",
        "screen": "Settings",
        "outcome": "finish_rejected",
        "detail": "framework evidence gaps remain",
        "remaining": [
            "Settings: Region Timers has coverage_complete=false",
            "Settings: Style needs restore",
        ],
        "rejection": {
            "reason_code": "completion_evidence_missing",
            "reason": "framework evidence gaps remain",
        },
    }])

    record = summary["active_rejection"]
    assert record["remaining"] == [
        "Settings: Region Timers has coverage_complete=false",
        "Settings: Style needs restore",
    ]


def test_finish_rejections_use_one_general_evidence_error(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    runtime.exploration_task = loop.ExplorationTask(
        task_type="survey_page", task_id="survey:Home", page_name="Home",
    )
    gaps = ["Home: Region Results has coverage_complete=false"]

    first = loop._finish_rejection_record(
        runtime, screen_name="Home", gaps=gaps)
    repeated = loop._finish_rejection_record(
        runtime, screen_name="Home", gaps=gaps)

    assert first["rejection"]["code"] == "completion_evidence_missing"
    assert repeated["rejection"]["code"] == "completion_evidence_missing"
    assert repeated["remaining"] == gaps


def test_general_rejection_boundary_suspends_task_then_stops_run(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new", matched_page_name="",
        surface_kind="page", regions=(), screenshot=screen["screenshot"],
        commit_regions=False,
    )
    _complete_fixture_survey(runtime, "Home", screen["screenshot"])
    entry_delta = runtime.entry_ledger.inspect_region(
        page_name="Home",
        region_name="Main",
        frame_id=loop.screenshot_frame_id(screen["screenshot"]),
        observations=[
            {"target": "First function", "status": "discovered"},
            {"target": "Second function", "status": "discovered"},
        ],
    )
    entries = [runtime.entry_ledger.get(entry_id) for entry_id in entry_delta.added]
    loop._sync_exploration_task(runtime)
    first_task_id = runtime.exploration_task.task_id
    assert first_task_id == f"explore:{entries[0].entry_id}"

    history = []
    for _index in range(loop.TASK_REJECTION_LIMIT):
        rejected = {
            "kind": "protocol_feedback",
            "rejection": {
                "status": "rejected", "code": "fixture_rejection",
            },
        }
        history.append(rejected)
        assert loop._update_rejection_boundary(
            runtime, history, [rejected], progress_made=False,
        ) is False

    assert first_task_id in runtime.suspended_task_keys
    assert runtime.exploration_task is None
    assert runtime.run_rejection_streak == loop.TASK_REJECTION_LIMIT
    assert history[-1]["kind"] == "task_suspended"

    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task.task_id == f"explore:{entries[1].entry_id}"
    for _index in range(loop.RUN_REJECTION_LIMIT - loop.TASK_REJECTION_LIMIT):
        rejected = {
            "kind": "protocol_feedback",
            "rejection": {
                "status": "rejected", "code": "fixture_rejection",
            },
        }
        history.append(rejected)
        should_stop = loop._update_rejection_boundary(
            runtime, history, [rejected], progress_made=False,
        )

    assert should_stop is True
    assert runtime.graph.stop_reason == "framework_rejection_limit"
    assert history[-1]["kind"] == "traversal_stopped"


def test_real_progress_resets_both_rejection_streaks(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    runtime.exploration_task = loop.ExplorationTask(
        task_type="survey_page", task_id="survey:Home", page_name="Home",
    )
    rejected = {
        "kind": "protocol_feedback",
        "rejection": {"status": "rejected", "code": "fixture_rejection"},
    }
    loop._update_rejection_boundary(
        runtime, [rejected], [rejected], progress_made=False,
    )
    assert runtime.task_rejection_streak == 1
    assert runtime.run_rejection_streak == 1

    read_only = {
        "kind": "tool", "tool_name": "page_identity", "outcome": "known",
        "tool_result": {"status": "known", "data": {"page": "Home"}},
    }
    loop._update_rejection_boundary(
        runtime, [rejected, read_only], [read_only], progress_made=False,
    )
    assert runtime.task_rejection_streak == 1
    assert runtime.run_rejection_streak == 1

    accepted_without_new_fact = {
        "kind": "page_update_result",
        "status": "partial",
        "accepted_regions": ["Main"],
        "rejected_items": [{"kind": "new_entry"}],
    }
    loop._update_rejection_boundary(
        runtime, [rejected, accepted_without_new_fact],
        [accepted_without_new_fact], progress_made=False,
    )
    assert runtime.task_rejection_streak == 1
    assert runtime.run_rejection_streak == 1

    loop._update_rejection_boundary(
        runtime, [rejected, accepted_without_new_fact],
        [accepted_without_new_fact], progress_made=True,
    )
    assert runtime.task_rejection_streak == 0
    assert runtime.run_rejection_streak == 0


def test_repeated_failed_entry_attempts_are_not_stable_progress(tmp_path) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new", matched_page_name="",
        surface_kind="page", regions=(), screenshot=screenshot,
        commit_regions=False,
    )
    frame_id = loop.screenshot_frame_id(screenshot)
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Home", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Open details"}],
    ).added[0]
    before = loop._rejection_progress_token(runtime)

    pending = runtime.entry_ledger.begin_explicit_action(
        entry_id, frame_id=frame_id, page_name="Home")
    assert loop._rejection_progress_token(runtime) == before
    runtime.entry_ledger.finish_action(
        pending.action_id, action_executed=True, outcome_verified=False,
        result="wrong control", destination_page="Unrelated",
    )

    assert loop._rejection_progress_token(runtime) == before


def test_action_null_without_stage_or_ledger_progress_hits_shared_boundary(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn("Home", action="NONE", identity="known")
            for _index in range(loop.RUN_REJECTION_LIMIT)
        ],
    )
    _bind_incomplete_page(runtime, "Home", screen["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert env.actions == []
    assert graph.stop_reason == "all_remaining_work_suspended"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    stalled = [
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "stage_incomplete_no_action"
    ]
    assert len(stalled) == loop.TASK_REJECTION_LIMIT
    assert any(item.get("kind") == "task_suspended"
               for item in trace["history"])


def test_route_stage_no_action_feedback_names_first_known_step(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    runtime.exploration_task = loop.ExplorationTask(
        task_type="explore_entry",
        task_id="explore:ae8",
        entry_id="ae8",
        page_name="Recipe details",
        region_name="Actions",
        target="Browse recipes",
        phase="route_to_source",
        route_hint=[{
            "from": "Pantry",
            "via": "Open recipe button",
            "to": "Recipe details",
        }],
    )

    detail = loop._stage_incomplete_no_action_detail(
        runtime, stage_name="route_to_source", current_page="Pantry")

    assert "current Page 'Pantry'" in detail
    assert "target Page 'Recipe details'" in detail
    assert "'Pantry' --Open recipe button--> 'Recipe details'" in detail
    assert "report_record_error" in detail


def test_reworded_record_error_on_same_task_frame_hits_shared_boundary(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    reports = [
        _turn(
            "Home",
            action="CALL_TOOL",
            identity="known",
            tool_name="report_record_error",
            tool_arguments={
                "kind": "page_identity",
                "subject": f"page identity wording {index}",
                "observed_problem": f"same visual dispute reworded {index}",
            },
        )
        for index in range(12)
    ]
    runtime, env, _agent = _runtime(tmp_path, screen, reports)
    _bind_incomplete_page(runtime, "Home", screen["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert env.actions == []
    assert graph.stop_reason == "all_remaining_work_suspended"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    accepted = [
        item for item in trace["history"]
        if item.get("kind") == "tool"
        and item.get("tool_name") == "report_record_error"
    ]
    duplicates = [
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "duplicate_record_error_same_frame"
    ]
    assert len(accepted) == 1
    assert len(duplicates) == loop.TASK_REJECTION_LIMIT
    assert all(item.get("outcome") == "not_executed" for item in duplicates)


def test_history_summary_warns_after_same_tool_result_repeats() -> None:
    history = []
    for decision in (1, 2, 3):
        history.extend([{
            "kind": "observation",
            "decision": decision,
            "screen": "Settings",
        }, {
            "kind": "tool",
            "screen": "Settings",
            "tool_name": "page_identity",
            "outcome": "uncertain",
            "tool_result": {
                "status": "uncertain",
                "data": {"reported_current_page": "Settings"},
            },
        }])

    summary = loop._history_summary(history)

    assert summary["repeat_warning"] == (
        "刚才的 page_identity 连续得到相同结果；不要原样重试。"
    )


def test_page_identity_specialist_uses_stateless_luna_adapter(tmp_path) -> None:
    agent = loop.CodexAutonomousAgent(
        "gpt-5.6-luna", str(tmp_path), timeout=1)
    captured = {}

    def invoke_specialist(**values):
        captured.update(values)
        return {"status": "uncertain"}

    agent.invoke_specialist = invoke_specialist
    current = _png("navy")
    candidate = _png("orange")
    result = agent.resolve_page_identity({
        "specialist_prompt": "identity rules",
        "current_screenshot": current,
        "suspected_pages": ["Home"],
        "proposed_new_name": "Settings",
        "reason": "The current surface is ambiguous.",
        "registered_pages": [{
            "page_name": "Home",
            "summary": "Main page",
            "surface_kind": "page",
            "regions": [],
            "representative_screenshot": candidate,
        }],
        "previous_tool_feedback": {},
        "arrival_context": {
            "source_page": "Home",
            "via_action": "CLICK",
            "via_control": "Settings",
            "source_neighbors": [],
        },
    })

    assert result == {"status": "uncertain"}
    assert captured["tool_name"] == "page_identity"
    assert captured["screenshots"] == [current, candidate]
    assert captured["response_schema"] is loop.PAGE_IDENTITY_RESPONSE_SCHEMA
    assert "候选页面“Home”代表截图" in captured["prompt"]
    assert '"source_page": "Home"' in captured["prompt"]
    assert '"via_control": "Settings"' in captured["prompt"]


def test_qwen_api_agent_handles_main_turn_and_specialist(tmp_path) -> None:
    current = _png("navy")
    frame_id = loop.screenshot_frame_id(current)
    turn_response = {
        "screen": {
            "name": "Chats", "summary": "Chat list", "identity": "new",
            "matched_page_name": "", "surface_kind": "page", "regions": [],
        },
        "reason": "The chat list is a clear new Page and waiting is the current safe step.",
        "previous_action": {
            "outcome": "not_applicable", "summary": "",
            "temporary_state": {
                "status": "not_applicable", "page_name": "",
                "control": "", "before_value": "", "current_value": "",
            },
        },
        "task_progress": {"status": "working", "summary": "Finding Search"},
        "loop_assessment": {"status": "progress", "summary": ""},
        "previous_tool_review": None,
        "page_update": None,
        "action": {
            "type": "CALL_TOOL", "target": "wait", "point_1000": None,
            "direction": None, "reason": "", "expected_result": "",
            "safety": "safe", "tool_name": "navigate",
            "tool_arguments": {
                "frame_id": frame_id, "operation": "wait", "purpose": "",
            },
        },
    }
    identity_response = {
        "status": "new", "page_name": "Chats", "matched_page_name": "",
        "surface_kind": "page", "summary": "Chat list",
        "supporting_evidence": ["Chats title"], "conflicting_evidence": [],
        "checked_candidates": [], "reason": "Clear initial page",
    }
    transport = _QwenTransport([
        json.dumps(turn_response), json.dumps(identity_response),
    ])
    agent = loop.QwenAutonomousAgent(
        "qwen3.7-plus", str(tmp_path), transport, timeout=10)
    catalog = [item for item in loop.action_tool_catalog(frame_id)
               if item["name"] == "navigate"]

    turn = agent.decide(
        current,
        [],
        app_name="mingle",
        platform="local_html",
        tool_catalog=catalog,
    )
    identity = agent.resolve_page_identity({
        "specialist_prompt": "identity rules",
        "current_screenshot": current,
        "suspected_pages": [],
        "proposed_new_name": "Chats",
        "reason": "Register root",
        "registered_pages": [],
        "registered_page_count": 0,
        "previous_tool_feedback": {},
    })

    assert turn is not None and turn.decision.tool_name == "navigate"
    assert identity["status"] == "new"
    assert transport.model_version == "qwen3.7-plus"
    assert len(transport.calls) == 2
    main_prompt = transport.calls[0]["prompt"]
    assert "本轮 JSON Schema" in main_prompt
    catalog_text, schema_text = main_prompt.split("本轮 JSON Schema", 1)
    assert '"input_schema"' not in catalog_text
    assert '"frame_id"' not in schema_text
    assert transport.calls[0]["images"] == [current]
    assert {item["backend"] for item in agent.backend_runs} == {"qwen_api"}
    debug = [json.loads(line) for line in (
        tmp_path / "_autonomous_debug.jsonl").read_text(
            encoding="utf-8").splitlines()]
    assert debug[0]["backend"]["prompt_tokens"] == 123
    assert debug[1]["role"] == "autonomous_page_identity_specialist"


def test_qwen_region_reviewer_receives_reason_partition_and_screenshot(
    tmp_path,
) -> None:
    screenshot = _png("white")
    response = {
        "decision": "reject",
        "partition_issues": [
            "Four visible tabs have no functional navigation owner group."
        ],
        "equivalence_checks": [],
        "reason": "The visible navigation group is missing.",
    }
    transport = _QwenTransport([json.dumps(response)])
    agent = loop.QwenAutonomousAgent(
        "qwen3.7-plus", str(tmp_path), transport, timeout=10)

    result = agent.review_region_proposal({
        "current_screenshot": screenshot,
        "page_name": "World",
        "main_agent_reason": (
            "Top navigation is global switching and will not be recorded."
        ),
        "existing_regions": [],
        "proposed_regions": [{
            "name": "World Clock List Area",
            "coverage_complete": True,
        }],
        "proposed_entries": [{
            "region_name": "World Clock List Area",
            "target": "Add World Clock button",
        }],
        "equivalence_candidates": [],
        "review_attempt": 2,
        "review_attempt_limit": 3,
        "previous_review": {
            "decision": "reject",
            "reason": "The first proposal omitted the visible navigation.",
        },
    })

    assert result == response
    assert transport.calls[0]["images"] == [screenshot]
    prompt = transport.calls[0]["prompt"]
    assert "main_agent_reason" in prompt
    assert "Top navigation is global switching" in prompt
    assert "World Clock List Area" in prompt
    assert "partition_issues" in prompt
    assert "missing_regions" not in prompt
    assert '"review_attempt": 2' in prompt
    assert '"review_attempt_limit": 3' in prompt
    assert "The first proposal omitted the visible navigation." in prompt
    debug = [json.loads(line) for line in (
        tmp_path / "_autonomous_debug.jsonl").read_text(
            encoding="utf-8").splitlines()]
    assert debug[0]["role"] == "autonomous_region_reviewer_specialist"


def test_qwen_entry_reviewer_is_stateless_and_checks_main_reason(tmp_path) -> None:
    screenshot = _png("white")
    response = {
        "independent_entries": [{
            "region_name": "Top navigation",
            "target": "Timer tab",
        }],
        "missed_entries": [],
        "deferred_entries": [],
        "deferred_regions": [],
        "reason_consistent": False,
        "reason": "The window buttons are not application functions.",
    }
    transport = _QwenTransport([json.dumps(response)])
    agent = loop.QwenAutonomousAgent(
        "qwen3.7-plus", str(tmp_path), transport, timeout=10)

    result = agent.review_entry_candidates({
        "current_screenshot": screenshot,
        "page_name": "World",
        "main_agent_reason": "Every toolbar control is an entry.",
        "regions": [{"name": "Top navigation"}],
        "candidates": [
            {"region_name": "Top navigation", "target": "Timer tab"},
            {"region_name": "Top navigation", "target": "maximize button"},
        ],
        "known_entries": [],
    })

    assert result == response
    assert transport.calls[0]["images"] == [screenshot]
    prompt = transport.calls[0]["prompt"]
    assert "main_agent_reason" in prompt
    assert "Every toolbar control is an entry" in prompt
    assert "主要功能" in prompt
    assert "必须检查”不等于“必须保留" in prompt
    debug = [json.loads(line) for line in (
        tmp_path / "_autonomous_debug.jsonl").read_text(
            encoding="utf-8").splitlines()]
    assert debug[0]["role"] == "autonomous_entry_reviewer_specialist"


def test_qwen_interruption_handler_receives_task_observation_and_screenshot(
    tmp_path,
) -> None:
    screenshot = _png("white")
    response = {
        "surface_is_temporary": True,
        "blocks_current_target": True,
        "strategy": "hover",
        "target": "Software Updates notification card",
        "point_1000": [530, 60],
        "target_is_close_control": False,
        "reason": "Hover the visible card to reveal its own controls.",
    }
    transport = _QwenTransport([json.dumps(response)])
    agent = loop.QwenAutonomousAgent(
        "qwen3.7-plus", str(tmp_path), transport, timeout=10)

    result = agent.review_interruption({
        "current_screenshot": screenshot,
        "platform": "desktop",
        "current_page": "World",
        "current_task": {"task_type": "survey_page", "page_name": "World"},
        "main_agent_observation": {
            "suspected_surface": "Software Updates notification card",
            "obstruction_reason": "It covers the Alarms tab.",
        },
        "handling_round": 1,
        "handling_round_limit": 3,
    })

    assert result == response
    assert transport.calls[0]["images"] == [screenshot]
    prompt = transport.calls[0]["prompt"]
    assert "current_task" in prompt
    assert "survey_page" in prompt
    assert "main_agent_observation" in prompt
    assert "It covers the Alarms tab" in prompt
    assert "ignore" in prompt and "hover" in prompt
    debug = [json.loads(line) for line in (
        tmp_path / "_autonomous_debug.jsonl").read_text(
            encoding="utf-8").splitlines()]
    assert debug[0]["role"] == "autonomous_interruption_handler_specialist"


def test_click_reviewer_compares_visible_owner_without_agent_intent_fields(
    tmp_path,
) -> None:
    stream = io.BytesIO()
    Image.new("RGB", (600, 400), "navy").save(stream, format="PNG")
    current = stream.getvalue()
    response = {
        "decision": "reject",
        "observed_target": "Done",
        "point_matches_target": True,
        "target_matches_request": True,
        "risk": "unsafe",
        "reason": "This would save the configured schedule.",
    }
    transport = _QwenTransport([json.dumps(response)])
    agent = loop.QwenAutonomousAgent(
        "qwen3.7-plus", str(tmp_path), transport, timeout=10)

    result = agent.review_click({
        "current_screenshot": current,
        "frame_id": loop.screenshot_frame_id(current),
        "target": "Done",
        "purpose": "Complete the setup wizard.",
        "expected_result": "Save the configured schedule.",
        "point_1000": [800, 900],
        "tool_name": "click",
        "requested_entry": {
            "entry_id": "ae9", "page_name": "Setup",
            "region_name": "Wizard Footer", "target": "Done",
            "control_type": "button", "current_value": "enabled",
        },
    })

    assert result["decision"] == "reject"
    prompt = transport.calls[0]["prompt"]
    assert "只发现功能、不执行功能" in prompt
    assert '"purpose"' not in prompt
    assert '"expected_result"' not in prompt
    assert '"point_1000"' not in prompt
    assert '"region_name": "Wizard Footer"' in prompt
    assert "实际控件及其直接归属" in prompt
    assert "observed_target" in prompt
    images = transport.calls[0]["images"]
    assert images[0] == current
    zoom = Image.open(io.BytesIO(images[1])).convert("RGB")
    assert zoom.size == (256, 256)
    assert zoom.size[0] < 600 and zoom.size[1] < 400
    assert zoom.getpixel((110, 110)) == (255, 0, 255)
    assert "图1是最新完整截图" in prompt
    assert "四个洋红色角标" in prompt
    assert "中心像素是唯一拟点击点" in prompt
    assert "physical mouse cursor" in prompt
    assert "hover-expanded menus" in prompt


def test_click_reviewer_without_reason_is_not_accepted(tmp_path) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [], [])
    captured = {}

    def reviewer(request):
        captured.update(request)
        return {
            "decision": "approve",
            "point_matches_target": True,
            "target_matches_request": True,
            "risk": "safe",
            "reason": "",
        }

    runtime.click_reviewer = reviewer
    decision = loop.AutonomousDecision(
        action="CALL_TOOL",
        target="Open workspace",
        point_1000=[500, 500],
        reason="Open the assigned workspace entry.",
        expected_result="Workspace opens.",
        safety="safe",
        direction="",
        tool_name="click",
        tool_arguments={"entry_id": ""},
    )

    approved, review = loop._review_click(
        runtime, screen["screenshot"], decision)

    assert approved is False
    assert review["decision"] == "uncertain"
    assert review["reason"] == "click reviewer returned no non-empty reason"
    assert captured["target"] == "Open workspace"
    assert "purpose" not in captured
    assert "expected_result" not in captured


def test_parse_turn_accepts_tool_call_envelope() -> None:
    payload = {
        "screen": {
            "name": "Chats", "summary": "Chat list is visible",
            "identity": "new", "matched_page_name": "",
            "surface_kind": "page",
        },
        "reason": "Chats is a new Page and Weekend Plan is the selected visible entry.",
        "previous_action": {
            "outcome": "not_applicable",
            "summary": "No previous action",
            "matches_intent": True,
            "temporary_state": {
                "status": "not_applicable", "page_name": "",
                "control": "", "before_value": "", "current_value": "",
            },
        },
        "task_progress": {
            "status": "working", "summary": "Open one conversation",
        },
        "loop_assessment": {"status": "progress", "summary": "First action"},
        "previous_tool_review": None,
        "page_update": None,
        "action": {
            "type": "CALL_TOOL", "target": "Weekend Plan",
            "point_1000": None, "direction": None,
            "reason": "Open an unexplored conversation",
            "expected_result": "Conversation opens", "safety": "safe",
            "tool_name": "click", "tool_arguments": {
                "frame_id": "frame-latest", "target": "Weekend Plan",
                "point_1000": [420, 315], "temporary_bbox_1000": None,
                "entry_id": "ae1",
                "current_value": "", "expected_new_value": "",
                "restore_required": False,
            },
        },
    }

    turn, error = loop.parse_turn(payload, has_previous=False)

    assert error == ""
    assert turn is not None
    assert turn.decision.target == "Weekend Plan"
    assert turn.decision.tool_name == "click"
    assert turn.decision.reason == payload["reason"]
    assert turn.decision.tool_arguments["point_1000"] == [420, 315]
    assert "exploration_memory" not in loop.RESPONSE_SCHEMA["properties"]
    assert turn.registration.regions == []
    assert "regions" not in loop.RESPONSE_SCHEMA["properties"]["screen"][
        "properties"]

    payload["previous_tool_review"] = {
        "decision": "accept", "reason": "The proposal matches.",
        "correction": "",
    }
    reviewed, error = loop.parse_turn(
        payload, has_previous=False, requires_tool_review=True)
    assert error == ""
    assert reviewed is not None
    assert reviewed.previous_tool_review == loop.PreviousToolReview(
        "accept", "The proposal matches.", "")

    payload["action"].update({
        "type": "CALL_TOOL", "target": "identity", "point_1000": None,
        "tool_name": "page_identity",
        "tool_arguments": {
            "page_name": "", "region_name": "", "bbox_1000": None,
            "suspected_pages": [], "proposed_new_name": "Home",
            "reason": "Check the page.",
        },
    })
    hidden, error = loop.parse_turn(
        payload,
        has_previous=False,
        requires_tool_review=True,
        available_tools=["show_map"],
    )
    assert hidden is None
    assert "exposed" in error

    payload.pop("previous_tool_review")
    missing, error = loop.parse_turn(
        payload, has_previous=False, requires_tool_review=True)
    assert missing is None
    assert "previous_tool_review" in error


def test_state_specific_schema_and_parser_accept_minimal_main_turn() -> None:
    catalog = [{
        "name": "navigate",
        "description": "wait",
        "input_schema": {
            "type": "object", "properties": {}, "required": [],
            "additionalProperties": False,
        },
    }]
    schema = loop.response_schema_for_tools(catalog)

    assert schema["required"] == ["screen", "reason", "action"]
    assert "previous_action" not in schema["properties"]
    assert "previous_tool_review" not in schema["properties"]
    assert "task_progress" not in schema["properties"]
    assert "page_update" in schema["properties"]
    assert "loop_assessment" not in schema["properties"]

    turn, error = loop.parse_turn({
        "screen": {
            "name": "Settings",
            "summary": "Settings sidebar and panel",
            "identity": "new",
            "matched_page_name": "",
            "surface_kind": "page",
        },
        "reason": "Settings remains the current Page and no GUI action is needed.",
        "action": None,
    }, has_previous=False)

    assert error == ""
    assert turn is not None
    assert turn.decision.action == "NONE"
    assert turn.previous.outcome == "not_applicable"
    assert turn.task_progress == loop.TaskProgress(status="working")
    assert turn.loop_assessment == loop.LoopAssessment(status="progress")
    assert turn.previous_tool_review is None
    assert turn.page_update is None

    pending_schema = loop.response_schema_for_tools(
        catalog, has_previous=True, requires_tool_review=True)
    assert pending_schema["required"] == [
        "screen", "reason", "action", "previous_action", "previous_tool_review",
    ]
    assert pending_schema["properties"]["previous_tool_review"]["anyOf"][0][
        "required"
    ] == ["decision", "reason"]


def test_entry_review_turn_only_selects_pending_candidates() -> None:
    catalog = [{
        "name": "navigate",
        "description": "wait",
        "input_schema": {
            "type": "object", "properties": {}, "required": [],
            "additionalProperties": False,
        },
    }]
    schema = loop.response_schema_for_tools(
        catalog, requires_entry_review=True)

    assert schema["required"] == ["screen", "reason", "action", "entry_review"]
    assert schema["properties"]["action"] == {"type": "null"}
    assert "page_update" not in schema["properties"]
    assert schema["properties"]["entry_review"]["anyOf"][0]["required"] == [
        "independent_entries", "missed_entries", "deferred_entries",
        "deferred_regions",
    ]
    missed_description = schema["properties"]["entry_review"]["anyOf"][0][
        "properties"
    ]["missed_entries"]["description"]
    assert "clearly distinct from every candidate" in missed_description
    assert "position-only names" in missed_description
    assert "partially obscured views" in missed_description

    payload = {
        "screen": {
            "name": "Timer", "summary": "Timer setup controls",
            "identity": "known", "matched_page_name": "Timer",
            "surface_kind": "page",
        },
        "reason": (
            "The preset and value controls only configure the current Timer "
            "function, so none opens a new functional surface."
        ),
        "entry_review": {
            "independent_entries": [],
            "missed_entries": [],
            "deferred_entries": [],
            "deferred_regions": [],
        },
        "action": None,
    }
    turn, error = loop.parse_turn(
        payload, has_previous=False, requires_entry_review=True)

    assert error == ""
    assert turn is not None
    assert turn.entry_review == loop.EntryReview(
        independent_entries=[], missed_entries=[], deferred_entries=[],
        deferred_regions=[])
    assert turn.page_update is None
    assert turn.decision.action == "NONE"


def test_entry_candidates_are_not_scheduled_until_entry_reviewer_keeps_them(
    tmp_path,
) -> None:
    screenshot = _png("orange")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="Timer", summary="Timer setup", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-timer", screenshot=screenshot,
        page_name=page_name, summary="Timer setup", is_new=True,
    )
    internal_targets = [
        "1 minute preset", "2 minute preset", "3 minute preset",
        "5 minute preset", "10 minute preset", "15 minute preset",
        "30 minute preset", "45 minute preset", "1 hour preset",
        "Increase hours", "Decrease hours", "Increase minutes",
        "Decrease minutes", "Increase seconds",
    ]
    history = []
    update = loop.PageUpdate(
        page_name="Timer",
        regions=[{
            "name": "Timer setup controls",
            "summary": "Presets and duration controls",
            "coverage_complete": True,
        }],
        new_entries=[{
            "region_name": "Timer setup controls",
            "target": target,
        } for target in internal_targets],
    )

    issue = loop._stage_main_agent_page_update(
        runtime, update, scene, screenshot, history)

    assert issue == ""
    assert runtime.pending_entry_review is not None
    assert len(runtime.pending_entry_review["candidates"]) == 14
    assert runtime.entry_ledger.entries == ()
    region = loop._region_state(runtime, "Timer").snapshot()["regions"][0]
    assert region["coverage_complete"] is False
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "review_entries"

    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(independent_entries=[]),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    assert runtime.pending_entry_review is None
    assert runtime.entry_ledger.entries == ()
    region = loop._region_state(runtime, "Timer").snapshot()["regions"][0]
    assert region["coverage_complete"] is True
    assert history[-1]["status"] == "accepted"
    assert len(history[-1]["dropped"]) == 14


def test_entry_review_defers_obscured_candidate_and_reopens_owner_region(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clock", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clock", is_new=True,
    )
    history = []
    issue = loop._stage_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "summary": "Primary page switches",
                "coverage_complete": True,
            }],
            new_entries=[
                {
                    "region_name": "Top Navigation Bar",
                    "target": "Menu button",
                },
                {
                    "region_name": "Top Navigation Bar",
                    "target": "Alarms tab",
                },
            ],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""

    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(
            independent_entries=[{
                "region_name": "Top Navigation Bar",
                "target": "Menu button",
            }],
            deferred_entries=[{
                "region_name": "Top Navigation Bar",
                "target": "Alarms tab",
            }],
        ),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    assert [entry.target for entry in runtime.entry_ledger.entries] == [
        "Menu button",
    ]
    region = loop._region_state(runtime, "World").region(
        "Top Navigation Bar")
    assert region is not None and region["coverage_complete"] is False
    assert history[-1]["deferred"] == [{
        "region_name": "Top Navigation Bar",
        "target": "Alarms tab",
    }]
    assert history[-1]["frame_id"] == loop.screenshot_frame_id(screenshot)
    assert history[-1]["dropped"] == []
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "survey_region"
    assert runtime.exploration_task.region_name == "Top Navigation Bar"


def test_entry_review_defers_obscured_region_when_missing_entry_is_not_named(
    tmp_path,
) -> None:
    screenshot = _png("purple")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clock", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clock", is_new=True,
    )
    history = []
    issue = loop._stage_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Header Bar",
                "summary": "Visible actions and partly covered navigation",
                "coverage_complete": True,
            }],
            new_entries=[{
                "region_name": "Top Header Bar",
                "target": "Menu button",
            }],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""

    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(
            independent_entries=[{
                "region_name": "Top Header Bar",
                "target": "Menu button",
            }],
            deferred_regions=["Top Header Bar"],
        ),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    assert [entry.target for entry in runtime.entry_ledger.entries] == [
        "Menu button",
    ]
    region = loop._region_state(runtime, "World").region("Top Header Bar")
    assert region is not None and region["coverage_complete"] is False
    assert history[-1]["deferred"] == []
    assert history[-1]["deferred_regions"] == ["Top Header Bar"]
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "survey_region"
    assert runtime.exploration_task.region_name == "Top Header Bar"


def test_entry_review_cannot_complete_deferred_region_on_same_frame(
    tmp_path,
) -> None:
    screenshot = _png("purple")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clock", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clock", is_new=True,
    )
    history = []
    issue = loop._stage_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "coverage_complete": True,
            }],
            new_entries=[{
                "region_name": "Top Navigation Bar",
                "target": "Alarms tab",
            }],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""
    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(
            deferred_regions=["Top Navigation Bar"],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""
    region = loop._region_state(runtime, "World").region(
        "Top Navigation Bar")
    assert region is not None and region["coverage_complete"] is False

    issue = loop._stage_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[
                {
                    "name": "Top Navigation Bar",
                    "coverage_complete": True,
                },
                {
                    "name": "World Clock Content Area",
                    "coverage_complete": True,
                },
            ],
            new_entries=[{
                "region_name": "World Clock Content Area",
                "target": "Add World Clock button",
            }],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""
    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(independent_entries=[{
            "region_name": "World Clock Content Area",
            "target": "Add World Clock button",
        }]),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    region = loop._region_state(runtime, "World").region(
        "Top Navigation Bar")
    assert region is not None and region["coverage_complete"] is False
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "survey_region"
    assert runtime.exploration_task.region_name == "Top Navigation Bar"

    fresh_screenshot = _png("green")
    fresh_scene = loop.ObservedScene(
        state_id="state-world", screenshot=fresh_screenshot,
        page_name=page_name, summary="World clock", is_new=False,
    )
    issue = loop._apply_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[{
                "name": "Top Navigation Bar",
                "coverage_complete": True,
            }],
        ),
        fresh_scene,
        fresh_screenshot,
        history,
    )
    assert issue == ""
    region = loop._region_state(runtime, "World").region(
        "Top Navigation Bar")
    assert region is not None and region["coverage_complete"] is True
    assert runtime.entry_review_deferred_frames == {}


def test_entry_review_can_add_visible_entries_omitted_by_page_survey(
    tmp_path,
) -> None:
    screenshot = _png("navy")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": screenshot}, [])
    page_name, issue = runtime.protocol_map.observe(
        name="World", summary="World clock", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screenshot, commit_regions=False,
    )
    assert issue == ""
    scene = loop.ObservedScene(
        state_id="state-world", screenshot=screenshot,
        page_name=page_name, summary="World clock", is_new=True,
    )
    history = []
    issue = loop._stage_main_agent_page_update(
        runtime,
        loop.PageUpdate(
            page_name="World",
            regions=[
                {
                    "name": "Top Navigation Bar",
                    "summary": "Primary page switches",
                    "coverage_complete": True,
                },
                {
                    "name": "World Clock Content",
                    "summary": "World clock actions",
                    "coverage_complete": True,
                },
            ],
            new_entries=[{
                "region_name": "World Clock Content",
                "target": "Add World Clock button",
            }],
        ),
        scene,
        screenshot,
        history,
    )
    assert issue == ""
    loop._sync_exploration_task(runtime)
    view = loop._exploration_map_view(
        runtime, None, current_screenshot=screenshot)
    assert [item["name"] for item in view["pending_entry_review"]["regions"]] == [
        "Top Navigation Bar", "World Clock Content",
    ]

    issue = loop._apply_entry_review(
        runtime,
        loop.EntryReview(
            independent_entries=[{
                "region_name": "World Clock Content",
                "target": "Add World Clock button",
            }],
            missed_entries=[
                {
                    "region_name": "Top Navigation Bar",
                    "target": "Alarms tab",
                },
                {
                    "region_name": "Top Navigation Bar",
                    "target": "Timer tab",
                },
            ],
        ),
        scene,
        screenshot,
        history,
    )

    assert issue == ""
    assert [entry.target for entry in runtime.entry_ledger.entries] == [
        "Add World Clock button", "Alarms tab", "Timer tab",
    ]
    assert [item["target"] for item in history[-1]["added"]] == [
        "Alarms tab", "Timer tab",
    ]


def test_parse_turn_accepts_page_update_without_a_gui_action() -> None:
    payload = {
        "screen": {
            "name": "Alarm", "summary": "Alarm list with one card",
            "identity": "known", "matched_page_name": "Alarm",
            "surface_kind": "page",
        },
        "reason": "Alarm is the known Page and its visible structure can be registered now.",
        "page_update": {
            "page_name": "Alarm",
            "regions": [{
                "name": "Alarm List",
                "coverage_complete": True,
                "entries": [{"target": "Add alarm"}],
            }],
        },
        "action": None,
    }

    turn, error = loop.parse_turn(payload, has_previous=False)

    assert error == ""
    assert turn is not None
    assert turn.decision.action == "NONE"
    assert turn.page_update is not None
    assert turn.page_update.page_name == "Alarm"
    assert turn.page_update.regions == [{
        "name": "Alarm List", "coverage_complete": True,
    }]
    assert turn.page_update.new_entries == [{
        "region_name": "Alarm List", "target": "Add alarm",
    }]


def test_parse_turn_preserves_independent_invalid_page_update_item() -> None:
    payload = {
        "screen": {
            "name": "Alarm", "summary": "Alarm list",
            "identity": "known", "matched_page_name": "Alarm",
            "surface_kind": "page",
        },
        "reason": "Alarm is the known Page; preserve the independent valid update item.",
        "page_update": {
            "page_name": "Alarm",
            "regions": [{
                "name": "Main", "coverage_complete": True,
                "entries": [
                    {"target": "Bad model ID", "entry_id": "ae13"},
                    {"target": "Independent good item"},
                ],
            }],
        },
        "action": None,
    }

    turn, error = loop.parse_turn(payload, has_previous=False)

    assert error == ""
    assert turn is not None and turn.page_update is not None
    assert turn.page_update.new_entries[0]["entry_id"] == "ae13"
    assert turn.page_update.new_entries[1]["target"] == "Independent good item"


def test_parse_turn_keeps_semantic_judgment_with_vlm() -> None:
    payload = {
        "screen": {
            "name": "Chats", "summary": "", "identity": "known",
            "matched_page_name": "Chats", "surface_kind": "page",
            "regions": [],
        },
        "reason": "Chats is still the current Page, but the identity proposal needs correction.",
        "previous_action": {
            "outcome": "not_applicable",
            "reason": "The screenshots do not provide enough evidence.",
            "matches_intent": True,
            "temporary_state": {
                "status": "not_applicable", "page_name": "",
                "control": "", "before_value": "", "current_value": "",
            },
        },
        "task_progress": {"status": "working", "summary": ""},
        "loop_assessment": {"status": "progress", "summary": ""},
        "previous_tool_review": {
            "decision": "reject",
            "reason": "The proposal lacks enough visual evidence.",
            "correction": "",
        },
        "page_update": None,
        "action": {
            "type": "CALL_TOOL", "target": "identity",
            "point_1000": None, "direction": None, "reason": "",
            "expected_result": "", "safety": "safe",
            "tool_name": "page_identity", "tool_arguments": {
                "suspected_pages": ["Chats"],
                "proposed_new_name": "",
                "reason": "",
            },
        },
    }

    turn, error = loop.parse_turn(
        payload,
        has_previous=True,
        requires_tool_review=True,
        available_tools=["page_identity"],
    )

    assert error == ""
    assert turn is not None
    assert turn.previous.outcome == "uncertain"
    assert turn.previous.reason == (
        "The screenshots do not provide enough evidence."
    )
    assert turn.task_progress == loop.TaskProgress(status="working")
    assert turn.previous_tool_review == loop.PreviousToolReview(
        "reject", "The proposal lacks enough visual evidence.", "")


def test_parse_turn_requires_reason_for_abnormal_previous_action() -> None:
    payload = {
        "screen": {"name": "Recipes", "identity": "known"},
        "reason": "Recipes remains the current Page after the attempted click.",
        "previous_action": {
            "outcome": "no_visible_change",
            "reason": "",
            "matches_intent": False,
        },
        "action": None,
    }

    turn, error = loop.parse_turn(payload, has_previous=True)

    assert turn is None
    assert "previous_action.reason is required" in error


def test_parse_turn_requires_reason_for_every_main_turn() -> None:
    turn, error = loop.parse_turn({
        "screen": {"name": "Recipes", "identity": "known"},
        "action": None,
    }, has_previous=False)

    assert turn is None
    assert "reason is required" in error


def test_parse_turn_rejects_removed_direct_click_interface() -> None:
    payload = {
        "screen": {
            "name": "Chats", "summary": "Chat list is visible",
            "identity": "new", "matched_page_name": "",
            "surface_kind": "page", "regions": [],
        },
        "reason": "Chats is a new Page and Weekend Plan is the next visible entry.",
        "previous_action": {
            "outcome": "not_applicable",
            "summary": "No previous action",
            "temporary_state": {
                "status": "not_applicable", "page_name": "",
                "control": "", "before_value": "", "current_value": "",
            },
        },
        "task_progress": {
            "status": "working", "summary": "Open one conversation",
        },
        "loop_assessment": {"status": "progress", "summary": "First action"},
        "previous_tool_review": None,
        "page_update": None,
        "action": {
            "type": "CLICK", "target": "Weekend Plan",
            "point_1000": [1200, 315], "direction": None,
            "reason": "Open it", "expected_result": "It opens",
            "safety": "safe",
            "tool_name": "", "tool_arguments": {
                "page_name": "", "region_name": "", "bbox_1000": None,
                "suspected_pages": [], "proposed_new_name": "", "reason": "",
            },
        },
    }

    turn, error = loop.parse_turn(payload, has_previous=False)

    assert turn is None
    assert error == "CALL_TOOL requires a tool exposed in the current turn"


def test_model_observes_dialog_and_directly_clicks_without_grounder(tmp_path) -> None:
    home = {"screenshot": _png("white")}
    dialog = {"screenshot": _png("gray")}
    details = {"screenshot": _png("blue")}
    runtime, env, agent = _runtime(
        tmp_path,
        home,
        [
            _turn(
                "Home", action="CLICK", identity="known",
                target="More", point=[800, 200],
            ),
            _turn(
                "Notice", action="NONE", identity="known",
                outcome="changed", corrected_target="More",
            ),
            _turn(
                "Notice", action="CLICK", identity="known",
                target="Got it", point=[500, 700],
            ),
            _turn(
                "Details", action="NONE", identity="known",
                outcome="changed", corrected_target="Got it",
            ),
            _turn("Details", action="FINISH", identity="known"),
        ],
        [dialog, details],
    )
    for page_name, screenshot in (
        ("Home", home["screenshot"]),
        ("Notice", dialog["screenshot"]),
        ("Details", details["screenshot"]),
    ):
        runtime.protocol_map.observe(
            name=page_name, summary=f"Visible {page_name}", identity="new",
            matched_page_name="", surface_kind="page", regions=(),
            screenshot=screenshot, commit_regions=False,
        )
        _complete_fixture_survey(runtime, page_name, screenshot)
    runtime.protocol_map.observe(
        name="Home", summary="Visible Home", identity="known",
        matched_page_name="Home", surface_kind="page", regions=(),
        screenshot=home["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, home)

    assert graph.stop_reason == "model_finished"
    assert runtime.action_count == 2
    assert [item[0]["action_type"] for item in env.actions] == [
        "CLICK", "CLICK",
    ]
    assert env.actions[0][0]["parameters"]["x"] == 79
    assert graph.graph.number_of_nodes() == 3
    assert len(graph.action_edges) == 2
    assert not hasattr(runtime, "perception")
    assert not hasattr(runtime, "router")
    assert agent.calls[1][2]["previous_screenshot"] == home["screenshot"]

    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    assert trace["model"] == "gpt-5.6-luna"
    assert trace["stop_reason"] == "model_finished"
    assert list((Path(tmp_path) / "action_attempts").rglob("before.png"))
    assert list((Path(tmp_path) / "action_attempts").rglob("after.png"))


def test_previous_assessment_cannot_rewrite_pending_target(tmp_path) -> None:
    before = {"screenshot": _png("red")}
    after = {"screenshot": _png("green")}
    runtime, _env, _agent = _runtime(
        tmp_path,
        before,
        [
            _turn(
                "Chat", action="CLICK", identity="known",
                target="Plus", point=[900, 700]),
            _turn(
                "Attachment menu", action="NONE", identity="known",
                outcome="changed",
                corrected_target="Add attachment",
            ),
            _turn("Attachment menu", action="FINISH", identity="known"),
        ],
        [after],
    )
    for page_name, screenshot in (
        ("Chat", before["screenshot"]),
        ("Attachment menu", after["screenshot"]),
    ):
        runtime.protocol_map.observe(
            name=page_name, summary=f"Visible {page_name}", identity="new",
            matched_page_name="", surface_kind="page", regions=(),
            screenshot=screenshot, commit_regions=False,
        )
        _complete_fixture_survey(runtime, page_name, screenshot)
    runtime.protocol_map.observe(
        name="Chat", summary="Visible Chat", identity="known",
        matched_page_name="Chat", surface_kind="page", regions=(),
        screenshot=before["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, before)

    assert graph.action_edges[0]["element_label"] == "Plus"
    attempt = graph.action_edges[0]["attempts"][0]
    assert attempt["evidence"]["initial_target"] == "Plus"
    assert attempt["evidence"]["corrected_target"] == "Plus"


def test_model_marked_unsafe_action_is_not_executed(tmp_path) -> None:
    screen = {"screenshot": _png("black")}
    runtime, env, _agent = _runtime(
        tmp_path,
        screen,
            [
                _turn(
                    "Account", action="CALL_TOOL", identity="known",
                    target="Delete account",
                    safety="unsafe", tool_name="click", tool_arguments={
                        "frame_id": loop.screenshot_frame_id(
                            screen["screenshot"]),
                        "target": "Delete account",
                        "point_1000": [500, 800],
                        "temporary_bbox_1000": None,
                        "entry_id": "",
                        "current_value": "", "expected_new_value": "",
                        "restore_required": False,
                    }),
                _turn(
                    "Account", action="CALL_TOOL", identity="known",
                    tool_name="finish_exploration", tool_arguments={
                        "reason": "No safe entry remains.",
                        "unreachable_evidence": [],
                    }),
        ],
    )
    runtime.protocol_map.observe(
        name="Account", summary="Visible Account", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )
    _complete_fixture_survey(runtime, "Account", screen["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert env.actions == []
    assert graph.action_edges == []


def test_reviewer_unsafe_task_is_recorded_without_repeated_dispatch(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("black")}
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    runtime, env, _agent = _runtime(tmp_path, screen, [])
    runtime.protocol_map.observe(
        name="Alarm", summary="Alarm page", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"],
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Alarm", region_name="Alarm List",
        frame_id=frame_id,
        observations=[{"target": "Delete Button"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Alarm", screen["screenshot"])
    reviews = []

    def reject_unsafe(request):
        reviews.append(request)
        return {
            "decision": "reject",
            "observed_target": "Delete Button",
            "point_matches_target": True,
            "target_matches_request": True,
            "risk": "unsafe",
            "reason": "The click itself may delete user data.",
        }

    runtime.click_reviewer = reject_unsafe
    runtime.decision_agent.turns = iter([
        _turn(
            "Alarm", action="CALL_TOOL", target="Delete Button",
            identity="known", page_update=_simple_page_update("Alarm"),
            tool_name="click", tool_arguments={
                "frame_id": frame_id,
                "target": "Delete Button",
                "point_1000": [500, 600],
                "temporary_bbox_1000": None,
                "entry_id": entry_id,
                "current_value": "", "expected_new_value": "",
                "restore_required": False,
            }),
        _turn(
            "Alarm", action="CALL_TOOL", identity="known",
            tool_name="finish_exploration", tool_arguments={
                "reason": "The unsafe entry is recorded.",
                "unreachable_evidence": [{
                    "page_name": "Alarm", "subject": entry_id,
                    "evidence": "Independent review found direct deletion risk.",
                }],
            }),
    ])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert env.actions == []
    record = runtime.entry_ledger.get(entry_id)
    assert record.status.value == "unresolved"
    assert record.task_eligible is False
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "completion_ready"
    assert reviews[0]["requested_entry"] == {
        "page_name": "Alarm",
        "region_name": "Alarm List",
        "target": "Delete Button",
        "control_type": "control",
        "current_value": "",
    }
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    rejection = next(
        item for item in trace["history"]
        if item.get("kind") == "click_review")
    assert rejection["entry_disposition"] == {
        "entry_id": entry_id,
        "status": "unresolved",
        "task_eligible": False,
        "reason": "The click itself may delete user data.",
    }


def test_finish_with_unverified_entries_is_rejected_with_factual_gaps(tmp_path) -> None:
    screen = {"screenshot": _png("purple")}
    runtime, _env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Chats", action="NONE", identity="known",
                page_update=_simple_page_update("Chats"),
            ),
            _turn("Chats", action="NONE", identity="known"),
            _turn(
                "Chats", action="CALL_TOOL", identity="known",
                tool_name="finish_exploration", tool_arguments={
                    "reason": "Propose completion.",
                    "unreachable_evidence": [],
                },
            ),
        ],
    )
    runtime.entry_ledger.inspect_region(
        page_name="Chats",
        region_name="Main",
        frame_id=loop.screenshot_frame_id(screen["screenshot"]),
        observations=[
            {"target": "Contacts", "status": "discovered"},
            {"target": "Explore", "status": "discovered"},
        ],
    )
    runtime.protocol_map.observe(
        name="Chats", summary="Visible Chats", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "framework_rejection_limit"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    gap = next(item for item in trace["history"]
               if item.get("kind") == "finish_gap")
    assert gap["remaining"] == [
        "Chats: entry Contacts is discovered",
        "Chats: entry Explore is discovered",
    ]


def test_finish_unreachable_evidence_retires_only_the_exact_entry(tmp_path) -> None:
    screen = {"screenshot": _png("purple")}
    runtime, _env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Chats", action="NONE", identity="known",
                page_update=_simple_page_update("Chats"),
            ),
            _turn("Chats", action="NONE", identity="known"),
            _turn(
                "Chats", action="CALL_TOOL", identity="known",
                tool_name="finish_exploration", tool_arguments={
                    "reason": "One repeated task is unreachable.",
                    "unreachable_evidence": [{
                        "page_name": "Chats",
                        "entry_id": "ae1",
                        "subject": "Contacts",
                        "evidence": (
                            "Repeated clicks landed on the same wrong page."
                        ),
                    }],
                },
            ),
        ],
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Chats",
        region_name="Main",
        frame_id=loop.screenshot_frame_id(screen["screenshot"]),
        observations=[{"target": "Contacts", "status": "discovered"}],
    ).added[0]
    runtime.protocol_map.observe(
        name="Chats", summary="Visible Chats", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert entry_id == "ae1"
    assert graph.stop_reason == "model_finished"
    record = runtime.entry_ledger.get(entry_id)
    assert record.status.value == "unresolved"
    assert record.task_eligible is False
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    evidence = next(
        item for item in trace["history"]
        if item.get("kind") == "unreachable_evidence")
    assert evidence["entry_dispositions"] == [{
        "entry_id": "ae1",
        "status": "unresolved",
        "task_eligible": False,
        "reason": "Repeated clicks landed on the same wrong page.",
    }]


def test_no_visible_change_is_preserved_as_luna_assessment(tmp_path) -> None:
    screen = {"screenshot": _png("yellow")}
    runtime, env, _agent = _runtime(
        tmp_path,
        screen,
            [
                _turn(
                    "Search", action="CALL_TOOL", identity="known",
                    target="Message",
                    tool_name="click", tool_arguments={
                        "frame_id": loop.screenshot_frame_id(
                            screen["screenshot"]),
                        "target": "Message", "point_1000": [500, 500],
                        "temporary_bbox_1000": None,
                        "entry_id": "",
                        "current_value": "", "expected_new_value": "",
                        "restore_required": False,
                    }),
                _turn(
                    "Search", action="CALL_TOOL", identity="known",
                    outcome="no_visible_change", corrected_target="Message input",
                    tool_name="finish_exploration", tool_arguments={
                        "reason": "Propose completion.",
                        "unreachable_evidence": [],
                    },
                ),
        ],
        [screen],
    )
    _bind_incomplete_page(runtime, "Search", screen["screenshot"])
    _complete_fixture_survey(runtime, "Search", screen["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert len(env.actions) == 1
    attempt = graph.action_edges[0]["attempts"][0]
    assert attempt["outcome"] == "no_visible_change"
    assert attempt["landing_verified"] is True
    assert attempt["evidence"]["pixel_changed"] is False


def test_identical_frames_reject_changed_assessment_before_next_action(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("yellow")}
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    runtime, env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Timer", action="CALL_TOOL", identity="known",
                target="00 Shortcut Button",
                tool_name="click", tool_arguments={
                    "frame_id": frame_id,
                    "target": "00 Shortcut Button",
                    "point_1000": [300, 600],
                    "temporary_bbox_1000": None,
                    "entry_id": "",
                    "current_value": "", "expected_new_value": "",
                    "restore_required": False,
                }),
            _turn(
                "Timer", action="CALL_TOOL", identity="known",
                outcome="changed", corrected_target="Backspace Button",
                target="Backspace Button", tool_name="click",
                tool_arguments={
                    "frame_id": frame_id,
                    "target": "Backspace Button",
                    "point_1000": [700, 600],
                    "temporary_bbox_1000": None,
                    "entry_id": "",
                    "current_value": "", "expected_new_value": "",
                    "restore_required": False,
                }),
            _turn(
                "Timer", action="CALL_TOOL", identity="known",
                outcome="no_visible_change",
                corrected_target="00 Shortcut Button",
                tool_name="finish_exploration", tool_arguments={
                    "reason": "No remaining gap.",
                    "unreachable_evidence": [],
                }),
        ],
        [screen],
    )
    _bind_incomplete_page(runtime, "Timer", screen["screenshot"])
    _complete_fixture_survey(runtime, "Timer", screen["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 1
    attempt = graph.action_edges[0]["attempts"][0]
    assert attempt["outcome"] == "no_visible_change"
    assert attempt["element_label"] == "00 Shortcut Button"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    feedback = next(item for item in trace["history"]
                    if item.get("kind") == "previous_action_feedback")
    assert feedback["rejection"]["code"] == (
        "previous_action_frame_conflict")
    assert "byte-identical" in feedback["rejection"]["message"]


def test_no_visible_change_cannot_settle_on_another_reported_page(
    tmp_path,
) -> None:
    home = {"screenshot": _png("navy")}
    landing = {"screenshot": _png("orange")}
    runtime, env, _agent = _runtime(
        tmp_path,
        home,
        [
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                target="Browse library", tool_name="click",
                tool_arguments={
                    "target": "Browse library", "entry_id": "",
                    "point_1000": [500, 500],
                },
            ),
            _turn(
                "Pantry", action="NONE", identity="known",
                outcome="no_visible_change",
                corrected_target="Browse library", matches_intent=False,
            ),
            _turn(
                "Pantry", action="NONE", identity="known",
                outcome="changed", corrected_target="Browse library",
            ),
        ],
        [landing],
        max_actions=1,
    )
    runtime.protocol_map.observe(
        name="Pantry", summary="Pantry", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=_png("blue"), commit_regions=False,
    )
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=home["screenshot"], commit_regions=False,
    )
    _complete_fixture_survey(runtime, "Home", home["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, home)

    assert len(env.actions) == 1
    assert runtime.protocol_map.current_page == "Pantry"
    assert graph.stop_reason == "max_actions"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    conflict = next(
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "previous_action_page_conflict"
    )
    assert "no_visible_change" in conflict["detail"]
    assert "Home" in conflict["detail"]
    assert "Pantry" in conflict["detail"]
    assert not any(
        item.get("rejection", {}).get("code")
        == "landing_identity_unverified"
        for item in trace["history"]
    )


def test_no_visible_change_rejects_unregistered_known_page_name(
    tmp_path,
) -> None:
    home = {"screenshot": _png("navy")}
    runtime, env, _agent = _runtime(
        tmp_path,
        home,
        [
            _turn(
                "Home", action="CALL_TOOL", identity="known",
                target="Browse library", tool_name="click",
                tool_arguments={
                    "target": "Browse library", "entry_id": "",
                    "point_1000": [500, 500],
                },
            ),
            _turn(
                "Pantry", action="NONE", identity="known",
                outcome="no_visible_change",
                corrected_target="Browse library", matches_intent=False,
            ),
            _turn(
                "Home", action="NONE", identity="known",
                outcome="no_visible_change",
                corrected_target="Browse library", matches_intent=False,
            ),
        ],
        [home],
        max_actions=1,
    )
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=home["screenshot"], commit_regions=False,
    )
    _complete_fixture_survey(runtime, "Home", home["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, home)

    assert len(env.actions) == 1
    assert runtime.protocol_map.current_page == "Home"
    assert graph.stop_reason == "max_actions"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    conflict = next(
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "previous_action_page_conflict"
    )
    assert "reported='Pantry'" in conflict["detail"]
    assert "screen.name='Home'" in conflict["rejection"]["feedback"]
    observations = [
        item for item in trace["history"] if item.get("kind") == "observation"
    ]
    assert observations
    assert all(item.get("reason") for item in observations)


def test_no_visible_change_verifies_bound_entry_and_closes_task(tmp_path) -> None:
    screen = {"screenshot": _png("yellow")}
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    runtime, env, _agent = _runtime(tmp_path, screen, [], [screen])
    runtime.protocol_map.observe(
        name="Timer", summary="Timer page", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"],
    )
    added = runtime.entry_ledger.inspect_region(
        page_name="Timer", region_name="Numeric Keypad",
        frame_id=frame_id,
        observations=[{"target": "00 Shortcut Button"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Timer", screen["screenshot"])
    runtime.decision_agent.turns = iter([
        _turn(
            "Timer", action="CALL_TOOL", target="00 Shortcut Button",
            identity="known", page_update=_simple_page_update("Timer"),
            tool_name="click", tool_arguments={
                "frame_id": frame_id,
                "target": "00 Shortcut Button",
                "point_1000": [300, 600],
                "temporary_bbox_1000": None,
                "entry_id": added,
                "current_value": "", "expected_new_value": "",
                "restore_required": False,
            }),
        _turn(
            "Timer", action="CALL_TOOL", identity="known",
            outcome="no_visible_change",
            corrected_target="00 Shortcut Button",
            tool_name="finish_exploration", tool_arguments={
                "reason": "The no-effect behavior was observed.",
                "unreachable_evidence": [],
            }),
        _turn(
            "Timer", action="CALL_TOOL", identity="known",
            tool_name="finish_exploration", tool_arguments={
                "reason": "The no-effect behavior was observed.",
                "unreachable_evidence": [],
            }),
    ])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 1
    record = runtime.entry_ledger.get(added)
    assert record.status.value == "verified"
    assert record.task_eligible is False
    loop._sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.phase == "completion_ready"


def test_changed_result_cannot_rename_reviewer_bound_entry(
    tmp_path,
) -> None:
    expanded = {"screenshot": _png("yellow")}
    collapsed = {"screenshot": _png("green")}
    frame_id = loop.screenshot_frame_id(expanded["screenshot"])
    runtime, env, _agent = _runtime(
        tmp_path, expanded, [], [collapsed], max_actions=1)
    runtime.protocol_map.observe(
        name="Alarm", summary="Expanded alarm card", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=expanded["screenshot"],
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Alarm", region_name="Alarm Card",
        frame_id=frame_id,
        observations=[{"target": "Vibrate Toggle"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Alarm", expanded["screenshot"])
    runtime.decision_agent.turns = iter([
        _turn(
            "Alarm", action="CALL_TOOL", target="Vibrate Toggle",
            identity="known", tool_name="click", tool_arguments={
                "frame_id": frame_id,
                "target": "Vibrate Toggle",
                "point_1000": [880, 580],
                "temporary_bbox_1000": None,
                "entry_id": entry_id,
                "current_value": "", "expected_new_value": "",
                "restore_required": False,
            }),
        _turn(
            "Alarm", action="CALL_TOOL", identity="known",
            outcome="changed", corrected_target="Alarm Expand Arrow",
            matches_intent=False,
            tool_name="finish_exploration", tool_arguments={
                "reason": "Review remaining gaps.",
                "unreachable_evidence": [],
            }),
    ])

    graph = loop.run_autonomous_traversal(runtime, expanded)

    assert len(env.actions) == 1
    record = runtime.entry_ledger.get(entry_id)
    assert record.status.value == "unresolved"
    assert record.task_eligible is True
    assert graph.action_edges[0]["attempts"][0]["element_label"] == (
        "Vibrate Toggle")
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    feedback = next(
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "action_did_not_match_entry"
    )
    assert feedback["entry_id"] == entry_id
    assert feedback["target"] == "Vibrate Toggle"
    assert "actual_target" not in feedback
    assert "Reviewer-confirmed target 'Vibrate Toggle'" in feedback["detail"]


def test_unexplained_page_change_is_rejected_without_screenshot_identity(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("teal")}
    turns = [_turn(
        "Pantry", action="CALL_TOOL", identity="new",
        tool_name="navigate", tool_arguments={"operation": "back"},
    )]
    runtime, env, _agent = _runtime(
        tmp_path, screen, turns, [screen], max_actions=1)
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert len(env.actions) == 0
    assert list(runtime.protocol_map.pages) == ["Recipe collection"]
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    conflict = next(
        item for item in trace["history"]
        if item.get("rejection", {}).get("code") == "page_identity_conflict"
    )
    assert "Recipe collection" in conflict["detail"]
    assert "Pantry" in conflict["detail"]
    assert "call page_identity" in conflict["detail"]


def test_pending_changed_landing_uses_agent_reported_known_page(tmp_path) -> None:
    source = {"screenshot": _png("orange")}
    landing = {"screenshot": _png("teal")}
    runtime, env, _agent = _runtime(
        tmp_path,
        source,
        [
            _turn(
                "Sunday tomato pasta", action="CALL_TOOL", identity="known",
                target="Back button", tool_name="click",
                tool_arguments={
                    "target": "Back button", "entry_id": "",
                    "point_1000": [60, 35],
                },
            ),
            _turn(
                "Recipe collection", action="NONE", identity="known",
                outcome="changed", corrected_target="Back button",
            ),
        ],
        [landing],
        max_actions=1,
    )
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=landing["screenshot"], commit_regions=False,
    )
    runtime.protocol_map.observe(
        name="Sunday tomato pasta", summary="Recipe detail", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=source["screenshot"], commit_regions=False,
    )
    _complete_fixture_survey(
        runtime, "Sunday tomato pasta", source["screenshot"])

    graph = loop.run_autonomous_traversal(runtime, source)

    assert len(env.actions) == 1
    assert graph.stop_reason == "max_actions"
    assert runtime.protocol_map.current_page == "Recipe collection"
    assert runtime.protocol_map.connections == [{
        "from": "Sunday tomato pasta", "via": "Back button",
        "action": "CLICK", "to": "Recipe collection",
        "provenance": "observed",
    }]


def test_page_identity_can_propose_a_new_page_without_hash_authority(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("teal")}
    resolver_calls = []

    def resolver(request):
        resolver_calls.append(request)
        return {
            "status": "new",
            "page_name": "Pantry",
            "matched_page_name": "",
            "surface_kind": "page",
            "summary": "Pantry",
            "reason": "The foreground has distinct Pantry content.",
        }

    turns = [
        _turn(
            "Pantry", action="CALL_TOOL", identity="new",
            tool_name="page_identity", tool_arguments={
                "suspected_pages": ["Recipe collection"],
                "proposed_new_name": "Pantry",
            },
        ),
        _turn(
            "Pantry", action="NONE", identity="new",
            tool_review={
                "decision": "accept",
                "reason": "The specialist evidence supports a distinct Page.",
                "correction": "",
            },
        ),
    ]
    runtime, env, _agent = _runtime(
        tmp_path, screen, turns, [screen], max_actions=1,
        identity_resolver=resolver,
    )
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert len(resolver_calls) == 1
    assert runtime.pending_page_identity is None
    assert list(runtime.protocol_map.pages) == ["Recipe collection", "Pantry"]
    assert len(env.actions) == 0
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    assert any(
        item.get("kind") == "tool" and item.get("tool_name") == "page_identity"
        for item in trace["history"])
    assert not any(
        item.get("rejection", {}).get("code") == "page_identity_conflict"
        for item in trace["history"])


def test_prompt_view_uses_current_semantic_page_not_screenshot_bytes(
    tmp_path,
) -> None:
    recipe = _png("teal")
    sunday = _png("red")
    runtime, _env, _agent = _runtime(
        tmp_path, {"screenshot": recipe}, [])
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=recipe, commit_regions=False,
    )
    runtime.protocol_map.observe(
        name="Sunday tomato pasta", summary="Recipe detail", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=sunday, commit_regions=False,
    )

    view = loop._exploration_map_view(
        runtime, None, current_screenshot=recipe)

    assert runtime.protocol_map.current_page == "Sunday tomato pasta"
    assert view["current_page"] == "Sunday tomato pasta"


def test_page_identity_dispute_returns_readable_specialist_feedback(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("teal")}
    resolver_calls = []

    def resolver(request):
        resolver_calls.append(request)
        return {
            "status": "known",
            "page_name": "Recipe collection",
            "matched_page_name": "Recipe collection",
            "surface_kind": "page",
            "summary": "The same recipe list after scrolling.",
            "checked_candidates": ["Recipe collection"],
            "reason": "The content matches the registered Page.",
        }

    turns = [
        _turn(
            "Pantry", action="CALL_TOOL", identity="new",
            tool_name="report_record_error", tool_arguments={
                "kind": "page_identity", "subject": "Recipe collection",
                "observed_problem": "The sticky shell says Pantry.",
            },
        ),
        _turn(
            "Recipe collection", action="CALL_TOOL", identity="known",
            tool_review={
                "decision": "accept", "reason": "The specialist matched it.",
                "correction": "",
            },
            tool_name="navigate", tool_arguments={"operation": "back"},
        ),
        _turn(
            "Recipe collection", action="CALL_TOOL", identity="known",
            tool_name="navigate", tool_arguments={"operation": "back"},
        ),
        _turn(
            "Recipe collection", action="NONE", identity="known",
            outcome="no_visible_change", corrected_target="back",
        ),
    ]
    runtime, env, _agent = _runtime(
        tmp_path, screen, turns, [screen], max_actions=1,
        identity_resolver=resolver,
    )
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "max_actions"
    assert len(env.actions) == 1
    assert len(resolver_calls) == 1
    challenge = resolver_calls[0]["arrival_context"]["page_identity_dispute"]
    assert challenge["framework_current_page"] == "Recipe collection"
    assert list(runtime.protocol_map.pages) == ["Recipe collection"]
    assert runtime.protocol_map.current_page == "Recipe collection"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    report = next(
        item for item in trace["history"]
        if item.get("tool_name") == "report_record_error"
    )
    review = report["tool_result"]["data"]["identity_review"]
    assert review["status"] == "known"
    assert review["data"]["page_name"] == "Recipe collection"
    feedback = report["tool_result"]["data"]["feedback"]
    assert "Page Identity specialist 判断" in feedback
    assert "Recipe collection" in feedback
    assert "The content matches the registered Page" in feedback
    assert "report_id" not in report["tool_result"]["data"]
    model_view = loop._history_summary([report])["recent_results"][0]
    assert model_view == {"feedback": feedback}
    assert report["tool_result"]["pending_review"] is True
    assert not any(
        item.get("kind") == "tool" and item.get("tool_name") == "page_identity"
        for item in trace["history"])
    assert not any(
        item.get("rejection", {}).get("code") == "page_identity_conflict"
        for item in trace["history"])


def test_page_identity_dispute_preserves_new_proposal_for_agent_review(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("teal")}
    before = _png("red")
    resolver_calls = []

    def resolver(request):
        resolver_calls.append(request)
        return {
            "status": "new", "page_name": "Pantry",
            "matched_page_name": "", "surface_kind": "page",
            "summary": "A proposed shell-named Page.",
            "reason": "The shell title says Pantry.",
        }

    runtime, _env, _agent = _runtime(
        tmp_path, screen, [], identity_resolver=resolver)
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )
    history = [{
        "kind": "action",
        "screen": "Recipe collection",
        "action": "SCROLL",
        "target": "Recipe list",
        "outcome": "no_visible_change",
        "landed_screen": "Recipe collection",
        "validated_action": {
            "operation": "scroll",
            "arguments": {"container_hint": "Recipe list"},
        },
        "action_tool_result": {
            "operation": "scroll",
            "before_frame_id": loop.screenshot_frame_id(before),
            "after_frame_id": loop.screenshot_frame_id(screen["screenshot"]),
        },
    }]
    report_turn = _turn(
        "Pantry", action="CALL_TOOL", identity="new",
        tool_name="report_record_error", tool_arguments={
            "kind": "page_identity", "subject": "Recipe collection",
            "observed_problem": "The shell title says Pantry.",
        },
    )
    loop._dispatch_tool_call(
        runtime, report_turn, screen["screenshot"],
        "Recipe collection", history,
    )

    assert list(runtime.protocol_map.pages) == ["Recipe collection"]
    assert runtime.pending_page_identity is not None
    result = history[-1]["tool_result"]
    review = result["data"]["identity_review"]
    assert result["status"] == "reported"
    assert result["pending_review"] is True
    assert review["status"] == "new"
    assert review["data"]["page_name"] == "Pantry"
    assert "new Page" not in result["data"]["feedback"]
    assert "新页面“Pantry”" in result["data"]["feedback"]
    pending_view = loop._pending_tool_view(runtime)
    assert pending_view is not None
    assert set(pending_view) == {"feedback"}
    assert "新页面“Pantry”" in pending_view["feedback"]
    assert "The shell title says Pantry" in pending_view["feedback"]
    origin = resolver_calls[0]["arrival_context"]["recent_action"]
    assert origin == {
        "source_page": "Recipe collection",
        "operation": "scroll",
        "target": "Recipe list",
        "landed_page": "Recipe collection",
        "frame_changed": True,
        "result_reason": "",
    }


def test_same_task_rejects_exact_visited_frame_action_pair() -> None:
    frame_id = loop.screenshot_frame_id(_png("teal"))
    action = loop.validate_action_tool_call(
        "click",
        {"target": "Back button", "entry_id": "", "point_1000": [60, 35]},
        latest_frame_id=frame_id,
    )
    history = [{
        "kind": "action",
        "exploration_task_id": "explore:ae16",
        "exploration_task_phase": "locate_entry",
        "validated_action": action.to_dict(),
        "action_tool_result": {
            "status": "observed",
            "operation": "click",
            "env_action": True,
        },
    }]

    issue = loop._repeat_task_frame_action_issue(
        history, action, "explore:ae16", "locate_entry")

    assert "already executed" in issue
    assert loop._repeat_task_frame_action_issue(
        history, action, "explore:another", "locate_entry") == ""
    assert loop._repeat_task_frame_action_issue(
        history, action, "explore:ae16", "route_to_source") == ""
    changed_point = loop.validate_action_tool_call(
        "click",
        {"target": "Back button", "entry_id": "", "point_1000": [80, 35]},
        latest_frame_id=frame_id,
    )
    assert loop._repeat_task_frame_action_issue(
        history, changed_point, "explore:ae16", "locate_entry") == ""
    wait = loop.validate_action_tool_call(
        "navigate", {"operation": "wait"}, latest_frame_id=frame_id)
    assert loop._repeat_task_frame_action_issue(
        history, wait, "explore:ae16", "locate_entry") == ""


def test_reviewer_bound_target_wins_over_redundant_settlement_name(
    tmp_path,
) -> None:
    home = {"screenshot": _png("navy")}
    details = {"screenshot": _png("orange")}
    frame_id = loop.screenshot_frame_id(home["screenshot"])
    runtime, env, _agent = _runtime(
        tmp_path, home, [], [details], max_actions=1)
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new", matched_page_name="",
        surface_kind="page", regions=(), screenshot=home["screenshot"],
        commit_regions=False,
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Home", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Browse library"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Home", home["screenshot"])
    runtime.click_reviewer = lambda _request: {
        "decision": "approve",
        "observed_target": "Browse library",
        "point_matches_target": True,
        "target_matches_request": True,
        "risk": "safe",
        "reason": "The point is on the requested visible button.",
    }
    runtime.decision_agent.turns = iter([
        _turn(
            "Home", action="CALL_TOOL", identity="known",
            target="Browse library", tool_name="click", tool_arguments={
                "target": "Browse library", "entry_id": entry_id,
                "point_1000": [500, 500],
            }),
        _turn(
            "Details", action="NONE", identity="new", outcome="changed",
            corrected_target="Open workspace", matches_intent=True),
    ])

    graph = loop.run_autonomous_traversal(runtime, home)

    assert len(env.actions) == 1
    assert runtime.entry_ledger.get(entry_id).status.value == "verified"
    assert runtime.protocol_map.connections == [{
        "from": "Home", "via": "Browse library", "action": "CLICK",
        "to": "Details", "provenance": "observed",
    }]
    attempt = graph.action_edges[0]["attempts"][0]
    assert attempt["element_label"] == "Browse library"
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    conflicts = [
        item for item in trace["history"]
        if item.get("rejection", {}).get("code")
        == "settlement_target_conflict"
    ]
    assert conflicts == []


def test_verified_same_page_entry_requests_one_delta_region_survey(
    tmp_path,
) -> None:
    closed = {"screenshot": _png("navy")}
    menu_open = {"screenshot": _png("orange")}
    frame_id = loop.screenshot_frame_id(closed["screenshot"])
    runtime, env, agent = _runtime(
        tmp_path, closed, [], [menu_open], max_actions=0)
    runtime.protocol_map.observe(
        name="Home", summary="Home", identity="new", matched_page_name="",
        surface_kind="page", regions=(), screenshot=closed["screenshot"],
        commit_regions=False,
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Home", region_name="Main", frame_id=frame_id,
        observations=[{"target": "Application menu"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Home", closed["screenshot"])
    runtime.click_reviewer = lambda _request: {
        "decision": "approve",
        "observed_target": "Application menu",
        "point_matches_target": True,
        "target_matches_request": True,
        "risk": "safe",
        "reason": "The point is on the requested visible menu button.",
    }
    runtime.decision_agent.turns = iter([
        _turn(
            "Home", action="CALL_TOOL", identity="known",
            target="Application menu", tool_name="click", tool_arguments={
                "target": "Application menu", "entry_id": entry_id,
                "point_1000": [900, 80],
            }),
        _turn(
            "Home", action="NONE", identity="known", outcome="changed",
            corrected_target="Application menu", matches_intent=True,
            previous_reason="The application menu opened on the same page.",
        ),
        _turn(
            "Home", action="NONE", identity="known",
            page_update=loop.PageUpdate(
                page_name="Home",
                regions=[{
                    "name": "Application menu panel",
                    "summary": "Newly revealed menu commands.",
                    "coverage_complete": True,
                }],
            ),
        ),
        _turn(
            "Home", action="CALL_TOOL", identity="known",
            tool_name="finish_exploration", tool_arguments={
                "reason": "All visible work is covered.",
                "unreachable_evidence": [],
            },
        ),
    ])

    graph = loop.run_autonomous_traversal(runtime, closed)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 1
    assert runtime.pending_page_resurveys == {}
    assert runtime.entry_ledger.get(entry_id).status.value == "verified"
    assert loop._region_state(runtime, "Home").region(
        "Main")["coverage_complete"] is True
    assert loop._region_state(runtime, "Home").region(
        "Application menu panel")["coverage_complete"] is True
    assert agent.calls[2][2]["exploration_map"]["task"] == {
        "task_id": "survey:Home",
        "type": "survey_page",
        "page": "Home",
        "phase": "record_regions",
        "reason": "same_page_functional_surface_changed",
    }
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    assert any(
        item.get("kind") == "page_resurvey_requested"
        for item in trace["history"]
    )


def test_reviewed_exact_entry_no_effect_closes_the_probe_without_retry(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("white")}
    frame_id = loop.screenshot_frame_id(screen["screenshot"])
    runtime, env, _agent = _runtime(tmp_path, screen, [])
    runtime.protocol_map.observe(
        name="Recipe collection", summary="Recipes", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=screen["screenshot"], commit_regions=False,
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Recipe collection", region_name="Recipe list",
        frame_id=frame_id,
        observations=[{"target": "Garden bowl card"}],
    ).added[0]
    _complete_fixture_survey(runtime, "Recipe collection", screen["screenshot"])
    runtime.click_reviewer = lambda _request: {
        "decision": "approve",
        "observed_target": "Garden bowl card",
        "point_matches_target": True,
        "target_matches_request": True,
        "risk": "safe",
        "reason": "The point is on the exact requested card.",
    }
    runtime.decision_agent.turns = iter([
        _turn(
            "Recipe collection", action="CALL_TOOL", identity="known",
            target="Garden bowl card", tool_name="click", tool_arguments={
                "target": "Garden bowl card", "entry_id": entry_id,
                "point_1000": [500, 400],
            },
        ),
        _turn(
            "Recipe collection", action="NONE", identity="known",
            outcome="no_visible_change", corrected_target="Garden bowl card",
            matches_intent=False,
            previous_reason=(
                "The card is static recipe content rather than a functional "
                "control; the before and after screenshots show no response."
            ),
            failure_kind="not_interactive",
        ),
        _turn(
            "Recipe collection", action="CALL_TOOL", identity="known",
            tool_name="finish_exploration",
            tool_arguments={"unreachable_evidence": []},
        ),
    ])

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 1
    record = runtime.entry_ledger.get(entry_id)
    assert record.status.value == "unresolved"
    assert record.task_eligible is False
    assert record.last_result == (
        "The card is static recipe content rather than a functional control; "
        "the before and after screenshots show no response."
    )
    assert graph.graph.number_of_edges() == 0
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    probes = [
        item for item in trace["history"]
        if item.get("kind") == "entry_probe"
    ]
    assert len(probes) == 1
    assert probes[0]["outcome"] == "no_effect_observed"
    assert probes[0]["classification"] == "not_interactive"
    assert probes[0]["detail"] == record.last_result
    assert not any(
        item.get("rejection", {}).get("code")
        == "no_effect_classification_required"
        for item in trace["history"]
    )
    assert not any(
        item.get("kind") == "unreachable_evidence"
        and item.get("records")
        for item in trace["history"]
    )


def test_changed_foreground_does_not_terminalize_reviewed_entry(tmp_path) -> None:
    before = {"screenshot": _png("#ffffff")}
    after = {"screenshot": _png("#fffffe")}
    destination = {"screenshot": _png("#eeeeff")}
    frame_id = loop.screenshot_frame_id(before["screenshot"])
    runtime, env, _agent = _runtime(
        tmp_path, before, [], [after, destination])
    runtime.protocol_map.observe(
        name="Project workspace", summary="Workspace", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=before["screenshot"], commit_regions=False,
    )
    entry_id = runtime.entry_ledger.inspect_region(
        page_name="Project workspace", region_name="Page header",
        frame_id=frame_id,
        observations=[{"target": "Project view button"}],
    ).added[0]
    _complete_fixture_survey(
        runtime, "Project workspace", before["screenshot"])
    runtime.click_reviewer = lambda _request: {
        "decision": "approve",
        "observed_target": "Project view button",
        "point_matches_target": True,
        "target_matches_request": True,
        "risk": "safe",
        "reason": "The point is on the exact requested target.",
    }
    runtime.decision_agent.turns = iter([
        _turn(
            "Project workspace", action="CALL_TOOL", identity="known",
            target="Project view button", tool_name="click", tool_arguments={
                "target": "Project view button", "entry_id": entry_id,
                "point_1000": [870, 180],
            },
        ),
        _turn(
            "Project workspace", action="NONE", identity="known",
            outcome="no_visible_change", matches_intent=False,
            previous_reason=(
                "The foreground menu closed, but the requested control did not "
                "activate."
            ),
        ),
        _turn(
            "Project workspace", action="CALL_TOOL", identity="known",
            target="Project view button", tool_name="click", tool_arguments={
                "target": "Project view button", "entry_id": entry_id,
                "point_1000": [870, 180],
            },
        ),
        _turn(
            "Project workspace", action="NONE", identity="known",
            outcome="changed", matches_intent=True,
            previous_reason=(
                "The clean second click activated the requested project view."
            ),
        ),
    ])

    graph = loop.run_autonomous_traversal(runtime, before)

    assert graph.stop_reason == "all_remaining_work_suspended"
    assert len(env.actions) == 2
    record = runtime.entry_ledger.get(entry_id)
    assert record.status.value == "verified"
    assert record.task_eligible is False
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    assert not [
        item for item in trace["history"]
        if item.get("kind") == "entry_probe"
        and item.get("entry_id") == entry_id
    ]
    assert not any(
        item.get("rejection", {}).get("code")
        == "no_effect_classification_required"
        for item in trace["history"]
    )


def test_record_error_remains_exposed_after_use(
    tmp_path,
) -> None:
    screen = _png("yellow")
    runtime, _env, _agent = _runtime(tmp_path, {"screenshot": screen}, [])

    normal = {
        item["name"] for item in loop._dynamic_tool_catalog(runtime, screen)
    }
    assert "report_record_error" in normal
    assert "report_record_error" in {
        item["name"] for item in loop._dynamic_tool_catalog(runtime, screen)
    }


def test_route_to_is_not_a_public_tool(tmp_path) -> None:
    screen = _png("yellow")
    runtime, _env, _agent = _runtime(tmp_path, {"screenshot": screen}, [])

    names = {
        item["name"] for item in loop._dynamic_tool_catalog(
            runtime,
            screen,
        )
    }

    assert "route_to" not in names


def test_sequential_temporary_actions_share_one_restore_chain(tmp_path) -> None:
    stopped = {"screenshot": _png("yellow")}
    running = {"screenshot": _png("green")}
    paused = {"screenshot": _png("blue")}

    def assessed(turn, *, status, control, before, current):
        return replace(
            turn,
            previous=replace(
                turn.previous,
                temporary_state=loop.TemporaryStateReport(
                    status=status,
                    page_name="Stopwatch",
                    control=control,
                    before_value=before,
                    current_value=current,
                ),
            ),
        )

    runtime, env, _agent = _runtime(
        tmp_path,
        stopped,
        [],
        [running, paused, stopped],
    )
    runtime.protocol_map.observe(
        name="Stopwatch", summary="Stopwatch page", identity="new",
        matched_page_name="", surface_kind="page", regions=(),
        screenshot=stopped["screenshot"],
    )
    _complete_fixture_survey(runtime, "Stopwatch", stopped["screenshot"])
    runtime.decision_agent.turns = iter([
        _turn(
            "Stopwatch", action="CALL_TOOL", target="Start Button",
            identity="known",
            tool_name="click", tool_arguments={
                "frame_id": loop.screenshot_frame_id(stopped["screenshot"]),
                "target": "Start Button", "point_1000": [500, 760],
                "temporary_bbox_1000": None, "entry_id": "",
                "current_value": "Stopped",
                "expected_new_value": "Running",
                "restore_required": True,
            }),
        assessed(
            _turn(
                "Stopwatch", action="NONE",
                identity="known", outcome="changed",
                corrected_target="Start Button",
            ),
            status="still_changed", control="Stopwatch Timer",
            before="Stopped (00:00)", current="Running (02:02)",
        ),
        _turn(
            "Stopwatch", action="CALL_TOOL", target="Pause Button",
            identity="known", tool_name="click",
            tool_arguments={
                "frame_id": loop.screenshot_frame_id(
                    running["screenshot"]),
                "target": "Pause Button", "point_1000": [500, 780],
                "temporary_bbox_1000": None, "entry_id": "",
                "current_value": "Running",
                "expected_new_value": "Paused",
                "restore_required": True,
            }),
        assessed(
            _turn(
                "Stopwatch", action="CALL_TOOL", target="Reset Button",
                identity="known", outcome="changed",
                corrected_target="Pause Button", tool_name="click",
                tool_arguments={
                    "frame_id": loop.screenshot_frame_id(
                        paused["screenshot"]),
                    "target": "Reset Button", "point_1000": [215, 765],
                    "temporary_bbox_1000": None, "entry_id": "",
                    "current_value": "Paused (20:81)",
                    "expected_new_value": "Stopped (00:00)",
                    "restore_required": True,
                }),
            status="still_changed", control="Stopwatch Running State",
            before="Running", current="Paused (20:81)",
        ),
        assessed(
            _turn(
                "Stopwatch", action="NONE", identity="known",
                outcome="changed", corrected_target="Reset Button",
            ),
            status="restored", control="Stopwatch Timer State",
            before="Paused (20:81)", current="Stopped (00:00)",
        ),
        _turn(
            "Stopwatch", action="CALL_TOOL", identity="known",
            tool_name="finish_exploration", tool_arguments={
                "reason": "The stopwatch was restored.",
                "unreachable_evidence": [],
            }),
    ])

    graph = loop.run_autonomous_traversal(runtime, stopped)

    assert graph.stop_reason == "model_finished"
    assert len(env.actions) == 3
    assert list(runtime.temporary_states.values()) == [{
        "page_name": "Stopwatch",
        "control": "Start Button",
        "before": "Stopped",
        "current": "Stopped (00:00)",
        "status": "restored",
    }]


def test_nested_restore_claim_cannot_close_the_original_state_chain(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("navy")}
    runtime, _env, _agent = _runtime(tmp_path, screen, [])
    state_key = "bedtime mode::activation mode"
    runtime.temporary_states[state_key] = {
        "page_name": "Bedtime mode",
        "control": "Activation mode",
        "before": "Based on schedule",
        "current": "Off",
        "status": "needs_restore",
    }
    history = []

    loop._apply_temporary_state_report(
        runtime,
        loop.TemporaryStateReport(
            status="restored",
            page_name="Bedtime mode",
            control="While charging at bedtime Radio Button",
            before_value="Off",
            current_value="While charging at bedtime",
        ),
        history,
        preferred_state_key=state_key,
    )

    assert runtime.temporary_states[state_key] == {
        "page_name": "Bedtime mode",
        "control": "Activation mode",
        "before": "Based on schedule",
        "current": "While charging at bedtime",
        "status": "needs_restore",
    }
    assert history[-1]["outcome"] == "restore_did_not_reach_original_value"


def test_new_page_identity_commits_only_after_accept(tmp_path) -> None:
    screen = {"screenshot": _png("white")}
    runtime = None

    def resolver(_request):
        assert runtime is not None
        assert runtime.protocol_map.pages == {}
        assert runtime.graph.graph.number_of_nodes() == 0
        return {
            "status": "new",
            "page_name": "Home",
            "surface_kind": "page",
            "summary": "Primary navigation is visible.",
            "supporting_evidence": ["no registered candidate has this layout"],
            "conflicting_evidence": [],
            "checked_candidates": [],
            "reason": "This is the first distinct application page.",
        }

    runtime, env, agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Proposed Home", action="CALL_TOOL", target="page identity",
                tool_name="page_identity",
                tool_arguments=_identity_arguments("Home"),
            ),
            _turn(
                "Home", action="FINISH",
                tool_review={
                    "decision": "accept",
                    "reason": "The proposal matches the current screenshot.",
                    "correction": "",
                },
            ),
            _turn("Home", action="FINISH", identity="known"),
        ],
        identity_resolver=resolver,
    )

    graph = loop.run_autonomous_traversal(runtime, screen)

    assert env.actions == []
    assert graph.graph.number_of_nodes() == 1
    assert list(runtime.protocol_map.pages) == ["Home"]
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    tool = next(item for item in trace["history"] if item["kind"] == "tool")
    review = next(
        item for item in trace["history"] if item["kind"] == "tool_review")
    assert tool["tool_result"]["pending_review"] is True
    assert review["outcome"] == "accepted"


def test_rejected_identity_is_not_committed_and_correction_reaches_retry(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("gray")}
    requests = []

    def resolver(request):
        requests.append(request)
        name = "Wrong Home" if len(requests) == 1 else "Settings"
        return {
            "status": "new", "page_name": name, "surface_kind": "page",
            "summary": f"Visible {name}", "supporting_evidence": [],
            "conflicting_evidence": [], "checked_candidates": [],
            "reason": "No known candidate matched.",
        }

    runtime, _env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Unknown", action="CALL_TOOL", target="page identity",
                tool_name="page_identity",
                tool_arguments=_identity_arguments("Wrong Home"),
            ),
            _turn(
                "Settings", action="WAIT", target="identity correction",
                tool_review={
                    "decision": "reject",
                    "reason": "The proposal described the background.",
                    "correction": "Judge the foreground Settings dialog.",
                },
            ),
            _turn(
                "Settings", action="CALL_TOOL", target="retry identity",
                tool_name="page_identity",
                tool_arguments=_identity_arguments("Settings"),
            ),
            _turn(
                "Settings", action="FINISH",
                tool_review={
                    "decision": "accept",
                    "reason": "The corrected foreground identity is right.",
                    "correction": "",
                },
            ),
            _turn("Settings", action="FINISH", identity="known"),
        ],
        identity_resolver=resolver,
    )

    loop.run_autonomous_traversal(runtime, screen)

    assert "Wrong Home" not in runtime.protocol_map.pages
    assert list(runtime.protocol_map.pages) == ["Settings"]
    assert requests[1]["previous_tool_feedback"] == {
        "decision": "reject",
        "reason": "The proposal described the background.",
        "correction": "Judge the foreground Settings dialog.",
    }


def test_uncertain_review_keeps_identity_pending_until_later_accept(
    tmp_path,
) -> None:
    screen = {"screenshot": _png("blue")}
    resolver_calls = []

    def resolver(request):
        resolver_calls.append(request)
        return {
            "status": "new", "page_name": "Details",
            "surface_kind": "dialog", "summary": "A detail dialog is visible.",
            "supporting_evidence": [], "conflicting_evidence": [],
            "checked_candidates": [], "reason": "No candidate matched.",
        }

    runtime, _env, _agent = _runtime(
        tmp_path,
        screen,
        [
            _turn(
                "Details", action="CALL_TOOL", target="page identity",
                tool_name="page_identity",
                tool_arguments=_identity_arguments("Details"),
            ),
            _turn(
                "Details", action="CALL_TOOL", target="premature retry",
                tool_name="page_identity",
                tool_arguments=_identity_arguments("Details"),
                tool_review={
                    "decision": "uncertain",
                    "reason": "I need another comparison before accepting.",
                    "correction": "",
                },
            ),
            _turn(
                "Details", action="FINISH",
                tool_review={
                    "decision": "accept",
                    "reason": "The additional map check found no conflict.",
                    "correction": "",
                },
            ),
            _turn("Details", action="FINISH", identity="known"),
        ],
        identity_resolver=resolver,
    )

    loop.run_autonomous_traversal(runtime, screen)

    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    outcomes = [item["outcome"] for item in trace["history"]
                if item["kind"] == "tool_review"]
    assert outcomes[:2] == ["unresolved", "accepted"]
    assert len(resolver_calls) == 2
    assert not any(item.get("detail") == "tool is not exposed in the current turn"
                   for item in trace["history"])
    assert list(runtime.protocol_map.pages) == ["Details"]


def test_pending_identity_can_be_reviewed_after_passive_frame_change(
    tmp_path,
) -> None:
    first = {"screenshot": _png("red")}
    changed = {"screenshot": _png("green")}

    class _ChangingEnv(_Env):
        def __init__(self):
            super().__init__(first)
            self.reads = 0

        def _get_obs(self):
            self.reads += 1
            if self.reads == 1:
                self.current = changed
            return self.current

    def resolver(_request):
        return {
            "status": "new", "page_name": "Transient",
            "surface_kind": "dialog", "summary": "A transient dialog.",
            "supporting_evidence": [], "conflicting_evidence": [],
            "checked_candidates": [], "reason": "No candidate matched.",
        }

    agent = _Agent([
        _turn(
            "Transient", action="CALL_TOOL", target="page identity",
            tool_name="page_identity",
            tool_arguments=_identity_arguments("Transient"),
        ),
        _turn(
            "Transient", action="FINISH",
            tool_review={
                "decision": "accept",
                "reason": "Only dynamic pixels changed; the surface is the same.",
                "correction": "",
            },
        ),
    ])
    runtime = loop.AutonomousTraversalRuntime(
        env=_ChangingEnv(), decision_agent=agent, app_name="fixture",
        output_root=str(tmp_path), max_states=20, max_actions=6,
        identity_resolver=resolver,
    )

    loop.run_autonomous_traversal(runtime, first)

    assert "Transient" in runtime.protocol_map.pages
    trace = json.loads(
        (Path(tmp_path) / "autonomous_trace.json").read_text(encoding="utf-8"))
    assert not any(item.get("outcome") == "stale_screenshot"
                   for item in trace["history"])
    assert any(item.get("outcome") == "accepted"
               for item in trace["history"])
