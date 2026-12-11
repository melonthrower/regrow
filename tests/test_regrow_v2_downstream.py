"""Offline collector-to-SFT regressions using real manifests, images and tool contracts."""
import base64
import json
import mailbox
import re
import shlex
import subprocess
import sys
import wave
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, Mock
from xml.etree import ElementTree
from zipfile import ZIP_STORED, ZipFile

import jsonschema
import pytest
import requests
from PIL import Image

from regrow.runtime.qwen_actions import argument_schema, mobile_commands
from regrow_v2.__main__ import main
from regrow_v2.adapter import AndroidAdapter, DesktopAdapter
from regrow_v2.collect import _PROMPT, _load_collection_graph, _parse_step, _step_schema, run_collection, build_step_ledger, select_anchor_frames, verify_trajectory_outcome
from regrow_v2.consolidate import _JsonModel, consolidate_graph, validate_frozen_graph
from regrow_v2.export_qwen3vl import _system_prompt, convert_trajectory, export_qwen3vl
from regrow_v2.generate import (
    _PROMPTS, _check_params, describe_function_outcome, extract_env_summary, generate_tasks,
    normalize_verification_contract, parse_structures_spec, review_tasks,
)
from regrow_v2.loop import TraversalLoop
from regrow_v2.seed_env import (
    _FILE_FORMATS, _file_payload, apply_android_scenario, apply_desktop_scenario, build_base_env, generate_scenario_pack,
    snapshot_file_checks, validate_local_site_urls, verify_file_checks,
)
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
        fn.update(entry_region="alarms", involved_regions=["alarms"])
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    return path, graph


def test_validate_all_28_frozen_graphs():
    def sample_value(domain):
        if isinstance(domain, dict):
            return sample_value(next(iter(domain.values()))) if domain else "Review"
        if isinstance(domain, list):
            if not domain:
                return "review-tag"
            first = domain[0]
            if isinstance(first, (dict, list)):
                return sample_value(first)
            if isinstance(first, bool):
                return "FaLsE"
            if len(domain) == 1 and type(first) in (int, float):
                return first + 1
            return first
        if isinstance(domain, str):
            return {"Text": "Review", "Boolean": True, "Integer": 3, "Numeric value": 1.5,
                    "Date": "2026-12-11", "Time": "09:30"}.get(domain, domain if domain.isascii() else "Review")
        return domain

    root = Path(__file__).resolve().parents[1] / "artifacts/runs/20261202_v2_sol12"
    paths = sorted(root.glob("*/frozen_graph.json"))
    assert len(paths) == 28
    android_apps = []
    for path in paths:
        graph = json.loads(path.read_text(encoding="utf-8"))
        validate_frozen_graph(graph, str(path))
        if path.parent.name.startswith("android_"):
            key = re.sub(r"[\s_-]+", "", graph["app"].casefold())
            assert AndroidAdapter._APP_PACKAGES[key], path
            android_apps.append(key)
        for fn in graph["functions"]:
            params = {key: sample_value(domain) for key, domain in fn["parameters"].items()}
            assert _check_params(params, [fn], strict_names=True).keys() == params.keys(), (path, fn["id"])
    assert len(set(android_apps)) == 17


def test_parameter_examples_and_boolean_enums():
    functions = [{"parameters": {"count": [1.5], "tags": [], "examples": [["old"]],
                                 "records": [{"title": "old"}], "enabled": [True], "mode": ["on", "off"]}}]
    params = {"count": 2.5, "tags": "review", "examples": "new", "records": "updated", "enabled": "FaLSe"}
    assert _check_params(params, functions, strict_names=True) == params
    assert _check_params({"enabled": "TRUE"}, functions) == {"enabled": "TRUE"}
    for key, value in [("enabled", "yes"), ("mode", "true")]:
        with pytest.raises(ValueError, match="unsupported enum value"):
            _check_params({key: value}, functions)


@pytest.mark.parametrize(("field", "value", "source", "ref"), [
    ("entry_regions", ["external"], "Demo", "external"),
    ("to_region", "unknown", "home", "unknown"),
    ("entry_region", "unknown", "edit", "unknown"),
    ("involved_regions", ["home"], "edit", "editor"),
    ("param_controls", {"title": "open"}, "edit", "open"),
])
def test_frozen_graph_rejects_broken_references(field, value, source, ref):
    edge = {"from_control": "open", "to_region": "editor"}
    fn = {"entry_region": "home", "involved_regions": ["home", "editor"], "controls": ["type"],
          "parameters": {"title": "text"}, "param_controls": {"title": "type"}}
    graph = {"app": "Demo", "entry_regions": ["home"], "functions": {"edit": fn},
             "regions": {"home": {"transitions": [edge]}, "editor": {}, "external": {"external": True}},
             "controls": {"open": {"region_id": "home"}, "type": {"region_id": "editor"}}}
    target = graph if field == "entry_regions" else edge if field in edge else fn
    target[field] = value
    with pytest.raises(ValueError) as exc:
        validate_frozen_graph(graph, "fixture.json")
    assert all(fragment in str(exc.value) for fragment in ("fixture.json", source, repr(ref)))


def test_consolidate_scopes_functions_and_includes_parameter_control_owners(tmp_path):
    regions = {rid: {"name": rid, "inspected": True, "controls": [cid]}
               for rid, cid in (("home", "open"), ("editor", "title"), ("outside", "help"))}
    regions["outside"]["external"] = True
    controls = {region["controls"][0]: {"name": region["controls"][0], "region_id": rid}
                for rid, region in regions.items()}
    regions["unvisited"] = {"name": "Unvisited", "external": False}
    path = tmp_path / "raw.json"
    path.write_text(json.dumps({"regions": regions, "controls": controls}))
    reply = {"functions": [{"name": "Help", "entry_region": "outside"},
                           {"name": "Edit", "entry_region": "home", "involved_regions": ["outside"],
                            "controls": ["open", "help"], "parameters": {"title": "text", "help": "text"},
                            "param_controls": {"title": "title", "help": "help"}}]}
    frozen = consolidate_graph(path, tmp_path / "frozen.json", Mock(return_value=reply))
    assert frozen["regions"]["outside"]["external"]
    assert frozen["regions"]["unvisited"]["external"]
    fn, = frozen["functions"]
    assert fn["controls"] == ["open", "title"]
    assert fn["involved_regions"] == ["home", "editor"]
    assert fn["param_controls"] == {"title": "title"}


@pytest.mark.parametrize("consumer", ["generate", "collect"])
def test_frozen_graph_readers_report_invalid_reference_before_model(tmp_path, consumer):
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps({"regions": {"home": {"controls": ["missing"]}}}))
    with pytest.raises(ValueError, match=r"invalid.json.*home.*missing"):
        if consumer == "generate":
            generate_tasks(path, None, Mock(), count=1)
        else:
            _load_collection_graph(path)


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


def test_repeated_function_parameters_validate_each_call(task_graph):
    _, graph = task_graph
    functions = [dict(fn, id=fid) for fid, fn in graph["functions"].items()]
    groups = {"f0001": [{"状态": "开启"}, {"状态": "关闭"}], "f0002": {"状态": "启用"}}
    assert _check_params(groups, functions, strict_names=True) == groups
    groups["f0001"][1]["days"] = "Funday"
    with pytest.raises(ValueError, match="days: unsupported enum value"):
        _check_params(groups, functions, strict_names=True)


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
    item = {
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
    if "verification_contract" not in item:
        item["verification_contract"] = normalize_verification_contract(item)
    return item


def test_generation_exposes_graph_commit_evidence_and_keeps_frozen_graph_intact(task_graph):
    path, graph = task_graph
    graph["regions"].update(form={"name": "Form"}, saved={"name": "Saved alarms"})
    graph["controls"] = {
        "days": {"region_id": "form", "usage": "Select weekdays."},
        "save": {"region_id": "form", "usage": "Save the alarm and return to the list."},
    }
    graph["regions"]["form"]["transitions"] = [
        {"from_control": "days", "to_region": "alarms"},
        {"from_control": "save", "to_region": "saved"},
    ]
    graph["functions"]["f0001"].update(summary="Update the alarm.", controls=["days", "save"],
                                        involved_regions=["alarms", "form"], param_controls={"days": "days"})
    original = json.dumps(graph)
    path.write_text(original)
    fn = describe_function_outcome(graph, "f0001")
    assert fn["param_regions"] == {"days": "form"}
    assert fn["exec_controls"] == ["save"]
    assert fn["outcome_regions"] == ["saved"]
    assert fn["commit_evidence"] == ["Update the alarm.", graph["controls"]["save"]["usage"]]
    assert describe_function_outcome(graph, "f0002")["outcome_regions"] == ["alarms"]
    item = generation_item("single", ["f0001"], expected_branch="", expected_params={"days": "Mon"})
    model = Mock(return_value={"tasks": [item]})
    task, = generate_tasks(path, None, model, count=1)["tasks"]
    context, _ = json.JSONDecoder().raw_decode(model.call_args.args[0]["user_prompt"])
    actual = context["functions"][0]
    for field in ("param_regions", "outcome_regions", "commit_evidence"):
        assert actual[field] == fn[field]
    assert task["verification_contract"] == {
        "source_regions": [], "executed_functions": ["f0001"], "file_checks": [],
        "expected_observations": [{"function_id": "f0001", "name": "days", "expected_value": "Mon"}],
    }
    assert json.dumps(graph) == path.read_text() == original


def test_legacy_parameter_groups_and_query_normalize_without_a_graph():
    task = {"functions": ["find", "read"], "expected_params": {"find": {"key": "Standup"}},
            "expected_answer": "Monday"}
    contract = normalize_verification_contract(task)
    assert contract == {"executed_functions": ["find", "read"], "source_regions": [], "file_checks": [],
                        "expected_observations": [
                            {"function_id": "find", "name": "key", "expected_value": "Standup"},
                            {"function_id": "read", "name": "answer", "expected_value": "Monday"},
                        ]}
    assert normalize_verification_contract({"verification_contract": contract}) == contract


@pytest.mark.parametrize("path", ["/sdcard/Notes.txt", "../escape.txt", "Notes/../escape.txt"])
def test_unsafe_file_check_rejected_before_guest_access(task_graph, path):
    item = generation_item("single", ["f0001"], expected_branch="")
    checks = [{"path": path, "expect": "created", "must_contain": [], "must_not_contain": []}]
    item["verification_contract"]["file_checks"] = checks
    with pytest.raises(ValueError, match="relative"):
        generate_tasks(task_graph[0], None, Mock(return_value={"tasks": [item]}), count=1)
    read = Mock()
    with pytest.raises(ValueError, match="relative"):
        snapshot_file_checks(checks, read)
    read.assert_not_called()


def test_nested_local_site_urls_match_seeded_port_and_page(task_graph):
    sites = [{"port": 8765, "pages": {"route.html": "Harbor schedule"}}]
    validate_local_site_urls(["Visit http://127.0.0.1:8765/ or http://127.0.0.1:8765/route.html?day=Mon."], sites)
    for url in ("http://127.0.0.1:8766/", "http://127.0.0.1:8765/missing.html"):
        item = generation_item("single", ["f0001"], instruction=f"Open {url} for the alarm.", expected_branch="")
        with pytest.raises(ValueError, match="seeded"):
            generate_tasks(task_graph[0], None, Mock(return_value={"tasks": [item]}), count=1,
                           env_summary={"base_fixtures": {"local_sites": sites}})


_MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".xcf", ".wav", ".mp3", ".ogg",
                  ".flac", ".mp4", ".mkv", ".gz"}
_SEED_SUFFIXES = {"." + ext for apps in _FILE_FORMATS.values() for formats in apps.values() for ext in formats.split()}


@pytest.mark.parametrize("suffix", sorted((_SEED_SUFFIXES | {".tsv", ".htm", ".xml", ".svg", ".vcf", ".m3u8",
                                                             ".ini", ".cfg", ".conf", ".yaml", ".yml", ".log", ".rtf"})
                                          - _MEDIA_SUFFIXES - {".pdf", ".zip"}))
def test_file_snapshot_states_and_content_gates(suffix):
    path = "Documents/Review" + suffix
    content = "Orders,Total\nKyoto,33"
    raw = _file_payload(Path(path), content)
    if isinstance(raw, str):
        raw = raw.encode("utf-8-sig")
    check = {"path": path, "expect": "created", "must_contain": ["Kyoto", "33"], "must_not_contain": ["Tokyo"]}
    absent = snapshot_file_checks([check], lambda _: None)
    present = snapshot_file_checks([check], lambda _: raw)
    assert present[path]["sha256"] == sha256(raw).hexdigest()
    assert not present[path]["text"].startswith("\ufeff")
    assert verify_file_checks([check], absent, present)[0]["passed"]
    assert not verify_file_checks([check], present, present)[0]["passed"]
    check["expect"] = "unchanged"
    assert verify_file_checks([check], present, present)[0]["passed"]
    assert not verify_file_checks([check], absent, absent)[0]["passed"]
    check["must_not_contain"] = ["33"]
    assert not verify_file_checks([check], present, present)[0]["passed"]


@pytest.mark.parametrize("suffix", sorted(_MEDIA_SUFFIXES))
def test_media_snapshot_requires_nonempty_bytes(suffix):
    path = "Documents/Review" + suffix
    raw = _file_payload(Path(path), "Review") if suffix in {".png", ".wav"} else b"\xffReview"
    checks = [{"path": path, "expect": "created", "must_contain": [], "must_not_contain": ["Review"]}]
    absent = snapshot_file_checks(checks, lambda _: None)
    present = snapshot_file_checks(checks, lambda _: raw)
    assert present[path] == {"sha256": sha256(raw).hexdigest(), "text": ""}
    assert verify_file_checks(checks, absent, present)[0]["passed"]
    with pytest.raises(ValueError) as error:
        snapshot_file_checks(checks, lambda _: b"")
    assert str(error.value) == f"Empty {suffix} payload"


def test_zip_snapshot_checks_names_and_only_utf8_bodies():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("notes/", b"")
        archive.writestr("notes/report.txt", "预算 33")
        archive.writestr("data.bin", b"\xffpartial")
    raw = buffer.getvalue()
    path = "Documents/Review.zip"
    checks = [{"path": path, "expect": "created", "must_contain": ["notes/report.txt", "预算 33", "data.bin"],
               "must_not_contain": ["partial"]}]
    absent = snapshot_file_checks(checks, lambda _: None)
    present = snapshot_file_checks(checks, lambda _: raw)
    assert "notes/" in present[path]["text"].splitlines()
    assert present[path]["sha256"] == sha256(raw).hexdigest()
    assert verify_file_checks(checks, absent, present)[0]["passed"]


def test_snapshot_rejects_unknown_extension():
    with pytest.raises(ValueError, match=r"^Unsupported file type: \.exe$"):
        snapshot_file_checks([{"path": "Documents/Review.exe"}], lambda _: b"MZ")


def test_pdf_snapshot_checks_text_on_each_page():
    import pymupdf

    with pymupdf.open() as document:
        for word in ("Kyoto", "Budget"):
            document.new_page().insert_text((72, 72), word)
        raw = document.tobytes()
    path = "Documents/Budget.pdf"
    checks = [{"path": path, "expect": "created", "must_contain": ["Kyoto", "Budget"], "must_not_contain": ["Tokyo"]}]
    before = snapshot_file_checks(checks, lambda _: None)
    after = snapshot_file_checks(checks, lambda _: raw)
    assert after[path]["sha256"] == sha256(raw).hexdigest()
    assert verify_file_checks(checks, before, after)[0]["passed"]
    with pytest.raises(ValueError, match="Invalid PDF payload"):
        snapshot_file_checks(checks, lambda _: b"plain text")


def test_generation_and_export_prompts_use_benchmark_neutral_wording():
    export_prompts = [_system_prompt(platform, "norm1000") for platform in ("desktop", "android")]
    for prompt in (*_PROMPTS.values(), *export_prompts):
        assert not re.search(r"osworld|androidworld", prompt, re.IGNORECASE)
    assert all("0–999 normalized coordinates" in prompt for prompt in export_prompts)


def test_review_tasks_partitions_by_id_in_candidate_order():
    tasks = [{"id": key, "instruction": f"Task {key}"} for key in "abc"]
    data = {"tasks": tasks, "app": "Clock", "batch": {"wave": 2}}
    decisions = [{"id": key, "causal_needed": True, "env_feasible": key != "b", "objectively_verifiable": True,
                  "keep": True, "reason": "missing recording" if key == "b" else "executable"}
                 for key in "cba"]
    model = Mock(return_value={"reviews": decisions})
    result = review_tasks(data, model)
    request = model.call_args.args[0]
    jsonschema.validate(model.return_value, request["schema"])
    assert json.JSONDecoder().raw_decode(request["user_prompt"])[0] == {"tasks": tasks}
    assert result == {**data, "tasks": [tasks[0], tasks[2]],
                      "rejected": [{**tasks[1], "review_reason": "missing recording"}],
                      "review_stats": {"total": 3, "kept": 2, "rejected": 1}}


@pytest.mark.parametrize(("ids", "error"), [
    (["a"], "Missing"), (["a", "other"], "Unknown"), (["a", "a"], "Duplicate"),
])
def test_review_tasks_requires_exact_id_coverage(ids, error):
    model = Mock(return_value={"reviews": [{"id": key, "causal_needed": True, "env_feasible": True,
                                            "objectively_verifiable": True, "keep": True, "reason": "executable"}
                                           for key in ids]})
    with pytest.raises(ValueError, match=error):
        review_tasks({"tasks": [{"id": "a"}, {"id": "b"}]}, model)


@pytest.mark.parametrize("generate", [False, True])
def test_review_cli(task_graph, tmp_path, monkeypatch, capsys, generate):
    output = tmp_path / "reviewed.json"
    output.write_text("previous result")
    base = tmp_path / "base.json"
    env = {"files": [{"name": "tone.wav", "duration_seconds": 1}]}
    base.write_text(json.dumps(env))
    instruction = "Seek to 28:40 in tone.wav"
    task = {"id": "g0001", "instruction": instruction}
    if generate:
        args = ["generate", str(task_graph[0]), "--review", "--count", "1"]
    else:
        candidates = tmp_path / "tasks.json"
        candidates.write_text(json.dumps({"tasks": [task]}))
        args = ["review-tasks", str(candidates)]

    def model(request):
        if request["stage"] == "generate":
            return {"tasks": [generation_item("single", ["f0001"], expected_branch="", instruction=instruction)]}
        assert request["stage"] == "review_tasks"
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["env_summary"] == env
        candidate, = context["tasks"]
        assert (candidate["id"], candidate["instruction"]) == (task["id"], instruction)
        assert output.read_text() == "previous result"
        return {"reviews": [{"id": task["id"], "causal_needed": True, "env_feasible": False,
                             "objectively_verifiable": True, "keep": False, "reason": "Past the end of the tone"}]}

    adapter = Mock(return_value=model)
    monkeypatch.setattr("regrow_v2.adapter.LunaAdapter", adapter)
    monkeypatch.setattr(sys, "argv", ["regrow_v2", *args, "--base-env", str(base), "--out", str(output)])
    main()
    result = json.loads(output.read_text())
    expected_calls = ([{"max_output_tokens": 32768}, {"reasoning_effort": "high", "max_output_tokens": 8192}]
                      if generate else [{"reasoning_effort": "high", "max_output_tokens": 8192}])
    assert [call.kwargs for call in adapter.call_args_list] == expected_calls
    assert result["tasks"] == []
    assert result["review_stats"] == {"total": 1, "kept": 0, "rejected": 1}
    assert result["rejected"][0]["review_reason"] == "Past the end of the tone"
    if not generate:
        assert json.loads(capsys.readouterr().out) == result["review_stats"]


@pytest.mark.parametrize(("lang", "language_rule"), [
    (None, "指令统一使用自然英文编写"),
    ("en", "指令统一使用自然英文编写"),
    ("zh", "指令统一使用自然中文编写"),
    ("mixed", "批次内自然混合英文指令与中文指令"),
])
def test_small_graph_generates_directly_with_requested_language(task_graph, tmp_path, lang, language_rule):
    graph_path, graph = task_graph
    graph["regions"].update(editor={"name": "Editor"}, unused={"name": "Unused"})
    graph["functions"]["f0002"]["involved_regions"] = ["alarms", "editor"]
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

    item["verification_contract"]["executed_functions"] = []

    def model(request):
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["env_summary"] == env_summary
        reply = {"tasks": [item]}
        jsonschema.validate(reply, request["schema"])
        return reply

    result = generate_tasks(graph_path, output, model, count=1, mode="wave2", env_summary=env_summary)
    task, = result["tasks"]
    assert task["verification_contract"]["executed_functions"] == []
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
    item = generation_item(structure, ["f0001"], expected_branch="", expected_answer="Monday")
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
    contract = item["verification_contract"]
    contract["executed_functions"] = functions.copy()
    contract["expected_observations"] = [
        {"function_id": "f0002", "name": "name", "expected_value": name} for name in ("Standup", "Morning Run")]
    model = Mock(return_value={"tasks": [item]})
    output = tmp_path / "tasks.json"
    result = generate_tasks(graph_path, output, model, count=1, mode=mode)
    model.assert_called_once()
    jsonschema.validate(model.return_value, model.call_args.args[0]["schema"])
    task, = result["tasks"]
    assert task["functions"] == functions
    assert task["verification_contract"] == contract
    assert task["difficulty"] == "multi"
    assert json.loads(output.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("name,value", [("title", "Standup"), (" ", "Tea"), ("title", " ")])
def test_repeated_observations_reject_exact_duplicate_and_blank_fields(name, value):
    contract = {"source_regions": [], "executed_functions": ["f0002", "f0002"], "file_checks": [],
                "expected_observations": [{"function_id": "f0002", "name": "title", "expected_value": "Standup"},
                                          {"function_id": "f0002", "name": name, "expected_value": value}]}
    with pytest.raises(ValueError):
        normalize_verification_contract({"functions": ["f0002", "f0002"], "verification_contract": contract})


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


def successful_verdict():
    return {"source_verified": True, "committed": True, "instruction_satisfied": True,
            "evidence_summary": "The change is visible.", "unmet_requirements": []}


def perceived_outcome(request):
    reply = successful_verdict()
    schema = request["schema"]
    assert set(schema["properties"]) == set(schema["required"]) == set(reply)
    jsonschema.validate(reply, schema)
    return reply


@pytest.fixture
def conditional_collection(task_graph, tmp_path):
    graph_path, _ = task_graph
    groups = {"f0001": {"状态": "关闭", "days": ["Mon", "Wed", "Fri"]}, "f0002": {"状态": "启用"}}
    task = generation_item("conditional", ["f0001", "f0002"], expected_branch="else", expected_params=groups)
    task.update(init_env={"private": "unseen-seed"}, verification_contract={
        "source_regions": ["alarms"], "executed_functions": ["f0002"], "expected_observations": [
            {"function_id": "f0002", "name": "状态", "expected_value": "启用"}], "file_checks": []})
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
        return perceived_outcome(request)

    def screenshot(path):
        Image.new("L", (20, 20)).save(path)

    result = run_collection(graph_path, task, tmp_path / "run", platform="desktop", call_model=model,
                            screenshot_fn=screenshot, execute_action_fn=lambda _: pytest.fail("Unexpected action"),
                            verify_outcome=True)
    return result, requests


def test_collector_keeps_branch_out_of_model_requests(conditional_collection):
    result, requests = conditional_collection
    assert result["status"] == "done"
    assert result["max_steps"] == 35
    assert result["task"]["expected_branch"] == "else"
    assert [request["stage"] for request in requests] == ["collect_plan", "collect", "collect_verify"]
    for request in requests:
        assert "expected_branch" not in json.dumps(request)


def test_private_contract_only_reaches_collect_verify(conditional_collection):
    result, (planner, executor, verifier) = conditional_collection
    for request in (planner, executor):
        for key in ("verification_contract", "init_env", "expected_branch", "expected_params", "expected_answer",
                    "unseen-seed"):
            assert key not in json.dumps(request)
    obs, _ = json.JSONDecoder().raw_decode(verifier["user_prompt"])
    assert obs["expected_observations"] == result["task"]["verification_contract"]["expected_observations"]
    assert list(obs["source_regions"]) == ["alarms"]
    assert obs["expected_params"] == result["task"]["expected_params"]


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
        assert {"function_id": "f0003", "name": "answer", "expected_value": "Monday"} in observation["expected_observations"]
        assert observation["agent_answer"] == "On Monday."
        assert request["screenshots"] == [str(tmp_path / "run" / "frames" / "step_0001_before.png")]
        return perceived_outcome(request)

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
    assert assistant.splitlines()[0] == "Action: Answer On Monday."
    payload, = re.findall(r"<tool_call>\n(.*?)\n</tool_call>", assistant)
    call = json.loads(payload)
    assert call == {"name": tool, "arguments": {"action": "answer", "text": "On Monday."}}
    jsonschema.validate(call["arguments"], argument_schema(platform, outcomes=True))


@pytest.mark.parametrize("app", ["", "Clock"])
def test_collector_uses_reported_visibility_and_passes_failure_to_next_step(tmp_path, monkeypatch, app):
    monkeypatch.chdir(tmp_path)
    graph = {"functions": {}, "controls": {"open": {"name": "Open"}},
             "regions": {"home": {"name": "Home", "controls": ["open"], "transitions": [
                 {"from_control": "open", "action": "left_click", "to_region": "dialog"}]},
                         "dialog": {"name": "Dialog", "controls": [], "transitions": []}}}
    graph_path = Path("graph.json")
    if app:
        graph["app"] = app
    graph_path.write_text(json.dumps(graph))
    observations = []
    verifier_frames = []
    replies = iter([("continue", ["home"]), ("continue", []), ("done", [])])

    def model(request):
        if request["stage"] == "collect_plan":
            assert json.JSONDecoder().raw_decode(request["user_prompt"])[0].get("app", "") == app
            return {"visible_regions": [], "goals": [
                {"id": "g1", "target_region": "home", "goal": "Save", "done_signal": "Saved"}]}
        if request["stage"] == "collect_verify":
            assert all(Path(frame).is_file() for frame in request["screenshots"])
            context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
            assert context["step_ledger"][0]["post_observation"] == "Dialog opened."
            verifier_frames.extend(request["screenshots"])
            return perceived_outcome(request)
        observations.append(json.JSONDecoder().raw_decode(request["user_prompt"])[0])
        status, visible = next(replies)
        return {"status": status, "visible_regions": visible, "active_goal": "g1",
                "prev_step_effective": True, "prev_step_observation": "  Dialog opened.  " if len(observations) == 2 else "",
                "reason": "Save the change",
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
    saved = json.loads(Path("run/trajectory.json").read_text())["verification"]
    assert verifier_frames and [str(Path("run") / f) for f in saved["frames"]] == verifier_frames
    if app:
        nav = observations[0]["navigation"]
        assert (nav["status"], nav["target_app"], nav["target_slug"], nav["target_region"]) == (
            "switch_app", app, "", "home")
        assert observations[0]["app"] == app
    else:
        assert observations[0]["navigation"] == "no_known_path"
    assert observations[1]["visible_regions"] == ["home"]
    assert [region["id"] for region in observations[1]["region_details"]] == ["home"]
    assert observations[2]["visible_regions"] == []
    assert observations[2]["navigation"] == "no_known_path"
    assert result["steps"][0]["observation"] == "Dialog opened."
    assert observations[2]["last_steps"][-2]["observation"] == "Dialog opened."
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
                                  "prev_step_effective", "prev_step_observation", "navigation", "检查点"])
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
        **reply, "answer": "", "completed_goals": [], "prev_step_observation": "",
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


@pytest.mark.parametrize("value", [None, 0, [], False])
def test_prev_step_observation_requires_string(value):
    step = {"status": "done", "visible_regions": [], "active_goal": "g1", "prev_step_effective": True,
            "think": "The alarm is visible.", "reason": "Done"}
    with pytest.raises(ValueError, match="prev_step_observation"):
        _parse_step({**step, "prev_step_observation": value}, "desktop")


def test_completed_goals_schema_and_parse():
    reply = {"status": "done", "active_goal": "g1", "visible_regions": [], "prev_step_effective": True,
             "reason": "", "think": "The schedule is visible."}
    assert "completed_goals" in _step_schema("desktop")["required"]
    assert _parse_step(reply, "desktop", ["g1"])["completed_goals"] == []
    for invalid in ("g1", ["unknown"]):
        with pytest.raises(ValueError, match="completed_goals"):
            _parse_step({**reply, "completed_goals": invalid}, "desktop", ["g1"])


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


def test_mobile_commands_type_preserves_line_breaks_and_quoting():
    enter = ["shell", "input", "keyevent", "66"]
    assert mobile_commands({"action": "type", "text": "\nA & B\r\n\rC\n"}) == [
        enter, ["shell", "input", "text", "'A%s&%sB'"], enter, enter,
        ["shell", "input", "text", "C"], enter,
    ]
    assert mobile_commands({"action": "type", "text": ""}) == [["shell", "input", "text", "''"]]


@pytest.mark.parametrize("invalid", ["café", "a\tb", "%s"])
def test_mobile_commands_type_rejects_invalid_multiline_text(invalid):
    with pytest.raises(ValueError, match="cannot deliver this string verbatim"):
        mobile_commands({"action": "type", "text": "first line\n" + invalid})


@pytest.mark.parametrize(("name", "package"), [
    ("Markor", "net.gsantner.markor"), ("Files", "com.google.android.documentsui"),
    ("Settings", "com.android.settings"), ("Clock", "com.google.android.deskclock"),
    ("Simple SMS Messenger", "com.simplemobiletools.smsmessenger"),
    ("Messages", "com.google.android.apps.messaging"), ("Simple Gallery Pro", "com.simplemobiletools.gallery.pro"),
    ("Simple Calendar Pro", "com.simplemobiletools.calendar.pro"), ("Simple Draw Pro", "com.simplemobiletools.draw.pro"),
    ("Pro Expense", "com.arduia.expense"), ("Broccoli Recipe", "com.flauschcode.broccoli"),
    ("Tasks", "org.tasks"), ("Joplin", "net.cozic.joplin"), ("VLC", "org.videolan.vlc"),
    ("OsmAnd", "net.osmand"), ("OpenTracks", "de.dennisguse.opentracks"),
    ("Retro Music", "code.name.monkey.retromusic"), ("Audio Recorder", "com.dimowner.audiorecorder"),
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
        successful_verdict(),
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
    benchmark = (Path(__file__).resolve().parents[1] / "artifacts/runs/20261202_v2_sol12"
                 / "sft_2wave_500x2/eval_benchmarks")
    monkeypatch.syspath_prepend(str(benchmark))
    from run_androidworld_qwen3vl import parse_tool_call

    point = [20, 30]
    actions = [{"action": "open", "text": "Markor"}, {"action": "left_click", "coordinate": point},
               {"action": "right_click", "coordinate": point},
               {"action": "scroll", "coordinate": point, "pixels": 50},
               {"action": "type", "coordinate": point, "text": "example"},
               {"action": "key", "keys": ["ESC"]}]
    path, data = manifest(tmp_path / "android", "android", actions)
    data["steps"][1]["target"] = "Notes"
    path.write_text(json.dumps(data))
    monkeypatch.chdir(tmp_path)
    sample, = convert_trajectory(path)[0]
    assert "mobile_use" in sample["messages"][0]["content"]
    assert "Linux" not in sample["messages"][0]["content"]
    assert all(Path(image).is_absolute() and Path(image).is_file() for image in sample["images"])
    args = []
    descriptions = []
    for turn in sample["messages"][2::2]:
        descriptions.append(turn["content"].splitlines()[0])
        for payload in re.findall(r"<tool_call>\n(.*?)\n</tool_call>", turn["content"]):
            call = json.loads(payload)
            assert call["name"] == "mobile_use"
            jsonschema.validate(call["arguments"], argument_schema("android", outcomes=True))
            args.append(call["arguments"])
        assert parse_tool_call(turn["content"])["arguments"] == json.loads(
            re.search(r"<tool_call>\n(.*?)\n</tool_call>", turn["content"])[1])["arguments"]
    assert descriptions[:2] == ["Action: Open Markor", "Action: Tap Notes"]
    assert 'Type "example"' in descriptions[4]
    assert descriptions[-2:] == ["Action: Press Back", "Action: Terminate with success"]
    assert args == [{"action": "open", "text": "Markor"}, {"action": "click", "coordinate": point},
                    {"action": "long_press", "coordinate": point, "time": 0.6},
                    {"action": "swipe", "coordinate": point, "coordinate2": [20, 80]},
                    {"action": "click", "coordinate": point}, {"action": "type", "text": "example"},
                    {"action": "system_button", "button": "Back"},
                    {"action": "terminate", "status": "success"}]


def test_desktop_round_trips_fixed_osworld_parser(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "OSWorld"))
    from mm_agents.qwen3vl_agent import Qwen3VLAgent

    actions = [{"action": "left_click", "coordinate": [30, 40]}, {"action": "key", "keys": ["ctrl", "s"]},
               {"action": "scroll", "pixels": -190}, {"action": "scroll", "pixels": 2000}, {"action": "wait"}]
    path, data = manifest(tmp_path, actions=actions)
    data["steps"][0]["target"] = "Save"
    path.write_text(json.dumps(data))
    samples, _ = convert_trajectory(path, sample_format="step")
    commands = []
    descriptions = ["Click Save", "Press ctrl+s", "Scroll down", "Scroll up", "Wait", "Terminate with success"]
    for sample, phrase in zip(samples, descriptions, strict=True):
        text = sample["messages"][-1]["content"]
        instruction, code = Qwen3VLAgent.parse_response(None, text)
        assert text.splitlines()[0] == f"Action: {phrase}"
        assert instruction == phrase
        commands.extend(code)
    assert "click(" in commands[0]
    assert "hotkey(" in commands[1]
    assert commands[2:] == ["pyautogui.scroll(-2)", "pyautogui.scroll(8)", "WAIT", "DONE"]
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
    functions = {f"f{i}": {"name": str(i), "entry_region": f"r{i}", "involved_regions": [f"r{i}"],
                           "parameters": {"title": "text"},
                           "controls": ["c"], "param_controls": {"title": "c"}} for i in range(20)}
    graph = {"app": "Editor", "functions": functions, "controls": {"c": {"name": "Title"}},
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


@pytest.mark.parametrize(("with_base", "with_previous"), [(True, False), (True, True), (False, True)])
def test_generate_cli_passes_environment_summary(monkeypatch, tmp_path, with_base, with_previous):
    generate = Mock(return_value={"tasks": []})
    monkeypatch.setattr("regrow_v2.generate.generate_tasks", generate)
    monkeypatch.setattr("regrow_v2.adapter.LunaAdapter", Mock())
    argv = ["regrow_v2", "generate", "graph.json", "--out", str(tmp_path / "tasks.json")]
    fixtures = {"files": ["Budget.csv"]}
    session = [{"task_id": "", "instruction": "Save the change", "outcome": "",
                "functions": [], "expected_params": {}}]
    if with_base:
        base_env = tmp_path / "base.json"
        base_env.write_text(json.dumps(fixtures), encoding="utf-8")
        argv.extend(["--base-env", str(base_env)])
    if with_previous:
        trajectory, _ = manifest(tmp_path / "previous")
        argv.extend(["--prev-trajectories", str(trajectory)])

    monkeypatch.setattr(sys, "argv", argv)
    main()

    if with_base and with_previous:
        expected = {"base_fixtures": fixtures, "session_entities": session}
    else:
        expected = fixtures if with_base else session
    assert generate.call_args.kwargs["env_summary"] == expected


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
    params = {"mail/f0001": {"text": "Kyoto draft 225"}}
    item = generation_item("sequential", functions, instruction="Copy the title and mail it.",
                           expected_branch="", target_regions=[writer, mail_target], expected_params=params)
    item["verification_contract"]["source_regions"] = [writer, mail_home]
    generate_model = Mock(side_effect=[
        {"selected_functions": functions, "scenarios": []},
        {"tasks": [item]},
    ])
    result = generate_tasks(paths, tmp_path / "tasks.json", generate_model, count=1, mode="osworld")
    task, = result["tasks"]
    assert result["mode"] == "osworld"
    generation_requests = [call.args[0] for call in generate_model.call_args_list]
    assert [request["step"] for request in generation_requests] == ["generate_plan", "generate"]
    plan_prompt, generation_prompt = [req["system_prompt"] for req in generation_requests]
    assert "一并选入该应用对应的保存或导出功能" in plan_prompt
    assert "created/modified 且编辑功能未自带落盘" in generation_prompt
    assert "保存或导出功能列入公开 functions 和实际分支 executed_functions" in generation_prompt
    assert "must_contain 仅填写指令要求目标文件逐字包含的文本" in generation_prompt
    assert "默认填 []" in generation_prompt
    assert "12/24 小时制" in generation_prompt
    assert "仅用于定位来源的文件名或事件名，一律填 [] 并由验收结合提取文本综合核对" in generation_prompt
    assert "纯查询填 []" in generation_prompt
    for request in generation_requests:
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["app_names"] == {"writer": "Text Editor", "mail": "Mail Client"}
        for field in ("system_prompt", "user_prompt"):
            assert not re.search(r"osworld|androidworld", request[field], re.IGNORECASE)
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
        for field in ("system_prompt", "user_prompt"):
            assert not re.search(r"osworld|androidworld", request[field], re.IGNORECASE)
        if request["stage"] == "collect_verify":
            assert observation["expected_observations"] == [
                {"name": "text", "expected_value": "Kyoto draft 225", "function_id": functions[1]}]
            frames = [Path(frame) for frame in request["screenshots"]]
            expected_steps = [1, 2 + len(switch_steps), 3 + len(switch_steps), 4 + len(switch_steps)]
            assert [frame.name for frame in frames] == [f"step_{idx:04d}_before.png" for idx in expected_steps]
            assert len({frame.read_bytes() for frame in frames}) == len(frames)
            return perceived_outcome(request)
        assert "expected_params" not in json.dumps(request) and "Kyoto draft 225" not in json.dumps(request)
        prompt = request["system_prompt"]
        assert "额外搜索、重开条目详情或按 Ctrl+O 打开文件选择器回查" in prompt
        if request["stage"] == "collect_plan":
            assert "done_signal 描述提交或读取完成的界面标志" in prompt
            assert "非只读查询" in prompt
            assert "对应目标与 done_signal 也须包含已执行保存或提交落盘" in prompt
            assert "保存/导出弹窗正常关闭返回主界面或编辑器未保存标记消失" in prompt
            assert "严禁规划保存后额外搜索" in prompt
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
        assert "completed_goals 只列结合最新画面与 last_steps 可证实 done_signal 且先前未登记的目标 ID" in prompt
        assert "结合画面保存状态与 last_steps 确认已执行保存或提交" in prompt
        assert "点确认/保存前核准表单各字段，尤其是起止时间各自的时、分及 AM/PM" in prompt
        assert "保存/导出后弹窗正常关闭返回主界面且无未保存标记，即登记该目标完成" in prompt
        assert "若所有目标均已完成，立即返回 status=done" in prompt
        assert "严禁为自证结果额外搜索" in prompt
        assert "只读查询查看后退出，勿保存或更改。" in prompt
        for field in ("answer", "think"):
            assert f"{field} 使用与 instruction 相同的语言，英文 instruction 必须输出英文 {field}" in prompt
        visible, goal, target = next(responses)
        assert request["schema"]["properties"]["action"]["anyOf"][:-1] == argument_schema(platform)["anyOf"]
        action = {}
        if target:
            if platform == "android":
                action = ({"action": "open", "text": target} if target == "Mail Client" else
                          {"action": "click", "coordinate": [5, 5]})
            else:
                action = {"action": "left_click", "coordinate": [5, 5]}
        completed = (["g2"] if not target else ["g1"] if len(observations) == 2 else [])
        return {"status": "continue" if target else "done", "completed_goals": completed,
                "active_goal": goal, "visible_regions": visible,
                "prev_step_effective": True, "action": action, "target": target or "",
                "reason": "", "think": f"Select {target}." if target else "Mail sent."}

    def screenshot(path):
        _, step, phase = path.stem.split("_")
        Image.new("L", (20, 20), int(step) - (phase == "before")).save(path)

    execute = Mock(return_value={"exit_code": 0})
    result = run_collection(paths, task, tmp_path / "run", platform=platform, call_model=model,
                            screenshot_fn=screenshot, execute_action_fn=execute, verify_outcome=True)
    assert result["status"] == "done", result["reason"]
    assert result["verification"]["verified"]
    assert result["steps_executed"] == 3 + len(switch_steps) and result["steps"][0]["current_region"] == writer
    if platform == "android":
        execute.assert_any_call({"action": "open", "text": "Mail Client"})
    assert [obs["completed_goals"] for obs in observations] == [[], []] + [["g1"]] * (len(observations) - 2)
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


def test_anchor_frames_reserve_final_and_latest_effective_and_limit_sources():
    regions = ["first", "first", "second", "third", "fourth", "fifth", "other", "other"]
    steps = [{"before": str(i), "action": {"action": "click"}, "effective": i != 7,
              "visible_regions": [region]} for i, region in enumerate(regions)]
    assert select_anchor_frames(steps, "final", regions[:6]) == list(map(Path, ["0", "2", "3", "6", "final"]))


def test_anchor_frames_use_previous_app_last_effective_when_source_unseen():
    regions = ["writer/home", "writer/edit", "writer/menu", "mail/inbox", "mail/sent"]
    steps = [{"before": str(i), "current_region": region, "visible_regions": [region],
              "action": {"action": "click"}, "effective": i != 2} for i, region in enumerate(regions)]
    assert select_anchor_frames(steps, "final", ["mail/inbox"]) == list(map(Path, ["1", "3", "4", "final"]))


@pytest.mark.parametrize("steps", [[], [{"before": "final", "status": "done"}]])
def test_single_anchor_is_final(steps):
    assert select_anchor_frames(steps, "final") == [Path("final")]


def test_step_ledger_observations_follow_the_action():
    click = {"action": "click"}
    steps = [{"step": 1, "action": click, "target": "Open", "current_region": "home",
              "effective": True, "observation": "Menu opened."},
             {"action": click, "effective": True, "think": "Legacy text."},
             {"action": click, "effective": False, "think": "Settings visible."},
             {"status": "done", "think": "Unrelated."}]
    records = build_step_ledger(steps)
    assert records[0] == {"step": 1, "action": click, "region": "home", "target": "Open",
                          "effective": True, "post_observation": "Menu opened."}
    assert [r["post_observation"] for r in records] == ["Menu opened.", "Settings visible.", ""]


@pytest.fixture
def isolate_guest_process_reset(monkeypatch):
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] in {"pkill", "pgrep"}:
            return subprocess.CompletedProcess(command, 0 if command[0] == "pkill" else 1)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.fixture
def desktop_scenario():
    return {
        "scenario": "Kyoto Conference Travel", "platform": "desktop",
        "files": [{"path": "Documents/Budget.csv", "content": "City,Total\nKyoto,225\n", "app": "osworld_calc"}],
        "trash_files": [{"name": "old plan.txt", "original_path": "/home/user/Documents/old plan.txt",
                         "content": "Old itinerary"}],
        "emails": [{"sender": "Maya <maya@example.org>", "subject": "Kyoto budget", "body": "From Maya: 225 USD",
                    "attachments": [{"filename": "budget.txt", "content": "Kyoto: 225 USD"}]},
                   {"sender": "Cora <cora@example.org>", "subject": "Arrival", "body": "Arrive June 12"}],
    }


@pytest.fixture
def android_scenario():
    return {
        "scenario": "Kyoto Conference Travel", "platform": "android",
        "files": [{"path": "/sdcard/Documents/markor/Kyoto plan.md", "app": "android_markor", "content": "Maya's plan\n" + "a" * 500},
                  {"path": "Download/Travel.csv", "app": "android_files", "content": "City,Date\nKyoto,June 12\n"}],
        "sms": [{"sender": "Maya", "address": "+15550100123", "body": "Kyoto: Maya's arrival is June 12."}],
    }


def test_seed_base_env_groups_compact_entities(desktop_scenario, android_scenario):
    desktop_scenario["emails"][1]["folder"] = "Travel"
    env = build_base_env(desktop_scenario)
    assert env["scenario"] == desktop_scenario["scenario"]
    assert env["environment_source"] == "wave0_scripted_seed"
    apps = env["apps"]
    assert set(apps) == {"osworld_calc", "osworld_files", "osworld_thunderbird"}
    assert apps["osworld_calc"][0]["path"] == "/home/user/Documents/Budget.csv"
    assert apps["osworld_files"][0]["in_trash"] is True
    assert apps["osworld_thunderbird"][0]["attachments"] == ["budget.txt"]
    assert [item["folder"] for item in apps["osworld_thunderbird"]] == ["Local Folders/Inbox", "Local Folders/Travel"]
    apps = build_base_env(android_scenario)["apps"]
    assert set(apps) == {"android_markor", "android_files", "android_simple_sms"}
    assert len(apps["android_markor"][0]["preview"]) == len(android_scenario["files"][0]["content"])
    assert apps["android_files"][0]["path"] == "/sdcard/Download/Travel.csv"
    assert apps["android_simple_sms"] == [{"type": "sms", **android_scenario["sms"][0]}]


def test_thunderbird_offline_profile_without_seed_mail(tmp_path, isolate_guest_process_reset):
    scenario = {"scenario": "Local drafts", "platform": "desktop", "files": []}
    op, = apply_desktop_scenario(scenario, controller_url="http://guest", apps=["osworld_thunderbird"], dry_run=True)
    profile = tmp_path / ".thunderbird/profile"
    folders = profile / "Mail/Local Folders"
    folders.mkdir(parents=True)
    prefs = profile / "prefs.js"
    prefs.write_text('user_pref("mail.accountmanager.accounts", "account1,account2");\n'
                     'user_pref("mail.accountmanager.defaultaccount", "account1");\n'
                     'user_pref("mail.accountmanager.localfoldersserver", "server2");\n'
                     'user_pref("mail.account.account1.server", "server1");\n'
                     'user_pref("mail.account.account1.identities", "id2");\n'
                     'user_pref("mail.server.server1.type", "imap");\n'
                     'user_pref("mail.server.server1.hostname", "outlook.office365.com");\n'
                     'user_pref("mail.server.server1.check_new_mail", true);\n'
                     'user_pref("mail.account.account2.server", "server2");\n'
                     'user_pref("mail.server.server2.type", "none");\n'
                     'user_pref("mail.identity.id2.draft_folder", "imap://inbox");\n'
                     'user_pref("calendar.registry.test.disabled", true);\n')
    index = profile / "global-messages-db.sqlite"
    index.touch()
    sessions = [profile / name for name in ("session.json", "sessionCheckpoints.json")]
    for session in sessions:
        session.write_text("{}")
    script = op["command"][2].removeprefix("from pathlib import Path\n")
    exec(script, {"Path": lambda path: tmp_path / Path(path).relative_to("/home/user")})
    values = {key: json.loads(value) for key, value in re.findall(r'user_pref\("([^"]+)", (.+)\);', prefs.read_text())}
    assert values["mail.accountmanager.accounts"] == values["mail.accountmanager.defaultaccount"] == "account2"
    assert set(values["mail.account.account2.identities"].split(",")) == {"id1", "id2"}
    assert values["mail.identity.id1.useremail"] == "user@local.example"
    assert (folders / "Inbox").is_file()
    for key in ("mailnews.start_page.enabled", "mail.server.server1.login_at_startup",
                "mail.server.server1.check_new_mail", "calendar.registry.test.readOnly", "calendar.registry.test.disabled"):
        assert values[key] is False
    for key, folder in (("draft_folder", "Drafts"), ("fcc_folder", "Sent")):
        assert (folders / folder).is_file()
        for identity in ("id1", "id2"):
            assert values[f"mail.identity.{identity}.{key}"] == f"mailbox://nobody@Local%20Folders/{folder}"
    assert not index.exists()
    assert all(not session.exists() for session in sessions)


@pytest.mark.parametrize("method", ["execute", "execute_qwen"])
@pytest.mark.parametrize("length,interval", [(80, 0.03), (81, 0.004), (2200, 0.004)])
def test_desktop_typing_interval_and_timeout(monkeypatch, method, length, interval):
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    adapter = DesktopAdapter("http://guest", action_wait=0)
    literal = ",interval=0.03)"
    text = literal.ljust(length - 2, "x") + "\ny"
    getattr(adapter, method)({"action": "type", "text": text})
    call = post.call_args.kwargs
    code = call["json"]["command"][-1].removeprefix("import pyautogui, time; ")
    keyboard = Mock()
    exec(code, {"pyautogui": keyboard})
    typed = keyboard.write.call_args_list
    assert "\n".join(item.args[0] for item in typed) == text
    assert all(item.kwargs["interval"] == interval for item in typed)
    assert call["timeout"] == (30 if len(code) <= 200 else min(120, 30 + len(code) // 20))


def test_desktop_seed_dry_run_plans_files_trash_and_mime_mail(tmp_path, desktop_scenario, isolate_guest_process_reset):
    desktop_scenario["emails"][0]["attachments"].append({"filename": "budget.ods", "content": "ID\n0012"})
    post = Mock()
    operation, = apply_desktop_scenario(desktop_scenario, controller_url="http://guest/", dry_run=True, post_fn=post)
    post.assert_not_called()
    assert operation["url"] == "http://guest/execute" and operation["command"][:2] == ["python3", "-c"]
    script = operation["command"][2].removeprefix("from pathlib import Path\n")
    guest = {"Path": lambda path: tmp_path / Path(path).relative_to("/home/user")}
    folders = tmp_path / ".thunderbird/profile/Mail/Local Folders"
    folders.mkdir(parents=True)
    exec(script, guest)
    folder = folders / "Inbox"
    folder.write_bytes(folder.read_bytes().rstrip(b"\n"))
    index = folders / "Inbox.msf"
    index.touch()
    exec(script, guest)
    assert not index.exists()
    trash = tmp_path / ".local/share/Trash"
    assert (tmp_path / "Documents/Budget.csv").read_text() == "City,Total\nKyoto,225\n"
    assert (trash / "files/old plan.txt").read_text() == "Old itinerary"
    assert re.fullmatch(r"\[Trash Info\]\nPath=/home/user/Documents/old%20plan\.txt\n"
                        r"DeletionDate=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\n",
                        (trash / "info/old plan.txt.trashinfo").read_text())
    with_mime = mailbox.mbox(folder, create=False)
    try:
        first, second, *appended = with_mime.values()
        assert [message["Subject"] for message in appended] == ["Kyoto budget", "Arrival"]
        assert (first["Subject"], second["Subject"]) == ("Kyoto budget", "Arrival")
        assert first["To"] == "user@local.example"
        body, attachment, sheet = first.get_payload()
        assert "From Maya: 225 USD" in body.get_payload()
        assert (attachment.get_filename(), attachment.get_payload(decode=True).strip()) == ("budget.txt", b"Kyoto: 225 USD")
        assert sheet.get_filename() == "budget.ods" and sheet.get_content_maintype() == "application"
        with ZipFile(BytesIO(sheet.get_payload(decode=True))) as archive:
            assert b'office:value-type="string"><text:p>0012</text:p>' in archive.read("content.xml")
    finally:
        with_mime.close()


def test_retired_clock_functions_and_verified_recipe_and_rename_paths():
    root = Path(__file__).resolve().parents[1] / "artifacts/runs/20261202_v2_sol12"
    clock = json.loads((root / "android_clock/frozen_graph.json").read_bytes())
    assert [fn["id"] for fn in clock["functions"]] == [f"f{i:04d}" for i in range(1, 57)]
    assert clock["stats"]["functions_count"] == clock["stats"]["functions"] == 56
    for app, source, control, action, target in (
        ("android_broccoli", "r0015", "c0084", "left_click", "r0006"),
        ("osworld_files", "r0001", "c0001", "key:F2", "r0052"),
    ):
        raw, frozen = (json.loads((root / app / name).read_bytes())
                       for name in ("graph.json", "frozen_graph.json"))
        edge, = [e for e in raw["regions"][source]["transitions"]
                 if (e["from_control"], e["action"], e["to_region"]) == (control, action, target)]
        assert frozen["regions"][source]["transitions"].count(edge) == 1
        if app == "android_broccoli":
            edit, = (fn for fn in frozen["functions"] if fn["id"] == "f0013")
            assert edit["controls"] == ["c0008", "c0010", "c0048", "c0050", "c0051", "c0052", "c0053",
                                        "c0054", "c0055", "c0056", "c0022", "c0023", "c0057"]


def test_android_seed_dry_run_plans_push_scan_and_quoted_sms(android_scenario):
    run = Mock()
    operations = apply_android_scenario(android_scenario, serial="offline", adb_bin="r-adb", dry_run=True, run_fn=run)
    run.assert_not_called()
    commands = [operation["command"] for operation in operations]
    assert all(command[:3] == ["r-adb", "-s", "offline"] for command in commands)
    assert shlex.split(commands[0][-1]) == ["mkdir", "-p", "/sdcard/Documents/markor"]
    assert commands[1][3:] == ["push", "<staging>/0", "/sdcard/Documents/markor/Kyoto plan.md"]
    assert operations[1]["content"] == android_scenario["files"][0]["content"]
    assert commands[2][3:] == ["shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                               "-d", "file:///sdcard/Documents/markor/Kyoto%20plan.md"]
    assert shlex.split(commands[3][-1]) == ["content", "call", "--uri", "content://media", "--method",
                                            "scan_file", "--arg", "/sdcard/Documents/markor/Kyoto plan.md", "||", "true"]
    sms = android_scenario["sms"][0]
    role, raw, data, delivery, inbox = commands[8:13]
    assert "content://sms/inbox" in inbox[-1] and "exit 1" in inbox[-1]
    collapse, home = commands[-2:]
    assert shlex.split(role[-1]) == ["cmd", "role", "add-role-holder", "android.app.role.SMS",
                                     "com.simplemobiletools.smsmessenger"]
    assert "content insert --uri content://com.android.contacts/raw_contacts" in raw[-1]
    assert "vnd.android.cursor.item/name --bind data1:s:Maya" in data[-1]
    assert "vnd.android.cursor.item/phone_v2 --bind data1:s:+15550100123" in data[-1]
    assert delivery[3:] == ["emu", "sms", "send", sms["address"], sms["body"]]
    assert collapse[3:] == ["shell", "cmd statusbar collapse"]
    assert home[3:] == ["shell", "input keyevent KEYCODE_HOME"]
    assert apply_android_scenario(android_scenario, serial="offline", adb_bin="r-adb", dry_run=True) == operations


@pytest.mark.parametrize("suffix, mime, content", [
    ("docx", None, "A & B\n\n<Agenda>"),
    ("odt", "text", "A & B\n\n<Agenda>"),
    ("ods", "spreadsheet", 'City,Total\n"Kyoto, Japan",225.50'),
    ("odp", "presentation", "Agenda & costs\nFlights\n---\n<Hotel>"),
    ("odp", "presentation", "Agenda & costs\nFlights"),
])
def test_seed_office_archives(suffix, mime, content):
    payload = _file_payload(Path(f"Trip.{suffix}"), content)
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.testzip() is None
        if suffix == "docx":
            assert set(archive.namelist()) == {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
            relation, = ElementTree.fromstring(archive.read("_rels/.rels"))
            assert relation.attrib["Target"] == "word/document.xml"
            document = ElementTree.fromstring(archive.read("word/document.xml"))
            assert ["".join(p.itertext()) for p in document.findall(".//{*}p")] == content.splitlines()
            return
        first, *_ = archive.infolist()
        assert first.filename == "mimetype" and first.compress_type == ZIP_STORED
        expected_mime = f"application/vnd.oasis.opendocument.{mime}"
        assert archive.read("mimetype").decode() == expected_mime
        manifest = ElementTree.fromstring(archive.read("META-INF/manifest.xml"))
        namespace = "{urn:oasis:names:tc:opendocument:xmlns:manifest:1.0}"
        assert {entry.attrib[namespace + "full-path"]: entry.attrib[namespace + "media-type"]
                for entry in manifest} == {"/": expected_mime, "content.xml": "text/xml"}
        document = ElementTree.fromstring(archive.read("content.xml"))
    if suffix == "odt":
        assert [p.text or "" for p in document.findall(".//{*}p")] == content.splitlines()
    elif suffix == "ods":
        header, data = document.findall(".//{*}table-row")
        assert [cell.find("{*}p").text for cell in header] == ["City", "Total"]
        assert data[0].find("{*}p").text == "Kyoto, Japan"
        office = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
        assert data[1].attrib == {office + "value-type": "float", office + "value": "225.50"}
    else:
        assert [[p.text for p in page.findall("{*}frame/{*}text-box/{*}p")]
                for page in document.findall(".//{*}page")] == [slide.splitlines() for slide in content.split("\n---\n")]


def test_desktop_seed_binary_files_and_offline_bookmarks(tmp_path, isolate_guest_process_reset):
    assets = {
        "Trip.docx": ("osworld_writer", "Itinerary"), "Notes.odt": ("osworld_writer", "Draft"),
        "Budget.ods": ("osworld_calc", "City,Total\nKyoto,225"),
        "Plan.odp": ("osworld_impress", "Agenda"), "Map.PNG": ("osworld_gimp", "Map"),
        "Tone.wav": ("osworld_vlc", "Reminder"), "Mix.m3u": ("osworld_vlc", "#EXTM3U\nTone.wav\n"),
        "Start.wav": ("osworld_vlc", "Start"), "End.wav": ("osworld_vlc", "End"),
        "Trip.html": ("osworld_chrome", "<h1>Kyōto</h1>"),
    }
    bookmark = {"name": "Trip", "url": "file:///home/user/Documents/Trip.html"}
    scenario = {"scenario": "Travel", "platform": "desktop", "bookmarks": [bookmark], "files": [
        {"path": f"Documents/{name}", "content": content} for name, (_, content) in assets.items()
    ]}
    apps = build_base_env(scenario)["apps"]
    assert set(apps) == {app for app, _ in assets.values()}
    for name, (app, _) in assets.items():
        assert any(item["name"] == name and item["type"] == "file" for item in apps[app])
    png, = apps["osworld_gimp"]
    wav, playlist, *_ = apps["osworld_vlc"]
    assert "preview" not in png and png["asset_note"] == "synthetic 160x120 solid/striped RGB PNG (no drawn scene)"
    assert "preview" not in wav and wav["asset_note"] == "synthetic 20-second 8kHz PCM WAV tone"
    assert wav["duration_seconds"] == 20
    assert playlist["preview"] == assets["Mix.m3u"][1]
    assert apps["osworld_writer"][0]["preview"] == assets["Trip.docx"][1]
    assert apps["osworld_chrome"][-1] == {"type": "bookmark", **bookmark}

    def post_script(url, *, json, timeout):
        def guest_path(path):
            return tmp_path / Path(path).relative_to("/home/user")

        assert url == "http://guest/execute" and json["shell"] is False
        assert json["command"][:2] == ["python3", "-c"]
        assert len(json["command"][2].encode()) < 32_000
        script = json["command"][2].removeprefix("from pathlib import Path\n")
        exec(script, {"Path": guest_path})
        return Mock(json=lambda: {"returncode": 0})

    post = Mock(side_effect=post_script)
    registry = tmp_path / ".config/libreoffice/4/user/registrymodifications.xcu"
    registry.parent.mkdir(parents=True)
    registry.write_text('<oor:items xmlns:oor="urn:oor"><item oor:path="/WriterWindowState"><node/></item>'
                        '<item oor:path="/Calc"><prop oor:name="WindowState"><value>10</value></prop>'
                        '<prop oor:name="ooSetupFactoryWindowAttributes"><value>0,0,2,2</value></prop>'
                        '<prop oor:name="Zoom"><value>100</value></prop></item></oor:items>')
    dry_run = apply_desktop_scenario(scenario, controller_url="http://guest", dry_run=True, post_fn=post)
    assert json.loads(json.dumps(dry_run)) == dry_run
    post.assert_not_called()
    apply_desktop_scenario(scenario, controller_url="http://guest", post_fn=post)
    post.assert_called_once()
    documents = tmp_path / "Documents"
    assert [p.attrib["{urn:oor}name"] for p in ElementTree.parse(registry).findall(".//prop")] == ["Zoom"]
    assert "WindowState" not in registry.read_text()
    for name in ("Map.PNG", "Tone.wav", "Start.wav", "End.wav"):
        assert (documents / name).read_bytes() == _file_payload(Path(name), assets[name][1])
    for name in ("Trip.docx", "Notes.odt", "Budget.ods", "Plan.odp"):
        with ZipFile(documents / name) as archive:
            assert archive.testzip() is None
    with Image.open(documents / "Map.PNG") as image:
        assert (image.mode, image.size) == ("RGB", (160, 120))
    with wave.open(str(documents / "Tone.wav")) as audio:
        assert (audio.getframerate(), audio.getnframes()) == (8000, 160000)
    for name in ("Mix.m3u", "Trip.html"):
        assert (documents / name).read_text(encoding="utf-8") == assets[name][1]

    path = tmp_path / ".config/google-chrome/Default/Bookmarks"
    initial = json.loads(path.read_text(encoding="utf-8"))
    assert initial["version"] == 1 and set(initial["roots"]) == {"bookmark_bar", "other", "synced"}
    trip, = initial["roots"]["bookmark_bar"]["children"]
    assert (trip["type"], trip["name"], trip["url"]) == ("url", bookmark["name"], bookmark["url"])
    existing = dict(trip, id="23", guid="b913f5de-55c6-4de7-8c1f-6887202a156f", name="Existing")
    initial["roots"]["other"]["children"].append(existing)
    path.write_text(json.dumps(initial), encoding="utf-8")
    agenda = {"name": "Agenda", "url": bookmark["url"] + "#agenda"}
    apply_desktop_scenario(dict(scenario, files=[], bookmarks=[bookmark, agenda]),
                           controller_url="http://guest", post_fn=post)
    merged = json.loads(path.read_text(encoding="utf-8"))["roots"]
    assert merged["other"]["children"] == [existing]
    retained, added = merged["bookmark_bar"]["children"]
    assert retained == trip
    assert (added["id"], added["name"], added["url"]) == ("24", agenda["name"], agenda["url"])


def test_android_seed_binary_media_staging():
    scenario = {"scenario": "Travel", "platform": "android", "files": [
        {"path": "Pictures/Map.png", "content": "Kyoto map"},
        {"path": "Music/Tone.wav", "content": "Boarding reminder"},
    ]}
    apps = build_base_env(scenario)["apps"]
    assert apps["android_gallery"][0]["name"] == "Map.png"
    assert apps["android_retromusic"][0]["name"] == "Tone.wav"
    staged = {}

    def record_push(command, **kwargs):
        if command[3] == "push":
            staged[command[-1]] = Path(command[-2]).read_bytes()

    run = Mock(side_effect=record_push)
    operations = apply_android_scenario(scenario, serial="offline", dry_run=True, run_fn=run)
    assert json.loads(json.dumps(operations)) == operations
    run.assert_not_called()
    apply_android_scenario(scenario, serial="offline", run_fn=run)
    commands = [call.args[0] for call in run.call_args_list]
    for index, command in enumerate(commands):
        if command[3] == "push":
            assert commands[index + 1] == ["adb", "-s", "offline", "shell", "am", "broadcast", "-a",
                                           "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", f"file://{command[-1]}"]
    pushes = [operation for operation in operations if operation["command"][3] == "push"]
    assert len(pushes) == 2
    for operation in pushes:
        assert operation["encoding"] == "base64"
        assert staged[operation["command"][-1]] == base64.b64decode(operation["content"])
    other_png = _file_payload(Path("Map.png"), "Different map")
    with Image.open(BytesIO(staged["/sdcard/Pictures/Map.png"])) as image, Image.open(BytesIO(other_png)) as other:
        assert (image.mode, image.size) == ("RGB", (160, 120))
        assert image.getpixel((0, 0)) != other.getpixel((0, 0))
    with wave.open(BytesIO(staged["/sdcard/Music/Tone.wav"])) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getnframes()) == (1, 1, 8000, 160000)
        samples = audio.readframes(160000)
        assert (len(samples), samples[0], min(samples), max(samples)) == (160000, 128, 68, 188)


def test_guest_file_readers_distinguish_missing_and_failed_reads(monkeypatch):
    desktop = DesktopAdapter("http://offline")
    response = Mock()
    monkeypatch.setattr("regrow_v2.adapter.requests.post", Mock(return_value=response))
    response.json.side_effect = [
        {"returncode": 44}, {"returncode": 1, "error": "Permission denied"},
        {"returncode": 0, "output": "/wA="},
    ]
    assert desktop.read_guest_file("Documents/test") is None
    with pytest.raises(RuntimeError, match="Permission denied"):
        desktop.read_guest_file("Documents/test")
    assert desktop.read_guest_file("Documents/test") == b"\xff\x00"

    android = AndroidAdapter("offline")
    results = [subprocess.CompletedProcess([], 1, b"", b"No such file or directory"),
               subprocess.CompletedProcess([], 1, b"", b"Permission denied"),
               subprocess.CompletedProcess([], 0, b"0" * 64, b""),
               subprocess.CompletedProcess([], 0, b"changed during transfer", b"")]
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", Mock(side_effect=results))
    assert android.read_guest_file("Download/test") is None
    with pytest.raises(subprocess.CalledProcessError):
        android.read_guest_file("Download/test")
    with pytest.raises(RuntimeError, match="integrity"):
        android.read_guest_file("Download/test")


def test_android_read_screen_retries_only_screencap(monkeypatch):
    image = BytesIO()
    Image.new("RGB", (80, 60)).save(image, format="PNG")
    png = image.getvalue()
    truncated = png[:png.index(b"IDAT") + 6]
    with Image.open(BytesIO(truncated)) as header:
        assert header.size == (80, 60)
    run = Mock(side_effect=[Mock(returncode=0, stdout=truncated), Mock(returncode=0, stdout=png)])
    sleep = Mock()
    monkeypatch.setattr("regrow_v2.adapter.subprocess.run", run)
    monkeypatch.setattr("regrow_v2.adapter.time.sleep", sleep)
    device = AndroidAdapter("offline")
    assert device._read_screen() == png and device._size == (80, 60)
    sleep.assert_called_once_with(0.4)
    run.side_effect = [Mock(returncode=1, stderr=b"offline"), Mock(returncode=0, stdout=b""),
                       Mock(returncode=0, stdout=png[:-1])]
    with pytest.raises(RuntimeError, match="3 attempts"):
        device._read_screen()
    assert run.call_count == 5 and sleep.call_count == 3
    assert all(call.args[0] == ["adb", "-s", "offline", "exec-out", "screencap", "-p"]
               for call in run.call_args_list)


def test_generated_scenario_uses_today_for_scheduled_dates(monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2031, 12, 30)
    monkeypatch.setattr("regrow_v2.seed_env.datetime", clock)
    model = Mock(return_value={"scenario": "Travel", "platform": "android", "files": []})
    generate_scenario_pack("Travel", "android", ["android_calendar"], model)
    prompt = model.call_args.args[0]["system_prompt"]
    assert "Today is 2031-12-30" in prompt
    assert "today or within the next 1-60 days" in prompt


def test_generated_desktop_bookmarks_are_optional():
    desktop_scenario = {"scenario": "Travel", "platform": "desktop", "files": [
        {"path": "Documents/Trip.html", "content": "<p>Travel</p>", "app": "osworld_chrome"}]}
    scenario = dict(desktop_scenario, bookmarks=[{"name": "Trip", "url": "file:///home/user/Documents/Trip.html"}])
    model = Mock(side_effect=[json.dumps(desktop_scenario), json.dumps(scenario)])
    for expected in (desktop_scenario, scenario):
        assert generate_scenario_pack("Travel", "desktop", ["osworld_chrome"], model) == expected
        request = model.call_args.args[0]
        jsonschema.validate(expected, request["schema"])
    assert model.call_count == 2


@pytest.mark.parametrize("platform", ["desktop", "android"])
def test_wave0_minimal_pack_keeps_original_summary(platform):
    pack = {"scenario": "Empty", "platform": platform, "files": []}
    if platform == "android":
        run = Mock()
        apply_android_scenario(pack, serial="offline", run_fn=run)
        commands = [call.args[0][-1] for call in run.call_args_list]
        assert set(commands[:-2]) == {f"am force-stop {pkg}" for pkg in AndroidAdapter._APP_PACKAGES.values()}
        assert commands[-2:] == ["cmd statusbar collapse", "input keyevent KEYCODE_HOME"]
    else:
        assert len(apply_desktop_scenario(pack, controller_url="http://guest", dry_run=True)) == 1
    assert build_base_env(pack) == {
        "scenario": "Empty", "environment_source": "wave0_scripted_seed", "apps": {},
    }


@pytest.mark.parametrize("platform,app,allowed,forbidden", [
    ("android", "android_clock", {"alarms"}, {"sms", "calendar_events", "contacts", "call_logs"}),
    ("android", "android_simple_sms", {"sms"}, {"contacts", "alarms", "call_logs"}),
    ("android", "android_calendar", {"calendar_events"}, {"contacts", "device_state"}),
    ("desktop", "osworld_vscode", {"git_repos"}, {"local_sites", "emails", "bookmarks"}),
    ("desktop", "osworld_chrome", {"local_sites", "bookmarks"}, {"git_repos", "emails"}),
])
def test_requested_apps_scope_schema_and_validation(platform, app, allowed, forbidden):
    pack = {"scenario": "Review", "platform": platform, "files": []}
    model = Mock(return_value=pack)
    assert generate_scenario_pack("Review", platform, [app], model) == pack
    schema = model.call_args.args[0]["schema"]
    jsonschema.validate(pack, schema)
    assert allowed <= set(schema["properties"])
    for field in forbidden | {"clipboard", "notifications", "system_time"}:
        assert field not in schema["properties"]
        model.return_value = {**pack, field: []}
        with pytest.raises(ValueError):
            generate_scenario_pack("Review", platform, [app], model)


@pytest.mark.parametrize("apps,path,owner,expected", [
    (["android_draw"], "Pictures/Map.PNG", None, None),
    (["android_gallery", "android_draw"], "Pictures/Map.png", "android_draw", "android_draw"),
    (["android_draw"], "Download/Map.png", "android_draw", None),
    (["android_vlc"], "Music/Tone.wav", "android_vlc", "android_vlc"),
    (["android_retromusic"], "Pictures/Tone.wav", "android_retromusic", None),
    (["android_markor"], "/sdcard/Documents/markor/notes.md", "android_markor", "android_markor"),
    (["android_markor"], "/sdcard/Download/notes.md", None, None),
    (["android_markor"], "/sdcard/Documents/markor/notes.png", None, None),
    (["android_gallery"], "Download/Map.png", "android_draw", None),
    (["android_draw"], "Download/Map.wav", "android_draw", None),
    (["android_simple_sms"], "Download/notes.txt", None, None),
])
def test_file_ownership_follows_requested_apps(apps, path, owner, expected):
    item = {"path": path, "content": "Travel"}
    if owner:
        item["app"] = owner
    pack = {"scenario": "Travel", "platform": "android", "files": [item]}
    model = Mock(return_value=pack)
    if expected is None:
        with pytest.raises(ValueError):
            generate_scenario_pack("Travel", "android", apps, model)
    else:
        generated = generate_scenario_pack("Travel", "android", apps, model)
        assert set(build_base_env(generated, apps=apps)["apps"]) == {expected}


def test_android_device_state_is_owned_by_settings():
    state = {"battery_level": 0, "charging": False, "geo": {"lat": 35.5, "lon": 139.7},
             "dnd": "priority", "wifi": False, "bluetooth": True}
    pack = {"scenario": "Review", "platform": "android", "files": [], "device_state": state}
    apps = ["android_settings"]
    assert build_base_env(pack, apps=apps)["apps"] == {"android_settings": [{"type": "device_state", **state}]}
    commands = [op["command"][3:] for op in apply_android_scenario(pack, serial="offline", dry_run=True, apps=apps)]
    assert ["emu", "power", "capacity", "0"] in commands and ["emu", "power", "ac", "off"] in commands
    assert ["emu", "geo", "fix", "139.7", "35.5"] in commands
    shell = [shlex.split(" ".join(cmd[1:])) for cmd in commands if cmd[0] == "shell"]
    assert ["cmd", "notification", "set_dnd", "priority"] in shell
    assert ["svc", "wifi", "disable"] in shell and ["svc", "bluetooth", "enable"] in shell


def test_calendar_events_use_app_database_and_verify_insert():
    event = {"title": "Team's review", "start": "2030-12-10 10:00", "end": "2030-12-10 11:00",
             "location": "Room B", "description": "Team review"}
    pack = {"scenario": "Review", "platform": "android", "files": [], "calendar_events": [event]}
    assert build_base_env(pack)["apps"] == {"android_calendar": [{"type": "calendar_event", **event}]}
    ops = apply_android_scenario(pack, serial="offline", dry_run=True)
    script = "\n".join(" ".join(op["command"][3:]) for op in ops)
    assert "content://com.android.calendar/events" not in script
    for expected in ("com.simplemobiletools.calendar.pro", "events.db", "su 0 stat -c %u",
                     'su "$uid" sqlite3 -bail', "Room B", "Team review", "CHECK(n = 1)", "COUNT(*)"):
        assert expected in script


def test_wave0_desktop_archive_git_and_local_site(tmp_path, monkeypatch):
    site = {"port": 8123, "root": "Sites/ops", "bookmark_name": "Ops", "pages": {"docs/index.html": "<p>Team</p>"}}
    repo = {"path": "Projects/ops", "commits": [
        {"message": "Initial roster", "files": {"team/list": "First"}},
        {"message": "Update roster", "files": {"team/list": "Second"}}], "uncommitted": {"team/list": "Draft"}}
    timestamp = "2026-12-10 01:00:00"
    pack = {"scenario": "Team", "platform": "desktop", "files": [
        {"path": "Files/ops.zip", "content": "=== a.txt ===\nOne\n=== docs/b.txt ===\nTwo",
         "mtime": timestamp, "readonly": True}], "git_repos": [repo],
        "local_sites": [site]}
    env = build_base_env(pack)
    entry, = env["apps"]["osworld_files"]
    assert entry["readonly"] and entry["mtime"] == timestamp and entry["archive_entries"] == ["a.txt", "docs/b.txt"]
    assert env["apps"]["osworld_vscode"] == [{"type": "git_repo", "path": "/home/user/Projects/ops", "branch": "main",
                                              "commits": ["Initial roster", "Update roster"], "uncommitted": ["team/list"]}]
    url = "http://127.0.0.1:8123/"
    assert env["apps"]["osworld_chrome"] == [
        {"type": "local_site", "url": url, "pages": ["docs/index.html"], "previews": site["pages"]},
        {"type": "bookmark", "name": "Ops", "url": url}]
    post = Mock()
    op, = apply_desktop_scenario(pack, controller_url="http://guest", dry_run=True, post_fn=post)
    post.assert_not_called()
    real_popen = subprocess.Popen
    server = Mock()
    server.return_value.poll.return_value = None
    os_command = Mock(return_value=subprocess.CompletedProcess([], 1))
    real_run = subprocess.run

    def run(args, **kwargs):
        return (real_run if args[0] == "git" else os_command)(args, **kwargs)

    def popen(args, **kwargs):
        return (real_popen if args[0] == "git" else server)(args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", run)
        patch.setattr(subprocess, "Popen", popen)
        probe = MagicMock()
        patch.setattr("socket.create_connection", probe)
        script = op["command"][2].removeprefix("from pathlib import Path\n")
        exec(script, {"Path": lambda path: tmp_path / Path(path).relative_to("/home/user")})
    probe.assert_called_once_with(("127.0.0.1", site["port"]), timeout=1)
    path = tmp_path / "Files/ops.zip"
    assert path.stat().st_mtime == 1796864400 and path.stat().st_mode & 0o777 == 0o444
    with ZipFile(path) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == {"a.txt": b"One\n", "docs/b.txt": b"Two"}
    root = tmp_path / repo["path"]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    assert git("branch", "--show-current") == "main"
    assert git("log", "--format=%s", "--reverse").splitlines() == ["Initial roster", "Update roster"]
    assert git("show", "HEAD:team/list") == "Second" and (root / "team/list").read_text() == "Draft"
    assert git("diff", "--name-only") == "team/list"
    site_root = tmp_path / site["root"]
    assert (site_root / "docs/index.html").read_text() == "<p>Team</p>"
    server.assert_called_once_with(["python3", "-m", "http.server", "8123", "--bind", "127.0.0.1",
                                    "--directory", str(site_root)], start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    bookmarks = json.loads((tmp_path / ".config/google-chrome/Default/Bookmarks").read_text())
    bookmark, = bookmarks["roots"]["bookmark_bar"]["children"]
    assert (bookmark["name"], bookmark["url"]) == ("Ops", url)


def test_wave0_zip_fallback_and_prompt_awareness():
    with ZipFile(BytesIO(_file_payload(Path("notes.zip"), "unstructured notes"))) as archive:
        assert archive.read("README.txt") == b"unstructured notes"
    reply = {"id": "t1", "causal_needed": True, "env_feasible": True, "objectively_verifiable": True,
             "keep": True, "reason": "Local site is seeded"}
    model = Mock(return_value={"reviews": [reply]})
    review_tasks({"tasks": [{"id": "t1"}]}, model)
    for prompt in [*_PROMPTS.values(), model.call_args.args[0]["system_prompt"]]:
        assert all(key in prompt for key in ("local_sites", "device_state", "http://127.0.0.1:<port>"))


def test_desktop_seed_chunks_one_oversized_file(tmp_path, monkeypatch, isolate_guest_process_reset):
    monkeypatch.setattr("regrow_v2.seed_env._DESKTOP_HOME", tmp_path)
    content = "Kyōto 東京\n" * 12_000
    pack = {"scenario": "Travel", "platform": "desktop", "files": [{"path": "trip.txt", "content": content}]}

    def post(url, *, json, timeout):
        script = json["command"][2]
        assert len(script.encode()) <= 60_000
        exec(script, {})
        return Mock(json=lambda: {"returncode": 0})

    ops = apply_desktop_scenario(pack, controller_url="http://guest", post_fn=post)
    assert len(ops) > 1 and (tmp_path / "trip.txt").read_text() == content


def test_desktop_settings_only_and_controller_errors(monkeypatch):
    setting = {"schema": "org.gnome.desktop.interface", "key": "clock-format", "value": "24h"}
    pack = {"platform": "desktop", "scenario": "Clock", "files": [], "settings": [setting]}
    assert build_base_env(pack)["apps"] == {"osworld_settings": [{"type": "setting", **setting}]}
    post = Mock()
    post.return_value.json.return_value = {"returncode": 1, "error": "unknown key"}
    with pytest.raises(RuntimeError, match="unknown key"):
        apply_desktop_scenario(pack, controller_url="http://guest", post_fn=post)
    run = Mock(return_value=subprocess.CompletedProcess([], 1))
    monkeypatch.setattr("subprocess.run", run)
    exec(post.call_args.kwargs["json"]["command"][2], {})
    for name in ("code", "gedit", "gimp", "gimp-2.10", "vlc", "nautilus", "gnome-control-c"):
        run.assert_any_call(["pkill", "-TERM", "-x", name])
    run.assert_any_call(["gsettings", "set", setting["schema"], "clock-format", "24h"], check=True)
    post.return_value.raise_for_status.side_effect = requests.HTTPError("HTTP 500")
    post.return_value.text = "argument list too long".ljust(300) + "excess"
    with pytest.raises(requests.HTTPError, match="HTTP 500.*argument list too long") as exc:
        apply_desktop_scenario(pack, controller_url="http://guest", post_fn=post)
    assert "excess" not in str(exc.value)


def test_android_settings_alarms_and_staged_imports():
    settings = [{"kind": "uimode", "value": "yes"},
                {"kind": "settings", "namespace": "system", "key": "time_12_24", "value": "24"}]
    alarms = [{"hour": 6, "minutes": 5, "message": "Maya's train"}, {"hour": 23, "minutes": 59}]
    pack = {"platform": "android", "scenario": "Trip", "settings": settings, "alarms": alarms,
            "files": [{"path": "Download/Trip.GPX", "app": "android_opentracks", "content": "<gpx/>"},
                      {"path": "Download/Trip.ics", "app": "android_calendar", "content": "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"}]}
    apps = build_base_env(pack)["apps"]
    assert generate_scenario_pack("Trip", "android", list(apps), Mock(return_value=pack)) == pack
    assert apps["android_settings"] == [{"type": "setting", **s} for s in settings]
    assert apps["android_clock"] == [{"type": "alarm", **a} for a in alarms]
    ops = apply_android_scenario(pack, serial="offline", dry_run=True)
    assert apps["android_opentracks"][0]["path"] == "/sdcard/Download/Tracks/Trip.GPX"
    assert apps["android_calendar"][0]["path"] == "/sdcard/Download/Trip.ics"
    for index, app in enumerate(["android_opentracks", "android_calendar"]):
        entry, = apps[app]
        push = ops[4 * index + 1]
        assert entry["ready_for_import"] is True and entry["path"] == push["command"][-1]
        assert push["content"] == pack["files"][index]["content"]
    night, clock, *alarm_commands = [shlex.split(op["command"][-1]) for op in [*ops[8:11], ops[12]]]
    assert night == ["cmd", "uimode", "night", "yes"]
    assert clock == ["settings", "put", "system", "time_12_24", "24"]
    extra = "android.intent.extra.alarm."
    for command, alarm in zip(alarm_commands, alarms, strict=True):
        label = ["--es", extra + "MESSAGE", alarm["message"]] if "message" in alarm else []
        assert command == ["am", "start", "-W", "-a", "android.intent.action.SET_ALARM", "-p", "com.google.android.deskclock",
                           "--ei", extra + "HOUR", str(alarm["hour"]), "--ei", extra + "MINUTES", str(alarm["minutes"]),
                           *label, "--ez", extra + "SKIP_UI", "true"]


@pytest.mark.parametrize("generate", [False, True])
def test_seed_env_dry_run_cli_writes_base_env(tmp_path, monkeypatch, capsys, android_scenario, generate):
    model = Mock(return_value=json.dumps(android_scenario))
    adapter = Mock(return_value=model)
    run = Mock()
    monkeypatch.setattr("regrow_v2.adapter.LunaAdapter", adapter)
    monkeypatch.setattr("regrow_v2.seed_env.subprocess.run", run)
    scenario_path, out_env = tmp_path / "scenario.json", tmp_path / "output" / "base_env.json"
    if generate:
        source = ["--theme", "Kyoto Travel", "--apps", "android_markor", "android_simple_sms", "android_files",
                  "--save-scenario", str(scenario_path)]
    else:
        scenario_path.write_text(json.dumps(android_scenario), encoding="utf-8")
        source = ["--scenario", str(scenario_path)]
    monkeypatch.setattr(sys, "argv", ["regrow_v2", "seed-env", "--platform", "android", *source,
                                     "--out-env", str(out_env), "--dry-run"])
    main()
    run.assert_not_called()
    assert json.loads(out_env.read_text(encoding="utf-8")) == build_base_env(android_scenario)
    assert json.loads(scenario_path.read_text(encoding="utf-8")) == android_scenario
    assert json.loads(capsys.readouterr().out)[0]["command"][:4] == ["adb", "-s", "<serial>", "shell"]
    if generate:
        request = model.call_args.args[0]
        jsonschema.validate(android_scenario, request["schema"])
        assert request["stage"] == "seed_env" and request["screenshots"] == []
        assert all(value in request["user_prompt"] for value in ("Kyoto Travel", "android_markor", "android_simple_sms"))
    else:
        adapter.assert_not_called()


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
    assert collect.call_args.kwargs["read_file_fn"] is adapter.read_guest_file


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
    assert "未指定原句" in calls[1]["system_prompt"] and "字符串须精确" in calls[1]["system_prompt"]
    assert "不要填入指令未要求的交互方式或控件模式" in calls[1]["system_prompt"]
    assert "可在已展开的 functions 内修正场景" in calls[1]["system_prompt"]


@pytest.mark.parametrize("failed", [None, "source_verified", "committed", "instruction_satisfied", "unmet_requirements"])
def test_verification_requires_each_model_judgment(failed):
    reply = successful_verdict()
    if failed:
        reply[failed] = ["Missing requested value."] if failed == "unmet_requirements" else False
    result = verify_trajectory_outcome({"instruction": "Save"}, "screen.png", Mock(return_value=reply))
    assert result["verified"] is (failed is None)


@pytest.mark.parametrize("case", ["formatted", "unsaved", "forbidden", "read_error", "no_reader"])
def test_collection_verified_against_extracted_file_text(task_graph, tmp_path, case):
    path, _ = task_graph
    checked = "Documents/budget.csv"
    check = {"path": checked, "expect": "modified", "must_contain": ["Total,33"], "must_not_contain": ["draft"]}
    task = {"instruction": "Set the total to 33 and save.", "functions": ["f0001"], "verification_contract": {
        "source_regions": [], "executed_functions": ["f0001"], "expected_observations": [], "file_checks": [check]}}
    calls = []
    before = b"Total,14"
    after = b"Total,33.00 draft" if case == "forbidden" else b"Total, 33.00"

    def read(file):
        assert file == checked
        calls.append("read")
        if case == "read_error":
            raise OSError("guest unavailable")
        return before if "collect" not in calls or case == "unsaved" else after

    def model(request):
        stage = request["stage"]
        calls.append(stage)
        if stage == "collect_plan":
            return {"visible_regions": ["alarms"], "goals": [
                {"id": "g1", "target_region": "alarms", "goal": "Save", "done_signal": "Saved"}]}
        if stage == "collect":
            return {"status": "done", "active_goal": "g1", "visible_regions": ["alarms"],
                    "prev_step_effective": True, "reason": "Saved", "think": "The amount is visible."}
        if case == "formatted":
            context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
            row, = context["checked_files"]
            assert row["path"] == checked and row["expect"] == "modified"
            assert row["before_sha256"] == sha256(before).hexdigest()
            assert row["after_sha256"] == sha256(after).hexdigest()
            assert row["changed"] and not row["forbidden_found"] and after.decode() in row["text"]
        return perceived_outcome(request)

    result = run_collection(path, task, tmp_path / "run", platform="desktop", call_model=model,
                            screenshot_fn=lambda p: Image.new("L", (2, 2)).save(p), execute_action_fn=None,
                            verify_outcome=True, read_file_fn=None if case == "no_reader" else read)
    assert result["status"] == ("done" if case == "formatted" else "unverified")
    if case == "formatted":
        assert calls == ["read", "collect_plan", "collect", "read", "collect_verify"]


@pytest.mark.parametrize("expect,before,after,passes", [
    ("created", None, "new", True), ("created", "old", "new", False), ("created", None, None, False),
    ("modified", "old", "new", True), ("modified", "old", "old", False), ("modified", None, "new", False),
    ("unchanged", "old", "old", True), ("unchanged", "old", "new", False), ("unchanged", None, None, False)])
def test_verifier_checks_file_hash_transition(expect, before, after, passes):
    path = "Documents/file.txt"
    task = {"instruction": "Check file", "verification_contract": {"source_regions": [], "executed_functions": [],
            "expected_observations": [], "file_checks": [{"path": path, "expect": expect,
                                                         "must_contain": [], "must_not_contain": []}]}}
    row = {"path": path, "expect": expect, "before_sha256": before, "after_sha256": after}
    model = Mock(return_value=successful_verdict())
    assert verify_trajectory_outcome(task, "frame.png", model, file_check_rows=[row])["verified"] is passes
    if expect == "created" and passes:
        missing_before = {key: value for key, value in row.items() if key != "before_sha256"}
        assert not verify_trajectory_outcome(task, "frame.png", model, file_check_rows=[missing_before])["verified"]
    if passes:
        for rows in ([], [row, row], [{**row, "path": "Documents/other.txt"}], [{**row, "expect": "unknown"}]):
            assert not verify_trajectory_outcome(task, "frame.png", model, file_check_rows=rows)["verified"]


def test_read_only_observation_owner_must_exist_in_graph(task_graph):
    _, graph = task_graph
    contract = {"source_regions": [], "executed_functions": [], "file_checks": [],
                "expected_observations": [{"function_id": "missing", "name": "answer", "expected_value": "Monday"}]}
    task = {"structure": "query", "functions": ["missing"], "expected_answer": "Monday",
            "verification_contract": contract}
    with pytest.raises(ValueError, match="known public function IDs"):
        normalize_verification_contract(task, graph)


def test_graphless_query_checks_actor_answer_against_named_observation():
    observation = {"function_id": "get", "name": "schedule", "expected_value": "Monday"}
    task = {"structure": "query", "instruction": "When?", "functions": ["get"], "expected_answer": "Monday",
            "verification_contract": {"source_regions": ["list"], "executed_functions": [],
                                      "expected_observations": [observation], "file_checks": []}}

    def model(request):
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["expected_answer"] == "Monday"
        assert context["source_regions"] == {"list": {}}
        assert context["instruction"] == "When?"
        assert context["step_ledger"] == []
        assert list(context["numbered_anchors"].values()) == ["frame.png"]
        assert context["expected_observations"] == [observation]
        reply = perceived_outcome(request)
        reply["instruction_satisfied"] = context["agent_answer"] != "Friday"
        return reply

    assert not verify_trajectory_outcome(task, "frame.png", model, agent_answer="Friday")["verified"]
    assert verify_trajectory_outcome(task, "frame.png", model, agent_answer="Monday")["verified"]
    assert not verify_trajectory_outcome(task, "frame.png", model, agent_answer="")["verified"]


@pytest.mark.parametrize(("matches", "rows", "passes"), [(False, None, False), (True, [{"passed": False}], False),
                                                          (True, None, True)])
def test_graphless_actor_answer_and_unsolicited_failed_readback(matches, rows, passes):
    def model(request):
        context, _ = json.JSONDecoder().raw_decode(request["user_prompt"])
        assert context["agent_answer"] == ("Monday" if matches else "Friday")
        reply = perceived_outcome(request)
        reply["instruction_satisfied"] = matches
        return reply

    result = verify_trajectory_outcome({"instruction": "When?"}, "frame.png", model,
                                       agent_answer="Monday" if matches else "Friday", file_check_rows=rows)
    assert result["verified"] is passes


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


def test_desktop_key_validation_rejects_super_and_accepts_pyautogui_keys():
    from regrow_v2.prompts import validate_platform_action

    validate_platform_action({"action": "key", "keys": ["CTRL", "SHIFT", "N"]}, "desktop")
    validate_platform_action({"action": "key", "keys": ["win"]}, "desktop")
    with pytest.raises(ValueError, match="Unsupported desktop key: SUPER"):
        validate_platform_action({"action": "key", "keys": ["SUPER"]}, "desktop")


def test_build_base_env_does_not_attribute_disk_files_to_private_db_android_apps():
    scenario = {
        "scenario": "Test",
        "platform": "android",
        "files": [
            {"path": "Download/recipe.txt", "content": "Soup", "app": "android_broccoli"},
            {"path": "Download/plan.md", "content": "# Plan", "app": "android_joplin"},
            {"path": "Download/receipts.csv", "content": "item,cost\npen,2", "app": "android_expense"},
            {"path": "Download/event.ics", "content": "BEGIN:VCALENDAR", "app": "android_calendar"},
        ],
    }
    apps = build_base_env(scenario)["apps"]
    assert not (set(apps) & {"android_broccoli", "android_joplin", "android_expense"})
    assert {f["name"] for f in apps["android_files"]} == {"recipe.txt", "receipts.csv", "plan.md"}
    assert apps["android_calendar"][0]["ready_for_import"] is True


def test_english_generation_normalizes_typography_and_preserves_exact_graph_values(task_graph):
    path, graph = task_graph
    enum = "Week–end"
    graph["functions"]["f0001"]["parameters"].update(days=[enum], title="text")
    path.write_text(json.dumps(graph))
    raw = "“Sam’s”\u00a0plan—due…"
    clean = "\"Sam's\" plan-due..."
    item = generation_item("query", ["f0001"], expected_branch="", instruction=raw,
                           coupling_reason=raw, expected_answer=raw,
                           expected_params={"f0001": {"days": enum, "title": enum}})
    item["verification_contract"]["file_checks"] = [
        {"path": "Documents/test.txt", "expect": "modified", "must_contain": [raw], "must_not_contain": []}]
    model = Mock(return_value={"tasks": [item]})
    task, = generate_tasks(path, None, model, count=1)["tasks"]
    model.assert_called_once()
    assert [task[k] for k in ("instruction", "coupling_reason", "expected_answer")] == [clean] * 3
    assert task["expected_params"] == {"f0001": {"days": enum, "title": "Week-end"}}
    contract = task["verification_contract"]
    values = {obs["name"]: obs["expected_value"] for obs in contract["expected_observations"]}
    assert values["answer"] == clean and values["days"] == enum and values["title"] == "Week-end"
    assert contract["file_checks"][0]["must_contain"] == [clean]
