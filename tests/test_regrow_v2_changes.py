"""Offline regressions for the ReGROW v2 function and traversal contracts."""
import hashlib
import json
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from PIL import Image

from regrow_v2.__main__ import main
from regrow_v2.adapter import DesktopAdapter, LunaAdapter
from regrow_v2.consolidate import _clean_edges, consolidate_graph
from regrow_v2.generate import generate_tasks
from regrow_v2.loop import TraversalLoop, _action_intent_digest, _measure_effect
from regrow_v2.prompts import _SYSTEM_PROMPTS, build_request, parse_reply
from regrow_v2.tree import (
    compute_entry_depths, find_region_path, format_region_path, render_context,
    render_global_audit_context, render_skeleton_tree,
)


def _request_context(request):
    return json.loads(request["user_prompt"].split("\nJSON Schema：", 1)[0])


def _action_summary(request):
    return json.loads(request["user_prompt"].split("\n动作：", 1)[1].split("\nJSON Schema：", 1)[0])


def test_consolidation_keeps_preconditions_and_deduplicates_across_chunks(tmp_path):
    graph_path = tmp_path / "graph.json"
    output_path = tmp_path / "frozen.json"
    graph_path.write_text(json.dumps({
        "app": "Clock",
        "entry_regions": ["r0001", "r0003", "r9999"],
        "regions": {
            "r0001": {"name": "Alarms", "role": "Main list", "inspected": True, "controls": ["c0001"]},
            "r0002": {"name": "Alarm editor", "inspected": True, "controls": ["c0002", "c0003"]},
            "r0003": {"name": "External help"},
        },
        "controls": {
            "c0001": {"name": "Alarm row", "region_id": "r0001"},
            "c0002": {"name": "Save alarm", "region_id": "r0002"},
            "c0003": {"name": "Delete alarm", "region_id": "r0002"},
        },
    }), encoding="utf-8")
    app_entry_regions = [{"id": "r0001", "name": "Alarms", "role": "Main list"}]
    reduce_contexts = []
    stages = []

    def call_model(request):
        stages.append(request["stage"])
        if request["stage"] == "consolidate_map":
            return {"merges": [], "rewrites": []}
        assert request["stage"] == "consolidate_reduce"
        context = _request_context(request)
        assert context["app_entry_regions"] == app_entry_regions
        schema = request["schema"]["properties"]["functions"]["items"]
        assert "kind" not in schema["properties"]
        assert "prerequisite_functions" not in schema["properties"]
        assert "next_function_id" not in context
        reduce_contexts.append(context)
        if context["entry_regions"] == ["r0001"]:
            return {"functions": [{
                "name": "Edit alarm", "entry_region": "r0001", "controls": ["c0001"],
                "preconditions": ["An alarm exists"], "kind": "manage",
                "prerequisite_functions": ["f0002"],
            }]}
        assert context["entry_regions"] == ["r0002"]
        return {"functions": [
            {
                "name": "  EDIT ALARM ", "entry_region": "r0002", "involved_regions": ["r0001"],
                "controls": ["c0003"], "kind": "query",
            },
            {
                "name": "Create alarm", "entry_region": "r0002", "controls": ["c0002"],
                "preconditions": [],
            },
            {
                "name": "Delete alarm", "entry_region": "r0002", "controls": ["c0003"],
                "preconditions": ["An alarm exists"],
            },
        ]}

    frozen = consolidate_graph(graph_path, output_path, call_model, max_chunk_regions=1)

    assert stages == ["consolidate_map", "consolidate_reduce", "consolidate_reduce"]
    assert all(not {"surface_type", "landmarks"} & region.keys() for region in frozen["regions"].values())
    assert len(reduce_contexts) == 2
    first, second = reduce_contexts
    assert first["existing_functions"] == []
    edit, = second["existing_functions"]
    assert (edit["id"], edit["controls"], edit["preconditions"]) == (
        "f0001", ["c0001"], ["An alarm exists"],
    )

    assert frozen["entry_regions"] == ["r0001"]
    assert all("kind" not in fn and "prerequisite_functions" not in fn for fn in frozen["functions"])
    assert [(fn["id"], fn["name"], fn["preconditions"]) for fn in frozen["functions"]] == [
        ("f0001", "Edit alarm", ["An alarm exists"]),
        ("f0002", "Create alarm", []),
        ("f0003", "Delete alarm", ["An alarm exists"]),
    ]
    assert json.loads(output_path.read_text(encoding="utf-8")) == frozen


def test_clean_edges_preserves_keyboard_transitions_and_distinct_notes():
    escape = {"from_control": None, "to_region": "r0002", "action": "key:esc", "note": "return"}
    right = {"from_control": "", "to_region": "r0002", "action": "key:RIGHT", "note": "entry"}
    click = {"from_control": "old", "to_region": "r0002", "action": "left_click"}
    regions = {"r0001": {"transitions": [
        escape, dict(escape), dict(escape, note="entry"), right, click,
        dict(click, from_control="unknown"), dict(click, from_control="r0002"),
        dict(escape, action=""), dict(escape, to_region="unknown"), dict(escape, to_region="r0001"),
    ]}, "r0002": {}}

    _clean_edges(regions, {"c0001": {}, "r0002": {}}, {"old": "c0001"})

    assert regions["r0001"]["transitions"] == [
        escape, dict(escape, note="entry"), dict(right, from_control=None), dict(click, from_control="c0001"),
    ]


@pytest.mark.parametrize(("point", "expected"), [
    ([10, 41], [10, 41]),
    ([0, 0], [20, 30]),
    ([1, 1], [20, 30]),
    ([999, 999], [20, 30]),
    ([], [20, 30]),
])
def test_pointer_coordinate_uses_bbox_fallback(point, expected):
    action = {"action": "left_click", "coordinate": point, "bbox": [10, 20, 31, 41]}
    result, error = parse_reply("propose_tasks", {"tasks": [action]})
    assert error is None
    assert result["tasks"][0]["action"] == "left_click"
    assert result["tasks"][0]["coordinate"] == expected


@pytest.mark.parametrize(("legacy", "overlay", "expect_hit"), [
    (False, False, True), (False, True, False), (True, False, True), (True, True, False),
])
def test_scroll_cache_checks_foreground_and_replays_at_box(tmp_path, legacy, overlay, expect_hit):
    proposal = tmp_path / "proposal.png"
    image = Image.new("RGB", (80, 60))
    image.save(proposal)
    call_model = Mock(return_value={"action": "none", "reason": "Reconsider from current screen"})
    execute = Mock(return_value={"exit_code": 1})
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model, execute_action_fn=execute,
                         screenshot_fn=image.save, anchor_check_fn=lambda *a, **k: True)
    canvas = loop.store.add_or_get_region("Canvas")
    menu = loop.store.add_or_get_region("Menu")
    for r in (canvas, menu):
        r.update(inspected=True, proposed=True)
    rid = canvas["id"]
    loop.store.data["visible_regions"] = [rid]
    task = loop.store.add_task(rid, "Scroll canvas", initial_action={
        "action": "scroll", "bbox": [40, 10, 60, 30], "pixels": -300,
    }, proposed_frame=str(proposal))
    assert task["proposed_visible_regions"] == [rid]
    if legacy:
        del task["proposed_visible_regions"]
    if overlay:
        loop.store.data["visible_regions"] = [menu["id"], rid]
        image.paste("white", (0, 0, 24, 24))  # The target's local patch is unchanged.

    result = loop.step()
    if expect_hit:
        assert result["status"] == "paused_execution_failed"
        assert execute.call_args.args[0]["coordinate"] == [50, 20]
        call_model.assert_not_called()
    else:
        assert result["status"] == "task_done_no_action"
        assert call_model.call_args.args[0]["stage"] == "act"
        execute.assert_not_called()


def test_region_ref_with_conflicting_name_resolves_by_name(tmp_path):
    loop = TraversalLoop(tmp_path, app_name="Writer", call_model=None, screenshot_fn=None, execute_action_fn=None)
    loop.store.data["next_ids"]["r"] = 7
    old = loop.store.add_or_get_region("Area 标签页")
    resolve = loop._resolve_region_ref
    for create in (False, True):
        assert resolve("r0007", create=create) == old["id"]
        assert resolve("r0007  AREA 标签页 ", create=create) == old["id"]
    ref = "r0007 Page 标签页"
    assert resolve(ref, create=False) is None
    new = resolve(ref, create=True)
    assert new != old["id"] and loop.store.data["regions"][new]["name"] == "Page 标签页"
    assert resolve(ref, create=False) == resolve("Page 标签页") == resolve(ref) == new
    assert old["name"] == "Area 标签页"


@pytest.mark.parametrize("legacy_order", [False, True], ids=["after-inspect", "saved-wrong-foreground"])
@pytest.mark.parametrize("change", ["return", "same"])
def test_writer_0037_menu_dismissal_does_not_record_return_edge(tmp_path, legacy_order, change):
    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Writer", call_model=model, screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    names = ("文档编辑区", "菜单栏", "标准工具栏与格式工具栏", "右侧侧边栏", "通知横幅", "状态栏")
    page = [store.add_or_get_region(name)["id"] for name in names]
    menu, status = page[1], page[-1]
    store.data["next_ids"]["r"] = 9
    zoom = store.add_or_get_region("缩放比例菜单")["id"]
    store.add_or_merge_control(page[0], "文档正文编辑区")
    file = store.add_or_merge_control(menu, "File 菜单")["id"]
    store.add_or_merge_control(status, "页数与字数统计")
    # A stale box in the overlay must not override the confirmed click on File.
    store.add_or_merge_control(zoom, "缩放比例", bbox=[230, 130, 250, 150])
    store.data["visible_regions"] = [zoom, *page]
    model.return_value = {"region_match": status, "region_name": "状态栏", "other_visible_regions": [*page[:-1], zoom]}
    assert loop._inspect(status, "frame.png")["status"] == "inspected"
    assert store.data["visible_regions"][0] == zoom

    kwargs = dict(tid="", act_focus=menu, frame="before.png", after_frame="after.png",
                  receipt={"exit_code": 0}, cache_hit=False, nav_dist_before=0, attempts_before=None)
    model.return_value = {"change": "same", "effective": True, "visible_regions": [*page, zoom]}
    assert loop._settle_update(**kwargs, act={"action": "scroll"})["visible_regions"][0] == zoom
    if legacy_order:
        store.data["visible_regions"] = [status, *page[:-1], zoom]  # Original 0037 pre-action order.
    remaining = [status, *page[:-1]]
    model.return_value = {"change": change, "effective": True, "target_matched": True, "actual_control_id": file,
                          "dest_region": status if change == "return" else "", "visible_regions": remaining}
    click = {"action": "left_click", "control_id": file, "coordinate": [240, 140]}
    action_seq = store.data["action_seq"]
    result = loop._settle_update(**kwargs, act=click)
    if change == "return":
        assert result["visible_regions"] == remaining
    assert set(store.data["visible_regions"]) == set(page)
    assert store.data["action_seq"] == action_seq + 1
    assert all(not region["transitions"] for region in store.data["regions"].values())


def test_unchanged_background_action_preserves_foreground_for_next_return(tmp_path):
    before, after = tmp_path / "open.png", tmp_path / "closed.png"
    Image.new("RGB", (64, 64), "black").save(before)
    Image.new("RGB", (64, 64), "white").save(after)
    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=model, execute_action_fn=None,
                         screenshot_fn=None)
    data = loop.store.data
    canvas, menu = [loop.store.add_or_get_region(name)["id"] for name in ("Canvas", "Menu")]
    data["visible_regions"] = [menu, canvas]
    model.return_value = {"change": "same", "effective": False, "visible_regions": [canvas]}
    kwargs = dict(tid="", act_focus=canvas, receipt={"exit_code": 0}, cache_hit=False,
                  nav_dist_before=0, attempts_before=None)
    loop._settle_update(**kwargs, act={"action": "scroll", "pixels": -300},
                        frame=str(before), after_frame=str(before))
    assert data["visible_regions"] == [menu, canvas]
    assert data["regions"][menu]["transitions"] == []
    model.return_value = {"change": "return", "effective": True, "dest_region": canvas,
                          "visible_regions": [canvas]}
    loop._settle_update(**kwargs, act={"action": "key", "keys": ["esc"]},
                        frame=str(before), after_frame=str(after))
    assert data["visible_regions"] == [canvas]
    assert data["regions"][menu]["transitions"] == [
        {"from_control": None, "to_region": canvas, "action": "key:esc", "note": "return"}
    ]


def test_pointer_coordinate_without_bbox():
    action = {"action": "left_click", "coordinate": [0, 0]}
    result, error = parse_reply("act", action)
    assert error is None
    assert result["coordinate"] == [0, 0]

    result, error = parse_reply("act", dict(action, coordinate=[]))
    assert result is None
    assert "coordinate" in error


@pytest.mark.parametrize(("options", "prefix"), [
    ({}, ""),
    ({"failsafe": False}, "pyautogui.FAILSAFE = False; "),
], ids=["default", "disabled"])
def test_desktop_execute_failsafe_option(monkeypatch, options, prefix):
    post = Mock()
    post.return_value.json.return_value = {"returncode": 0}
    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    adapter = DesktopAdapter("http://controller", action_wait=0, **options)

    assert adapter.execute({"action": "left_click", "coordinate": [20, 30]})["exit_code"] == 0
    command = post.call_args.kwargs["json"]["command"]
    assert command[:2] == ["python", "-c"]
    assert command[2].endswith(prefix + "pyautogui.click(20, 30)")
    assert ("pyautogui.FAILSAFE = False" in command[2]) is bool(prefix)
    assert ("in pyautogui.FAILSAFE_POINTS" in command[2]) is not bool(prefix)
    compile(command[2], "<guest-command>", "exec")


def test_desktop_focus_background_dialog_uses_guest_window_ids(monkeypatch, capsys):
    import subprocess

    active_window = "_NET_ACTIVE_WINDOW(WINDOW): window id # "
    listing = "0x00000041  0 host Editor\n0x00000052  0 host Open Folder\n"
    check_output = Mock(side_effect=[active_window + "0x41", listing, active_window + "0x52"])
    activate = Mock()
    monkeypatch.setattr(subprocess, "check_output", check_output)
    monkeypatch.setattr(subprocess, "run", activate)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", Mock())

    def guest_post(url, *, json, timeout):
        assert url == "http://controller/execute" and json["shell"] is False
        exec(json["command"][2], {})
        return Mock(json=lambda: {"returncode": 0, "output": capsys.readouterr().out})

    monkeypatch.setattr("regrow_v2.adapter.requests.post", guest_post)
    adapter = DesktopAdapter("http://controller")
    assert adapter.focus_background_dialog() is True
    activate.assert_called_once_with(["wmctrl", "-i", "-a", "0x00000052"], check=True, timeout=2)

    check_output.side_effect = [active_window + "0x52", listing]
    activate.reset_mock()
    assert adapter.focus_background_dialog() is False
    activate.assert_not_called()

    monkeypatch.setattr("regrow_v2.adapter.requests.post", Mock(side_effect=requests.Timeout()))
    assert adapter.focus_background_dialog() is False


@pytest.mark.parametrize("stage", ["act", "propose_tasks"])
def test_desktop_pointer_limits_repair_before_dispatch(tmp_path, monkeypatch, stage):
    frame = tmp_path / "current.png"
    Image.new("RGB", (102, 80)).save(frame)
    post = Mock()
    post.return_value.json.return_value = {"returncode": 0, "output": "[[102,80],[[0,0],[101,79]]]"}
    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    adapter = DesktopAdapter("http://controller")
    unsafe = {"action": "type", "text": "Example", "coordinate": [0, 0]}
    focused = {**unsafe, "coordinate": []}
    wrap = (lambda item: {"tasks": [item]}) if stage == "propose_tasks" else (lambda item: item)
    model = Mock(side_effect=[wrap(unsafe), wrap(focused)])
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=model, screenshot_fn=None,
                         execute_action_fn=None, pointer_limits_fn=adapter.pointer_limits)
    result, error = loop._ask(stage, context="", screenshots=[str(frame)])
    assert error is None and (result["tasks"][0] if stage == "propose_tasks" else result)["coordinate"] == []
    original, retry = [c.args[0] for c in model.call_args_list]
    assert original["schema"] == retry["schema"] and "急停" in retry["user_prompt"]
    for point in ([101, 79], [102, 78], [-1, 0], [0.5, 2]):
        assert parse_reply(stage, wrap({**unsafe, "coordinate": point}), schema=original["schema"])[0] is None
    for point in ([0, 79], [100, 79]):
        assert parse_reply(stage, wrap({**unsafe, "coordinate": point}), schema=original["schema"])[1] is None
    # The resolved GUI contract is only read once at a given resolution.
    assert adapter.pointer_limits(str(frame))["not"]["enum"] == [[0, 0], [101, 79]]
    post.assert_called_once()
    generic = build_request(stage, context="", screenshots=[])["schema"]
    android = build_request(stage, context="", screenshots=[], android=True)["schema"]
    assert parse_reply(stage, wrap(unsafe), schema=generic)[1] is None
    assert parse_reply(stage, wrap({"action": {"action": "click", "coordinate": [0, 0]}}),
                       schema=android)[1] is None


def test_desktop_dispatch_rechecks_reserved_target_without_moving(monkeypatch):
    import types

    executed = Mock()
    gui = types.SimpleNamespace(FAILSAFE=True, FAILSAFE_POINTS=[(0, 0)], onScreen=lambda x, y: True,
                                click=executed, write=executed)
    monkeypatch.setitem(sys.modules, "pyautogui", gui)

    def guest_post(url, *, json, timeout):
        response = Mock()
        try:
            exec(json["command"][2], {})
        except ValueError as exc:
            response.json.return_value = {"returncode": 1, "error": str(exc)}
        else:
            response.json.return_value = {"returncode": 0}
        return response

    monkeypatch.setattr("regrow_v2.adapter.requests.post", guest_post)
    desktop = DesktopAdapter("http://controller", action_wait=0)
    assert desktop.execute({"action": "type", "coordinate": [0, 0], "text": "x"})["exit_code"] == 1
    executed.assert_not_called()
    assert gui.FAILSAFE is True
    assert desktop.execute({"action": "type", "coordinate": [], "text": "x"})["exit_code"] == 0
    executed.assert_called_once_with("x", interval=0.03)


@pytest.fixture
def offline_luna(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.delenv("REGROW_LLM_BACKEND", raising=False)
    from gui_rewalk.src.core.explore import api_config

    config = api_config.ExploreAPIConfig("https://model.invalid", "test-key", "test-model")
    monkeypatch.setattr(api_config, "load_explore_api_config", lambda path: config)


def test_luna_codex_command_and_fenced_output(tmp_path, monkeypatch, offline_luna):
    from gui_rewalk.src.core.explore import api_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_config, "local_explore_api_config_path", lambda: tmp_path / ".guiwalk.local.yaml")
    monkeypatch.setenv("REGROW_LLM_BACKEND", "CoDeX")
    monkeypatch.setenv("REGROW_CODEX_BIN", "/custom/codex")
    monkeypatch.setenv("REGROW_CODEX_MODEL", "test-codex-model")
    Image.new("RGB", (32, 24)).save("first.png")
    Image.new("RGB", (64, 48)).save("second.png")

    def run_codex(command, **options):
        work_dir = Path(command[5])
        out_file = Path(command[-2])
        assert list(work_dir.iterdir()) == []
        assert work_dir != tmp_path and out_file.parent != work_dir
        assert command == [
            "/custom/codex", "exec", "-m", "test-codex-model", "-C", str(work_dir),
            "--skip-git-repo-check", "-s", "read-only", "--ephemeral", "--ignore-rules",
            "-c", 'model_reasoning_effort="high"',
            "-i", str(tmp_path / "first.png"), "-i", str(tmp_path / "second.png"),
            "-o", str(out_file), "-",
        ]
        assert options["timeout"] == 300
        assert options["input"] == (
            "System instructions\n\n"
            "Do NOT call any tools, do NOT inspect files, and do NOT run any shell commands. "
            "Answer directly from the prompt and attached screenshots. "
            "Return ONLY a single valid JSON object with no markdown fences and no extra prose.\n\n"
            "User instructions\n图1原图 32x24 像素\n图2原图 64x48 像素"
        )
        out_file.write_text(' \n```json\n{"ok": true}\n```\n ', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    run = Mock(side_effect=run_codex)
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", run)
    luna = LunaAdapter(reasoning_effort="high")
    assert luna.backend == "codex"
    assert luna({"system_prompt": "System instructions", "user_prompt": "User instructions",
                 "screenshots": ["first.png", tmp_path / "second.png"]}) == '{"ok": true}'
    run.assert_called_once()
    assert not Path(run.call_args.args[0][-2]).exists()


@pytest.mark.parametrize("final_output", [None, "{}"])
def test_luna_codex_retries_without_reusing_failed_output(tmp_path, monkeypatch, offline_luna, final_output):
    from gui_rewalk.src.core.explore import api_config

    config_path = tmp_path / ".guiwalk.local.yaml"
    config_path.write_text("explore_api:\n  model: configured-model\n  timeout_seconds: 42\n", encoding="utf-8")
    monkeypatch.setattr(api_config, "local_explore_api_config_path", lambda: config_path)
    monkeypatch.setenv("REGROW_LLM_BACKEND", "codex")
    monkeypatch.delenv("REGROW_CODEX_BIN", raising=False)
    monkeypatch.delenv("REGROW_CODEX_MODEL", raising=False)
    monkeypatch.setattr("regrow_v2.adapter.shutil.which", lambda command: "/path/codex")
    backoff = Mock()
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", backoff)

    def run_codex(command, *, timeout, **options):
        assert command[:4] == ["/path/codex", "exec", "-m", "configured-model"]
        assert "-i" not in command
        assert timeout == 42
        out_file = Path(command[-2])
        assert not out_file.exists()
        if run.call_count <= 2:
            out_file.write_text('{"stale": true}', encoding="utf-8")
            if run.call_count == 1:
                return subprocess.CompletedProcess(command, 1)
            raise subprocess.TimeoutExpired(command, timeout)
        if final_output is not None:
            out_file.write_text(final_output, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    run = Mock(side_effect=run_codex)
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", run)
    luna = LunaAdapter()
    request = {"system_prompt": "System", "user_prompt": "User", "screenshots": []}
    if final_output is None:
        with pytest.raises(RuntimeError, match="after 3 attempts: returned empty output"):
            luna(request)
    else:
        assert luna(request) == final_output
    assert run.call_count == 3
    assert [call.args[0] for call in backoff.call_args_list] == [2, 4]


@pytest.mark.parametrize(("command", "device_arg", "device_adapter", "error_kind"), [
    ("run-desktop", "--controller", "DesktopAdapter", "redirect"),
    ("run-android", "--serial", "AndroidAdapter", "timeout"),
])
def test_traversal_reserves_each_send_and_resumes_after_transport_failure(
    tmp_path, monkeypatch, offline_luna, command, device_arg, device_adapter, error_kind,
):
    monkeypatch.setattr(sys, "argv", [
        "regrow_v2", command, device_arg, "unused", "--app", "Editor", "--work-dir", str(tmp_path), "--max-calls", "2",
    ])
    monkeypatch.setattr(f"regrow_v2.adapter.{device_adapter}.screenshot",
                        lambda self, path: Image.new("RGB", (32, 24)).save(path))
    sends = []
    backoff = Mock()
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", backoff)
    failure_sends = 4 if error_kind == "timeout" else 1

    def post(url, **options):
        assert options["allow_redirects"] is False
        pending = json.loads(sorted((tmp_path / "calls").glob("*.json"))[-1].read_text())
        assert pending["status"] == "pending" and pending["raw"] is None
        payload = options["json"]
        assert pending["system_prompt"] == payload["instructions"]
        assert payload["input"][0]["content"][0]["text"] == pending["user_prompt"] + "\n图1原图 32x24 像素"
        assert len(pending["screenshots"]) == 1 and Path(pending["screenshots"][0]).exists()
        sends.append(pending)
        if len(sends) <= failure_sends:
            if error_kind == "timeout":
                raise requests.Timeout("private-error-details")
            return Mock(status_code=307)
        raw = "not a reply" if len(sends) == failure_sends + 1 else '{"region_name":"Toolbar"}'
        response = Mock(status_code=200)
        response.json.return_value = {"output_text": raw}
        return response

    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    with pytest.raises(RuntimeError, match="0001_inspect failed"):
        main()
    assert len(sends) == failure_sends and all(send == sends[0] for send in sends)
    assert [call.args[0] for call in backoff.call_args_list] == ([2, 4, 6] if error_kind == "timeout" else [])
    call_dir = tmp_path / "calls"
    first_file = call_dir / "0001_inspect.json"
    original = first_file.read_bytes()
    failed = json.loads(original)
    assert failed["status"] == "failed" and failed["raw"] is None
    assert failed["error"] == ("Timeout" if error_kind == "timeout" else "HTTPError (HTTP 307)")
    assert json.loads((tmp_path / "trace.jsonl").read_text())["calls_delta"] == 1

    main()  # Same work directory, two calls including the format correction.
    assert len(sends) == failure_sends + 2 and first_file.read_bytes() == original
    second, corrected = [json.loads(path.read_text()) for path in sorted(call_dir.glob("*.json"))[1:]]
    assert second["status"] == corrected["status"] == "succeeded"
    assert second["raw"] == "not a reply" and json.loads(corrected["raw"])["region_name"] == "Toolbar"
    assert corrected["user_prompt"].startswith(second["user_prompt"] + "\n")
    assert corrected["schema"] == second["schema"]
    assert "private-error-details" not in (tmp_path / "trace.jsonl").read_text()
    assert b"test-key" not in original and b"private-error-details" not in original
    assert json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[-1])["calls_delta"] == 2


def test_luna_default_transport_still_retries(monkeypatch, offline_luna):
    ok = Mock(status_code=200)
    ok.json.return_value = {"output_text": "{}"}
    post = Mock(side_effect=[requests.Timeout(), ok])
    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", lambda seconds: None)

    luna = LunaAdapter()
    assert luna.backend == "api"
    assert luna(build_request("audit_gaps", context="", screenshots=[])) == "{}"
    assert post.call_count == 2 and all(call.kwargs["allow_redirects"] for call in post.call_args_list)


def test_luna_single_attempt_retries_only_configured_transport_errors(monkeypatch, offline_luna):
    ok = Mock(status_code=200)
    ok.json.return_value = {"output_text": "{}"}
    post = Mock(side_effect=requests.exceptions.SSLError())
    backoff = Mock()
    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", backoff)
    request = build_request("audit_gaps", context="", screenshots=[])

    with pytest.raises(requests.exceptions.SSLError):
        LunaAdapter(single_attempt=True)(request)
    post.assert_called_once()
    backoff.assert_not_called()

    post.reset_mock()
    post.side_effect = [requests.exceptions.SSLError(), requests.exceptions.ProxyError(), ok]
    assert LunaAdapter(single_attempt=True, transient_retries=2)(request) == "{}"
    assert post.call_count == 3
    assert all(call.kwargs["allow_redirects"] is False for call in post.call_args_list)
    assert [call.args[0] for call in backoff.call_args_list] == [2, 4]


@pytest.mark.parametrize("status", [307, 403])
def test_luna_transport_retry_does_not_retry_http_errors(monkeypatch, offline_luna, status):
    response = requests.Response()
    response.status_code = status
    post = Mock(return_value=response)
    backoff = Mock()
    monkeypatch.setattr("regrow_v2.adapter.requests.post", post)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", backoff)

    with pytest.raises(requests.HTTPError) as error:
        LunaAdapter(single_attempt=True, transient_retries=2)(build_request("audit_gaps", context="", screenshots=[]))

    assert error.value.response is response
    if status == 307:
        assert str(error.value) == "Unexpected model endpoint redirect"
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False
    backoff.assert_not_called()


@pytest.mark.parametrize("mode", ["wave1", "wave2"])
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_generation_waves_use_preconditions(tmp_path, mode, legacy):
    graph_path = tmp_path / "frozen.json"
    output_path = tmp_path / "tasks.json"
    functions = [
        {
            "id": "f0001", "name": "Create alarm", "entry_region": "r0001", "involved_regions": ["r0001"],
            "parameters": {"label": "文本"},
            "preconditions": [],
        },
        {
            "id": "f0002", "name": "Edit alarm", "entry_region": "r0001", "involved_regions": ["r0001"],
            "parameters": {"label": "文本"},
            "preconditions": ["An alarm exists"],
        },
    ]
    if legacy:
        functions[0].update(kind="produce", prerequisite_functions=[])
        del functions[0]["preconditions"]
        functions[1].update(kind="manage", prerequisite_functions=["f0001"])
        functions = {fn["id"]: fn for fn in functions}
    graph_path.write_text(json.dumps({
        "app": "Clock", "regions": {"r0001": {"name": "Alarms"}}, "functions": functions,
    }), encoding="utf-8")
    env_summary = [{"outcome": "Morning alarm exists"}] if mode == "wave2" else None
    function_id = "f0002" if mode == "wave2" else "f0001"
    instruction = "Rename the Morning alarm to Standup." if mode == "wave2" else "Create a Standup alarm."
    coupling_reason = "Update the saved alarm label." if mode == "wave2" else "Seed a named alarm."

    def call_model(request):
        if request["stage"] == "generate_plan":
            return {
                "scenarios": [{
                    "structure": "single", "theme": instruction,
                    "handoff": "", "candidate_functions": [function_id],
                }],
                "selected_functions": ["f0001", "f0002"],
            }
        assert request["stage"] == "generate"
        prompt = request["system_prompt"]
        assert "kind=" not in prompt
        assert "preconditions" in prompt
        assert "prerequisite_functions" not in prompt
        if mode == "wave2":
            assert "env_summary" in prompt
        context = _request_context(request)
        assert context.get("env_summary") == env_summary
        assert all("kind" not in fn and "prerequisite_functions" not in fn for fn in context["functions"])
        assert [fn["preconditions"] for fn in context["functions"]] == [[], ["An alarm exists"]]
        return {"tasks": [{
            "instruction": instruction, "structure": "single", "difficulty": "single",
            "coupling_reason": coupling_reason, "expected_branch": "", "expected_answer": "",
            "functions": [function_id], "target_regions": ["r0001"],
            "expected_params": {"label": "Standup"},
        }]}

    result = generate_tasks(graph_path, output_path, call_model, count=1, mode=mode, env_summary=env_summary)

    assert result["mode"] == mode
    assert len(result["tasks"]) == 1
    assert result["tasks"][0]["functions"] == [function_id]
    assert result["tasks"][0]["structure"] == result["tasks"][0]["difficulty"] == "single"
    assert result["tasks"][0]["coupling_reason"] == coupling_reason
    assert "expected_branch" not in result["tasks"][0]
    assert json.loads(output_path.read_text(encoding="utf-8")) == result


def test_update_and_audit_requests_include_targeted_guidance():
    update = build_request("update", context="", screenshots=[])["system_prompt"]
    first, rest = update.split("第2步：")
    second, third = rest.split("第3步：")
    assert "第1步：" in first
    assert first.index("先看图1红圈圆心是否在原控件所属区块") < first.index("再看是否落在该控件的图标或位置上")
    assert "命中原位置即使效果推翻旧名称或用途猜测也填 true，在 learned 更正" in first
    assert "另一区块的同类图标填 false" in first
    assert "actual_control_id：填实际触发生效的已登记控件 ID" in first
    assert '点击被前景菜单吞掉、仅使菜单关闭，或对象未登记、无法确认时填 ""' in first
    assert "切换标签页若替换表单主体，填 open，指向该标签页独立区块" in second
    assert "切回对话框默认首页复用原对话框 ID" in second
    assert "仅在同一宿主或跨页一致的全局面板复用旧 ID" in second
    assert "不同宿主的菜单即使图标相同，功能项不同就填带宿主的新名" in second
    assert '多区块同屏、仅浮层消失填 ""' in second
    assert "写完整修订 usage，删除被证伪的猜测，保留成立事实及其他触发方式（如左击与右击）的线索" in third
    audit = build_request("audit_gaps", context="", screenshots=[])["system_prompt"]
    assert "小粒度" in audit
    assert "一个具体操作或问题" in audit
    assert "2–3 步" in audit
    assert "创建、编辑、删除等多个阶段分别提题" in audit


def test_update_schema_requires_attribution_fields_and_accepts_legacy_replies():
    schema = build_request("update", context="", screenshots=[])["schema"]
    for field in ("target_matched", "continue_in_dest"):
        assert field in schema["required"]
        assert schema["properties"][field]["type"] == "boolean"
        assert parse_reply("update", {"change": "open", field: "false"}, schema=schema)[0] is None
    assert "actual_control_id" in schema["required"]
    assert schema["properties"]["actual_control_id"]["type"] == "string"
    for change in ("open", "return", "same", "external"):
        result, error = parse_reply("update", {"change": change}, schema=schema)
        assert error is None
        assert result["actual_control_id"] == ""
        assert result["target_matched"] is True
        assert result["continue_in_dest"] is (change == "open")
    legacy_schema = deepcopy(schema)
    del legacy_schema["properties"]["actual_control_id"]
    legacy_schema["required"].remove("actual_control_id")
    result, error = parse_reply("update", {"change": "open"}, schema=legacy_schema)
    assert error is None and result["actual_control_id"] == ""


def test_system_prompt_lengths():
    assert all(len(prompt) <= 1350 for prompt in _SYSTEM_PROMPTS.values())


def test_inspect_request_lists_only_directly_clickable_regions():
    prompt = build_request("inspect", context="", screenshots=[])["system_prompt"]
    assert (
        "- other_visible_regions：列出同屏其他当前可直接点击的独立区块（已有填 ID，未登记填名称）。"
        "有模态对话框/弹窗时，排除被遮挡、变暗或无法交互的底层背景，仍列出同一对话框/弹窗内可直接点击的其他区块（如标签栏、按钮栏）。"
        "排除未点开的目标页；没有其他符合条件的区块时填 []。"
    ) in prompt


def test_inspect_and_update_treat_async_notifications_as_external():
    inspect = build_request("inspect", context="", screenshots=[])["system_prompt"]
    assert "非动作触发的异步通知浮层（如闹钟响铃横幅、系统弹出通知）也填 is_external=true，不登记为应用区块" in inspect
    update = build_request("update", context="", screenshots=[])["system_prompt"]
    change = next(line for line in update.splitlines() if line.startswith("- change："))
    assert "或非动作触发的异步通知浮层，填 external" in change


def test_update_request_treats_plain_dropdowns_as_in_place_changes():
    prompt = build_request("update", context="", screenshots=[])["system_prompt"]
    change = next(line for line in prompt.splitlines() if line.startswith("- change："))
    assert "原地变化或无变化填 same（含普通下拉选项列表展开、收起，选项属于原控件，不另建区块）" in change
    return_clauses = [clause for clause in change.split("；") if "填 return" in clause]
    assert return_clauses
    assert all("下拉" not in clause for clause in return_clauses)


def test_update_request_distinguishes_in_place_controls_from_child_regions():
    prompt = build_request("update", context="", screenshots=[])["system_prompt"]
    assert (
        "regions_with_new_controls：仅填自身原地展开或露出新控件的已有区块 ID。"
        "打开独立子菜单或弹窗时，新控件属于目的区，不填不变的父区块。"
    ) in prompt


def test_act_request_distinguishes_occlusion_from_disabled_controls():
    prompt = build_request("act", context="", screenshots=[])["system_prompt"]
    assert "被顶层弹窗、菜单、对话框或临时界面遮挡，先执行关闭或退出该界面的动作" in prompt
    assert "在当前画面可用 1–2 步建立该状态，先执行一步准备动作并继续原任务" in prompt
    assert "ASCII 示例文本" in prompt
    assert "Ctrl+A" in prompt
    assert "将证实的条件记入目标控件的 conditions" in prompt
    assert '仅当前置条件确实无法在当前画面建立，才填 action="skip"' in prompt

    update = build_request("update", context="", screenshots=[])["system_prompt"]
    assert "记入 learned 中该控件的 conditions" in update
    assert "若准备动作尚未回答原问题，保持 task_done=false" in update


def test_prompts_require_evidence_that_answers_the_original_task():
    update = build_request("update", context="", screenshots=[])["system_prompt"]
    assert "若原问题只问能否到达或入口通往哪里，到达目标即可结案" in update
    assert "下拉选项、选中值回填到哪里、向导下一步有哪些控件，或提交、删除后的结果" in update
    assert "打开中间确认框、来源对话框时保持 task_done=false，直到观察到所问结果" in update

    act = build_request("act", context="", screenshots=[])["system_prompt"]
    assert '只有当前画面或先前动作的证据已直接回答该问题时，才填 action="none"' in act
    assert "仅到达中间确认框或向导首步，且任务所问的结果还未出现，选择推进原问题的动作" in act
    assert "仅见目标态且先前动作未证实起始态或触发变化时，先建立前提或填 skip，不填 none" in act
    assert "目录路径和对象名称与运行范围（scope）允许的测试样例完全一致" in act
    assert "勿对其他目录或预置对象执行写入" in act

    audit = build_request("audit_gaps", context="", screenshots=[])["system_prompt"]
    assert "已有任务的答案已证实所需的提交结果与状态变化，或操作依赖不可用的外部服务" in audit
    assert "若只打开对话框或填写输入，尚未验证提交或确认后的结果，仍需为该结果补题" in audit

    propose = build_request("propose_tasks", context="", screenshots=[])["system_prompt"]
    assert "进入其他区块只负责到达目标" in propose
    assert "活跃任务正在当前区块续接" in propose
    assert "请勿为同一操作重复提题，只为本页其他独立未知提题" in propose


def test_preparation_records_condition_on_original_task_control(tmp_path):
    condition = "Text must be selected."

    def call_model(request):
        if request["stage"] == "act":
            return {"action": "key", "keys": ["ctrl", "a"], "reason": condition}
        assert request["stage"] == "update"
        assert f'"reason": "{condition}"' in request["user_prompt"]
        return {
            "change": "same", "effective": True, "task_done": False,
            "learned": [{"control_id": copy_id, "conditions": [condition]}],
        }

    execute_action = Mock(return_value={"exit_code": 0})
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=execute_action)
    toolbar = loop.store.add_or_get_region("Toolbar")
    toolbar.update(inspected=True, proposed=True)
    rid = toolbar["id"]
    copy_id = loop.store.add_or_merge_control(rid, "Copy")["id"]
    loop.store.data["visible_regions"] = [rid]
    task = loop.store.add_task(rid, "Verify what Copy does", copy_id)

    result = loop.step()

    assert (result["status"], result["task"]) == ("step_done", task["id"])
    assert execute_action.call_args.args[0]["keys"] == ["ctrl", "a"]
    saved = json.loads(loop.store.path.read_text(encoding="utf-8"))
    assert saved["controls"][copy_id]["conditions"] == [condition]
    assert saved["active_task_id"] == task["id"]
    assert saved["tasks"][task["id"]]["status"] == "pending"


def test_step_trace_records_inspect_propose_and_action(tmp_path):
    question = "设置" * 80
    answer = "设置面板已打开。" * 30
    action = {
        "action": "left_click", "control_id": "c0001", "coordinate": [20, 30],
        "target": "Open settings " * 8, "reason": "Verify settings " * 10,
    }
    call_model = Mock(side_effect=[
        {"region_name": "Toolbar", "controls": [{"name": "Settings"}]},
        {"tasks": [{"control_id": "c0001", "question": question, "phase": "setup", "action": "none"}]},
        action,
        {"change": "open", "dest_region": "Settings", "task_done": True, "answer": answer},
    ])
    execute_action = Mock(return_value={"exit_code": 0})

    def screenshot(path):
        color = 255 if execute_action.called else 0
        Image.new("L", (64, 64), color).save(path)

    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=screenshot, execute_action_fn=execute_action)
    results = [loop.step() for _ in range(3)]
    assert [result["status"] for result in results] == ["inspected", "proposed", "step_done"]
    assert [call.args[0]["stage"] for call in call_model.call_args_list] == [
        "inspect", "propose_tasks", "act", "update",
    ]
    lines = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    inspected, proposed, executed = entries = [json.loads(line) for line in lines]
    assert lines == [json.dumps(entry, ensure_ascii=False, separators=(",", ":")) for entry in entries]
    assert [entry["step"] for entry in entries] == [1, 2, 3]
    assert [entry["status"] for entry in entries] == [result["status"] for result in results]
    assert all(datetime.fromisoformat(entry["ts"]).utcoffset() == timedelta(0) for entry in entries)
    assert [(entry["calls_delta"], entry["calls_used"]) for entry in entries] == [(1, 1), (1, 2), (2, 4)]

    toolbar = results[0]["region"]
    settings = results[2]["region"]
    assert [(entry["vis_before"], entry["vis_after"]) for entry in entries] == [
        ([], [toolbar]), ([toolbar], [toolbar]), ([toolbar], [settings]),
    ]
    assert [(entry["entry_regions_count"], entry["regions_count"], entry["controls_count"], entry["pending_count"])
            for entry in entries] == [(1, 1, 1, 0), (1, 1, 1, 1), (1, 2, 1, 0)]
    assert (inspected["region"], proposed["region"], proposed["tasks_added"]) == (toolbar, toolbar, 1)
    assert [inspected["frame"], proposed["frame"]] == [
        call.args[0]["screenshots"][0] for call in call_model.call_args_list[:2]
    ]
    assert (executed["task_id"], executed["task_phase"], executed["task_region"]) == (
        results[2]["task"], "setup", toolbar,
    )
    assert executed["task_question"] == question[:120]
    assert (executed["task_status"], executed["attempts"], executed["nav_dist_before"], executed["cache_hit"]) == (
        "done", 1, 0, False,
    )
    assert executed["action"] == {**action, "target": action["target"][:80], "reason": action["reason"][:120]}
    assert executed["receipt"] == {"exit_code": 0}
    assert executed["effect"] == {"changed_pixels": 64 * 61, "local_changed": True}
    assert (executed["change"], executed["dest_region"], executed["answer"]) == ("open", settings, answer[:160])
    update_request = call_model.call_args.args[0]
    assert executed["before_frame"] == _action_summary(update_request)["before_frame"]
    assert executed["after_frame"] == update_request["screenshots"][1]
    assert not Path(update_request["screenshots"][0]).exists()


def test_step_trace_resume_preserves_lines_and_counts_nonempty_entries(tmp_path):
    call_model = Mock(side_effect=[{"region_name": "Toolbar"}, {"tasks": []}])
    loop_args = dict(app_name="Editor", call_model=call_model,
                     screenshot_fn=lambda path: path.touch(), execute_action_fn=Mock())
    loop = TraversalLoop(tmp_path, **loop_args)
    assert loop.step()["status"] == "inspected"
    trace_path = tmp_path / "trace.jsonl"
    with trace_path.open("a", encoding="utf-8") as stream:
        stream.write("\n \n")
    original = trace_path.read_bytes()

    resumed = TraversalLoop(tmp_path, **loop_args)
    assert resumed.step()["status"] == "complete"
    contents = trace_path.read_bytes()
    assert contents.startswith(original)
    first, second = [json.loads(line) for line in contents.splitlines() if line.strip()]
    assert (first["step"], second["step"]) == (1, 2)
    assert (second["status"], second["tasks_added"], second["calls_delta"]) == ("complete", 0, 1)
    assert second["frame"] != first["frame"]


def test_step_result_survives_trace_write_failure(tmp_path):
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=Mock(return_value={"region_name": "Toolbar"}),
                         screenshot_fn=Mock(), execute_action_fn=Mock())
    loop.trace_path.mkdir()

    result = loop.step()

    assert result["status"] == "inspected"
    assert loop.store.data["visible_regions"] == [result["region"]]


@pytest.mark.parametrize(("use_cache", "cached_point", "expected_point"), [
    (False, None, [20, 30]),
    (True, None, [20, 30]),
    (True, [0, 0], [20, 30]),
    (True, [10, 20], [10, 20]),
], ids=["model-action", "missing-point", "outside-point", "inside-point"])
def test_execution_failure_pauses_before_update(tmp_path, use_cache, cached_point, expected_point):
    call_model = Mock(return_value={"action": "left_click", "coordinate": [20, 30]})
    receipt = {"exit_code": 1, "error": "FailSafeException " * 10}
    execute_action = Mock(return_value=receipt)
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=execute_action,
                         anchor_check_fn=Mock(return_value=True))
    toolbar = loop.store.add_or_get_region("Toolbar")
    toolbar.update(inspected=True, proposed=True)
    rid = toolbar["id"]
    loop.store.data["visible_regions"] = [rid]
    initial_action = None
    if use_cache:
        initial_action = {"action": "left_click", "bbox": [10, 20, 31, 41]}
        if cached_point is not None:
            initial_action["coordinate"] = cached_point
    task = loop.store.add_task(rid, "Open settings", initial_action=initial_action)
    task["attempts"] = 2

    result, = loop.run(max_steps=3)

    assert (result["status"], result["task"], result["receipt"]) == (
        "paused_execution_failed", task["id"], receipt,
    )
    assert [call.args[0]["stage"] for call in call_model.call_args_list] == ([] if use_cache else ["act"])
    execute_action.assert_called_once()
    assert execute_action.call_args.args[0]["coordinate"] == expected_point
    assert not loop.lock_path.exists()
    saved = json.loads(loop.store.path.read_text(encoding="utf-8"))
    saved_task = saved["tasks"][task["id"]]
    assert (saved_task["status"], saved_task["attempts"]) == ("pending", 2)
    assert not any(region["transitions"] for region in saved["regions"].values())
    entry, = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert (entry["step"], entry["status"], entry["task_status"], entry["attempts"], entry["cache_hit"]) == (
        1, "paused_execution_failed", "pending", 2, use_cache,
    )
    assert entry["calls_delta"] == entry["calls_used"] == (0 if use_cache else 1)
    assert entry["receipt"] == {"exit_code": 1, "error": receipt["error"][:120]}
    assert entry["action"]["coordinate"] == expected_point
    if use_cache:
        assert entry["action"]["bbox"] == [10, 20, 31, 41]
    assert entry["vis_before"] == entry["vis_after"] == [rid]


@pytest.mark.parametrize("stage", ["propose_tasks", "audit_gaps"])
def test_task_phase_schema_and_reply_defaults(stage):
    request = build_request(stage, context="", screenshots=[])
    item_schema = request["schema"]["properties"]["tasks"]["items"]
    phases = ["setup", "normal", "cleanup"]
    assert item_schema["properties"]["phase"] == {"type": "string", "enum": phases}
    assert "phase" in item_schema["required"]
    assert "defer" not in item_schema["properties"]
    assert all(f'phase="{phase}"' in request["system_prompt"] for phase in phases)

    result, error = parse_reply(stage, {"tasks": [
        {}, {"phase": "unknown"}, {"defer": True}, {"defer": False},
        {"phase": "unknown", "defer": True}, {"defer": "true"},
        {"phase": "setup", "defer": True}, {"phase": "normal", "defer": True}, {"phase": "cleanup"},
    ]})
    assert error is None
    assert [item["phase"] for item in result["tasks"]] == [
        "normal", "normal", "cleanup", "normal", "cleanup", "normal", "setup", "normal", "cleanup",
    ]


@pytest.mark.parametrize("corrected", [True, False])
def test_proposal_checks_owners_against_focus_before_registering_tasks(tmp_path, corrected):
    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Clock", call_model=model,
                         screenshot_fn=Mock(), execute_action_fn=Mock(), max_calls=2)
    nav = loop.store.add_or_get_region("Navigation")
    content = loop.store.add_or_get_region("Content")
    alarm = loop.store.add_or_merge_control(nav["id"], "Alarms")["id"]
    world = loop.store.add_or_merge_control(content["id"], "Add city")["id"]
    loop.store.data["visible_regions"] = [nav["id"], content["id"]]
    question = {"control_id": alarm, "question": "Which alarm options are available?", "action": "none"}
    invalid = {"tasks": [question, {**question, "control_id": world}]}
    model.side_effect = [invalid, {"tasks": [question]} if corrected else invalid]

    result = loop._propose(nav["id"], "clock.png")
    first, second = [call.args[0] for call in model.call_args_list]
    fields = first["schema"]["properties"]["tasks"]["items"]["properties"]
    assert fields["control_id"]["enum"] == [alarm] and "enum" not in fields["question"]
    assert second["schema"] == first["schema"] and "tasks[1].control_id" in second["user_prompt"]
    assert loop.calls_used == 2
    assert nav["proposed"] is corrected
    assert result["status"] == ("proposed" if corrected else "propose_failed")
    assert [t["control_id"] for t in loop.store.pending_tasks()] == ([alarm] if corrected else [])
    assert parse_reply("propose_tasks", {"tasks": []}, schema=first["schema"]) == ({"tasks": []}, None)
    assert parse_reply("propose_tasks", {}, schema=first["schema"])[0] is None


def test_propose_tasks_prompt_covers_independent_destinations():
    prompt = build_request("propose_tasks", context="", screenshots=[])["system_prompt"]
    assert (
        "对当前区块每个通往不同功能的入口，判断已有知识是否足以说明目标页提供哪些操作或选项。"
        "若只知道点它会进入哪里，就为该入口提一个到达任务。"
        "若多个条目只是把同一操作应用于不同对象，只需选一个代表，学清共同用法。"
        "仅为发现不同操作或设置而滚动。"
    ) in prompt
    assert "同质列表或网格翻页仅增加同类实例时无需提题" in prompt
    assert "question 写清可观察终点" in prompt
    assert "已有可操作代表对象时，新建入口只按 normal 探索它打开的界面" in prompt


@pytest.mark.parametrize("stage", ["propose_tasks", "audit_gaps"])
def test_task_sources_store_phase_and_cleanup_peers(tmp_path, stage):
    def call_model(request):
        assert request["stage"] == stage
        assert request["screenshots"] == (["frame.png"] if stage == "propose_tasks" else [])
        tasks = []
        for phase, question in (
            ("setup", "Create a canvas"), ("normal", "Open settings"), ("cleanup", "Clear canvas"),
        ):
            item = {"control_id": cid, "question": question, "phase": phase}
            if stage == "propose_tasks":
                item.update(action="left_click", bbox=[10, 20, 30, 40])
            else:
                item["region_id"] = toolbar
            tasks.append(item)
        return {"tasks": tasks}

    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=None, execute_action_fn=None)
    toolbar = loop.store.add_or_get_region("Toolbar")["id"]
    canvas = loop.store.add_or_get_region("Canvas")["id"]
    cid = loop.store.add_or_merge_control(toolbar, "Canvas menu")["id"]
    loop.store.data["visible_regions"] = [toolbar, canvas]

    if stage == "propose_tasks":
        result = loop._propose(toolbar, "frame.png")
    else:
        result = loop._audit_gaps()
    assert result["tasks_added"] == 3
    setup, normal, cleanup = json.loads(loop.store.path.read_text(encoding="utf-8"))["tasks"].values()
    assert [(t["phase"], t["defer"], t["deferred_while"]) for t in (setup, normal, cleanup)] == [
        ("setup", False, []), ("normal", False, []), ("cleanup", True, [canvas]),
    ]
    if stage == "propose_tasks":
        assert setup["initial_action"]["coordinate"] == normal["initial_action"]["coordinate"] == [20, 30]
    else:
        assert setup["initial_action"] is normal["initial_action"] is None
    assert cleanup["initial_action"] is None


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy-graph"])
def test_traversal_schedules_setup_then_normal_then_cleanup(tmp_path, legacy):
    call_model = Mock(return_value={"action": "none"})
    execute_action = Mock()
    loop_args = dict(app_name="Editor", call_model=call_model, screenshot_fn=Mock(),
                     execute_action_fn=execute_action)
    loop = TraversalLoop(tmp_path, **loop_args)
    store = loop.store
    toolbar, canvas, dialog = [store.add_or_get_region(name) for name in ("Toolbar", "Canvas", "New Image")]
    for region in (toolbar, canvas, dialog):
        region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [toolbar["id"]]
    store.add_transition(toolbar["id"], None, canvas["id"], action="key:tab")
    store.add_transition(canvas["id"], None, dialog["id"], action="key:ctrl+n")

    cleanup_phase = {"defer": True} if legacy else {"phase": "cleanup"}
    cleanup = store.add_task(toolbar["id"], "Clear canvas", **cleanup_phase)
    normal = store.add_task(toolbar["id"], "Open format menu", defer=False if legacy else None)
    offscreen_normal = store.add_task(canvas["id"], "Check canvas filters")
    farther_setup = store.add_task(dialog["id"], "Confirm new image", phase="setup")
    nearby_setup = store.add_task(canvas["id"], "Draw first sample object", phase="setup")
    visible_setup = store.add_task(toolbar["id"], "Open new image dialog", phase="setup")
    store.data["active_task_id"] = normal["id"]
    if legacy:
        for task in (cleanup, normal, offscreen_normal):
            task.pop("phase")
    store.save()
    loop = TraversalLoop(tmp_path, **loop_args)

    for task in (visible_setup, nearby_setup, farther_setup, normal, offscreen_normal, cleanup):
        result = loop.step()
        assert (result["status"], result["task"]) == ("task_done_no_action", task["id"])
        assert call_model.call_args.args[0]["stage"] == "act"
    execute_action.assert_not_called()


def test_skeleton_ignores_return_edges_while_paths_keep_actions(tmp_path):
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=None, screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    dialog, entry, sidebar = [store.add_or_get_region(name)["id"] for name in ("Dialog", "Canvas", "Sidebar")]
    control = store.add_or_merge_control(entry, "Object")["id"]
    store.add_transition(entry, control, dialog, action="right_click")
    for parent in (entry, sidebar):
        store.add_transition(dialog, None, parent, action="key:ESC", note="return")

    lines = render_skeleton_tree(store.data).splitlines()
    assert [line.split(" (")[0] for line in lines] == [
        f"{entry} Canvas", f"  ├─ 经 Object[right_click] -> {dialog} Dialog", f"{sidebar} Sidebar",
    ]
    regions = store.data["regions"]
    path = find_region_path(regions, entry, sidebar)
    assert format_region_path(store.data, path) == (
        f"{entry} --[{control} Object[right_click]]--> {dialog} --[区块[key:ESC]]--> {sidebar}"
    )


def test_compute_entry_depths_ignores_return_edges():
    regions = {
        "settings": {"transitions": [
            {"to_region": "apps"},
            {"to_region": "all_apps", "note": "return"},
            {"to_region": "return_only", "note": "return"},
            {"to_region": "missing"},
        ]},
        "apps": {"transitions": [{"to_region": "all_apps", "note": ""}]},
        "all_apps": {"transitions": [
            {"to_region": "settings", "note": "return"}, {"to_region": "vlc"},
        ]},
        "shortcut": {"transitions": [{"to_region": "vlc"}]},
        "vlc": {},
        "return_only": {},
    }
    assert compute_entry_depths(regions, ["settings", "missing", "shortcut", "settings"]) == {
        "settings": 0, "shortcut": 0, "apps": 1, "all_apps": 2, "vlc": 1,
    }


@pytest.fixture
def settings_traversal(tmp_path):
    loop = TraversalLoop(tmp_path, app_name="Settings", call_model=Mock(return_value={"action": "none"}),
                         screenshot_fn=Mock(), execute_action_fn=Mock(return_value={"exit_code": 0}))
    store = loop.store
    region_ids = []
    for name in ("Settings", "Apps", "All apps", "Battery"):
        region = store.add_or_get_region(name)
        region.update(inspected=True, proposed=True)
        region_ids.append(region["id"])
    settings, apps, all_apps, battery = region_ids
    store.data.update(entry_regions=[settings], visible_regions=[all_apps])
    for source, dest in ((settings, apps), (apps, all_apps), (settings, battery)):
        store.add_transition(source, None, dest, action="key:enter")
    for source, dest in ((all_apps, apps), (apps, settings)):
        store.add_transition(source, None, dest, action="key:back", note="return")
    return loop, settings, apps, all_apps, battery


def test_depth_band_keeps_active_shallow_task_through_visible_intermediate(settings_traversal):
    loop, settings, apps, all_apps, battery = settings_traversal
    store = loop.store
    deep = store.add_task(all_apps, "Open the VLC app details")
    shallow = store.add_task(battery, "Check available battery usage options")
    store.data["active_task_id"] = deep["id"]
    loop.call_model.side_effect = [
        {"action": "key", "keys": ["back"]}, {"change": "return", "dest_region": apps},
        {"action": "key", "keys": ["back"]}, {"change": "return", "dest_region": settings},
    ]

    first = loop.step()
    assert (first["status"], first["task"], first["visible_regions"]) == ("step_done", shallow["id"], [apps])
    assert store.data["active_task_id"] == shallow["id"]
    intermediate = store.add_task(apps, "Inspect default-app options")

    second = loop.step()
    assert (second["status"], second["task"], second["visible_regions"]) == ("step_done", shallow["id"], [settings])
    assert store.data["active_task_id"] == shallow["id"]
    assert all(task["status"] == "pending" for task in (shallow, intermediate, deep))


def test_depth_band_yields_when_shallow_navigation_stalls(settings_traversal):
    loop, _, _, all_apps, battery = settings_traversal
    store = loop.store
    shallow = store.add_task(battery, "Check available battery usage options")
    shallow["history"] = [{"nav_dist_before": 3, "no_change": True} for _ in range(5)]
    store.data["active_task_id"] = shallow["id"]
    deep = store.add_task(all_apps, "Open the VLC app details")

    result = loop.step()
    assert (result["status"], result["task"]) == ("task_done_no_action", deep["id"])
    assert shallow["status"] == "pending"
    assert loop.step()["status"] == "paused_navigation_stalled"
    loop.call_model.assert_called_once()


def test_shallow_wave_audit_adds_tasks_before_deeper_band_and_runs_once(settings_traversal, monkeypatch):
    loop, settings, apps, all_apps, battery = settings_traversal
    store = loop.store
    battery_entry = store.add_or_merge_control(settings, "Battery")["id"]
    store.add_or_merge_control(apps, "Default apps")
    deep_control = store.add_or_merge_control(all_apps, "VLC")["id"]
    shallow = store.add_task(battery, "Check available battery usage options")
    deep = store.add_task(all_apps, "Open the VLC app details", deep_control)
    audit = Mock(wraps=loop._audit_gaps)
    monkeypatch.setattr(loop, "_audit_gaps", audit)
    loop.call_model.side_effect = [
        {"action": "none"},
        {"tasks": [
            {"region_id": settings, "control_id": battery_entry, "question": "Check the Battery entry"},
            {"region_id": all_apps, "control_id": deep_control, "question": "Check VLC controls"},
        ]},
        {"action": "none"},
        {"action": "none"},
    ]

    assert loop.step()["task"] == shallow["id"]
    audit.assert_not_called()
    result = loop.step()
    assert (result["status"], result["tasks_added"]) == ("audited_local", 1)
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["shallow_audit_done"] is True
    assert saved.get("gap_audits_done", 0) == 0
    [missed] = store.pending_tasks(settings)
    assert missed["control_id"] == battery_entry
    assert loop.step()["task"] == missed["id"]
    assert loop.step()["task"] == deep["id"]
    assert [call.args[0]["stage"] for call in loop.call_model.call_args_list] == [
        "act", "audit_gaps", "act", "act",
    ]
    audit.assert_called_once_with(scope_regions=[settings, apps])


@pytest.mark.parametrize("known_dialog", [False, True], ids=["new-dialog", "renamed-known-dialog"])
def test_cross_region_continuation_survives_multistep_actions_and_return(settings_traversal, known_dialog):
    loop, settings, apps, source, _ = settings_traversal
    store = loop.store
    store.add_or_merge_control(settings, "Settings search")
    task = store.add_task(source, "Verify what changes after confirming uninstall")
    peer = store.add_task(source, "Check application details")
    existing = store.add_or_get_region("Uninstall confirmation") if known_dialog else None
    loop.max_gap_audits = 0
    loop.screenshot_fn.side_effect = lambda path: Image.new(
        "L", (64, 64), loop.execute_action_fn.call_count * 40,
    ).save(path)
    loop.call_model.side_effect = [
        {"action": "key", "keys": ["delete"]},
        {"change": "open", "dest_region": "Remove application", "effective": True, "task_done": False},
    ]

    opened = loop.step()
    placeholder = opened["region"]
    assert (opened["status"], opened["task"], opened["visible_regions"]) == ("step_done", task["id"], [placeholder])
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["active_task_id"] == task["id"]
    assert task["status"] == "pending"
    assert task["continuation_region"] == placeholder
    assert "continuation_steps" not in task
    task["continuation_steps"] = 2  # Old snapshots can already carry the former limit.

    dialog = existing["id"] if existing is not None else placeholder
    loop.max_gap_audits = 2
    loop.call_model.side_effect = [
        {"region_match": dialog, "region_name": "Uninstall confirmation", "controls": [{"name": "Continue"}]},
        {"tasks": []},
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": True, "visible_regions": [dialog, source]},
        {"action": "key", "keys": ["enter"]},
        {"change": "same", "effective": True, "visible_regions": [dialog, source, settings]},
        {"action": "key", "keys": ["esc"]},
        {"change": "return", "effective": True, "dest_region": settings, "continue_in_dest": True},
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": True, "visible_regions": [settings]},
        {"action": "key", "keys": ["esc"]},
        {"change": "return", "effective": True, "dest_region": apps, "continue_in_dest": False,
         "visible_regions": [settings]},
        {"action": "none", "reason": "The search options are visible"},
    ]
    assert loop.step()["status"] == "inspected"
    assert task["continuation_region"] == dialog
    assert loop.step()["status"] == "proposed"
    proposal = loop.call_model.call_args.args[0]
    assert proposal["stage"] == "propose_tasks"
    prompt = proposal["user_prompt"]
    notice = (
        "当前正由活跃任务在此区块续接（请勿为同一操作重复提题，只为本页其他独立未知提题）：\n"
        f"- {task['id']} [{source}->{dialog}] {task['question']}"
    )
    assert notice in prompt
    assert prompt.index(notice) < prompt.index(f"- {peer['id']} [{source}] {peer['question']}")
    assert prompt.count(task["question"]) == 1

    assert loop.step()["task"] == task["id"]
    assert task["continuation_region"] == dialog
    assert not store.data.get("shallow_audit_done")
    shallow = store.add_task(settings, "Check the settings search options")
    task["initial_action"] = {"action": "key", "keys": ["delete"]}
    loop.anchor_check_fn = Mock(return_value=True)

    assert loop.step()["task"] == task["id"]
    loop.anchor_check_fn.assert_not_called()
    assert task["status"] == "pending"
    assert task["continuation_region"] == dialog
    assert loop.step()["task"] == task["id"]
    assert settings == "r0001" and task["continuation_region"] == settings
    assert loop.step()["task"] == task["id"]
    assert task["continuation_region"] == settings
    assert loop.step()["task"] == task["id"]
    assert "continuation_region" not in task
    assert task["continuation_steps"] == 2
    assert loop.step()["task"] == shallow["id"]

    traces = [json.loads(line) for line in loop.trace_path.read_text(encoding="utf-8").splitlines()]
    assert [entry["nav_dist_before"] for entry in traces[3:8]] == [0] * 5
    calls = [call.args[0] for call in loop.call_model.call_args_list]
    assert [call["stage"] for call in calls] == [
        "act", "update", "inspect", "propose_tasks", *(["act", "update"] * 5), "act",
    ]
    for act_request in (calls[4], calls[6]):
        assert f"[{dialog}] Uninstall confirmation" in act_request["user_prompt"]
        assert "导航提示" not in act_request["user_prompt"]


def test_in_region_skip_retries_once_after_another_action_changes_the_frame(tmp_path):
    execute_action = Mock(return_value={"exit_code": 0})

    def screenshot(path):
        frame = Image.new("RGB", (64, 64))
        if execute_action.call_count >= 2:
            frame.putpixel((0, 0), (0, 0, 1))
        frame.save(path)

    first_reason = "The editor is still in selection mode"
    retry_reason = "The editor cannot enter edit mode"
    loop = TraversalLoop(
        tmp_path, app_name="Editor", screenshot_fn=screenshot, execute_action_fn=execute_action,
        call_model=Mock(side_effect=[
            {"action": "skip", "reason": first_reason},
            {"action": "key", "keys": ["tab"]}, {"change": "same", "effective": False},
            {"action": "key", "keys": ["escape"]}, {"change": "same", "effective": True},
            {"action": "skip", "reason": retry_reason},
        ]),
    )
    store = loop.store
    region = store.add_or_get_region("Editor")
    region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [region["id"]]
    blocked = store.add_task(region["id"], "Create a sample paragraph", phase="setup")
    other = store.add_task(region["id"], "Inspect editor modes")
    store.data["active_task_id"] = blocked["id"]

    assert loop.step() == {
        "status": "task_deferred", "task": blocked["id"], "reason": first_reason, "calls_used": 1,
    }
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["active_task_id"] is None
    assert saved["tasks"][blocked["id"]]["deferred_skip_pending"] is True
    assert blocked["status"] == "pending"
    assert blocked["deferred_skip_seq"] == store.data["action_seq"] == 0
    execute_action.assert_not_called()

    assert loop.step()["task"] == other["id"]
    assert store.data["action_seq"] == 1
    assert loop.step()["task"] == other["id"]  # A new action with identical RGB pixels leaves it yielded.
    assert store.data["action_seq"] == 2
    assert blocked["deferred_skip_pending"] is True

    skipped = loop.step()
    assert (skipped["status"], skipped["task"]) == ("task_skipped", blocked["id"])
    assert (blocked["status"], blocked["answer"]) == ("skipped", retry_reason)
    assert other["status"] == "pending"
    assert not (blocked.keys() & {
        "deferred_skip_pending", "deferred_skip_frame", "deferred_skip_vis",
        "deferred_skip_reason", "deferred_skip_seq",
    })
    assert execute_action.call_count == store.data["action_seq"] == 2


def test_all_deferred_tasks_are_skipped_when_no_runnable_task_can_change_the_screen(tmp_path):
    loop = TraversalLoop(
        tmp_path, app_name="Editor", screenshot_fn=Mock(), execute_action_fn=Mock(),
        call_model=Mock(side_effect=[
            {"action": "skip", "reason": "Selection mode"},
            {"action": "skip", "reason": "Read-only mode"},
            {"tasks": []},
        ]),
    )
    store = loop.store
    region = store.add_or_get_region("Editor")
    region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [region["id"]]
    first = store.add_task(region["id"], "Edit sample text")
    second = store.add_task(region["id"], "Clear sample text")

    for task in (first, second):
        deferred = loop.step()
        assert (deferred["status"], deferred["task"]) == ("task_deferred", task["id"])
    assert loop.step()["status"] == "task_skipped"
    assert loop.call_model.call_count == 2
    loop.execute_action_fn.assert_not_called()
    assert store.pending_tasks() == []
    saved = json.loads(store.path.read_text(encoding="utf-8"))["tasks"]
    assert [(t["status"], t["answer"]) for t in saved.values()] == [
        ("skipped", "Selection mode"), ("skipped", "Read-only mode"),
    ]
    assert loop.step()["status"] == "complete"


def test_global_completion_requires_an_empty_audit_for_the_current_scope(tmp_path):
    model = Mock(side_effect=[{"tasks": [{"region_id": "unknown", "control_id": "missing", "question": "?"}]},
                              {"tasks": []}, {"tasks": []}])
    def open_loop(scope):
        return TraversalLoop(tmp_path, app_name="Viewer", call_model=model, scope=scope,
                             screenshot_fn=Mock(), execute_action_fn=Mock())

    loop = open_loop("Whole application")
    # Older graphs may have reached the old two-audit ceiling, or have an unscoped completion flag.
    loop.store.data.update(gap_audits_done=2, gap_audits_complete=True)
    loop.store.save()
    assert loop._audit_gaps()["status"] == "audit_failed"
    assert not loop.store.data.get("gap_audits_complete")
    assert loop._audit_gaps()["status"] == "complete"
    assert open_loop("Whole application")._audit_gaps()["status"] == "complete"
    assert model.call_count == 2
    assert open_loop("Expanded scope")._audit_gaps()["status"] == "complete"
    assert model.call_count == 3
    resumed = open_loop("Expanded scope")
    region = resumed.store.add_or_get_region("Newly identified view")
    resumed.store.add_task(region["id"], "Which operations become available?")
    assert not resumed.store.data.get("gap_audits_complete")
    assert "gap_audit_scope" not in resumed.store.data
    assert parse_reply("audit_gaps", {"tasks": [None]})[0] is None


def test_act_lists_only_terminal_evidence_for_its_registered_control(tmp_path):
    model = Mock(return_value={"action": "none", "reason": "The current panel shows three columns."})
    loop = TraversalLoop(tmp_path, app_name="Viewer", screenshot_fn=Mock(), execute_action_fn=Mock(),
                         call_model=model)
    store = loop.store
    pane = store.add_or_get_region("Columns")
    rid = pane["id"]
    pane.update(inspected=True, proposed=True)
    store.data.update(visible_regions=[rid], entry_regions=[rid])
    cid = store.add_or_merge_control(rid, "Column chooser")["id"]
    other = store.add_or_merge_control(rid, "Sort")["id"]
    skipped = store.add_task(rid, "Can the chooser be expanded?", cid)
    skipped["history"] = [{"action": "left_click", "target": "Chevron", "answer": "The list stayed closed."}]
    store.finish_task(skipped["id"], "skipped", "max_task_attempts_reached")
    visible = store.add_task(rid, "Is the chooser visible?", cid)
    store.finish_task(visible["id"], "done", "The chooser was already visible.")
    unrelated = store.add_task(rid, "Sort the columns?", other)
    store.finish_task(unrelated["id"], "done", "Unrelated sort result")
    current = store.add_task(rid, "How many columns are visible now?", cid)

    result = loop.step()
    prompt = model.call_args.args[0]["user_prompt"]
    assert skipped["id"] + " [已跳过]" in prompt and "max_task_attempts_reached" in prompt
    assert '"action":"left_click","target":"Chevron"' in prompt and "动作后的更新记录：The list stayed closed." in prompt
    assert visible["id"] + " [已完成]" in prompt and "The chooser was already visible. | 本任务无已记录动作" in prompt
    assert "Unrelated sort result" not in prompt
    assert result["status"] == "task_done_no_action" and current["status"] == "done"
    loop.execute_action_fn.assert_not_called()

    for mode in ("inspect", "propose_tasks", "update"):
        assert "The list stayed closed." not in render_context(store.data, mode=mode, focus_region=rid)
    assert "The list stayed closed." not in render_context(store.data, mode="act", focus_region=None)
    assert "The list stayed closed." not in render_context(store.data, mode="act", focus_region=rid, task_region=rid)


def test_audit_keeps_last_observation_with_skipped_task_reason(tmp_path):
    loop = TraversalLoop(tmp_path, app_name="Viewer", screenshot_fn=Mock(), execute_action_fn=Mock(), call_model=Mock())
    store = loop.store
    first = store.add_or_get_region("Tools")
    second = store.add_or_get_region("Page")
    first["inspected"] = second["inspected"] = True
    control = store.add_or_merge_control(first["id"], "Filter")
    task = store.add_task(first["id"], "Can filtering be enabled?", control["id"])
    task["history"] = [
        {"action": "left_click", "answer": "First uninformative attempt."},
        {"action": "key", "keys": ["ESC"], "answer": "Returned to the page; no filter was enabled."},
    ]
    store.finish_task(task["id"], "skipped", "consecutive_no_change_limit_reached")
    context = render_global_audit_context(store.data)
    assert task["id"] + " [已跳过]" in context
    assert "consecutive_no_change_limit_reached" in context and '"keys":["ESC"]' in context
    assert "Returned to the page; no filter was enabled." in context
    assert "First uninformative attempt." not in context
    assert task["id"] not in render_global_audit_context(store.data, scope_regions=[second["id"]])


def test_explicit_gap_audit_limit_stops_without_completing_graph(tmp_path):
    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Viewer", call_model=model, max_gap_audits=2,
                         screenshot_fn=Mock(), execute_action_fn=Mock())
    loop.store.data["gap_audits_done"] = 2
    result = loop._audit_gaps()
    assert (result["status"], result["error"]) == ("budget_exhausted", "gap_audit_limit")
    assert not loop.store.data.get("gap_audits_complete")
    model.assert_not_called()


def test_action_sequence_counts_confirmed_execution_once_across_settlement_retry(tmp_path):
    def screenshot(path):
        Image.new("RGB", (64, 64)).save(path)

    loop_args = dict(
        app_name="Editor", screenshot_fn=screenshot, execute_action_fn=Mock(return_value={"exit_code": 0}),
        call_model=Mock(side_effect=[
            {"action": "key", "keys": ["tab"]}, {}, {},
            {"change": "same", "task_done": True, "answer": "Focus moved to the next field"},
        ]),
    )
    loop = TraversalLoop(tmp_path, **loop_args)
    region = loop.store.add_or_get_region("Editor")
    region.update(inspected=True, proposed=True)
    loop.store.data["visible_regions"] = [region["id"]]
    task = loop.store.add_task(region["id"], "Check tab order")

    assert loop.step()["status"] == "update_failed"
    assert loop.store.data["action_seq"] == 1
    resumed = TraversalLoop(tmp_path, **loop_args)
    assert resumed.store.data["action_seq"] == 1
    result = resumed.step()
    assert (result["status"], result["actions_executed"]) == ("step_done", 0)
    assert resumed.store.data["tasks"][task["id"]]["status"] == "done"
    assert resumed.store.data["action_seq"] == 1
    loop_args["execute_action_fn"].assert_called_once()


@pytest.mark.parametrize("case", ["static", "late", "late-at-call-limit", "late-timeout"])
def test_delayed_gui_change_uses_original_action_once(tmp_path, case):
    frames = []
    execute = Mock(return_value={"exit_code": 0})
    updates = []

    def capture(path):
        # One source frame, one immediate action result, one post-update observation.
        color = 255 if len(frames) == 2 and case != "static" else 0
        Image.new("L", (64, 64), color).save(path)
        frames.append(str(path))

    def model(request):
        if request["stage"] == "act":
            return {"action": "left_click", "control_id": control["id"], "coordinate": [32, 32]}
        assert request["stage"] == "update"
        updates.append(request["screenshots"])
        assert _action_summary(request)["before_frame"] == frames[0]
        if len(updates) == 1:
            return {"change": "same", "effective": False}
        if len(updates) == 2 and case == "late-timeout":
            raise requests.Timeout()
        return {"change": "open", "effective": True, "dest_region": "Profile", "task_done": True,
                "answer": "Profile options are visible"}

    args = dict(app_name="Editor", screenshot_fn=capture, execute_action_fn=execute, call_model=model)
    loop = TraversalLoop(tmp_path, max_calls=2 if case == "late-at-call-limit" else 4, **args)
    source = loop.store.add_or_get_region("Home")
    source.update(inspected=True, proposed=True)
    loop.store.data["visible_regions"] = [source["id"]]
    control = loop.store.add_or_merge_control(source["id"], "Show profile")
    task = loop.store.add_task(source["id"], "Which profile options are visible?", control["id"])
    loop.store.save()

    if case == "late-timeout":
        with pytest.raises(RuntimeError, match="Timeout"):
            loop.step()
    else:
        result = loop.step()
    if case in ("late-at-call-limit", "late-timeout"):
        if case == "late-at-call-limit":
            assert result["status"] == "budget_exhausted" and loop.calls_used == 2
        lock = json.loads(loop.lock_path.read_text())
        assert lock["before_frame"] == frames[0]
        assert lock["after_frame"] == lock["checked_after_frame"] == frames[2]
        loop = TraversalLoop(tmp_path, max_calls=1, **args)
        result = loop.step()
        assert result["actions_executed"] == 0 and loop.calls_used == 1

    assert len(frames) == 3 and updates[0][1] == frames[1]
    assert all(pair[0] != frames[0] and not Path(pair[0]).exists() for pair in updates)
    execute.assert_called_once()
    assert result["status"] == "step_done" and not loop.lock_path.exists()
    data = json.loads(loop.store.path.read_text())
    assert data["action_seq"] == 1
    saved_task = data["tasks"][task["id"]]
    assert saved_task["total_steps"] == saved_task["attempts"] == len(saved_task["history"]) == 1
    edges = data["regions"][source["id"]]["transitions"]
    if case == "static":
        assert len(updates) == 1 and saved_task["status"] == "pending"
        assert not edges and data["visible_regions"] == [source["id"]]
    else:
        assert all(pair[1] == frames[2] for pair in updates[1:])
        assert len(updates) == (3 if case == "late-timeout" else 2)
        assert saved_task["status"] == "done" and len(edges) == 1
        target = edges[0]["to_region"]
        assert data["visible_regions"] == [target] and data["regions"][target]["name"] == "Profile"


@pytest.mark.parametrize("distance", [None, 1], ids=["no-known-path", "known-path"])
def test_navigation_steps_do_not_exhaust_task_limits(tmp_path, distance):
    call_model = Mock(side_effect=[
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": False},
    ] * 5)
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=Mock(return_value={"exit_code": 0}),
                         max_task_attempts=2)
    store = loop.store
    start = store.add_or_get_region("Form")
    start.update(inspected=True, proposed=True)
    target = store.add_or_get_region("Canvas")
    store.data["visible_regions"] = [start["id"]]
    if distance is not None:
        save = store.add_or_merge_control(start["id"], "Save")
        store.add_transition(start["id"], save["id"], target["id"], action="left_click")
    task = store.add_task(target["id"], "Check canvas filters")
    task.update(attempts=1, total_steps=5, history=[{"action": "key", "change": "same"} for _ in range(5)])

    for total_steps in range(6, 11):
        result = loop.step()
        assert (result["status"], result["task"]) == ("step_done", task["id"])
        assert (task["status"], task["attempts"], task["total_steps"]) == ("pending", 1, total_steps)
    assert [h["nav_dist_before"] for h in task["history"]] == [distance] * 5
    assert all(h["no_change"] is True for h in task["history"])

    prompt = call_model.call_args_list[0].args[0]["user_prompt"]
    assert (
        "若为补齐活跃任务的必要前提而进入并填写了表单，先保存或确认使前提生效，再继续原任务。"
        "仅在误入或只需只读查看时，用不提交的取消或返回离开表单。"
    ) in prompt
    if distance is None:
        assert "从当前可见区块暂无已登记正向路径" in prompt
    else:
        assert f"候选下一跳：from_region={start['id']}，from_control={save['id']} Save" in prompt

    assert loop.run(max_steps=3) == [{"status": "paused_navigation_stalled", "calls_used": 10}]
    assert task["status"] == "pending"


@pytest.mark.parametrize("engaged", [True, False], ids=["engaged-in-task-region", "first-time-navigation"])
def test_cross_region_task_settlement_records_model_completion(tmp_path, engaged):
    call_model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Clock", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=Mock(return_value={"exit_code": 0}))
    store = loop.store
    editor = store.add_or_get_region("Alarm editor")
    dialog = store.add_or_get_region("Repeat dialog")
    for region in (editor, dialog):
        region.update(inspected=True, proposed=True)
    store.add_transition(dialog["id"], None, editor["id"], action="key:esc", note="return")
    task = store.add_task(editor["id"], "Check the repeat options")

    if engaged:
        store.data["visible_regions"] = [editor["id"]]
        call_model.side_effect = [
            {"action": "key", "keys": ["enter"]},
            {"change": "open", "dest_region": dialog["id"], "task_done": False},
        ]
        assert loop.step()["status"] == "step_done"
        assert (task["status"], task["attempts"]) == ("pending", 1)
        assert store.data["visible_regions"] == [dialog["id"]]
        call_model.side_effect = [
            {"action": "key", "keys": ["down"]},
            {"change": "same", "task_done": True, "answer": "Repeat options are visible."},
        ]
    else:
        store.data["visible_regions"] = [dialog["id"]]
        call_model.side_effect = [
            {"action": "key", "keys": ["esc"]},
            {"change": "return", "dest_region": editor["id"], "task_done": True},
        ]

    result = loop.step()

    assert result["status"] == "step_done"
    assert result["region"] == (dialog["id"] if engaged else editor["id"])
    expected_status = "done" if engaged else "pending"
    assert task["status"] == expected_status
    trace = [json.loads(line) for line in loop.trace_path.read_text(encoding="utf-8").splitlines()]
    assert trace[-1]["vis_before"] == [dialog["id"]]
    assert trace[-1]["nav_dist_before"] == (0 if engaged else 1)
    assert trace[-1]["attempts"] == (2 if engaged else 0)
    assert trace[-1]["task_done"] is True
    assert trace[-1]["task_status"] == expected_status
    if engaged:
        assert trace[0]["task_done"] is False
        assert "continuation_region" not in task
        assert "continuation_steps" not in task


def test_in_region_steps_still_exhaust_task_attempts(tmp_path):
    call_model = Mock(side_effect=[
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": True},
    ] * 2)
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=Mock(return_value={"exit_code": 0}),
                         max_task_attempts=2)
    region = loop.store.add_or_get_region("Canvas")
    region.update(inspected=True, proposed=True)
    loop.store.data["visible_regions"] = [region["id"]]
    loop.store.data["consecutive_stalled_tasks"] = 1
    task = loop.store.add_task(region["id"], "Check canvas filters")

    for attempt in (1, 2):
        result = loop.step()
        assert (result["status"], result["task"]) == ("step_done", task["id"])
        assert task["attempts"] == task["total_steps"] == attempt
        assert task["status"] == "pending"
    assert [h["nav_dist_before"] for h in task["history"]] == [0, 0]

    assert loop.step() == {
        "status": "task_skipped", "task": task["id"], "error": "max_task_attempts", "calls_used": 4,
    }
    assert (task["status"], task["answer"]) == ("skipped", "max_task_attempts_reached")
    assert loop.store.data["consecutive_stalled_tasks"] == 1


def test_second_consecutive_stall_pauses_pending_task_and_resumes(tmp_path):
    call_model = Mock(side_effect=[
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": False},
    ] * 6 + [
        {"action": "key", "keys": ["enter"]},
        {"change": "same", "effective": True},
    ])
    execute_action = Mock(return_value={"exit_code": 0})
    loop_args = dict(app_name="Editor", call_model=call_model,
                     screenshot_fn=Mock(), execute_action_fn=execute_action)
    loop = TraversalLoop(tmp_path, **loop_args)
    store = loop.store
    region = store.add_or_get_region("Canvas")
    region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [region["id"]]
    first = store.add_task(region["id"], "Check canvas filters")
    second = store.add_task(region["id"], "Check canvas shortcuts")

    assert [loop.step()["status"] for _ in range(2)] == ["step_done", "step_done"]
    assert loop.step() == {
        "status": "task_skipped", "task": first["id"], "error": "consecutive_no_change",
        "actions_executed": 1, "cache_hit": False, "calls_used": 6,
    }
    assert (first["status"], first["answer"]) == ("skipped", "consecutive_no_change_limit_reached")
    assert store.data["consecutive_stalled_tasks"] == 1
    assert store.data["active_task_id"] is None
    assert not loop.lock_path.exists()

    results = loop.run(max_steps=5)
    assert [result["status"] for result in results] == ["step_done", "step_done", "paused_window_unresponsive"]
    assert results[-1] == {
        "status": "paused_window_unresponsive", "task": second["id"],
        "actions_executed": 1, "cache_hit": False, "calls_used": 12,
    }
    assert execute_action.call_count == 6
    assert not loop.lock_path.exists()

    resumed = TraversalLoop(tmp_path, **loop_args)
    saved = resumed.store.data
    saved_task = saved["tasks"][second["id"]]
    assert saved["active_task_id"] == second["id"]
    assert saved["consecutive_stalled_tasks"] == 0
    assert (saved_task["status"], saved_task["attempts"]) == ("pending", 3)
    assert all(h["no_change"] is True and h["nav_dist_before"] == 0 for h in saved_task["history"])

    result = resumed.step()

    assert (result["status"], result["task"], result["actions_executed"]) == ("step_done", second["id"], 1)
    assert execute_action.call_count == 7
    assert execute_action.call_args.args[0]["keys"] == ["enter"]
    assert (saved_task["status"], saved_task["attempts"]) == ("pending", 4)
    assert not saved_task["history"][-1].get("no_change")


def test_desktop_two_unchanged_actions_focus_and_reinspect_dialog(tmp_path):
    model = Mock(side_effect=[
        {"action": "key", "keys": ["tab"]},
        {"change": "same", "effective": False},
    ] * 2 + [
        {"region_name": "Open Folder"},
    ])
    execute = Mock(return_value={"exit_code": 0})
    focus_dialog = Mock(return_value=True)

    def screenshot(path):
        color = "blue" if focus_dialog.called else "white"
        Image.new("RGB", (48, 24), color).save(path)

    loop = TraversalLoop(tmp_path, app_name="Editor", screenshot_fn=screenshot, execute_action_fn=execute,
                         call_model=model, focus_dialog_fn=focus_dialog)
    region = loop.store.add_or_get_region("Editor")
    region.update(inspected=True, proposed=True)
    loop.store.data["visible_regions"] = [region["id"]]
    task = loop.store.add_task(region["id"], "Find the folder selection options")

    assert loop.step()["status"] == "step_done"
    focus_dialog.assert_not_called()
    assert loop.step()["status"] == "step_done"
    focus_dialog.assert_called_once_with()
    assert not loop.store.data["visible_regions"] and task["status"] == "pending"
    assert not region["transitions"]
    result = loop.step()
    assert result["status"] == "inspected"
    request = model.call_args.args[0]
    assert request["stage"] == "inspect"
    with Image.open(request["screenshots"][0]) as image:
        assert image.getpixel((0, 0)) == (0, 0, 255)
    assert loop.store.data["regions"][result["region"]]["name"] == "Open Folder"
    assert execute.call_count == 2


@pytest.mark.parametrize(("phase", "other_phase", "resume"), [
    ("setup", "normal", "visible"),
    ("setup", "cleanup", "visible"),
    ("normal", "cleanup", "closer"),
    ("cleanup", "cleanup", "visible"),
])
def test_stalled_navigation_yields_then_resumes(tmp_path, phase, other_phase, resume):
    call_model = Mock(return_value={"action": "none"})
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=Mock())
    store = loop.store
    start, nearer, target = [store.add_or_get_region(name) for name in ("Toolbar", "Canvas", "Filters")]
    for region in (start, nearer, target):
        region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [start["id"]]
    store.add_transition(start["id"], None, nearer["id"], action="key:tab")
    store.add_transition(nearer["id"], None, target["id"], action="key:enter")
    stalled = store.add_task(target["id"], "Check filter settings", phase=phase)
    stalled["history"] = [
        {"action": "key", "nav_dist_before": distance, "no_change": True}
        for distance in (None, 3, 2, 3, 3)
    ]
    other = store.add_task(nearer["id"], "Check canvas settings", phase=other_phase)
    store.data["active_task_id"] = stalled["id"]

    result = loop.step()
    assert (result["status"], result["task"]) == ("task_done_no_action", other["id"])
    assert stalled["status"] == "pending"

    store.data["active_task_id"] = stalled["id"]
    assert loop.run(max_steps=3) == [{"status": "paused_navigation_stalled", "calls_used": 1}]
    call_model.assert_called_once()
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["active_task_id"] is None
    assert saved["tasks"][stalled["id"]]["status"] == "pending"

    store.data["visible_regions"] = [target["id"] if resume == "visible" else nearer["id"]]
    result = loop.step()
    assert (result["status"], result["task"]) == ("task_done_no_action", stalled["id"])


@pytest.mark.parametrize("changed_outcome", [False, True])
def test_action_selection_shows_repeated_unresolved_exits_only_on_matching_frames(tmp_path, changed_outcome):
    def screenshot(path):
        Image.new("RGB", (80, 80), "white").save(path)

    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Library", call_model=model,
                         screenshot_fn=screenshot, execute_action_fn=Mock())
    region = loop.store.add_or_get_region("Catalog")
    region.update(inspected=True, proposed=True)
    rid = region["id"]
    cid = loop.store.add_or_merge_control(rid, "More information")["id"]
    loop.store.data["visible_regions"] = [rid]
    task = loop.store.add_task(rid, "Which details can I read here?", cid)
    before = str(tmp_path / "catalog.png")
    screenshot(before)
    for index in range(2):
        after = str(tmp_path / f"destination_{index}.png")
        Image.new("RGB", (80, 80), "red" if changed_outcome and index else "blue").save(after)
        model.side_effect = [{"change": "external", "effective": True, "task_done": False},
                             {"change": "return", "effective": True, "dest_region": rid, "visible_regions": [rid]}]
        common = dict(receipt={"exit_code": 0}, cache_hit=False)
        loop._settle_update(**common, tid=task["id"], act_focus=rid, frame=before, after_frame=after,
                            act={"action": "left_click", "control_id": cid, "coordinate": [40, 40]},
                            nav_dist_before=0, attempts_before=index)
        loop._settle_update(**common, tid="", act_focus="", frame=after, after_frame=before,
                            act={"action": "key", "keys": ["BACK"]}, nav_dist_before=None, attempts_before=None)

    model.side_effect = [{"action": "skip", "reason": "The app opens an external service."}]
    assert loop.step()["status"] == "task_skipped"
    request = model.call_args.args[0]
    assert request["stage"] == "act"
    assert request["screenshots"][1:] == ([] if changed_outcome else [before, after])
    assert ("图1是当前画面" in request["user_prompt"]) is not changed_outcome
    loop.execute_action_fn.assert_not_called()


def test_external_recovery_keeps_collecting_entry_regions_until_in_app_action(tmp_path):
    call_model = Mock(side_effect=[
        {"action": "key", "keys": ["esc"]},
        {"change": "return", "dest_region": "Canvas"},
        {"region_name": "Canvas", "other_visible_regions": ["Toolbar"]},
        {"region_name": "Toolbar", "other_visible_regions": ["Canvas", "Sidebar"]},
        {"region_name": "Sidebar", "other_visible_regions": ["Canvas", "Toolbar"]},
        {"action": "key", "keys": ["ctrl", ","]},
        {"change": "open", "dest_region": "Settings"},
        {"region_name": "Settings"},
    ])
    execute_action = Mock(return_value={"exit_code": 0})
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=Mock(), execute_action_fn=execute_action)
    canvas = loop.store.add_or_get_region("Canvas")["id"]
    data = loop.store.data
    data["external_overlay"] = True

    assert loop.step()["status"] == "step_done"
    assert execute_action.call_args.args[0]["keys"] == ["esc"]
    assert data["first_action_done"] is False
    assert data["entry_regions"] == []

    assert loop.step()["status"] == "inspected"
    assert [data["regions"][rid]["name"] for rid in data["entry_regions"]] == ["Canvas", "Toolbar"]
    assert loop.step()["status"] == "inspected"
    assert [data["regions"][rid]["name"] for rid in data["entry_regions"]] == ["Canvas", "Toolbar", "Sidebar"]
    assert loop.step()["status"] == "inspected"
    entry_regions = data["entry_regions"].copy()

    loop.store.add_task(canvas, "Open settings")
    assert loop.step()["status"] == "step_done"
    assert data["first_action_done"] is True
    assert loop.step()["status"] == "inspected"
    assert data["regions"][data["visible_regions"][0]]["name"] == "Settings"
    assert data["entry_regions"] == entry_regions


@pytest.mark.parametrize("same_pixels", [True, False], ids=["identical-rgb", "different-rgb"])
def test_open_edge_requires_different_frames_without_hiding_visible_regions(tmp_path, same_pixels):
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    frame = Image.new("RGB", (64, 64))
    frame.save(before)
    if not same_pixels:
        # A top-row color change that produces no grayscale difference.
        frame.putpixel((0, 0), (0, 0, 1))
    frame.save(after)
    effect = _measure_effect(str(before), str(after), None)
    assert effect["identical"] is same_pixels
    assert effect["changed_pixels"] == 0

    call_model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=call_model,
                         screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    source = store.add_or_get_region("Canvas")
    dest = store.add_or_get_region("Tools")
    call_model.return_value = {"change": "open", "dest_region": dest["id"], "visible_regions": [source["id"]]}
    store.data["visible_regions"] = [source["id"]]
    store.data["consecutive_stalled_tasks"] = 1

    result = loop._settle_update(
        tid="", act_focus=source["id"], act={"action": "key", "keys": ["tab"]},
        frame=str(before), after_frame=str(after), receipt={"exit_code": 0}, cache_hit=False,
        nav_dist_before=0, attempts_before=None,
    )

    assert result["status"] == "step_done"
    assert result["visible_regions"] == [dest["id"], source["id"]]
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["visible_regions"] == result["visible_regions"]
    assert saved["consecutive_stalled_tasks"] == int(same_pixels)
    edges = saved["regions"][source["id"]]["transitions"]
    assert edges == ([] if same_pixels else [{
        "from_control": None, "to_region": dest["id"], "action": "key:tab", "note": "",
    }])


def test_open_update_links_new_and_reopened_siblings_but_not_existing_foreground(tmp_path):
    before, after = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (48, 48), "black").save(before)
    Image.new("RGB", (48, 48), "white").save(after)
    call_model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Notes", call_model=call_model,
                         screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    source = store.add_or_get_region("Note list")["id"]
    opener = store.add_or_merge_control(source, "Open note")["id"]
    persistent = store.add_or_get_region("Status bar")["id"]
    reopened = store.add_or_get_region("Note outline")["id"]
    hidden_entry = store.add_or_get_region("App navigation")["id"]
    store.data["visible_regions"] = [source, persistent]
    store.data["entry_regions"] = [source, hidden_entry]
    call_model.return_value = {
        "change": "open", "effective": True, "actual_control_id": opener, "dest_region": "Note editor",
        "visible_regions": ["Markdown toolbar", persistent, reopened, hidden_entry],
    }

    result = loop._settle_update(
        tid="", act_focus=source, act={"action": "left_click", "coordinate": [15, 15]},
        frame=str(before), after_frame=str(after), receipt={"exit_code": 0}, cache_hit=False,
        nav_dist_before=0, attempts_before=None,
    )

    assert result["status"] == "step_done"
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    visible = saved["visible_regions"]
    assert [saved["regions"][rid]["name"] for rid in visible] == [
        "Note editor", "Markdown toolbar", "Status bar", "Note outline", "App navigation",
    ]
    assert saved["regions"][source]["transitions"] == [
        {"from_control": opener, "to_region": dest, "action": "left_click", "note": ""}
        for dest in (visible[0], visible[1], reopened)
    ]


def test_inspect_links_new_open_siblings_and_same_update_clears_edge(tmp_path):
    before, after = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (48, 48), "black").save(before)
    Image.new("RGB", (48, 48), "white").save(after)
    call_model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Notes", call_model=call_model,
                         screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    source = store.add_or_get_region("Note list")["id"]
    opener = store.add_or_merge_control(source, "Open history")["id"]
    existing = store.add_or_get_region("Status bar")["id"]
    store.data["visible_regions"] = [source, existing]
    store.data["first_action_done"] = True
    action = {"action": "left_click", "control_id": opener, "coordinate": [15, 15]}

    def settle(reply, *, unchanged=False):
        call_model.return_value = reply
        result = loop._settle_update(
            tid="", act_focus=source, act=action, frame=str(after if unchanged else before),
            after_frame=str(after), receipt={"exit_code": 0}, cache_hit=False,
            nav_dist_before=0, attempts_before=None,
        )
        assert result["status"] == "step_done"
        return result["region"]

    open_reply = {"change": "open", "effective": True, "dest_region": "History list",
                  "visible_regions": [source, existing]}
    opened = settle(open_reply)
    edge = (source, opener, "left_click", opened)
    assert loop._last_open_edge == edge
    call_model.return_value = {"region_match": opened, "region_name": "History list",
                               "other_visible_regions": [source, existing, "History sidebar"]}
    assert loop._inspect(opened, str(after))["status"] == "inspected"
    assert loop._last_open_edge is None
    sidebar = loop._resolve_region_ref("History sidebar", create=False)
    assert sidebar is not None
    expected_edges = [
        {"from_control": opener, "to_region": dest, "action": "left_click", "note": ""}
        for dest in (opened, sidebar)
    ]
    assert store.data["regions"][source]["transitions"] == expected_edges

    assert settle(open_reply) == opened
    assert loop._last_open_edge == edge
    settle({"change": "same", "effective": False}, unchanged=True)
    assert loop._last_open_edge is None
    call_model.return_value = {"region_match": opened, "region_name": "History list",
                               "other_visible_regions": ["History details"]}
    assert loop._inspect(opened, str(after))["status"] == "inspected"
    assert loop._resolve_region_ref("History details", create=False) in store.data["visible_regions"]
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["regions"][source]["transitions"] == expected_edges


def test_open_click_records_edge_only_with_evidenced_source_control(tmp_path):
    before, after = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (48, 48), "black").save(before)
    Image.new("RGB", (48, 48), "white").save(after)
    for case, point in (("miss", [40, 40]), ("overlap", [15, 15]), ("observed", [15, 15]),
                        ("unique", [25, 25]), ("explicit", [15, 15])):
        loop = TraversalLoop(tmp_path / case, app_name="Editor", screenshot_fn=None, execute_action_fn=None,
                             call_model=Mock(return_value={"change": "open", "effective": True, "dest_region": "Tools"}))
        store = loop.store
        source = store.add_or_get_region("Canvas")["id"]
        owner = store.add_or_merge_control(source, "Task owner", bbox=[0, 0, 20, 20])["id"]
        opener = store.add_or_merge_control(source, "Open tools", bbox=[10, 10, 30, 30])["id"]
        task = store.add_task(source, "Which tools are available?", owner)
        store.data["visible_regions"] = [source]
        action = {"action": "left_click", "coordinate": point}
        if case == "explicit":
            action["control_id"] = opener
            loop.call_model.return_value["actual_control_id"] = owner
        elif case == "observed":
            loop.call_model.return_value["actual_control_id"] = opener
        result = loop._settle_update(tid=task["id"], act_focus=source, act=action, frame=str(before),
                                     after_frame=str(after), receipt={"exit_code": 0}, cache_hit=False,
                                     nav_dist_before=0, attempts_before=0)

        assert result["status"] == "step_done"
        saved = json.loads(store.path.read_text())
        dest = result["region"]
        assert saved["visible_regions"][0] == dest and saved["regions"][dest]["name"] == "Tools"
        assert not saved["regions"][dest]["inspected"]
        entry, = saved["tasks"][task["id"]]["history"]
        assert (entry["action"], entry["coordinate"], entry["change"]) == ("left_click", point, "open")
        assert saved["regions"][source]["transitions"] == ([] if case in ("miss", "overlap") else [{
            "from_control": opener, "to_region": dest, "action": "left_click", "note": "",
        }]), case


@pytest.mark.parametrize("actual_cid", [" c0005 ", "", "c9999", "c0006", "c0001"],
                         ids=["observed", "empty", "unknown", "not-visible-before", "rejected-control"])
def test_missed_open_attributes_only_the_observed_edge(tmp_path, actual_cid):
    before, after = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (48, 48), "black").save(before)
    Image.new("RGB", (48, 48), "white").save(after)
    model = Mock()
    loop = TraversalLoop(tmp_path, app_name="Editor", screenshot_fn=None, execute_action_fn=None, call_model=model)
    store = loop.store
    source, sidebar, dest = [store.add_or_get_region(name)["id"] for name in ("Toolbar", "Sidebar", "Menu")]
    intended = store.add_or_merge_control(source, "Toolbar options", usage="Toolbar commands")["id"]
    store.data["next_ids"]["c"] = 5
    actual = store.add_or_merge_control(sidebar, "Sidebar options")["id"]
    hidden = store.add_or_merge_control(dest, "Menu item")["id"]
    assert (intended, actual, hidden) == ("c0001", "c0005", "c0006")
    task = store.add_task(source, "Which toolbar commands are available?", intended)
    store.data["visible_regions"] = [source, sidebar]
    model.return_value = {"change": "open", "effective": True, "target_matched": False, "actual_control_id": actual_cid,
                          "dest_region": dest, "visible_regions": [dest], "task_done": True, "answer": "Wrong answer",
                          "learned": [{"control_id": intended, "name": "Wrong", "usage": "Wrong usage"}]}

    action = {"action": "left_click", "control_id": intended, "coordinate": [24, 24]}
    result = loop._settle_update(tid=task["id"], act_focus=sidebar, act=action,
                                 frame=str(before), after_frame=str(after), receipt={"exit_code": 0},
                                 cache_hit=False, nav_dist_before=0, attempts_before=0)

    assert result["status"] == "step_done" and result["visible_regions"] == [dest]
    assert _action_summary(model.call_args.args[0])["source_control_region"] == f"{source} Toolbar"
    saved = json.loads(store.path.read_text())
    assert saved["tasks"][task["id"]]["status"] == "pending"
    intended_control = saved["controls"][intended]
    assert (intended_control["name"], intended_control["usage"]) == ("Toolbar options", "Toolbar commands")
    edges = [(rid, edge) for rid, region in saved["regions"].items() for edge in region["transitions"]]
    assert edges == ([(sidebar, {"from_control": actual, "to_region": dest, "action": "left_click", "note": ""})]
                     if actual_cid.strip() == actual else [])


def test_ineffective_same_does_not_infer_return_from_missing_foreground(tmp_path):
    before, after = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (48, 48), "black").save(before)
    Image.new("RGB", (48, 48), "white").save(after)
    loop = TraversalLoop(tmp_path, app_name="Editor", screenshot_fn=None, execute_action_fn=None, call_model=Mock())
    parent = loop.store.add_or_get_region("Canvas")["id"]
    dialog = loop.store.add_or_get_region("Tools")["id"]
    loop.store.data["visible_regions"] = [dialog, parent]
    loop.call_model.return_value = {"change": "same", "effective": False, "visible_regions": [parent]}
    result = loop._settle_update(tid="", act_focus=dialog, act={"action": "key", "keys": ["esc"]},
                                 frame=str(before), after_frame=str(after), receipt={"exit_code": 0},
                                 cache_hit=False, nav_dist_before=0, attempts_before=None)

    assert result["status"] == "step_done" and result["visible_regions"] == [parent]
    assert json.loads(loop.store.path.read_text())["regions"][dialog]["transitions"] == []


@pytest.mark.parametrize("change", ["return", "same"])
@pytest.mark.parametrize("restored_page", [False, True], ids=["single-visible-parent", "newly-visible-page"])
@pytest.mark.parametrize(("action", "keys", "edge_changes"), [
    ("key", ["ctrl", "a"], set()),
    ("key", ["esc"], {"return", "same"}),
    ("key", ["alt", "f4"], {"return", "same"}),
    ("key", [" ALT + Left "], {"return", "same"}),
    ("type", [], {"return"}),
])
def test_settlement_filters_return_edges_but_updates_visibility(tmp_path, change, restored_page,
                                                            action, keys, edge_changes):
    def call_model(request):
        assert request["stage"] == "update"
        return {
            "change": change, "dest_region": parent["id"] if change == "return" else "",
            "visible_regions": reported_vis, "effective": True,
        }

    loop = TraversalLoop(tmp_path, app_name="Clock", call_model=call_model,
                         screenshot_fn=None, execute_action_fn=None)
    parent = loop.store.add_or_get_region("Alarms")
    dialog = loop.store.add_or_get_region("Alarm editor")
    reported_vis = [parent["id"]]
    if restored_page:
        reported_vis.append(loop.store.add_or_get_region("Sidebar")["id"])
    loop.store.data["visible_regions"] = [dialog["id"]] if restored_page else [dialog["id"], parent["id"]]
    act = {"action": action, "keys": keys, "text": "Standup" if action == "type" else ""}

    result = loop._settle_update(
        tid="", act_focus=dialog["id"], act=act, frame="before.png", after_frame="after.png",
        receipt={"exit_code": 0}, cache_hit=False, nav_dist_before=0, attempts_before=None,
    )

    assert result["status"] == "step_done"
    assert result["visible_regions"] == reported_vis
    saved = json.loads(loop.store.path.read_text(encoding="utf-8"))
    assert saved["visible_regions"] == reported_vis
    edges = saved["regions"][dialog["id"]]["transitions"]
    if change in edge_changes:
        assert edges == [{
            "from_control": None, "to_region": parent["id"],
            "action": f"key:{'+'.join(keys)}" if keys else action, "note": "return",
        }]
    else:
        assert edges == []


@pytest.mark.parametrize("change", ["open", "return", "same"])
def test_rejected_target_keeps_action_and_visibility_without_attributing_outcome(tmp_path, change):
    execute = Mock(return_value={"exit_code": 0})
    coordinate = [64, 64]
    annotated = None
    original_bytes = None

    def capture(path):
        image = Image.new("RGB", (128, 128), "navy" if not execute.called else "green")
        image.putpixel(tuple(coordinate), (130, 140, 150))
        image.save(path)

    def model(request):
        nonlocal annotated, original_bytes
        if request["stage"] == "act":
            original_bytes = Path(request["screenshots"][0]).read_bytes()
            return {"action": "left_click", "control_id": control["id"], "coordinate": coordinate}
        assert request["stage"] == "update"
        annotated = Path(request["screenshots"][0])
        summary = _action_summary(request)
        assert annotated != Path(summary["before_frame"])
        assert "图1红圈圆心为实际落点" in summary["target_match_note"]
        with Image.open(annotated) as marked, Image.open(summary["before_frame"]) as original:
            center = (58, 58, 71, 71)
            assert marked.crop(center).tobytes() == original.crop(center).tobytes()
            assert marked.getpixel((93, 64)) == (255, 255, 255)
            for pixel in ((90, 64), (103, 64), (25, 64), (64, 103), (64, 25)):
                assert marked.getpixel(pixel) == (255, 32, 32)
        return {
            "change": change, "effective": True, "target_matched": False, "continue_in_dest": False,
            "dest_region": dest["id"] if change != "same" else "", "visible_regions": [dest["id"]],
            "task_done": True, "learned": [{"control_id": control["id"], "name": "Wrong", "usage": "Wrong usage"}],
        }

    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=model, screenshot_fn=capture,
                         execute_action_fn=execute)
    store = loop.store
    source = store.add_or_get_region("Tools")
    source.update(inspected=True, proposed=True)
    dest = store.add_or_get_region("Canvas")
    control = store.add_or_merge_control(source["id"], "Expected button", usage="Expected usage",
                                         bbox=[55, 55, 72, 72])
    task = store.add_task(source["id"], "Verify what the expected button does", control["id"])
    store.data["visible_regions"] = [source["id"]]

    result = loop.step()

    assert result["status"] == "step_done" and result["visible_regions"] == [dest["id"]]
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["visible_regions"] == [dest["id"]]
    assert saved["regions"][source["id"]]["transitions"] == ([] if change == "open" else [{
        "from_control": None, "to_region": dest["id"], "action": "left_click", "note": "return",
    }])
    saved_control = saved["controls"][control["id"]]
    assert (saved_control["name"], saved_control["usage"]) == ("Expected button", "Expected usage")
    assert saved["tasks"][task["id"]]["status"] == "pending"
    assert saved["action_seq"] == 1 and saved["tasks"][task["id"]]["history"][-1]["coordinate"] == coordinate
    trace = json.loads(loop.trace_path.read_text(encoding="utf-8"))
    assert trace["action"]["control_id"] == control["id"]
    assert trace["target_matched"] is False and trace["task_done"] is False
    assert Path(trace["before_frame"]).read_bytes() == original_bytes
    assert annotated is not None and not annotated.exists()
    execute.assert_called_once()


def test_matched_target_replaces_full_usage_only_for_source(tmp_path):
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    Image.new("RGB", (128, 128), "navy").save(before)
    Image.new("RGB", (128, 128), "green").save(after)
    old_usage = "Guessed to open a settings dialog. " + "Visible in the toolbar. " * 50 + "End of old usage."
    revised = "Directly adds a series. Visible in the toolbar."

    def model(request):
        assert _action_summary(request)["source_control_usage"] == old_usage
        return {"change": "same", "target_matched": True, "continue_in_dest": False, "task_done": True,
                "learned": [{"control_id": source["id"], "usage": revised},
                            {"control_id": other["id"], "usage": "New independent detail"}]}

    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=model, screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    rid = store.add_or_get_region("Toolbar")["id"]
    store.data["visible_regions"] = [rid]
    source = store.add_or_merge_control(rid, "Add", usage=old_usage)
    other = store.add_or_merge_control(rid, "Edit", usage="Existing detail")
    task = store.add_task(rid, "What does Add do?", source["id"])

    loop._settle_update(
        tid=task["id"], act_focus=rid, act={"action": "left_click", "control_id": source["id"], "coordinate": [64, 64]},
        frame=str(before), after_frame=str(after), receipt={"exit_code": 0}, cache_hit=False,
        nav_dist_before=0, attempts_before=0,
    )

    assert task["status"] == "done"
    assert source["usage"] == revised
    assert other["usage"] == "Existing detail；New independent detail"
    store.add_or_merge_control(rid, "Add", usage=" ", replace_usage=True)
    assert source["usage"] == revised
    store.add_or_merge_control(rid, "Add", usage="Another detail", replace_usage=False)
    assert source["usage"] == f"{revised}；Another detail"


def test_return_continuation_clears_when_destination_is_task_origin(tmp_path):
    model = Mock(return_value={"change": "return", "continue_in_dest": True, "effective": True})
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=model, screenshot_fn=None, execute_action_fn=None)
    store = loop.store
    origin = store.add_or_get_region("Canvas")["id"]
    menu = store.add_or_get_region("Tools")["id"]
    task = store.add_task(origin, "Place the selected shape")
    task["continuation_region"] = menu
    store.data["visible_regions"] = [menu]
    model.return_value["dest_region"] = origin

    result = loop._settle_update(
        tid=task["id"], act_focus=menu, act={"action": "key", "keys": ["esc"]},
        frame="before.png", after_frame="after.png", receipt={"exit_code": 0}, cache_hit=False,
        nav_dist_before=0, attempts_before=0,
    )

    assert result["visible_regions"] == [origin]
    assert task["status"] == "pending" and "continuation_region" not in task


@pytest.mark.parametrize("stage", ["act", "propose_tasks"])
@pytest.mark.parametrize("shortcut", [{"keys": ["ctrl", "a"]}, {"text": "Ctrl+A"}])
def test_android_actions_are_repaired_against_prepared_schema(tmp_path, stage, shortcut):
    invalid_action = {"action": {"action": "key", **shortcut}}
    valid_action = {"action": {"action": "system_button", "button": "Menu"}}
    replies = [{"tasks": [a]} if stage == "propose_tasks" else a for a in (invalid_action, valid_action)]
    model = Mock(side_effect=replies)
    loop = TraversalLoop(tmp_path, app_name="Editor", android=True, screenshot_fn=None,
                         execute_action_fn=None, call_model=model, max_calls=2)
    result, error = loop._ask(stage, context="current page", screenshots=[])
    assert error is None and loop.calls_used == 2
    entry = result["tasks"][0] if stage == "propose_tasks" else result
    assert entry["action"] == "system_button" and entry["button"] == "Menu"
    original, correction = [call.args[0] for call in model.call_args_list]
    assert original["schema"] == correction["schema"] and "上次回复错误" in correction["user_prompt"]
    fields = original["schema"]["properties"]
    if stage == "propose_tasks":
        fields = fields["tasks"]["items"]["properties"]
    actions = [branch["properties"]["action"]["enum"] for branch in fields["action"]["anyOf"]]
    assert ["click"] in actions and ["long_press"] in actions and ["swipe"] in actions
    assert ["left_click_drag"] not in actions and "keys" not in fields
    assert "ctrl+a" not in original["system_prompt"].casefold()
    desktop = build_request(stage, context="", screenshots=[])
    chord = {"action": "key", "keys": ["ctrl", "a"]}
    parsed, error = parse_reply(stage, {"tasks": [chord]} if stage == "propose_tasks" else chord,
                                schema=desktop["schema"])
    assert error is None and (parsed["tasks"][0] if stage == "propose_tasks" else parsed)["keys"] == ["ctrl", "a"]
    assert "Ctrl+A" in desktop["system_prompt"]


@pytest.mark.parametrize("name", ["left_click_drag", "mouse_move", "key"])
def test_android_rejects_unsupported_cache_and_never_taps_for_hover(tmp_path, monkeypatch, name):
    from regrow_v2.adapter import AndroidAdapter

    def capture(path):
        Image.new("L", (64, 64)).save(path)

    adb = Mock(return_value=Mock(returncode=0, stderr=""))
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", adb)
    adapter = AndroidAdapter("emulator-offline", action_wait=0)
    point = {"action": name, "coordinate": [32, 32]}
    if name == "key":
        point["keys"] = ["CTRL", "A"]
    model = Mock(return_value={"action": {"action": "none"}, "reason": "The page already answers the question."})
    loop = TraversalLoop(tmp_path, app_name="Editor", android=True, screenshot_fn=capture,
                         execute_action_fn=adapter.execute_qwen, call_model=model, anchor_check_fn=lambda *a, **kw: True)
    region = loop.store.add_or_get_region("Home")
    region.update(inspected=True, proposed=True)
    loop.store.data["visible_regions"] = [region["id"]]
    control = loop.store.add_or_merge_control(region["id"], "Entry")
    source_frame = tmp_path / "old.png"
    capture(source_frame)
    loop.store.add_task(region["id"], "What does Entry open?", control["id"],
                        initial_action=point, proposed_frame=str(source_frame))
    assert loop.step()["status"] == "task_done_no_action"
    assert model.call_args.args[0]["stage"] == "act"
    adb.assert_not_called()
    for key in ("BACK", "APP_SWITCH"):
        assert adapter.execute_qwen({"action": "key", "text": key})["exit_code"] == 0
        assert adb.call_args.args[0][-2:] == ["keyevent", f"KEYCODE_{key}"]


@pytest.mark.parametrize("android", [False, True], ids=["desktop","android"])
def test_recovery_request_distinguishes_overlay_from_another_app(tmp_path, android):
    requests_seen = []
    execute = Mock(return_value={"exit_code": 0})

    def model(request):
        requests_seen.append(request)
        if request["stage"] == "act":
            if android:
                return {"action": {"action": "click", "coordinate": [16, 32]}, "target": "Dismiss information"}
            return {"action": "left_click", "coordinate": [16, 32], "target": "Dismiss information"}
        return {"change": "return", "dest_region": settings["id"], "visible_regions": [settings["id"]]}

    loop = TraversalLoop(tmp_path, app_name="Recorder", android=android, call_model=model,
                         screenshot_fn=lambda path: Image.new("L", (64, 64)).save(path),
                         execute_action_fn=execute, max_calls=2)
    settings = loop.store.add_or_get_region("Settings")
    loop.store.data.update(external_overlay=True, visible_regions=[], external_return={"attempts": 3})

    assert loop.step()["status"] == "step_done"
    assert [r["stage"] for r in requests_seen] == ["act", "update"]
    question = json.loads(requests_seen[0]["user_prompt"].split("\n任务：")[1].split("\nJSON Schema：")[0])["question"]
    assert all(text in question for text in ("已读说明", "仅确认已读", "其他应用或系统界面", "接受条款", "保留其现状"))
    assert ("keys" not in requests_seen[0]["schema"]["properties"]) == android
    assert loop.store.data["visible_regions"] == [settings["id"]] and not loop.store.data["external_overlay"]
    execute.assert_called_once()


@pytest.mark.parametrize("case", ["defer", "skip", "alternate", "budget", "retry_budget",
                                  "one_exit", "other_control", "other_click", "changed_source",
                                  "ordinary_return", "uncertain_point", "parameter_target", "exact_point"])
def test_repeated_external_click_is_checked_before_dispatch(tmp_path, case):
    before, after = tmp_path/"source.png", tmp_path/"external.png"
    Image.new("L", (64, 64), 0).save(before)
    Image.new("L", (64, 64), 255).save(after)
    execute = Mock(return_value={"exit_code": 0})

    def screenshot(path):
        color = 80 if case == "changed_source" else 0
        Image.new("L", (64, 64), color).save(path)

    model = Mock()
    limit = 1 if case == "budget" else 2 if case == "retry_budget" else 5
    loop = TraversalLoop(tmp_path, app_name="Test app", call_model=model, screenshot_fn=screenshot,
                         execute_action_fn=execute, max_calls=limit)
    store = loop.store
    region = store.add_or_get_region("Settings")
    region.update(inspected=True, proposed=True)
    store.data["visible_regions"] = [region["id"]]
    main = store.add_or_merge_control(region["id"], "Service entry", bbox=[5, 5, 45, 35])
    other = store.add_or_merge_control(region["id"], "Other option", bbox=[49, 40, 63, 61])
    task = store.add_task(region["id"], "Which service options are available?", main["id"])
    op = {"action": "left_click", "control_id": main["id"], "coordinate": [24, 16]}
    histories = [{"nav_dist_before": 0, "change": "external", "before_frame": str(before),
                  "after_frame": str(after), **op, "coordinate": point} for point in ([20, 16], [22, 16])]
    task["history"] = histories
    if case == "one_exit":
        task["history"] = histories[1:]
    if case == "ordinary_return":
        for h in histories:
            h["change"] = "return"
    if case == "uncertain_point":
        main["bbox"] = None
    if case == "exact_point":
        main["bbox"] = None
        for h in histories:
            h["coordinate"] = op["coordinate"]
    if case == "parameter_target":
        # A shared region of a control and an option does not uniquely locate the selected member.
        store.add_or_merge_control(region["id"], "Option", bbox=[23, 14, 32, 20])
    if case == "other_control":
        op = {**op, "control_id": other["id"], "coordinate": [54, 44]}
    if case == "other_click":
        op = {**op, "action": "right_click"}
    if case == "defer":
        store.add_task(region["id"], "Inspect the alternative", other["id"])
        # Legacy cache must not send the same failed click past the act receiver.
        task.update(initial_action=dict(op), proposed_frame=str(before), proposed_visible_regions=[region["id"]])
        loop.anchor_check_fn = lambda *_a, **_kw: True
    store.save()
    alternate = {"action": "key", "keys": ["BACK"]}
    observed = {"change": "same", "effective": True, "task_done": True, "answer": "The alternative was observed"}
    if case in ("defer", "skip", "exact_point"):
        model.side_effect=[op, op]
    elif case in ("alternate","retry_budget"):
        model.side_effect=[op, alternate, observed]
    else:
        model.side_effect=[op, observed]
    result=loop.step()
    saved=store.data["tasks"][task["id"]]
    if case in ("skip", "defer", "exact_point"):
        execute.assert_not_called()
        assert model.call_count == 2 and loop.calls_used == 2
        assert all(len(c.args[0]["screenshots"]) == 3 for c in model.call_args_list)
        assert "重复已经两次" in model.call_args.args[0]["user_prompt"]
        assert saved["history"] == histories and not loop.lock_path.exists()
        if case == "defer":
            assert result["status"]=="task_deferred" and saved["deferred_skip_pending"]
            assert "调度防重" in saved["deferred_skip_reason"]
            model.side_effect=[{"action":"none","reason":"Already answered"}]
            assert loop.step()["status"]=="task_done_no_action"
            assert loop.step()["error"]=="repeated_external_click"
        else:
            assert result["error"]=="repeated_external_click" and "调度防重" in saved["answer"]
    elif case in ("budget", "retry_budget"):
        execute.assert_not_called()
        assert result["status"]=="budget_exhausted" and saved["status"]=="pending"
        assert model.call_count==(0 if case=="budget" else 2)
    else:
        assert result["status"]=="step_done" and saved["status"]=="done"
        assert execute.call_count==1 and model.call_count==(3 if case=="alternate" else 2)
        assert execute.call_args.args[0]["action"]==("key" if case=="alternate" else op["action"])


def test_native_action_receipt_is_saved_before_after_capture(tmp_path):
    receipt = {"exit_code": 0, "error": ""}

    def interrupted_capture(path):
        lock = json.loads(loop.lock_path.read_text())
        assert lock["receipt"] == receipt and "after_frame" not in lock
        raise OSError("interrupted after native acknowledgement")

    execute = Mock(return_value=receipt)
    loop = TraversalLoop(tmp_path, app_name="Editor", call_model=Mock(),
                         execute_action_fn=execute, screenshot_fn=interrupted_capture)
    with pytest.raises(OSError, match="native acknowledgement"):
        loop._execute_and_settle(tid="", act_focus="", act={"action": "key", "keys": ["esc"]},
                                 frame=str(tmp_path / "frame_0001.png"), trace={})
    assert json.loads(loop.lock_path.read_text())["receipt"] == receipt
    assert loop.step()["status"] == "paused_unconfirmed_action"
    execute.assert_called_once()


@pytest.mark.parametrize("variant", [
    "adjacent_only", "other_action", "different_after", "modified_before", "modified_record",
    "unconfirmed", "missing_source", "native_failure", "verified",
])
def test_observed_action_is_bound_to_its_evidence_and_registered_once(tmp_path, monkeypatch, variant):
    before = tmp_path / "frame_0001.png"
    adjacent = tmp_path / "frame_0002.png"
    late = tmp_path / "later_readonly_check.png"
    Image.new("RGB", (20, 12), "red").save(before)
    Image.new("RGB", (20, 12), "blue").save(adjacent)
    Image.new("RGB", (20, 12), "white").save(late)
    execute = Mock(side_effect=AssertionError("never repeat an uncertain dispatch"))
    model = Mock()
    kwargs = dict(app_name="Editor", call_model=model, execute_action_fn=execute,
                  screenshot_fn=Mock(side_effect=AssertionError("reuse the recorded observation")))
    loop = TraversalLoop(tmp_path, **kwargs)
    source, dest = [loop.store.add_or_get_region(n)["id"] for n in ("Menu", "Profile")]
    ctrl = loop.store.add_or_merge_control(source, "Customise")["id"]
    task = loop.store.add_task(source, "Open the profile", ctrl)
    loop.store.data["visible_regions"] = [source]
    loop.store.save()
    act = {"action": "left_click", "coordinate": [5, 5], "control_id": ctrl}
    lock = dict(task_id=task["id"], region_id=source, action=act, before_frame=str(before),
                nav_dist_before=0, attempts_before=0, action_seq_before=0)
    if variant != "adjacent_only":
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        record = {"intent_sha256": _action_intent_digest(lock), "before_frame": str(before),
                  "before_frame_sha256": digest(before), "after_frame": str(late),
                  "after_frame_sha256": digest(late), "effect_confirmed": variant != "unconfirmed",
                  "observed_at": datetime.now(timezone.utc).isoformat(),
                  "source": "Read-only window identity and exclusive screenshot inspection"}
        evidence = tmp_path / "observation.json"
        evidence.write_text(json.dumps(record))
        lock.update(after_frame=str(late), effect_observation={"path": str(evidence), "sha256": digest(evidence)})
        if variant == "other_action":
            lock["action"] = {**act, "coordinate": [6, 5]}
        elif variant == "different_after":
            lock["after_frame"] = str(adjacent)
        elif variant == "modified_before":
            Image.new("RGB", (20, 12), "green").save(before)
        elif variant == "modified_record":
            evidence.write_text(json.dumps({**record, "source": "another case"}))
        elif variant == "missing_source":
            evidence.unlink()
        elif variant == "native_failure":
            lock["receipt"] = {"exit_code": 1, "error": "failed"}
    loop._write_atomic(loop.lock_path, lock)
    model.return_value = dict(change="open", effective=True, dest_region=dest,
                              visible_regions=[dest], task_done=True, answer="Profile opened")
    if variant == "verified":
        unlink = Path.unlink

        def interrupt_after_save(path, *args, **kwargs):
            if path == loop.lock_path:
                raise OSError("interrupted after graph write")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as context:
            context.setattr(Path, "unlink", interrupt_after_save)
            with pytest.raises(OSError, match="after graph write"):
                loop.step()
        resumed = TraversalLoop(tmp_path, **kwargs)
        assert resumed.step()["status"] == "step_done"
        assert not resumed.lock_path.exists()
        model.assert_called_once()
        req = model.call_args.args[0]
        assert req["screenshots"][1] == str(late)
        assert not Path(req["screenshots"][0]).exists()
        summary = _action_summary(req)
        assert summary["before_frame"] == str(before)
        assert summary["receipt"] is None and summary["effect_observation"]["sha256"] == digest(evidence)
        last = json.loads(resumed.trace_path.read_text().splitlines()[-1])
        assert last["receipt"] is None and last["effect_observation"] == summary["effect_observation"]
        assert resumed.store.data["action_seq"] == 1
        assert len(resumed.store.data["tasks"][task["id"]]["history"]) == 1
        assert len(resumed.store.data["regions"][source]["transitions"]) == 1
    elif variant == "native_failure":
        assert loop.step()["status"] == "paused_execution_failed"
        model.assert_not_called()
    else:
        assert loop.step()["status"] == "paused_unconfirmed_action"
        assert loop.lock_path.exists() and loop.store.data["action_seq"] == 0
        model.assert_not_called()
    execute.assert_not_called()


@pytest.mark.parametrize(("kind", "point", "pixels", "segment"), [
    ("hscroll", [497, 2194], 120, [497, 2194, 377, 2194]),
    ("hscroll", [497, 2194], -120, [497, 2194, 617, 2194]),
    ("scroll", [15, 2100], -400, [15, 2100, 15, 1700]),
    ("scroll", [1067, 2260], 400, [1067, 2260, 1067, 2339]),
    ("hscroll", [3, 21], 150, [3, 21, 0, 21]),
    ("scroll", [], -400, [540, 1200, 540, 800]),
    ("hscroll", [], -90, [495, 1000, 585, 1000]),
    ("scroll", [500, 2339], 50, None),
    ("hscroll", [0, 880], 90, None),
    ("hscroll", [1080, 90], 30, None),
    ("scroll", [50, -1], -30, None),
    ("scroll", [500, 1000], 0, None),
])
def test_android_swipe_preserves_target_and_screen_direction(tmp_path, monkeypatch, kind, point, pixels, segment):
    from regrow_v2.adapter import AndroidAdapter

    frame = tmp_path / "phone.png"
    Image.new("RGB", (1080, 2340)).save(frame)
    run = Mock()
    run.return_value.returncode = 0
    run.return_value.stderr = ""
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", run)
    adapter = AndroidAdapter("emulator-offline", action_wait=0)
    adapter.pointer_limits(str(frame))
    result = adapter.execute({"action": kind, "coordinate": point, "pixels": pixels})
    if segment is None:
        assert result["exit_code"] != 0 and "重新定位" in result["error"]
        run.assert_not_called()
    else:
        assert result["exit_code"] == 0
        assert run.call_args.args[0] == [
            "adb", "-s", "emulator-offline", "shell", "input", "swipe", *map(str, segment), "300",
        ]


@pytest.mark.parametrize("stage", ["act", "propose_tasks"])
def test_android_swipe_invalid_start_reaches_normal_correction(tmp_path, stage):
    from regrow_v2.adapter import AndroidAdapter

    frame = tmp_path / "landscape.png"
    Image.new("RGB", (120, 60)).save(frame)
    device = AndroidAdapter("emulator-offline", action_wait=0)
    valid = {"action": "swipe", "coordinate": [9, 58], "coordinate2": [9, 8]}
    wrong = {**valid, "coordinate2": [9, 60]}
    wrap = (lambda item: {"tasks": [item]}) if stage == "propose_tasks" else (lambda item: item)
    model = Mock(side_effect=[wrap({"action": wrong}), wrap({"action": valid})])
    loop = TraversalLoop(tmp_path, app_name="Editor", android=True, screenshot_fn=None, execute_action_fn=None,
                         call_model=model, pointer_limits_fn=device.pointer_limits)
    answer, error = loop._ask(stage, context="", screenshots=[str(frame)])
    assert error is None and (answer["tasks"][0] if stage == "propose_tasks" else answer)["coordinate"] == [9, 58]
    original, retry = [c.args[0] for c in model.call_args_list]
    assert original["schema"] == retry["schema"] and "截图范围内" in retry["user_prompt"]
    item = original["schema"] if stage == "act" else original["schema"]["properties"]["tasks"]["items"]
    swipe = next(branch["properties"] for branch in item["properties"]["action"]["anyOf"]
                 if branch["properties"]["action"]["enum"] == ["swipe"])
    assert swipe["coordinate"]["items"][1]["maximum"] == swipe["coordinate2"]["items"][1]["maximum"] == 59


@pytest.mark.parametrize(("probe_pairs", "expected"), [
    ([("other.map", "other.map"), ("other.map", "other.map")], "other"),
    ([("target.app", "target.app"), ("target.app", "target.app")], "target"),
    ([("other.map", "keyboard.ui"), ("other.map", "keyboard.ui")], "unknown"),
    ([("other.map", "other.map"), ("target.app", "target.app")], "unknown"),
    ([(None, "other.map"), (None, "other.map")], "unknown"),
])
def test_android_recovery_frame_requires_stable_resumed_and_focus(tmp_path, monkeypatch, probe_pairs, expected):
    from io import BytesIO
    from regrow_v2.adapter import AndroidAdapter

    png = BytesIO()
    Image.new("RGB", (32, 24), "blue").save(png, "PNG")
    device = AndroidAdapter("emulator-offline")
    monkeypatch.setattr(device, "_foreground_packages", Mock(side_effect=probe_pairs))
    monkeypatch.setattr(device, "_read_screen", lambda: png.getvalue())
    loop = TraversalLoop(tmp_path, app_name="Notebook", screenshot_fn=None, execute_action_fn=None,
                         call_model=None, android=True, target_package="target.app",
                         recovery_capture_fn=device.recovery_screenshot)
    frame = loop._capture(recovery=True)
    assert loop._recovery_foreground(frame)["relation"] == expected
    Image.new("RGB", (32, 24), "white").save(frame)
    assert loop._recovery_foreground(frame)["relation"] == "unknown"


def test_verified_foreign_recovery_rejects_false_none_and_false_update_return(tmp_path):
    target, outsider = "example.notebook", "example.maps"
    observed = iter([outsider, outsider, target])

    def capture(path):
        owner = next(observed)
        Image.new("RGB", (32, 24), "blue" if owner == outsider else "green").save(path)
        return {"frame": str(path.resolve()), "frame_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "resumed_package": owner, "focused_package": owner}

    model = Mock(side_effect=[
        {"action": {"action": "none"}, "reason": "I see the target"},
        {"action": {"action": "system_button", "button": "Menu"}},
        {"change": "return", "effective": True, "dest_region": "Foreign map", "visible_regions": ["Foreign map"]},
        {"change": "external", "effective": True, "task_done": False, "answer": "Panel closed within the map app"},
        {"action": {"action": "none"}, "reason": "Notebook is now visible"},
    ])
    execute = Mock(return_value={"exit_code": 0})
    loop = TraversalLoop(tmp_path, app_name="Notebook", screenshot_fn=None, execute_action_fn=execute,
                         call_model=model, android=True, max_calls=8, target_package=target,
                         recovery_capture_fn=capture)
    loop.store.data.update(external_overlay=True, visible_regions=[], external_return={
        "attempts": 1, "last_action": {"action": "key", "answer": "Only the foreign details sheet closed"},
    })
    assert loop.step()["status"] == "step_done"
    assert loop.store.data["external_overlay"] and not loop.store.data["visible_regions"]
    assert not loop.store.data["regions"] and not loop.lock_path.exists()
    assert loop.step()["status"] == "task_done_no_action" and not loop.store.data["external_overlay"]
    prompts = [c.args[0]["user_prompt"] for c in model.call_args_list]
    assert "Only the foreign details sheet closed" in prompts[0] and outsider in prompts[0]
    assert all("Android 前台仍是" in prompts[i] for i in (1, 3))
    assert "Panel closed within the map app" in prompts[4] and '"relation": "target"' in prompts[4]
    execute.assert_called_once()


@pytest.mark.parametrize("picker", ["com.android.documentsui", "com.google.android.documentsui"])
def test_android_recovery_accepts_system_file_picker(tmp_path, picker):
    def capture(path):
        Image.new("RGB", (32, 24)).save(path)
        return {"frame": str(path.resolve()), "frame_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "resumed_package": picker, "focused_package": picker}

    model = Mock(return_value={"action": {"action": "none"}, "reason": "The notebook's file picker is visible"})
    execute = Mock()
    loop = TraversalLoop(tmp_path, app_name="Notebook", screenshot_fn=None, execute_action_fn=execute,
                         call_model=model, android=True, target_package="example.notebook",
                         recovery_capture_fn=capture)
    loop.store.data["external_overlay"] = True

    assert loop.step()["status"] == "task_done_no_action"
    assert not loop.store.data["external_overlay"]
    model.assert_called_once()
    execute.assert_not_called()
    request = model.call_args.args[0]
    assert '"relation": "target"' in request["user_prompt"]
    assert "继续识别选择器" in request["user_prompt"]
    assert loop._recovery_foreground(request["screenshots"][-1])["relation"] == "target"


def test_recovery_foreground_does_not_veto_local_document_selection(tmp_path):
    before = tmp_path / "drawing.png"
    after = tmp_path / "document-picker.png"
    Image.new("RGB", (48, 24), "black").save(before)
    Image.new("RGB", (48, 24), "white").save(after)
    loop = TraversalLoop(tmp_path, app_name="Drawing", screenshot_fn=None, execute_action_fn=None,
                         call_model=Mock(), android=True, target_package="test.drawing")
    loop._write_atomic(after.with_suffix(".foreground.json"), {
        "frame": str(after.resolve()), "frame_sha256": hashlib.sha256(after.read_bytes()).hexdigest(),
        "resumed_package": "system.documents", "focused_package": "system.documents"})
    assert loop._recovery_foreground(str(after))["relation"] == "other"
    source = loop.store.add_or_get_region("Save as")["id"]
    ctrl = loop.store.add_or_merge_control(source, "Confirm")["id"]
    task = loop.store.add_task(source, "Save the local test image", ctrl)
    loop.store.data["visible_regions"] = [source]
    loop.call_model.return_value = {"change": "open", "effective": True, "dest_region": "Choose local file",
                                    "visible_regions": [], "task_done": False}
    result = loop._settle_update(tid=task["id"], act_focus=source,
                                 act={"action": "left_click", "control_id": ctrl, "coordinate": [12, 10]},
                                 frame=str(before), after_frame=str(after), receipt={"exit_code": 0},
                                 cache_hit=False, nav_dist_before=0, attempts_before=0)
    assert result["status"] == "step_done" and not loop.store.data["external_overlay"]
    dest = loop.store.data["visible_regions"][0]
    assert loop.store.data["regions"][dest]["name"] == "Choose local file"
    assert loop.store.data["regions"][source]["transitions"][0]["to_region"] == dest
    assert "Android 外部恢复" not in loop.call_model.call_args.args[0]["user_prompt"]


def test_private_seed_manifest_and_scenario_typography(tmp_path):
    from regrow_v2.seed_env import build_base_env, generate_scenario_pack

    app = "android_tasks"
    pack = {"scenario": "Maya’s “plan” — today…", "platform": "android", "files": []}
    generated = generate_scenario_pack("Plan", "android", [app], Mock(return_value=pack))
    assert generated["scenario"] == '''Maya's "plan" - today...'''
    manifest = tmp_path / "manifest.json"
    assert build_base_env(generated, [app], manifest_path=manifest)["apps"] == {}
    manifest.write_text(json.dumps({"apps": {
        app: {"entities": [{"name": "Review notes", "priority": "High", "verification": {"evidence": []}}]},
        "android_broccoli": {"entities": [{"name": "Pasta"}]},
    }}))
    assert build_base_env(generated, [app], manifest_path=manifest)["apps"] == {
        app: [{"type": "preseeded_entity", "name": "Review notes", "priority": "High"}]}
    path = Path(__file__).resolve().parents[1] / "artifacts/runs/20261202_v2_sol12/seeds/seeded_android_manifest.json"
    entities = json.loads(path.read_text())["apps"]
    for app in ("android_tasks", "android_audiorecorder", "android_broccoli", "android_expense", "android_joplin"):
        seeded = build_base_env(generated, [app])["apps"]
        assert set(seeded) == {app}
        for summary, entity in zip(seeded[app], entities[app]["entities"], strict=True):
            assert summary["type"] == "preseeded_entity" and summary["name"] == entity["name"]
            assert "verification" not in summary


def test_alarm_poll_matches_sql_label_and_reports_timeout():
    import shlex
    import sqlite3
    from regrow_v2.seed_env import apply_android_scenario

    alarm = {"hour": 8, "minutes": 20, "message": "Maya's plan"}
    pack = {"scenario": "Plan", "platform": "android", "files": [], "alarms": [alarm]}
    operations = apply_android_scenario(pack, serial="offline", dry_run=True)
    poll = operations[1]["command"][-1]
    query = shlex.split(poll.split('do [ "$(', 1)[1].split(')" =', 1)[0])
    assert query[:4] == ["su", "0", "sqlite3", "-readonly"]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE alarm_templates (hour, minutes, label)")
    db.execute("INSERT INTO alarm_templates VALUES (8, 20, 'Other')")
    assert db.execute(query[-1]).fetchall() == []
    db.execute("INSERT INTO alarm_templates VALUES (8, 20, ?)", (alarm["message"],))
    assert db.execute(query[-1]).fetchall() == [(1,)]
    db.close()
    for value, expected in [("1", 0), ("", 1)]:
        result = subprocess.run(["sh", "-c", f"su() {{ echo '{value}'; }}; sleep() {{ :; }}; " + poll],
                                capture_output=True)
        assert result.returncode == expected
