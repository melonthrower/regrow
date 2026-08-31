from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gui_rewalk import run_visual_collection as collection_entry
from gui_rewalk.src.core.graph.state_graph import StateGraph


def _runtime_graph() -> StateGraph:
    graph = StateGraph("notes")
    graph.graph.add_node(
        "s1",
        page_id="p1",
        variant_id="rv1",
        elements=[{"uid": "e1", "name": "Body", "region_id": "r1"}],
        semantic_blocks=[{"region_id": "r1", "role": "editor"}],
    )
    return graph


def _runtime_authority() -> dict:
    return {
        "by_id": {
            "write_text": {
                "capability_id": "write_text",
                "name": "Write text",
                "verification_level": "effect_verified",
                "entry_surfaces": [{
                    "state_id": "s1",
                    "page_id": "p1",
                    "variant_id": "rv1",
                    "region_ref": "r1",
                    "element_uid": "e1",
                }],
                "parameters": [{
                    "name": "text",
                    "domain": {"values": ["alpha", "beta"]},
                }],
                "parameter_examples": [{"text": "alpha"}, {"text": "beta"}],
                "execution_recipe": [{
                    "primitive": "input_text",
                    "selector": {"element_uid": "e1"},
                    "parameters": {"text": "{{text}}"},
                }],
                "effects": [{"changes": [{"field": "body", "to": "{{text}}"}]}],
                "success_predicate": {"all": [{"field": "body", "equals": "{{text}}"}]},
            }
        }
    }


def test_collection_parser_exposes_named_snapshot_and_scenario_delta() -> None:
    args = collection_entry.build_parser().parse_args([
        "--instruction", "instruction.json",
        "--graph", "notes=graph.json",
        "--node-dir", "notes=nodes",
        "--vm-provider", "android",
        "--avd-name", "guitraverse_mobile_seed",
        "--android-snapshot-name", "guitraverse_mobile_seed_v2",
        "--scenario-delta", "dining.json",
        "--seed-manifest", "data/dev_seed/guitraverse_explore_seed_v2.yaml",
    ])

    assert args.android_snapshot_name == "guitraverse_mobile_seed_v2"
    assert args.scenario_delta == "dining.json"
    assert args.seed_manifest == "data/dev_seed/guitraverse_explore_seed_v2.yaml"
    assert collection_entry._android_environment_kwargs(
        args, "gen_data") == {
            "avd_name": "guitraverse_mobile_seed",
            "console_port": 5554,
            "grpc_port": 8554,
            "action_space": "gen_data",
            "headless": True,
            "snapshot_name": "guitraverse_mobile_seed_v2",
            "boot_from_snapshot": True,
        }


def test_capability_hydration_accepts_one_observed_string_from_slot() -> None:
    raw = {
        "ref_id": "write",
        "app_id": "notes",
        "capability_id": "write_text",
        "depends_on": ["read"],
        "params": {"text": {"from_slot": "dining_info"}},
    }
    hydrated = collection_entry._hydrate_capability_graph_ref(
        raw, 1, "notes", _runtime_authority(), _runtime_graph())

    assert hydrated["runtime"] is True
    assert hydrated["value"] == "<runtime>"
    assert hydrated["runtime_param_types"] == {"text": "string"}
    assert hydrated["params"] == {"text": {"from_slot": "dining_info"}}
    collection_entry._validate_runtime_instruction_refs([
        {"ref_id": "read", "output_slot": "dining_info", "depends_on": [], "params": {}},
        hydrated,
    ])

    without_dependency = dict(hydrated, depends_on=[])
    with pytest.raises(ValueError, match="depends_on"):
        collection_entry._validate_runtime_instruction_refs([
            {"ref_id": "read", "output_slot": "dining_info", "depends_on": [], "params": {}},
            without_dependency,
        ])


def test_seed_objects_are_copied_only_from_capability_authority() -> None:
    authority = _runtime_authority()
    authority["by_id"]["write_text"]["seed_objects"] = ["markor_01"]
    raw = {
        "ref_id": "write",
        "app_id": "notes",
        "capability_id": "write_text",
        "depends_on": [],
        "params": {"text": "alpha"},
    }

    hydrated = collection_entry._hydrate_capability_graph_ref(
        raw, 1, "notes", authority, _runtime_graph())

    assert hydrated["seed_objects"] == ["markor_01"]
    with pytest.raises(ValueError, match="cannot choose seed_objects"):
        collection_entry._hydrate_capability_graph_ref(
            dict(raw, seed_objects=["markor_02"]),
            1,
            "notes",
            authority,
            _runtime_graph(),
        )


def test_existing_authority_without_data_binding_stays_collection_compatible() -> None:
    raw = {
        "ref_id": "write",
        "app_id": "broccoli",
        "capability_id": "write_text",
        "depends_on": [],
        "params": {"text": "alpha"},
    }
    hydrated = collection_entry._hydrate_capability_graph_ref(
        raw, 1, "broccoli", _runtime_authority(), _runtime_graph())
    args = SimpleNamespace(
        vm_provider="android",
        android_snapshot_name="guitraverse_mobile_clean_base_v1",
        seed_manifest=str(
            Path(__file__).resolve().parents[1]
            / "data" / "dev_seed" / "guitraverse_explore_seed_v2.yaml"),
    )

    plan = collection_entry._build_collection_seed_plan(
        args, {"capability_refs": [hydrated]}, None)

    assert plan["apps"] == ["broccoli"]
    assert plan["objects"] == []


def test_resource_precondition_requires_authoritative_seed_binding() -> None:
    authority = _runtime_authority()
    authority["by_id"]["write_text"]["preconditions"] = [{
        "kind": "resource", "fact": "note_exists",
    }]
    raw = {
        "ref_id": "write",
        "app_id": "broccoli",
        "capability_id": "write_text",
        "depends_on": [],
        "params": {"text": "alpha"},
    }

    with pytest.raises(ValueError, match="seed_objects"):
        collection_entry._hydrate_capability_graph_ref(
            raw, 1, "broccoli", authority, _runtime_graph())

    authority["by_id"]["write_text"]["seed_objects"] = ["broccoli_01"]
    hydrated = collection_entry._hydrate_capability_graph_ref(
        raw, 1, "broccoli", authority, _runtime_graph())

    assert hydrated["seed_objects"] == ["broccoli_01"]


def test_collection_seed_manifest_builds_exact_provenance_plan() -> None:
    args = SimpleNamespace(
        vm_provider="android",
        android_snapshot_name="guitraverse_mobile_clean_base_v1",
        seed_manifest=str(
            Path(__file__).resolve().parents[1]
            / "data" / "dev_seed" / "guitraverse_explore_seed_v2.yaml"),
    )
    delta = SimpleNamespace(
        schema="guitraverse.scenario_delta.v1",
        task_id="dining-copy",
        base_snapshot="guitraverse_mobile_clean_base_v1",
        mutations=(),
        assertions=(),
        digest="d" * 64,
    )

    plan = collection_entry._build_collection_seed_plan(
        args,
        {
            "capability_refs": [{
                "app_id": "simple_sms",
                "seed_objects": ["simple_sms_ref_01"],
            }],
        },
        delta,
    )

    assert plan["base_snapshot"] == "guitraverse_mobile_clean_base_v1"
    assert plan["apps"] == ["simple_sms"]
    assert [item["seed_id"] for item in plan["objects"]] == ["sms_01"]
    assert plan["scenario_delta_digest"] == "d" * 64


class _Cleanup:
    action_events = ()

    def cleanup(self):
        return type("Report", (), {"to_dict": lambda self: {
            "status": "nothing_to_clean", "gui_action_count": 0,
        }})()


class _Executor:
    def execute(self, _instruction, **_kwargs):
        return {
            "instruction_id": "dining-copy",
            "instruction": "Copy the dining information into the note",
            "success": True,
            "scenario_success": True,
            "final_status": "complete",
            "trajectory": [],
            "total_action_steps": 0,
            "cleanup": {"status": "nothing_to_clean", "gui_action_count": 0},
            "blackboard": {"dining_info": "Friday 19:00, South Gate"},
        }


class _Runtime:
    def __init__(self):
        self.executor = _Executor()
        self.prerequisite_agent = _Cleanup()
        self.scenario_setup = {"schema": "guitraverse.scenario_setup.v1", "ok": True}
        self.scenario_delta = SimpleNamespace(
            task_id="dining-copy",
            base_snapshot="guitraverse_mobile_seed_v2",
            digest="delta-digest",
        )
        self.scenario_device = object()
        self.closed = False

    def close(self):
        self.closed = True


def _execute_args(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        initial_app="notes",
        output_root=str(tmp_path / "collections"),
        platform="android",
        vm_provider="android",
        date="20260830",
        collection_app="federated",
        uid="runtime-bridge",
    )


def _prepared() -> collection_entry.PreparedCollection:
    return collection_entry.PreparedCollection(
        instruction={
            "instruction_id": "dining-copy",
            "instruction": "Copy the dining information into the note",
            "capability_refs": [{
                "ref_id": "read",
                "output_slot": "dining_info",
            }],
        },
        app_graphs={},
        graph_paths={},
        node_dirs={},
        launch_names={},
        capability_count=0,
        scenario_delta=SimpleNamespace(
            task_id="dining-copy",
            base_snapshot="guitraverse_mobile_seed_v2",
            digest="delta-digest",
        ),
    )


def test_scenario_delta_identity_matches_instruction_and_snapshot() -> None:
    delta = SimpleNamespace(
        task_id="dining-copy",
        base_snapshot="guitraverse_mobile_seed_v2",
    )
    collection_entry._validate_scenario_delta_binding(
        delta,
        {"instruction_id": "dining-copy"},
        "guitraverse_mobile_seed_v2",
    )

    with pytest.raises(ValueError, match="task_id"):
        collection_entry._validate_scenario_delta_binding(
            delta,
            {"instruction_id": "different-task"},
            "guitraverse_mobile_seed_v2",
        )
    with pytest.raises(ValueError, match="base_snapshot"):
        collection_entry._validate_scenario_delta_binding(
            delta,
            {"instruction_id": "dining-copy"},
            "guitraverse_mobile_seed_v3",
        )


def test_execute_prepared_keeps_setup_bindings_and_evaluator_separate(tmp_path: Path) -> None:
    runtime = _Runtime()
    result = collection_entry.execute_prepared(
        _execute_args(tmp_path),
        _prepared(),
        runtime_factory=lambda _args, _prepared: runtime,
        scenario_evaluator=lambda _delta, _device, bindings: {
            "schema": "guitraverse.scenario_evaluation.v1",
            "ok": bindings == {"dining_info": "Friday 19:00, South Gate"},
            "items": [{"kind": "file_text_equals", "ok": True}],
        },
    )

    assert result["success"] is True
    assert result["scenario_setup"]["ok"] is True
    assert result["scenario_evaluation"]["ok"] is True
    assert result["data_bindings"] == {"dining_info": "Friday 19:00, South Gate"}
    assert result["trajectory"] == []
    meta = json.loads((Path(result["episode_dir"]) / "meta.json").read_text(encoding="utf-8"))
    trajectory = json.loads(
        (Path(result["episode_dir"]) / "trajectory.json").read_text(encoding="utf-8"))
    assert meta["scenario_setup"]["ok"] is True
    assert meta["scenario_evaluation"]["ok"] is True
    assert meta["data_bindings"] == {"dining_info": "Friday 19:00, South Gate"}
    assert trajectory["steps"] == []
    assert runtime.closed is True


def test_failed_scenario_assertion_fails_the_episode(tmp_path: Path) -> None:
    result = collection_entry.execute_prepared(
        _execute_args(tmp_path),
        _prepared(),
        runtime_factory=lambda _args, _prepared: _Runtime(),
        scenario_evaluator=lambda *_args: {
            "schema": "guitraverse.scenario_evaluation.v1",
            "ok": False,
            "items": [{"kind": "file_text_equals", "ok": False}],
        },
    )

    assert result["success"] is False
    assert result["scenario_success"] is False
    assert result["final_status"] == "scenario_assertion_failed"


def test_scenario_evaluator_exception_keeps_delta_provenance(tmp_path: Path) -> None:
    def explode(*_args):
        raise RuntimeError("synthetic evaluator failure")

    result = collection_entry.execute_prepared(
        _execute_args(tmp_path),
        _prepared(),
        runtime_factory=lambda _args, _prepared: _Runtime(),
        scenario_evaluator=explode,
    )

    assert result["scenario_evaluation"] == {
        "schema": "guitraverse.scenario_evaluation.v1",
        "task_id": "dining-copy",
        "digest": "delta-digest",
        "ok": False,
        "items": [],
        "error": "synthetic evaluator failure",
    }
    assert result["success"] is False
