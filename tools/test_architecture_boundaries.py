"""Offline regression checks for the screenshot-only framework boundary."""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


RETIRED_MODULES = {
    "traversal.py",
    "app_filter.py",
    "completion.py",
    "exploration_memory.py",
    "scenario_executor.py",
    "scenario_generator.py",
    "task_atom_extractor.py",
    "graph_supplement.py",
}


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found.append(node.module or "")
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
    return found


def test_retired_runtime_stays_deleted() -> None:
    roots = (
        ROOT / "gui_rewalk" / "src" / "core" / "graph",
        ROOT / "gui_rewalk" / "src" / "core" / "scenario",
    )
    existing = {path.name for root in roots for path in root.glob("*.py")}
    assert not (existing & RETIRED_MODULES), existing & RETIRED_MODULES
    for entry in (
        "run_random_walker.py",
        "run_scenario_pipeline.py",
        "run_capability_collection.py",
        "run_parallel_collect.py",
    ):
        assert not (ROOT / "gui_rewalk" / entry).exists(), entry


def test_active_consumers_only_use_visual_runtime() -> None:
    consumers = (
        ROOT / "gui_rewalk" / "run_visual_traversal.py",
        ROOT / "gui_rewalk" / "run_capability_synth.py",
        ROOT / "gui_rewalk" / "src" / "core" / "visual_traversal" / "visual_engine.py",
        ROOT / "gui_rewalk" / "src" / "core" / "scenario" / "capability_synthesizer.py",
        ROOT / "gui_rewalk" / "src" / "core" / "scenario" / "collection_writer.py",
    )
    forbidden = (
        "gui_rewalk.src.core.graph.traversal",
        "gui_rewalk.src.core.graph.app_filter",
        "gui_rewalk.src.core.scenario.scenario_executor",
        "gui_rewalk.src.core.scenario.scenario_generator",
    )
    for path in consumers:
        modules = _imports(path)
        bad = [name for name in modules if name in forbidden]
        assert not bad, f"{path.name}: {bad}"


def test_state_graph_is_visual_only_and_roundtrips_stop_reason() -> None:
    from gui_rewalk.src.core.graph.state_graph import StateGraph

    assert not hasattr(StateGraph, "compute_a11y_state_id")
    graph = StateGraph("setting")
    graph.stop_reason = "max_actions"
    graph.add_state("visual-1", [], "node.png", "setting")
    graph.add_transition("visual-1", "visual-1", {"type": "click"})
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "graph.json")
        graph.save(path)
        loaded = StateGraph.load(path)
    assert loaded.stop_reason == "max_actions"
    assert loaded.graph.nodes["visual-1"]["state_type"] == "visual"
    assert loaded.num_nodes == 1 and loaded.num_edges == 1


def test_capability_grounding_reads_visual_elements_only() -> None:
    from gui_rewalk.src.core.scenario.capability_synthesizer import (
        CapabilitySynthesizer,
    )

    with tempfile.TemporaryDirectory() as directory:
        node = Path(directory) / "visual-1"
        node.mkdir()
        (node / "elements.json").write_text(json.dumps([
            {
                "id": 7,
                "name": "IPv4",
                "el_type": "tab",
                "category": "navigation",
                "region": "tab_bar",
                "center": [400, 180],
                "scroll_steps": 0,
            }
        ]), encoding="utf-8")
        table, valid_ids = CapabilitySynthesizer(directory, agent=None)._build_element_table(
            "visual-1"
        )
    assert "label='IPv4'" in table and "region=tab_bar" in table
    assert valid_ids == {"7"}


def test_node_artifact_persists_page_name() -> None:
    from gui_rewalk.src.core.visual_traversal.artifacts import ArtifactWriter

    with tempfile.TemporaryDirectory() as directory:
        writer = ArtifactWriter(directory)
        writer.save_node(
            "visual-1",
            screenshot_bytes=b"fixture",
            elements=[],
            visual_fingerprint={"phash": "0"},
            page_name="Bluetooth",
        )
        meta = json.loads(
            (Path(directory) / "node_artifacts" / "visual-1" / "state_meta.json")
            .read_text(encoding="utf-8")
        )
        index = json.loads(
            (Path(directory) / "node_artifacts" / "node_index.json")
            .read_text(encoding="utf-8")
        )
        assert meta["page_name"] == "Bluetooth"
        assert index[0]["page_name"] == "Bluetooth"
        writer.discard_node_index("visual-1")
        index_after = json.loads(
            (Path(directory) / "node_artifacts" / "node_index.json")
            .read_text(encoding="utf-8")
        )
        assert index_after == []
        assert (Path(directory) / "node_artifacts" / "visual-1"
                / "state_meta.json").exists(), (
            "diagnostic files are retained outside the authoritative index")


def test_environment_observation_sources_are_screenshot_only() -> None:
    for relative in (
        "gui_rewalk/env/desktop_gui_gen_env.py",
        "gui_rewalk/env/android_gui_gen_env.py",
        "gui_rewalk/env/android_controller.py",
        "gui_rewalk/env/osworld_reload.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8-sig").lower()
        assert "accessibility_tree" not in source, relative
        assert "get_accessibility_tree" not in source, relative


def test_visual_runtime_imports_do_not_load_retired_modules() -> None:
    code = (
        "import sys; "
        "import gui_rewalk.src.core.visual_traversal.visual_engine; "
        "import gui_rewalk.src.core.scenario.capability_synthesizer; "
        "assert not any(name.endswith(('.graph.traversal', '.graph.app_filter', "
        "'.scenario.scenario_executor')) for name in sys.modules)"
    )
    subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, check=True)


def test_visual_package_excludes_retired_backtracker() -> None:
    retired = (
        ROOT / "gui_rewalk" / "src" / "core" / "visual_traversal"
        / "visual_backtrack.py"
    )
    assert not retired.exists()
    code = (
        "import importlib.util; "
        "import gui_rewalk.src.core.visual_traversal as package; "
        "assert not hasattr(package, 'VisualBacktracker'); "
        "assert importlib.util.find_spec("
        "'gui_rewalk.src.core.visual_traversal.visual_backtrack') is None"
    )
    subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, check=True)


def test_window_bbox_parser() -> None:
    from gui_rewalk.src.core import app_lifecycle

    listing = "0x03c00007  0  24  32  1600  900  guest  Settings\n"
    with (
        mock.patch.object(app_lifecycle.mobile_ops, "is_android_env", return_value=False),
        mock.patch.object(app_lifecycle, "_run_vm_command", return_value=listing),
    ):
        assert app_lifecycle._get_app_window_bbox(object(), "setting") == [
            24, 32, 1600, 900,
        ]


def test_startup_reset_signature_and_order() -> None:
    from gui_rewalk.src.core import app_lifecycle

    signature = inspect.signature(app_lifecycle.startup_reset_app)
    assert list(signature.parameters) == ["env", "app_name", "appear_check"]
    calls: list[tuple] = []
    env = object()
    checker = object()

    with (
        mock.patch.object(app_lifecycle, "_get_process_name", side_effect=lambda app: calls.append(("process", app)) or "settings-process"),
        mock.patch.object(app_lifecycle, "_kill_app", side_effect=lambda target, process: calls.append(("kill", target, process))),
        mock.patch.object(app_lifecycle.time, "sleep", side_effect=lambda seconds: calls.append(("sleep", seconds))),
        mock.patch.object(app_lifecycle, "_close_all_windows", side_effect=lambda target: calls.append(("close", target))),
        mock.patch.object(app_lifecycle, "_clear_app_cache", side_effect=lambda target, app: calls.append(("clear", target, app))),
        mock.patch.object(app_lifecycle, "launch_app", side_effect=lambda target, app, appear_check=None: calls.append(("launch", target, app, appear_check))),
        mock.patch.object(app_lifecycle, "wait_for_app", side_effect=lambda target, app, timeout=30, appear_check=None: calls.append(("wait", target, app, appear_check)) or True),
        mock.patch.object(app_lifecycle, "_maximize_app_window", side_effect=lambda target, app: calls.append(("maximize", target, app))),
    ):
        assert app_lifecycle.startup_reset_app(env, "setting", checker) is True

    assert calls == [
        ("process", "setting"),
        ("kill", env, "settings-process"),
        ("sleep", app_lifecycle.HARD_RESET_SETTLE_S),
        ("close", env),
        ("clear", env, "setting"),
        ("launch", env, "setting", checker),
        ("wait", env, "setting", checker),
        ("maximize", env, "setting"),
    ]


def main() -> None:
    tests = [value for name, value in globals().items() if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("PASS architecture boundaries")


if __name__ == "__main__":
    main()
