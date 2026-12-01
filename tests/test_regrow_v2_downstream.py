"""Offline collector-to-SFT regressions using real manifests, images and tool contracts."""
import json
import re
import sys
from pathlib import Path

import jsonschema
import pytest
from PIL import Image

from regrow.runtime.qwen_actions import argument_schema
from regrow_v2.__main__ import main
from regrow_v2.collect import run_collection
from regrow_v2.export_qwen3vl import convert_trajectory, export_qwen3vl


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
                "reason": "Save the change", "think": "", "action": "left_click",
                "coordinate": [5, 5], "target": "Open"}

    def screenshot(path):
        Image.new("L", (20, 20), 255 if "after" in path.name else 0).save(path)

    receipts = iter([{"exit_code": 0}, {"exit_code": 7, "error": "tap rejected"}])
    result = run_collection(graph_path, {"instruction": "Save"}, Path("run"), platform="android",
                            call_model=model, screenshot_fn=screenshot, execute_action_fn=lambda _: next(receipts),
                            max_steps=3, verify_outcome=True)
    assert result["steps_executed"] == 1
    assert result["status"] == "done" and result["verification"]["verified"] is True
    assert observations[1]["visible_regions"] == ["home"]
    assert "dialog" in [region["id"] for region in observations[1]["region_details"]]
    assert observations[2]["visible_regions"] == []
    assert observations[2]["navigation"] == "no_known_path"
    last = observations[2]["last_steps"][-1]
    assert (last["status"], last["exit_code"], last["error"]) == ("failed", 7, "tap rejected")
    assert result["steps"][1]["status"] == "failed"
    path = Path("run/trajectory.json").resolve()
    assert json.loads(path.read_text())["platform"] == "android"
    assert (path.parent / result["steps"][0]["before"]).is_file()
    assert convert_trajectory(path)[0] == []


@pytest.mark.parametrize("fault", ["failed_receipt", "missing_receipt", "missing_image", "corrupt_after",
                                   "no_done", "failed_trajectory", "unknown_platform"])
def test_whole_trajectory_rejected_before_pruning(tmp_path, fault):
    action = {"action": "left_click", "coordinate": [20, 30]}
    path, data = manifest(tmp_path, actions=[action, action])
    step = data["steps"][1]
    step["effect"] = {"local_changed": False, "screen_change_pct": 0}
    if fault == "failed_receipt":
        step["receipt"]["exit_code"] = 1
    elif fault == "missing_receipt":
        del step["receipt"]
    elif fault == "missing_image":
        step["before"] = "missing.png"
    elif fault == "corrupt_after":
        step["after"] = "bad.png"
        (tmp_path / "bad.png").write_bytes(b"bad")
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


def test_android_exports_exact_mobile_operations_from_another_cwd(tmp_path, monkeypatch):
    point = [20, 30]
    actions = [{"action": "left_click", "coordinate": point},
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
    assert args == [{"action": "click", "coordinate": point},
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
