"""Offline collector-to-SFT regressions using real manifests, images and tool contracts."""
import json
import re
import sys
from pathlib import Path
from unittest.mock import Mock

import jsonschema
import pytest
from PIL import Image

from regrow.runtime.qwen_actions import argument_schema
from regrow_v2.__main__ import main
from regrow_v2.adapter import AndroidAdapter, DesktopAdapter
from regrow_v2.collect import _PROMPT, _load_collection_graph, _parse_step, _select_verification_frames, _step_schema, run_collection
from regrow_v2.consolidate import _JsonModel
from regrow_v2.export_qwen3vl import convert_trajectory, export_qwen3vl
from regrow_v2.generate import _check_params, extract_env_summary, generate_tasks, parse_structures_spec
from regrow_v2.loop import TraversalLoop
from regrow_v2.store import GraphStore


@pytest.fixture
def task_graph(tmp_path):
    graph = {
        "app": "Clock",
        "regions": {"alarms": {"name": "Alarms", "controls": [], "transitions": []}},
        "controls": {},
        "functions": {
            "f0001": {"name": "Edit alarm", "parameters": {
                "状态": {"可选状态": ["开启", "关闭"], "当前状态": "开"},
                "days": ["Mon", "Wed", "Fri"],
            }},
            "f0002": {"name": "Create alarm", "parameters": {"状态": ["启用", "停用"]}},
            "f0003": {"name": "View alarm schedule"},
            "f0004": {"name": "Search alarms"},
        },
    }
    for fn in graph["functions"].values():
        fn["entry_region"] = "alarms"
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    return path, graph


def test_check_params_accepts_nested_enums_and_validates_groups_in_their_own_function(task_graph):
    _, graph = task_graph
    functions = [dict(fn, id=fid) for fid, fn in graph["functions"].items()]
    _check_params({"状态": ["开启", "关闭"]}, functions[:1], strict_names=True)
    _check_params({"f0001": {"状态": "关闭"}, "f0002": {"状态": "启用"}},
                  functions, strict_names=True)
    with pytest.raises(ValueError, match="unsupported enum value"):
        _check_params({"f0001": {"状态": "开启"}, "f0002": {"状态": "关闭"}}, functions)
    with pytest.raises(ValueError, match="unknown parameter"):
        _check_params({"f0002": {"days": "Mon"}}, functions, strict_names=True)


@pytest.mark.parametrize(("parameters", "key"), [
    ({"可填写字段": ["任务名称", "优先级"], "状态": ["开启", "关闭"]}, "任务名称"),
    ({}, "title"),
])
def test_strict_params_accept_free_fields_without_using_unrelated_domains(parameters, key):
    functions = [{"parameters": parameters}, {"parameters": {"priority": ["高", "低"]}}]
    _check_params({key: "Review roadmap"}, functions, strict_names=True)
    with pytest.raises(ValueError, match="free text must be ASCII"):
        _check_params({key: "高"}, functions, strict_names=True)
    with pytest.raises(ValueError, match="expected a flat parameter value"):
        _check_params({key: {"text": "Review roadmap"}}, functions, strict_names=True)
    with pytest.raises(ValueError, match="unknown parameter"):
        _check_params({key: "Review roadmap"}, functions[1:], strict_names=True)


def generation_item(structure, functions, **fields):
    return {
        "instruction": "Update the named alarm or create an alternative if needed.",
        "structure": structure,
        "coupling_reason": "The existing alarm determines whether to edit or create.",
        "difficulty": "multi",
        "functions": functions,
        "target_regions": ["alarms"],
        "expected_params": {},
        "expected_answer": "",
        **fields,
    }


@pytest.mark.parametrize(("lang", "language_rule"), [
    (None, "指令统一使用自然英文编写"),
    ("en", "指令统一使用自然英文编写"),
    ("zh", "指令统一使用自然中文编写"),
    ("mixed", "批次内自然混合英文指令与中文指令"),
])
def test_small_graph_generates_directly_with_requested_language(task_graph, tmp_path, lang, language_rule):
    graph_path, graph = task_graph
    graph["regions"].update(editor={"name": "Editor"}, unused={"name": "Unused"})
    graph["functions"]["f0002"]["involved_regions"] = ["editor"]
    graph_path.write_text(json.dumps(graph), encoding="utf-8")
    output = tmp_path / "tasks.json"
    item = generation_item("single", ["f0002"], expected_branch="", difficulty="single")
    model = Mock(return_value={"tasks": [item]})

    kwargs = {} if lang is None else {"lang": lang}
    result = generate_tasks(graph_path, output, model, count=1, mode="wave1", **kwargs)

    model.assert_called_once()
    request = model.call_args.args[0]
    jsonschema.validate(model.return_value, request["schema"])
    context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
    assert request["step"] == "generate"
    assert "只使用给定的 functions 和 regions。" in request["system_prompt"]
    assert language_rule in request["system_prompt"]
    assert context["lang"] == (lang or "en")
    assert "planned_scenarios" not in context
    assert [fn["id"] for fn in context["functions"]] == list(graph["functions"])
    assert context["regions"] == {"alarms": "Alarms", "editor": "Editor"}
    assert json.loads(output.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize(("functions", "difficulty"), [
    (["f0003"], "single"),
    (["f0003", "f0003"], "single"),
    (["f0004", "f0003"], "multi"),
])
def test_wave2_saves_query_expected_answer(task_graph, tmp_path, functions, difficulty):
    graph_path, _ = task_graph
    output = tmp_path / "tasks.json"
    env_summary = [{"outcome": "Standup is scheduled on Monday."}]
    item = generation_item("query", functions, expected_branch="", expected_answer="Monday",
                           instruction="What day is the Standup alarm scheduled for?")

    def model(request):
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["env_summary"] == env_summary
        reply = {"tasks": [item]}
        jsonschema.validate(reply, request["schema"])
        return reply

    result = generate_tasks(graph_path, output, model, count=1, mode="wave2", env_summary=env_summary)
    task, = result["tasks"]
    assert (task["structure"], task["difficulty"], task["expected_answer"]) == ("query", difficulty, "Monday")
    assert task["functions"] == list(dict.fromkeys(functions))
    assert "expected_branch" not in task
    assert json.loads(output.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize(("structure", "answer_fields", "error"), [
    ("query", {}, "query requires a non-empty expected_answer"),
    ("query", {"expected_answer": "  "}, "query requires a non-empty expected_answer"),
    ("single", {"expected_answer": "Monday"}, "single requires an empty expected_answer"),
])
def test_wave2_rejects_invalid_expected_answer(task_graph, tmp_path, structure, answer_fields, error):
    graph_path, _ = task_graph
    output = tmp_path / "tasks.json"
    item = generation_item(structure, ["f0001"], expected_branch="")
    del item["expected_answer"]
    item.update(answer_fields)
    with pytest.raises(ValueError, match=error):
        generate_tasks(graph_path, output, lambda _: {"tasks": [item]}, count=1, mode="wave2")
    assert not output.exists()


@pytest.mark.parametrize(("structure", "functions", "branch_fields", "error"), [
    ("single", ["f0001", "f0002"], {"expected_branch": ""}, "single requires 1 to 1 known functions"),
    ("sequential", ["f0001"], {"expected_branch": ""}, "sequential requires 2 to 4 known functions"),
    ("conditional", ["f0001"], {"expected_branch": "then"}, "conditional requires 2 to 4 known functions"),
    ("conditional", ["f0001", "f0002"], {}, "conditional requires expected_branch"),
    ("conjunctive", ["f0001", "f0002"], {"expected_branch": "else"}, "requires an empty expected_branch"),
])
def test_generation_rejects_invalid_structure_contract(task_graph, tmp_path, structure, functions,
                                                       branch_fields, error):
    graph_path, _ = task_graph
    item = generation_item(structure, functions, **branch_fields)
    output = tmp_path / "tasks.json"
    with pytest.raises(ValueError, match=error):
        generate_tasks(graph_path, output, lambda _: {"tasks": [item]}, count=1)
    assert not output.exists()


def test_wave2_saves_two_then_branches_on_first_reply(task_graph, tmp_path):
    graph_path, _ = task_graph
    functions = ["f0001", "f0002"]
    reply = {"tasks": [generation_item("conditional", functions, expected_branch="then", instruction=instruction)
                       for instruction in ("If Standup exists, enable it. Otherwise create Standup.",
                                           "If Tea Timer exists, disable it. Otherwise create Tea Timer.")]}
    model = Mock(return_value=reply)
    output = tmp_path / "tasks.json"
    result = generate_tasks(graph_path, output, model, count=2, mode="wave2")
    model.assert_called_once()
    request = model.call_args.args[0]
    jsonschema.validate(reply, request["schema"])
    assert "成对覆盖" not in request["system_prompt"]
    assert [task["expected_branch"] for task in result["tasks"]] == ["then", "then"]
    assert json.loads(output.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("mode", ["wave1", "mixed"])
def test_generation_preserves_two_operations_using_the_same_function(task_graph, tmp_path, mode):
    graph_path, _ = task_graph
    functions = ["f0002", "f0002"]
    item = generation_item("conjunctive", functions, expected_branch="",
                           instruction="Create alarms named Standup and Morning Run.",
                           coupling_reason="Set up both alarms for the morning routine.",
                           expected_params={"names": ["Standup", "Morning Run"]})
    model = Mock(return_value={"tasks": [item]})
    output = tmp_path / "tasks.json"
    result = generate_tasks(graph_path, output, model, count=1, mode=mode)
    model.assert_called_once()
    jsonschema.validate(model.return_value, model.call_args.args[0]["schema"])
    task, = result["tasks"]
    assert task["functions"] == functions
    assert task["difficulty"] == "multi"
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_extract_env_summary_preserves_operation_parameters_and_legacy_defaults(tmp_path):
    current, data = manifest(tmp_path / "current")
    data["task"].update(id="g0001", functions=["f0001"], expected_params={"f0001": {"状态": "开启"}})
    data.update(reason="  The named alarm is enabled.  ", answer="  Monday  ")
    data["steps"][-1]["think"] = "I will check the alarm."
    current.write_text(json.dumps(data), encoding="utf-8")
    fallback, data = manifest(tmp_path / "fallback")
    data.update(reason="  ", answer="  ")
    data["steps"][-1]["think"] = "The alarm list is visible."
    fallback.write_text(json.dumps(data), encoding="utf-8")
    manifest(tmp_path / "legacy")
    failed, data = manifest(tmp_path / "failed")
    failed.write_text(json.dumps({**data, "status": "failed"}), encoding="utf-8")

    assert extract_env_summary([current, tmp_path]) == [
        {"task_id": "g0001", "instruction": "Save the change", "outcome": "The named alarm is enabled.",
         "functions": ["f0001"], "expected_params": {"f0001": {"状态": "开启"}}, "answer": "Monday"},
        {"task_id": "", "instruction": "Save the change", "outcome": "The alarm list is visible.",
         "functions": [], "expected_params": {}},
        {"task_id": "", "instruction": "Save the change", "outcome": "",
         "functions": [], "expected_params": {}},
    ]


def test_collector_preserves_grouped_parameters_and_keeps_branch_out_of_model_requests(task_graph, tmp_path):
    graph_path, _ = task_graph
    groups = {"f0001": {"状态": "关闭", "days": ["Mon", "Wed", "Fri"]}, "f0002": {"状态": "启用"}}
    task = generation_item("conditional", ["f0001", "f0002"], expected_branch="else", expected_params=groups)
    requests = []

    def model(request):
        requests.append(request)
        if request["stage"] == "collect_plan":
            return {"visible_regions": ["alarms"], "goals": [
                {"id": "g1", "target_region": "alarms", "goal": "Update the alarms", "done_signal": "Saved"}]}
        if request["stage"] == "collect":
            return {"status": "done", "active_goal": "g1", "visible_regions": ["alarms"],
                    "prev_step_effective": True, "reason": "Saved", "think": "The alarms are saved."}
        assert request["stage"] == "collect_verify"
        return {"verified": True, "reason": "Saved"}

    def screenshot(path):
        Image.new("L", (20, 20)).save(path)

    result = run_collection(graph_path, task, tmp_path / "run", platform="desktop", call_model=model,
                            screenshot_fn=screenshot, execute_action_fn=lambda _: pytest.fail("Unexpected action"),
                            verify_outcome=True)
    assert result["status"] == "done"
    assert result["max_steps"] == 35
    assert result["task"]["expected_branch"] == "else"
    assert [request["stage"] for request in requests] == ["collect_plan", "collect", "collect_verify"]
    for request in requests:
        assert "expected_branch" not in json.dumps(request)
        observation, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert observation["expected_params"] == groups


def manifest(directory, platform="desktop", actions=()):
    directory.mkdir(exist_ok=True)
    Image.new("RGB", (120, 160)).save(directory / "screen.png")
    path = directory / "trajectory.json"
    steps = [{"before": "screen.png", "action": action, "receipt": {"exit_code": 0}}
             for action in actions]
    steps.append({"before": "screen.png", "status": "done"})
    data = {"task": {"instruction": "Save the change"}, "platform": platform, "status": "done",
            "verification": {"verified": True}, "steps": steps}
    path.write_text(json.dumps(data))
    return path, data


def test_collector_keeps_expected_answer_private_and_verifies_observed_answer(task_graph, tmp_path):
    graph_path, _ = task_graph
    task = generation_item("query", ["f0003"], instruction="When is the Standup alarm?",
                           expected_answer="Monday", expected_branch="private-branch")
    requests = []

    def model(request):
        requests.append(request)
        observation, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        stage = request["stage"]
        assert "expected_branch" not in json.dumps(request)
        if stage in ("collect_plan", "collect"):
            assert "expected_answer" not in json.dumps(request)
            assert "Monday" not in json.dumps(request)
        if stage == "collect_plan":
            return {"visible_regions": ["alarms"], "goals": [
                {"id": "g1", "target_region": "alarms", "goal": "Read the alarm",
                 "done_signal": "The alarm schedule is visible"}]}
        if stage == "collect":
            assert request["schema"]["properties"]["answer"]["type"] == "string"
            return {"status": "done", "active_goal": "g1", "visible_regions": ["alarms"],
                    "prev_step_effective": True, "reason": "The schedule is visible",
                    "think": "I can read the alarm schedule.",
                    "answer": "On Monday."}
        assert stage == "collect_verify"
        assert observation["expected_answer"] == "Monday"
        assert observation["agent_answer"] == "On Monday."
        assert request["screenshots"] == [str(tmp_path / "run" / "frames" / "step_0001_before.png")]
        return {"verified": True, "reason": "The screen supports the answer"}

    result = run_collection(
        graph_path, task, tmp_path / "run", platform="desktop", call_model=model,
        screenshot_fn=lambda path: Image.new("L", (20, 20)).save(path),
        execute_action_fn=lambda _: pytest.fail("Unexpected action"), verify_outcome=True,
    )
    assert [request["stage"] for request in requests] == ["collect_plan", "collect", "collect_verify"]
    assert result["status"] == "done"
    assert result["verification"]["verified"] is True
    assert result["steps"][-1]["answer"] == result["answer"] == "On Monday."
    assert json.loads((tmp_path / "run" / "trajectory.json").read_text(encoding="utf-8")) == result


@pytest.mark.parametrize(("platform", "tool"), [("android", "mobile_use"), ("desktop", "computer_use")])
def test_export_uses_answer_action_for_completed_queries(tmp_path, platform, tool):
    path, data = manifest(tmp_path, platform)
    data["task"] = {"instruction": "When is the Standup alarm?", "structure": "query",
                    "expected_answer": "Monday"}
    data["steps"][-1]["answer"] = " On Monday. "
    path.write_text(json.dumps(data), encoding="utf-8")
    output = tmp_path / "sft.jsonl"
    assert export_qwen3vl([path], output)["samples_written"] == 1
    sample = json.loads(output.read_text(encoding="utf-8"))
    assert "respond with action answer" in sample["messages"][0]["content"]
    assistant = sample["messages"][-1]["content"]
    payload, = re.findall(r"<tool_call>\n(.*?)\n</tool_call>", assistant)
    call = json.loads(payload)
    assert call == {"name": tool, "arguments": {"action": "answer", "text": "On Monday."}}
    jsonschema.validate(call["arguments"], argument_schema(platform, outcomes=True))


def test_collector_uses_reported_visibility_and_passes_failure_to_next_step(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    graph = {"functions": {}, "controls": {"open": {"name": "Open"}},
             "regions": {"home": {"name": "Home", "controls": ["open"], "transitions": [
                 {"from_control": "open", "action": "left_click", "to_region": "dialog"}]},
                         "dialog": {"name": "Dialog", "controls": [], "transitions": []}}}
    graph_path = Path("graph.json")
    graph_path.write_text(json.dumps(graph))
    observations = []
    replies = iter([("continue", ["home"]), ("continue", []), ("done", [])])

    def model(request):
        if request["stage"] == "collect_plan":
            return {"visible_regions": ["home"], "goals": [
                {"id": "g1", "target_region": "home", "goal": "Save", "done_signal": "Saved"}]}
        if request["stage"] == "collect_verify":
            assert all(Path(frame).is_file() for frame in request["screenshots"])
            return {"verified": True, "reason": "Saved"}
        observations.append(json.JSONDecoder().raw_decode(request["user_prompt"])[0])
        status, visible = next(replies)
        return {"status": status, "visible_regions": visible, "active_goal": "g1",
                "prev_step_effective": True, "reason": "Save the change",
                "think": "The change can be saved here.", "target": "Open",
                "action": {"action": "click", "coordinate": [5, 5]} if status == "continue" else {}}

    def screenshot(path):
        Image.new("L", (20, 20), 255 if "after" in path.name else 0).save(path)

    receipts = iter([{"exit_code": 0}, {"exit_code": 7, "error": "tap rejected"}])
    result = run_collection(graph_path, {"instruction": "Save"}, Path("run"), platform="android",
                            call_model=model, screenshot_fn=screenshot, execute_action_fn=lambda _: next(receipts),
                            max_steps=3, verify_outcome=True)
    assert result["steps_executed"] == 1
    assert result["status"] == "done" and result["verification"]["verified"] is True
    assert observations[1]["visible_regions"] == ["home"]
    assert [region["id"] for region in observations[1]["region_details"]] == ["home"]
    assert observations[2]["visible_regions"] == []
    assert observations[2]["navigation"] == "no_known_path"
    last = observations[2]["last_steps"][-1]
    assert (last["status"], last["exit_code"], last["error"]) == ("failed", 7, "tap rejected")
    assert last["effective"] is False
    assert result["steps"][0]["effective"] is True
    assert result["steps"][1]["status"] == "failed" and result["steps"][1]["effective"] is False
    path = Path("run/trajectory.json").resolve()
    assert json.loads(path.read_text())["platform"] == "android"
    assert (path.parent / result["steps"][0]["before"]).is_file()
    assert convert_trajectory(path)[0] == []


@pytest.mark.parametrize(("last_reply", "expected_status"), [("continue", "stalled"), ("done", "done")])
def test_collector_records_model_ineffectiveness_before_dispatch(task_graph, tmp_path, last_reply, expected_status):
    graph_path, _ = task_graph
    observations = []

    def model(request):
        if request["stage"] == "collect_plan":
            return {"visible_regions": ["alarms"], "goals": [
                {"id": "g1", "target_region": "alarms", "goal": "Save alarm", "done_signal": "Saved"}]}
        assert request["stage"] == "collect"
        assert request["schema"]["properties"]["prev_step_effective"] == {"type": "boolean"}
        observations.append(json.JSONDecoder().raw_decode(request["user_prompt"])[0])
        step = len(observations)
        assert len(request["screenshots"]) == (1 if step == 1 else 2)
        status = last_reply if step == 5 else "continue"
        return {"status": status, "prev_step_effective": step == 1,
                "visible_regions": ["alarms"], "active_goal": "g1", "reason": "The alarm list is visible.",
                "think": "The alarm list is visible.",
                "action": {"action": "left_click", "coordinate": [5, 5]} if status == "continue" else {}}

    def screenshot(path):
        Image.new("L", (20, 20)).save(path)

    execute = Mock(return_value={"exit_code": 0})
    result = run_collection(graph_path, {"instruction": "Save an alarm"}, tmp_path / "run", platform="desktop",
                            call_model=model, screenshot_fn=screenshot, execute_action_fn=execute,
                            max_steps=6, max_consecutive_noops=4)
    assert result["status"] == result["steps"][-1]["status"] == expected_status
    assert len(observations) == len(result["steps"]) == 5
    assert result["steps_executed"] == execute.call_count == 4
    assert "action" not in result["steps"][-1]
    assert [step["effective"] for step in result["steps"][:-1]] == [False] * 4
    assert observations[2]["last_steps"][0]["effective"] is False
    assert [step["effective"] for step in observations[-1]["last_steps"]] == [False, False, False, None]
    if expected_status == "stalled":
        assert result["reason"] == "Stalled for 4 consecutive ineffective steps"
    saved = json.loads((tmp_path / "run" / "trajectory.json").read_text())
    assert saved == result


@pytest.mark.parametrize("think", [None, "", " \t", "r0001", "c0001", "f0001", "g1", "图1", "前后画面",
                                  "prev_step_effective", "navigation", "检查点"])
def test_collector_retries_invalid_think(think):
    reply = {"status": "done", "visible_regions": [], "active_goal": "g1", "reason": "前后画面已核对",
             "prev_step_effective": True, "think": "The change is saved."}
    invalid = {**reply, "think": think}
    error = "think 必须非空且不得包含图1/图2、前后对比、检查点或内部编号"
    with pytest.raises(ValueError, match=error):
        _parse_step(invalid, "desktop")
    call_model = Mock(side_effect=[invalid, reply])
    model = _JsonModel(call_model)
    assert model.ask("collect", _PROMPT, {}, _step_schema("desktop"),
                     validate=lambda data: _parse_step(data, "desktop")) == {
        **reply, "answer": "",
    }
    assert model.calls_used == 2
    assert f"上次回复错误：{error}" in call_model.call_args.args[0]["user_prompt"]


@pytest.mark.parametrize("value", [None, 0, 1, "false"])
def test_collector_requires_boolean_prev_step_effective(value):
    reply = {"status": "done", "visible_regions": [], "active_goal": "g1", "reason": "",
             "think": "The change is saved."}
    if value is not None:
        reply["prev_step_effective"] = value
    with pytest.raises(ValueError, match="prev_step_effective 必须是布尔值"):
        _parse_step(reply, "desktop")


def test_export_prunes_only_model_confirmed_ineffective_steps(tmp_path, monkeypatch, capsys):
    actions = [{"action": "left_click", "coordinate": [point, 30]} for point in (10, 20, 30, 40)]
    path, data = manifest(tmp_path, actions=actions)
    for step in data["steps"][:-1]:
        step["effect"] = {"local_changed": False, "screen_change_pct": 0}
    data["steps"][0]["effective"] = True
    data["steps"][2]["effective"] = None
    data["steps"][3]["effective"] = False
    data["steps"][-1]["effective"] = False
    path.write_text(json.dumps(data))
    out = tmp_path / "default.jsonl"

    stats = export_qwen3vl([path], out, coord_mode="pixel")
    assert (stats["trajectories_exported"], stats["noop_steps_pruned"]) == (1, 1)
    sample = json.loads(out.read_text())
    assert sample["meta"]["steps"] == 4
    assert [f'"coordinate": [{point}, 30]' in turn["content"]
            for point, turn in zip((10, 20, 30), sample["messages"][2:-1:2])] == [True] * 3
    assert '"status": "success"' in sample["messages"][-1]["content"]

    out = tmp_path / "keep.jsonl"
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "export-qwen3vl", str(path), "--out", str(out),
                                      "--coord-mode", "pixel", "--keep-noop-steps"])
    main()
    assert json.loads(capsys.readouterr().out)["noop_steps_pruned"] == 0
    kept, pruned = convert_trajectory(path, coord_mode="pixel", drop_noop_steps=False)
    assert pruned == 0 and kept == [json.loads(out.read_text())]
    assert kept[0]["meta"]["steps"] == 5
    assert '"coordinate": [40, 30]' in kept[0]["messages"][-3]["content"]


@pytest.mark.parametrize("think", [None, " \t", "图1：点击保存。", "打开 r0001 后保存。"])
def test_export_with_think_rejects_entire_trajectory_if_a_kept_step_is_invalid(tmp_path, think):
    action = {"action": "left_click", "coordinate": [20, 30], "target": "Save"}
    path, data = manifest(tmp_path, actions=[action, action])
    clean = "保存按钮可见。  点击保存。"
    step, ineffective, done = data["steps"]
    step.update(think=f" {clean} ", reason="前后画面已核对")
    ineffective.update(effective=False, think="图1：点击了空白。")
    done.update(think="修改已保存。", reason="The change is saved.")
    path.write_text(json.dumps(data))
    clean_out = tmp_path / "clean.jsonl"
    stats = export_qwen3vl([path], clean_out, with_think=True)
    assert (stats["samples_written"], stats["noop_steps_pruned"]) == (1, 1)
    sample = json.loads(clean_out.read_text())
    assert sample["messages"][2]["content"].startswith(f"<think>\n{clean}\n</think>\n")
    assert sample["messages"][-1]["content"].startswith("<think>\n修改已保存。\n</think>\n")
    assert convert_trajectory(path, with_think=True, drop_noop_steps=False) == ([], 0)

    if think is None:
        del done["think"]
    else:
        done["think"] = think
    path.write_text(json.dumps(data))
    rejected_out = tmp_path / "rejected.jsonl"
    stats = export_qwen3vl([path], rejected_out, with_think=True)
    assert (stats["trajectories_skipped"], stats["samples_written"]) == (1, 0)
    assert not rejected_out.exists()
    assert convert_trajectory(path, with_think=True) == ([], 0)
    assert convert_trajectory(path)[0]


@pytest.mark.parametrize("fault", ["failed_receipt", "missing_receipt", "missing_image", "corrupt_after", "bad_coordinate",
                                   "no_done", "failed_trajectory", "unknown_platform"])
def test_whole_trajectory_rejected_before_pruning(tmp_path, fault):
    action = {"action": "left_click", "coordinate": [20, 30]}
    path, data = manifest(tmp_path, actions=[action, action])
    step = data["steps"][1]
    step["effective"] = False
    if fault == "failed_receipt":
        step["receipt"]["exit_code"] = 1
    elif fault == "missing_receipt":
        del step["receipt"]
    elif fault == "missing_image":
        step["before"] = "missing.png"
    elif fault == "corrupt_after":
        step["after"] = "bad.png"
        (tmp_path / "bad.png").write_bytes(b"bad")
    elif fault == "bad_coordinate":
        step["action"] = {**action, "coordinate": [120, 30]}
    elif fault == "no_done":
        data["steps"].pop()
    elif fault == "failed_trajectory":
        data["status"] = "failed"
    else:
        del data["platform"]
    path.write_text(json.dumps(data))
    output = tmp_path / "existing.jsonl"
    output.write_bytes(b"prior data\n")
    assert convert_trajectory(path, sample_format="step")[0] == []
    stats = export_qwen3vl([tmp_path], output, allow_unverified=True)
    assert (stats["trajectories_skipped"], stats["samples_written"]) == (1, 0)
    assert output.read_bytes() == b"prior data\n"


@pytest.mark.parametrize("verification", [None, {"verified": False}, {"verified": 1}])
def test_unverified_requires_explicit_debug_flag(tmp_path, monkeypatch, capsys, verification):
    path, data = manifest(tmp_path)
    if verification is None:
        del data["verification"]
    else:
        data["verification"] = verification
    path.write_text(json.dumps(data))
    out = tmp_path / "sft.jsonl"
    argv = ["regrow_v2", "export-qwen3vl", str(path), "--out", str(out)]
    assert convert_trajectory(path)[0] == []
    monkeypatch.setattr(sys, "argv", argv)
    main()
    assert json.loads(capsys.readouterr().out)["trajectories_skipped"] == 1
    monkeypatch.setattr(sys, "argv", [*argv, "--allow-unverified"])
    main()
    assert json.loads(capsys.readouterr().out)["samples_written"] == 1
    assert [json.loads(out.read_text())] == convert_trajectory(path, allow_unverified=True)[0]


@pytest.mark.parametrize(("name", "package"), [
    ("Markor", "net.gsantner.markor"), ("Files", "com.google.android.documentsui"),
    ("  Android_ Simple-SMS  ", "com.simplemobiletools.smsmessenger"), ("Tasks.Org", "org.tasks"),
    ("com.example.my_app", "com.example.my_app"), ("Unknown App", None),
])
def test_android_open_uses_launcher(monkeypatch, name, package):
    run = Mock(return_value=Mock(returncode=0, stderr="\n"))
    sleep = Mock()
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", run)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", sleep)
    receipt = AndroidAdapter("device", action_wait=0.2).execute({"action": "open", "text": name})
    if package is None:
        assert receipt == {"exit_code": 1, "error": f"unknown_android_app: {name}"}
        run.assert_not_called()
        sleep.assert_not_called()
    else:
        assert receipt == {"exit_code": 0, "error": "", "package": package}
        run.assert_called_once_with(["adb", "-s", "device", "shell", "monkey", "-p", package,
                                     "-c", "android.intent.category.LAUNCHER", "1"], capture_output=True, text=True)
        sleep.assert_called_once_with(0.2)


def test_collect_open_rejects_empty_app_and_desktop():
    step = dict(status="continue", prev_step_effective=True, visible_regions=[], active_goal="g1",
                reason="", think="Open the app.")
    with pytest.raises(ValueError, match="非空应用名"):
        _parse_step({**step, "action": {"action": "open", "text": " \t"}}, "android")
    for platform, text in (("android", None), ("android", 123), ("desktop", "Markor")):
        with pytest.raises(ValueError, match="平台 Schema"):
            _parse_step({**step, "action": {"action": "open", "text": text}}, platform)


@pytest.mark.parametrize("platform", ["android", "desktop"])
def test_collection_round_trips_only_its_platform_actions(task_graph, tmp_path, monkeypatch, platform):
    graph, _ = task_graph
    common = {"active_goal": "g1", "visible_regions": ["alarms"], "prev_step_effective": True,
              "reason": "Select the existing name", "think": "Replace the existing name."}
    if platform == "android":
        invalid = {"action": "key", "keys": ["CTRL", "A"]}
        action = {"action": "long_press", "coordinate": [8, 10], "time": 0.7}
        dispatch = Mock(return_value=Mock(returncode=0, stderr=""))
        monkeypatch.setattr("regrow_v2.adapter.subprocess.run", dispatch)
        adapter = AndroidAdapter("offline", action_wait=0)
        with pytest.raises(ValueError, match="Invalid Android key name"):
            _parse_step({**common, "status": "continue", "action": {"action": "key", "text": "Ctrl+A"}}, platform)
    else:
        invalid = {"action": "long_press", "coordinate": [8, 10], "time": 0.7}
        action = {"action": "key", "keys": ["ctrl", "a"]}
        dispatch = Mock(return_value=Mock(json=Mock(return_value={"returncode": 0})))
        monkeypatch.setattr("regrow_v2.adapter.requests.post", dispatch)
        adapter = DesktopAdapter("http://offline", action_wait=0)

    model = Mock(side_effect=[
        {"visible_regions": ["alarms"], "goals": [
            {"id": "g1", "target_region": "alarms", "goal": "Select the name", "done_signal": "Selected"}]},
        {**common, "status": "continue", "action": invalid},
        {**common, "status": "continue", "action": action},
        {**common, "status": "done", "action": {}},
        {"verified": True, "reason": "The name is selected."},
    ])
    result = run_collection(graph, {"instruction": "Select the alarm name"}, tmp_path / "run",
                            platform=platform, call_model=model,
                            screenshot_fn=lambda path: Image.new("RGB", (20, 20)).save(path),
                            execute_action_fn=adapter.execute_qwen, verify_outcome=True)
    assert result["status"] == "done", result["reason"]
    assert result["action_format"] == "qwen3vl"
    assert result["steps"][0]["action"] == action
    request = model.call_args_list[1].args[0]
    schema = request["schema"]["properties"]["action"]
    assert schema["anyOf"][:-1] == argument_schema(platform)["anyOf"]
    assert not jsonschema.Draft7Validator(schema).is_valid(invalid)
    assert "平台 Schema" in model.call_args_list[2].args[0]["user_prompt"]
    assert dispatch.call_count == 1
    if platform == "android":
        assert dispatch.call_args.args[0] == ["adb", "-s", "offline", "shell", "input", "swipe",
                                             "8", "10", "8", "10", "700"]
    else:
        assert "pyautogui.hotkey('ctrl', 'a')" in dispatch.call_args.kwargs["json"]["command"][-1]
    sample, = convert_trajectory(tmp_path / "run" / "trajectory.json")[0]
    payload, = re.findall(r"<tool_call>\n(.*?)\n</tool_call>", sample["messages"][2]["content"])
    assert json.loads(payload) == {"name": "mobile_use" if platform == "android" else "computer_use",
                                   "arguments": action}


def test_android_exports_exact_mobile_operations_from_another_cwd(tmp_path, monkeypatch):
    point = [20, 30]
    actions = [{"action": "open", "text": "Markor"}, {"action": "left_click", "coordinate": point},
               {"action": "right_click", "coordinate": point},
               {"action": "scroll", "coordinate": point, "pixels": 50},
               {"action": "type", "coordinate": point, "text": "example"},
               {"action": "key", "keys": ["ESC"]}]
    path, _ = manifest(tmp_path / "android", "android", actions)
    monkeypatch.chdir(tmp_path)
    sample, = convert_trajectory(path)[0]
    assert "mobile_use" in sample["messages"][0]["content"]
    assert "Linux" not in sample["messages"][0]["content"]
    assert all(Path(image).is_absolute() and Path(image).is_file() for image in sample["images"])
    args = []
    for turn in sample["messages"][2::2]:
        for payload in re.findall(r"<tool_call>\n(.*?)\n</tool_call>", turn["content"]):
            call = json.loads(payload)
            assert call["name"] == "mobile_use"
            jsonschema.validate(call["arguments"], argument_schema("android", outcomes=True))
            args.append(call["arguments"])
    assert args == [{"action": "open", "text": "Markor"}, {"action": "click", "coordinate": point},
                    {"action": "long_press", "coordinate": point, "time": 0.6},
                    {"action": "swipe", "coordinate": point, "coordinate2": [20, 80]},
                    {"action": "click", "coordinate": point}, {"action": "type", "text": "example"},
                    {"action": "system_button", "button": "Back"},
                    {"action": "terminate", "status": "success"}]


def test_desktop_round_trips_fixed_osworld_parser(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "OSWorld"))
    from mm_agents.qwen3vl_agent import Qwen3VLAgent

    actions = [{"action": "scroll", "pixels": -190}, {"action": "scroll", "pixels": 2000},
               {"action": "wait"}]
    path, _ = manifest(tmp_path, actions=actions)
    samples, _ = convert_trajectory(path, sample_format="step")
    commands = []
    for sample in samples:
        text = sample["messages"][-1]["content"]
        instruction, code = Qwen3VLAgent.parse_response(None, text)
        assert text.startswith("Action: ") and instruction
        commands.extend(code)
    assert commands == ["pyautogui.scroll(-2)", "pyautogui.scroll(8)", "WAIT", "DONE"]
    terminal = json.loads(text.split("<tool_call>")[1].split("</tool_call>")[0])
    assert terminal == {"name": "computer_use", "arguments": {"action": "terminate", "status": "success"}}


def test_output_cannot_alias_any_manifest(tmp_path):
    path, _ = manifest(tmp_path)
    old = path.read_bytes()
    alias = tmp_path / "out.jsonl"
    alias.hardlink_to(path)
    for output in (path, alias):
        with pytest.raises(ValueError, match="overwrite"):
            export_qwen3vl([tmp_path], output)
    assert path.read_bytes() == old


def test_collect_cli_rejects_two_devices_before_reading_graph(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "collect", "graph.json", "--tasks", "tasks.json",
                                      "--task-id", "t1", "--out-dir", "run", "--serial", "abc",
                                      "--controller", "desktop"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize("locked", [False, True], ids=["new-emulator-session", "unsettled-action"])
def test_traversal_resume_refreshes_non_entry_visibility_only_without_lock(tmp_path, locked):
    store = GraphStore(tmp_path / "graph.json")
    home = store.add_or_get_region("Home")
    detail = store.add_or_get_region("Deep settings")
    home.update(inspected=True, proposed=True)
    detail.update(inspected=True, proposed=True)
    store.data.update(app="Editor", first_action_done=True,
                      entry_regions=[home["id"]], visible_regions=[detail["id"]])
    store.save()

    lock_path = tmp_path / "action_in_flight.json"
    if locked:
        lock_path.write_text(json.dumps({"region_id": detail["id"], "action": {"action": "key", "keys": ["esc"]}}))
        lock_before = lock_path.read_bytes()
    screenshot = Mock(side_effect=lambda path: Image.new("RGB", (48, 24), "blue").save(path))
    execute = Mock()
    model = Mock(return_value={"region_match": home["id"], "region_name": "Home"})
    resumed = TraversalLoop(tmp_path, app_name="Editor", call_model=model, screenshot_fn=screenshot,
                            execute_action_fn=execute)
    result, = resumed.run(max_steps=1)
    trace = json.loads(resumed.trace_path.read_text())
    assert trace["vis_before"] == [detail["id"]]
    execute.assert_not_called()

    if locked:
        assert result["status"] == "paused_unconfirmed_action"
        assert resumed.store.data["visible_regions"] == [detail["id"]]
        assert lock_path.read_bytes() == lock_before
        screenshot.assert_not_called()
        model.assert_not_called()
    else:
        assert result["status"] == "inspected"
        assert trace["visibility_refreshed"] is True
        assert resumed.store.data["visible_regions"] == [home["id"]]
        request = model.call_args.args[0]
        assert request["stage"] == "inspect"
        assert request["screenshots"] == [str(screenshot.call_args.args[0])]


def test_plan_limits_expansion_and_retries_out_of_scope_region(tmp_path):
    functions = {f"f{i}": {"name": str(i), "entry_region": f"r{i}", "parameters": {"title": "text"},
                           "controls": ["c"], "param_controls": {"title": "c"}} for i in range(20)}
    graph = {"app": "Editor", "functions": functions,
             "regions": {f"r{i}": {"name": str(i)} for i in range(20)}}
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(graph))
    steps = []

    def model(request):
        steps.append(request["step"])
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert request["screenshots"] == ["desktop.png"]
        assert context["lang"] == "zh"
        assert "指令统一使用自然中文编写" in request["system_prompt"]
        if request["step"] == "generate_plan":
            groups = context["function_groups"]
            assert len(groups) == 20
            for group in groups:
                fn, = group["functions"]
                assert group["app"] == "Editor" and group["entry_region"] == functions[fn["id"]]["entry_region"]
                assert set(fn) == {"id", "name", "summary", "preconditions"}
            return {"selected_functions": ["unknown", "f1", "f1"], "scenarios": [
                {"structure": "single", "theme": "Edit", "handoff": "", "candidate_functions": list(functions)}]}
        ids = ["f1", "f0", *list(functions)[2:15]]
        assert [fn["id"] for fn in context["functions"]] == ids
        assert all(fn["parameters"] == {"title": "text"} and "controls" not in fn and "param_controls" not in fn
                   for fn in context["functions"])
        assert set(context["regions"]) == {f"r{i}" for i in range(15)}
        assert context["planned_scenarios"][0]["theme"] == "Edit"
        assert "按 planned_scenarios 与给定结构约束成题" in request["system_prompt"]
        if len(steps) == 3:
            assert "active regions" in request["user_prompt"]
        return {"tasks": [generation_item("single", ["f1"], expected_branch="",
                                          target_regions=["r19" if len(steps) == 2 else "r1"])]}

    result = generate_tasks([path], tmp_path / "out", model, count=1, lang="zh",
                            env_screenshots=["desktop.png"])
    assert steps == ["generate_plan", "generate", "generate"]
    assert result["app"] == "Editor" and "apps" not in result
    assert result["tasks"][0]["target_regions"] == ["r1"]
    assert json.loads(path.read_text()) == graph


@pytest.mark.parametrize("error", ["two apps", "namespaced function ID", "unsupported enum value", "unknown parameter"])
def test_namespaced_graphs_and_parameter_ownership(tmp_path, error):
    paths = []
    for app in ("writer", "mail"):
        path = tmp_path / app / "frozen.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"regions": {"r0001": {"name": app}}, "functions": {
            "f0001": {"name": app, "entry_region": "r0001", "involved_regions": ["r0001"],
                      "parameters": {"action": [app]}}}}))
        paths.append(path)
    ids = ["writer/f0001", "mail/f0001"]
    regions = ["writer/r0001", "mail/r0001"]
    params = {fid: {"action": app} for app, fid in zip(("writer", "mail"), ids)}
    steps = []

    def model(request):
        steps.append(request["step"])
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["apps"] == ["writer", "mail"]
        if request["step"] == "generate_plan":
            return {"selected_functions": ids[:1] if len(steps) == 1 else ids, "scenarios": []}
        assert list(context["regions"]) == regions
        assert [fn["involved_regions"] for fn in context["functions"]] == [[rid] for rid in regions]
        item = generation_item("sequential", ids, target_regions=regions, expected_branch="", expected_params=params)
        if len(steps) == 3:
            if error == "two apps":
                item.update(structure="single", functions=ids[:1])
            elif error == "namespaced function ID":
                item.update(expected_params={"action": "writer"})
            elif error == "unsupported enum value":
                item.update(expected_params={ids[0]: {"action": "mail"}})
            else:
                item.update(expected_params={ids[1]: {"unknown": "mail"}})
        else:
            assert error in request["user_prompt"]
        return {"tasks": [item]}

    result = generate_tasks(paths, tmp_path / "out", model, count=1)
    assert steps == ["generate_plan", "generate_plan", "generate", "generate"]
    assert result["app"] == "writer+mail" and result["apps"] == ["writer", "mail"]
    assert result["tasks"][0]["expected_params"] == params


@pytest.mark.parametrize(("spec", "invalid", "error"), [
    (["sequential,conditional"], "conjunctive", "Invalid task structure"),
    (["sequential:1,conditional:1"], "sequential", "structure_quota"),
])
def test_structure_request_and_batch_retry(task_graph, tmp_path, spec, invalid, error):
    path, _ = task_graph
    calls = []

    def model(request):
        calls.append(request)
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        if ":" in spec[0]:
            assert context["structure_quota"] == {"sequential": 1, "conditional": 1}
        else:
            assert context["allowed_structures"] == ["sequential", "conditional"]
        assert context["ops_range"] == {"min": 2, "max": 2}
        if len(calls) == 2:
            assert error in request["user_prompt"]
        structures = ["sequential", invalid if len(calls) == 1 else "conditional"]
        return {"tasks": [generation_item(s, ["f0001", "f0002"], expected_branch="then" if s == "conditional" else "")
                          for s in structures]}

    result = generate_tasks(path, tmp_path / "out", model, count=2,
                            structures=spec, min_ops=2, max_ops=2)
    assert [task["structure"] for task in result["tasks"]] == ["sequential", "conditional"]


@pytest.mark.parametrize(("structure", "size"), [("single", 1), ("sequential", 2), ("conditional", 4)])
def test_explicit_operation_bounds(task_graph, tmp_path, structure, size):
    path, graph = task_graph
    ids = list(graph["functions"])
    item = generation_item(structure, ids[:size], expected_branch="then" if structure == "conditional" else "")
    with pytest.raises(ValueError, match="single conflicts|3 to 3"):
        generate_tasks(path, tmp_path / "out", lambda _: {"tasks": [item]},
                       count=1, min_ops=3, max_ops=3)


@pytest.mark.parametrize("kwargs", [
    {"structures": ["unknown"]}, {"structures": ["single", "query:1"]}, {"structures": ["single:0"]},
    {"structures": {"single": True}}, {"structures": ["sequential:2"]},
    {"structures": {"single": 1}, "min_ops": 2}, {"min_ops": 0}, {"max_ops": 1.5},
    {"min_ops": 3, "max_ops": 2},
])
def test_invalid_generation_constraints_fail_before_model(task_graph, tmp_path, kwargs):
    with pytest.raises(ValueError):
        generate_tasks(task_graph[0], tmp_path / "out", None, count=1, **kwargs)


def test_generate_api_rejects_unknown_language(task_graph, tmp_path):
    model = Mock()
    output = tmp_path / "tasks.json"
    with pytest.raises(ValueError, match="Unknown language mode: fr"):
        generate_tasks(task_graph[0], output, model, count=1, lang="fr")
    model.assert_not_called()
    assert not output.exists()


@pytest.mark.parametrize("lang", [None, "en", "zh", "mixed"])
def test_structure_specs_and_generate_cli(monkeypatch, tmp_path, lang):
    assert parse_structures_spec(None) is None
    assert parse_structures_spec(["query,sequential", "query"]) == ["query", "sequential"]
    assert parse_structures_spec(["single:2", "query:1"], count=3) == {"single": 2, "query": 1}
    generate = Mock(return_value={"tasks": []})
    monkeypatch.setattr("regrow_v2.generate.generate_tasks", generate)
    monkeypatch.setattr("regrow_v2.adapter.LunaAdapter", Mock())
    argv = ["regrow_v2", "generate", "a.json", "b.json", "--out", str(tmp_path / "out"),
            "--structures", "sequential:2", "conditional:1", "--count", "3",
            "--min-ops", "2", "--max-ops", "5"]
    if lang is not None:
        argv.extend(["--lang", lang])
    monkeypatch.setattr(sys, "argv", argv)
    main()
    assert generate.call_args.args[:2] == ([Path("a.json"), Path("b.json")], tmp_path / "out")
    assert generate.call_args.kwargs == dict(count=3, mode="mixed", env_summary=None, env_screenshots=(),
                                             structures=["sequential:2", "conditional:1"],
                                             min_ops=2, max_ops=5, lang=lang or "en")


@pytest.mark.parametrize(("args", "message"), [
    (["--lang", "fr"], "invalid choice: 'fr'"),
    (["--env-fixture", "demo"], "unrecognized arguments: --env-fixture demo"),
])
def test_generate_cli_rejects_invalid_language_and_removed_option(monkeypatch, tmp_path, capsys, args, message):
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "generate", "graph.json", "--out", str(tmp_path / "out"), *args])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert message in capsys.readouterr().err


def test_zero_count_and_colliding_graph_directories(tmp_path):
    paths = []
    for i in range(3):
        path = tmp_path / str(i) / "shared" / "frozen.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"app": "Clock", "regions": {}, "functions": {}}))
        paths.append(path)
    model = Mock(side_effect=AssertionError("zero count should skip both stages"))
    result = generate_tasks(paths, tmp_path / "out", model, count=0, structures={})
    assert result == {"apps": ["shared", "Clock", "Clock-2"], "app": "shared+Clock+Clock-2",
                      "mode": "mixed", "tasks": []}
    assert list(_load_collection_graph(paths)["app_names"]) == result["apps"]
    model.assert_not_called()


@pytest.mark.parametrize(("platform", "switch_hint"), [("android", 'action="open"、text="Mail Client"'), ("desktop", "Alt+Tab")])
def test_collect_generated_cross_app_task(tmp_path, platform, switch_hint):
    paths = []
    for slug, app in [("writer", "Text Editor"), ("mail", "Mail Client")]:
        path = tmp_path / slug / "frozen_graph.json"
        path.parent.mkdir()
        graph = {"app": app, "entry_regions": ["r0001"], "regions": {
            "r0001": {"name": "Home", "controls": ["c0001"], "transitions": [
                {"from_control": "c0001", "to_region": "r0002", "action": "left_click"}]},
            "r0002": {"name": "Details", "controls": [], "transitions": []}},
            "controls": {"c0001": {"name": "Open", "region_id": "r0001"}},
            "functions": [{"id": "f0001", "name": app, "entry_region": "r0001", "controls": ["c0001"],
                           "involved_regions": ["r0001", "r0002"], "parameters": {"text": "string"},
                           "param_controls": {"text": "c0001"}}]}
        path.write_text(json.dumps(graph))
        paths.append(path)
        assert _load_collection_graph([path]) == _load_collection_graph(path) == graph

    writer, mail_home, mail_target = "writer/r0001", "mail/r0001", "mail/r0002"
    functions = ["writer/f0001", "mail/f0001"]
    item = generation_item("sequential", functions, instruction="Copy the title and mail it.",
                           expected_branch="", target_regions=[writer, mail_target])
    generate_model = Mock(side_effect=[
        {"selected_functions": functions, "scenarios": []},
        {"tasks": [item]},
    ])
    task, = generate_tasks(paths, tmp_path / "tasks.json", generate_model, count=1)["tasks"]
    assert [call.args[0]["step"] for call in generate_model.call_args_list] == ["generate_plan", "generate"]
    goals = [{"id": gid, "target_region": rid, "goal": goal, "done_signal": signal}
             for gid, rid, goal, signal in [("g1", writer, "Copy title", "Copied"),
                                            ("g2", mail_target, "Mail title", "Sent")]]
    switch_steps = ([([writer], "g2", "Mail Client")] if platform == "android" else
                    [([writer], "g2", "Launcher"), ([], "g2", "Mail Client")])
    responses = iter([([writer], "g1", "Copy"), *switch_steps,
                      ([mail_home], "g2", "Inspect"), ([mail_home], "g2", "Open"), ([mail_target], "g2", None)])
    observations = []

    def model(request):
        observation, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        if request["stage"] == "collect_verify":
            names = [Path(frame).name for frame in request["screenshots"]]
            assert names == sorted(names, key=lambda name: (name[:9], "after" in name))
            assert {"step_0001_after.png", "step_0002_before.png", "step_0002_after.png"} <= set(names)
            assert names[-1] == ("step_0005_before.png" if platform == "android" else "step_0006_before.png")
            return {"verified": True, "reason": "Source before leaving, switch action, and destination outcome"}
        if request["stage"] == "collect_plan":
            for slug, fn in zip(("writer", "mail"), observation["functions"]):
                assert fn["id"] == f"{slug}/f0001" and fn["entry_region"] == f"{slug}/r0001"
                assert fn["involved_regions"] == [f"{slug}/r0001", f"{slug}/r0002"]
                assert fn["controls"] == [f"{slug}/c0001"] and fn["param_controls"] == {"text": f"{slug}/c0001"}
            sections = observation["skeleton"].split("\n\n")
            assert len(sections) == 2 and "Text Editor" in sections[0] and "Mail Client" in sections[1]
            assert writer in sections[0] and "mail/" not in sections[0]
            assert mail_target in sections[1] and "writer/" not in sections[1]
            return {"visible_regions": [writer], "goals": goals}
        observations.append(observation)
        visible, goal, target = next(responses)
        assert request["schema"]["properties"]["action"]["anyOf"][:-1] == argument_schema(platform)["anyOf"]
        action = {}
        if target:
            if platform == "android":
                action = ({"action": "open", "text": target} if target == "Mail Client" else
                          {"action": "click", "coordinate": [5, 5]})
            else:
                action = {"action": "left_click", "coordinate": [5, 5]}
        return {"status": "continue" if target else "done", "active_goal": goal, "visible_regions": visible,
                "prev_step_effective": True, "action": action, "target": target or "",
                "reason": "", "think": f"Select {target}." if target else "Mail sent."}

    def screenshot(path):
        Image.new("L", (20, 20), 255 if "after" in path.name else 0).save(path)

    execute = Mock(return_value={"exit_code": 0})
    result = run_collection(paths, task, tmp_path / "run", platform=platform, call_model=model,
                            screenshot_fn=screenshot, execute_action_fn=execute, verify_outcome=True)
    assert result["status"] == "done", result["reason"]
    assert result["verification"]["verified"]
    assert result["steps_executed"] == 3 + len(switch_steps) and result["steps"][0]["current_region"] == writer
    if platform == "android":
        execute.assert_any_call({"action": "open", "text": "Mail Client"})
    assert observations[0]["navigation"] == "already_visible"
    assert all("Text Editor [writer]" in obs["skeleton"] and "Mail Client [mail]" in obs["skeleton"]
               for obs in observations)
    if platform == "desktop":
        assert observations[3]["visible_regions"] == []
    for obs in observations[2:2 + len(switch_steps)]:
        switch = obs["navigation"]
        assert switch == observations[0]["next_navigation"]
        assert (switch["status"], switch["target_app"], switch["target_slug"], switch["target_region"]) == (
            "switch_app", "Mail Client", "mail", mail_target)
        assert switch_hint in switch["hint"] and mail_home in [region["id"] for region in obs["region_details"]]
    hop = observations[-2]["navigation"]
    assert (hop["from_region"], hop["from_control"], hop["to_region"]) == (mail_home, "mail/c0001", mail_target)


@pytest.mark.parametrize("ineligible", [{"status": "failed"}, {"effective": False}])
def test_verification_frames_keep_last_successful_upstream_action(ineligible):
    steps = [{"before": f"{idx}-before", "after": f"{idx}-after", "current_region": region}
             for idx, region in enumerate(["a/home", "a/form", "a/form", "", "b/home", "b/detail", "b/done"])]
    steps[2].update(ineligible)
    final = Path(steps[-1]["before"])
    assert _select_verification_frames(steps, final, max_frames=3) == [Path("1-after"), Path("5-before"), final]
    assert _select_verification_frames(steps, final, max_frames=1) == [final]


@pytest.mark.parametrize("ineligible", [{"status": "failed"}, {"effective": False}])
def test_verification_frames_prioritize_all_goal_outcomes_before_final(ineligible):
    goals = ["g1", "g1", "g1", "g2", "g3", "g3", "g4"]
    regions = ["a/start", "a/form", "a/form", "a/detail", "", "b/home", "b/form"]
    steps = [{"before": f"{idx}-before", "after": f"{idx}-after", "current_region": region, "active_goal": goal}
             for idx, (goal, region) in enumerate(zip(goals, regions))]
    steps[2].update(ineligible)
    steps[5].update(ineligible)
    final = Path("7-before")
    steps.append({"before": str(final), "active_goal": "g4", "status": "done"})
    assert _select_verification_frames(steps, final) == [
        Path("1-after"), Path("3-after"), Path("4-after"), Path("6-before"), Path("6-after"), final]


def test_cli_rejects_removed_locate_command(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "locate", "graph.json", "screen.png"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "invalid choice: 'locate'" in capsys.readouterr().err


def test_collect_cli_forwards_graphs_in_order(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks.json"
    task = {"id": "generated"}
    tasks.write_text(json.dumps({"tasks": [task]}))
    collect = Mock(return_value={"status": "done", "reason": "", "calls_used": 0, "steps_executed": 0})
    monkeypatch.setattr("regrow_v2.collect.run_collection", collect)
    adapter = Mock()
    monkeypatch.setattr("regrow_v2.adapter.AndroidAdapter", Mock(return_value=adapter))
    monkeypatch.setattr("regrow_v2.adapter.LunaAdapter", Mock())
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "collect", "writer/frozen_graph.json", "mail/frozen_graph.json",
                                      "--serial", "offline", "--tasks", str(tasks), "--task-id", "generated",
                                      "--out-dir", str(tmp_path)])
    main()
    assert collect.call_args.args == ([Path("writer/frozen_graph.json"), Path("mail/frozen_graph.json")], task, tmp_path)
    assert collect.call_args.kwargs["max_steps"] == 35
    assert collect.call_args.kwargs["execute_action_fn"] is adapter.execute_qwen


@pytest.mark.parametrize(("structure", "count", "bounds"), [
    ("single", 1, {"min_ops": 2}), ("query", 4, {"min_ops": 4}), ("sequential", 1, {"max_ops": 1}),
])
def test_explicit_ops_override_default_range(task_graph, tmp_path, structure, count, bounds):
    path, graph = task_graph
    ids = list(graph["functions"])[:count]
    item = generation_item(structure, ids, expected_branch="", expected_answer="Monday" if structure == "query" else "")
    result = generate_tasks(path, tmp_path / "out", lambda _: {"tasks": [item]},
                            count=1, structures=[structure], **bounds)
    assert result["tasks"][0]["functions"] == ids


def test_generate_plan_receives_structure_and_branch_rules(tmp_path):
    functions = {
        f"f{i:04d}": {"id": f"f{i:04d}", "name": f"Action {i}", "summary": f"Do {i}",
                      "entry_region": "r0001", "involved_regions": ["r0001"],
                      "controls": ["c0001"], "preconditions": [], "parameters": {}}
        for i in range(1, 20)
    }
    graph = {"app": "Tasks", "regions": {"r0001": {"name": "Main", "controls": ["c0001"], "transitions": []}},
             "controls": {"c0001": {"name": "Btn", "region_id": "r0001"}}, "functions": functions}
    path = tmp_path / "frozen_graph.json"
    path.write_text(json.dumps(graph))
    calls = []

    def model(request):
        calls.append(request)
        if request["step"] == "generate_plan":
            return {"selected_functions": ["f0001", "f0002"], "scenarios": [
                {"structure": "conditional", "theme": "t", "handoff": "h", "candidate_functions": ["f0001", "f0002"]},
            ]}
        return {"tasks": [generation_item("conditional", ["f0001", "f0002"],
                                          expected_branch="then", target_regions=["r0001"])]}

    generate_tasks(path, tmp_path / "out.json", model, count=1, structures=["conditional"])
    assert [c["step"] for c in calls] == ["generate_plan", "generate"]
    plan_prompt = calls[0]["system_prompt"]
    assert "多层嵌套条件决策" in plan_prompt
    assert "禁止伪条件和幂等分支" in plan_prompt
    assert "必须查看当前界面才能得知的客观事实" in plan_prompt
    assert "不要询问随时间实时跳动的数值" in plan_prompt
    assert "不要填入指令未要求的交互方式或控件模式" in calls[1]["system_prompt"]
    assert "可在已展开的 functions 内修正场景" in calls[1]["system_prompt"]


def test_verify_outcome_treats_screenshot_and_instruction_as_ground_truth(tmp_path):
    from regrow_v2.collect import verify_trajectory_outcome

    frame = tmp_path / "step_0001_before.png"
    Image.new("L", (20, 20), 128).save(frame)
    seen = []

    def model(request):
        seen.append(request)
        return {"verified": True, "reason": "ok"}

    task = {
        "instruction": "How much time is left on the timer?",
        "structure": "query",
        "expected_params": {"输入方式": "键盘输入"},
        "expected_answer": "2:34 remaining",
    }
    res = verify_trajectory_outcome(task, [frame], model, agent_answer="1:15 remaining")
    assert res["verified"] is True
    prompt = seen[0]["system_prompt"]
    assert "不得因指令未要求的交互方式" in prompt
    assert "以当前截图为唯一真值" in prompt


def test_collect_stalls_after_three_consecutive_waits(task_graph, tmp_path):
    path, _ = task_graph
    prompts = []

    def model(request):
        if request["stage"] == "collect_plan":
            return {"visible_regions": ["r0001"], "goals": [
                {"id": "g1", "target_region": "r0001", "goal": "Send", "done_signal": "Sent"},
            ]}
        prompts.append(request["system_prompt"])
        return {"status": "continue", "active_goal": "g1", "visible_regions": ["r0001"],
                "prev_step_effective": True, "action": {"action": "wait", "time": 1.2}, "target": "Wait for send",
                "reason": "Still sending", "think": "Waiting."}

    def screenshot(dest):
        Image.new("L", (20, 20), 128).save(dest)

    task = {"id": "g0001", "instruction": "Send email", "functions": ["f0001"],
            "target_regions": ["r0001"], "expected_params": {}}
    result = run_collection(path, task, tmp_path / "run", platform="desktop", call_model=model,
                            screenshot_fn=screenshot, execute_action_fn=lambda _: {"exit_code": 0}, max_steps=10)
    assert result["status"] == "stalled"
    assert "3 consecutive waits" in result["reason"]
    assert result["steps_executed"] == 3
    assert "每步结合 last_steps 自检" in prompts[0]


def test_extract_env_summary_excludes_unverified_done(tmp_path):
    from regrow_v2.generate import extract_env_summary

    ok = tmp_path / "ok" / "trajectory.json"
    bad = tmp_path / "bad" / "trajectory.json"
    ok.parent.mkdir()
    bad.parent.mkdir()
    ok.write_text(json.dumps({"status": "done", "verification": {"verified": True},
                              "task": {"id": "g0001", "instruction": "A"}}))
    bad.write_text(json.dumps({"status": "done", "verification": {"verified": False},
                               "task": {"id": "g0002", "instruction": "B"}}))
    ledger = extract_env_summary([ok, bad])
    assert [entry["task_id"] for entry in ledger] == ["g0001"]
