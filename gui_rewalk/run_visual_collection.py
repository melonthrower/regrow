"""Run M13 capability instructions against independent visual app graphs.

The entry point is intentionally fail-closed: every application needs both a
resumable graph and a capability directory, every instruction reference must
resolve to that catalog, and live construction must succeed before any action
is executed. API credentials are read only by the existing model client from
its environment; this CLI has no credential arguments.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

logger = logging.getLogger("visual_collection.entry")


def _safe_path_component(value: Any, fallback: str) -> str:
    component = re.sub(
        r"[^0-9A-Za-z._-]+", "_", str(value or "")).strip("._")
    return (component or fallback)[:120]


@dataclass
class PreparedCollection:
    instruction: Dict[str, Any]
    app_graphs: Dict[str, Any]
    graph_paths: Dict[str, Path]
    node_dirs: Dict[str, Path]
    launch_names: Dict[str, str]
    capability_count: int


@dataclass
class LiveRuntime:
    env: Any
    executor: Any
    prerequisite_agent: Any
    adapters: Dict[str, Any]
    engines: Dict[str, Any]

    def close(self) -> None:
        for engine in self.engines.values():
            try:
                engine.vlm_ledger.save()
            except Exception as exc:
                logger.warning("VLM ledger save failed: %s", exc)
            try:
                engine.review_debug.close()
            except Exception:
                pass
        try:
            self.env.close()
        except Exception as exc:
            logger.warning("environment close failed: %s", exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instruction", required=True, metavar="INSTRUCTION_JSON")
    parser.add_argument(
        "--graph", action="append", required=True, metavar="APP_ID=GRAPH_JSON",
        help="Independent app graph; repeat once per application.")
    parser.add_argument(
        "--node-dir", action="append", required=True, metavar="APP_ID=NODE_DIR",
        help="Directory containing */page_capabilities.json; repeat per app.")
    parser.add_argument(
        "--launch-name", action="append", default=[], metavar="APP_ID=APP_NAME",
        help="Lifecycle launch name when it differs from APP_ID.")
    parser.add_argument("--initial-app", default="")
    parser.add_argument("--validate-only", action="store_true",
                        help="Validate graphs/catalog/instruction without a VM or model.")

    parser.add_argument("--vm-provider", default="vmware",
                        choices=["vmware", "virtualbox", "docker", "aws", "azure", "android"])
    parser.add_argument("--path-to-vm", default="")
    parser.add_argument("--screen-width", type=int, default=1920)
    parser.add_argument("--screen-height", type=int, default=1080)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--android-console-port", type=int, default=5554)
    parser.add_argument("--android-grpc-port", type=int, default=8554)
    parser.add_argument("--avd-name", default="")
    parser.add_argument(
        "--startup-wait", type=float, default=60.0,
        help="Desktop seconds to wait after env.reset (0 for an already-ready VM).")

    parser.add_argument("--model", default="Qwen")
    parser.add_argument("--model-version", default="qwen3.7-plus")
    parser.add_argument("--max-tokens", type=int, default=2000)
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--enable-thinking", action="store_true")
    parser.add_argument("--ocr-model-path", default="OmniParser/weights/icon_detect/model.pt")
    parser.add_argument("--caption-weights", default="")
    parser.add_argument("--no-ocr", action="store_true")
    parser.add_argument("--ocr-engine", default="easyocr", choices=["easyocr", "paddleocr"])
    parser.add_argument("--ocr-lang", default="en,ch_sim")
    parser.add_argument("--box-threshold", type=float, default=0.05)
    parser.add_argument("--iou-threshold", type=float, default=0.7)
    parser.add_argument("--vlm-grounding", action="store_true")
    parser.add_argument("--settle-pause", type=float, default=0.8)
    parser.add_argument("--max-replans", type=int, default=3)

    parser.add_argument("--output-root", default="collections")
    parser.add_argument("--platform", default="",
                        help="Output platform label (defaults to desktop/android).")
    parser.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))
    parser.add_argument("--collection-app", default="federated")
    parser.add_argument("--uid", default="")
    return parser


def _assignment_map(
    values: Sequence[str], option: str, *, path_kind: str = ""
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for raw in values:
        if "=" not in raw:
            raise ValueError(f"{option} expects APP_ID=VALUE, got {raw!r}")
        app_id, value = raw.split("=", 1)
        app_id, value = app_id.strip(), value.strip()
        if not app_id or not value:
            raise ValueError(f"{option} expects non-empty APP_ID=VALUE")
        if app_id in result:
            raise ValueError(f"duplicate {option} app id {app_id!r}")
        if path_kind:
            path = Path(value).expanduser().resolve()
            exists = path.is_file() if path_kind == "file" else path.is_dir()
            if not exists:
                raise ValueError(f"{option} path does not exist for {app_id!r}: {path}")
            result[app_id] = path
        else:
            result[app_id] = value
    return result


def _load_json_object(path: Path, label: str) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load {label} {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object: {path}")
    return value


def _hydrate_instruction(
    instruction: Mapping[str, Any], catalog: Any, app_graphs: Mapping[str, Any]
) -> Dict[str, Any]:
    refs = instruction.get("capability_refs") or []
    if not isinstance(refs, list) or not refs:
        raise ValueError("instruction.capability_refs must be a non-empty list")
    hydrated: List[Dict[str, Any]] = []
    for index, raw in enumerate(refs):
        if not isinstance(raw, Mapping):
            raise ValueError(f"capability_refs[{index}] must be an object")
        app_id = str(raw.get("app_id") or raw.get("app") or "").strip()
        if app_id not in app_graphs:
            raise ValueError(
                f"capability_refs[{index}] names unknown app {app_id!r}")
        capability_id = str(raw.get("capability_id") or "").strip()
        identifier = capability_id
        if identifier.startswith(f"{app_id}::"):
            identifier = identifier.split("::", 1)[1]
        try:
            if identifier:
                atom = catalog.resolve(identifier, app_id=app_id)
            else:
                page = str(raw.get("page_name") or "").strip()
                name = str(raw.get("name") or "").strip()
                if not page or not name:
                    raise ValueError(
                        f"capability_refs[{index}] needs capability_id or page_name+name")
                atom = catalog.resolve(f"{app_id}::{page}::{name}")
        except Exception as exc:
            raise ValueError(
                f"capability_refs[{index}] does not resolve in {app_id!r}: {exc}") from exc

        availability_status = str(
            getattr(atom, "availability_status", "") or "").strip().casefold()
        if availability_status != "verified":
            raise ValueError(
                f"capability_refs[{index}] resolves to "
                f"{availability_status or 'unknown'} capability "
                f"{atom.capability_id!r}; formal collection requires verified "
                "action evidence")

        base = atom.to_dict()
        param = dict(base.pop("param", {}) or {})
        base.update({
            "param_type": str(param.get("type") or "none"),
            "slot": str(param.get("slot") or ""),
            "runtime": str(param.get("source") or "") == "discover_at_runtime",
            "value": "",
            "ref_id": str(raw.get("ref_id") or atom.capability_id),
        })
        base.update(dict(raw))
        supplied_node = str(raw.get("node_id") or atom.node_id)
        if supplied_node != atom.node_id:
            raise ValueError(
                f"capability_refs[{index}] node {supplied_node!r} conflicts with "
                f"catalog node {atom.node_id!r}")
        base["app_id"] = app_id
        base["capability_id"] = atom.capability_id
        base["node_id"] = atom.node_id
        base["source_path"] = atom.source_path
        node_id = str(base.get("node_id") or "")
        target_node = str(base.get("target_node") or node_id)
        graph = app_graphs[app_id].graph
        if node_id not in graph:
            raise ValueError(
                f"capability_refs[{index}] entry node {node_id!r} is absent from {app_id!r}")
        if target_node and target_node not in graph:
            raise ValueError(
                f"capability_refs[{index}] target node {target_node!r} is absent from {app_id!r}")
        hydrated.append(base)

    value = dict(instruction)
    value["capability_refs"] = hydrated
    apps = value.get("apps_involved") or []
    if isinstance(apps, str):
        apps = [apps]
    if not isinstance(apps, Sequence):
        raise ValueError("instruction.apps_involved must be a list")
    if not apps:
        apps = list(dict.fromkeys(ref["app_id"] for ref in hydrated))
    unknown_apps = [app for app in apps if str(app) not in app_graphs]
    if unknown_apps:
        raise ValueError(f"instruction.apps_involved contains unknown apps: {unknown_apps}")
    value["apps_involved"] = [str(app) for app in apps]
    return value


def prepare_collection(args: argparse.Namespace) -> PreparedCollection:
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    from gui_rewalk.src.core.scenario.federated_capability_catalog import (
        FederatedCapabilityCatalog,
    )

    graph_paths = _assignment_map(args.graph, "--graph", path_kind="file")
    node_dirs = _assignment_map(args.node_dir, "--node-dir", path_kind="dir")
    if set(graph_paths) != set(node_dirs):
        raise ValueError(
            "--graph and --node-dir must name the same app ids; "
            f"graphs={sorted(graph_paths)}, node_dirs={sorted(node_dirs)}")
    launch_names = {app_id: app_id for app_id in graph_paths}
    launch_names.update(_assignment_map(args.launch_name, "--launch-name"))
    unknown_launch = sorted(set(launch_names) - set(graph_paths))
    if unknown_launch:
        raise ValueError(f"--launch-name contains unknown apps: {unknown_launch}")

    app_graphs: Dict[str, Any] = {}
    for app_id, path in graph_paths.items():
        try:
            graph = StateGraph.load(str(path))
        except Exception as exc:
            raise ValueError(f"cannot load graph for {app_id!r}: {exc}") from exc
        if graph.graph.number_of_nodes() == 0:
            raise ValueError(f"graph for {app_id!r} has no nodes")
        app_graphs[app_id] = graph

    catalog = FederatedCapabilityCatalog.from_node_dirs(node_dirs)
    capability_count = len(catalog.all_atoms())
    if capability_count == 0:
        raise ValueError("capability catalogs contain no page_capabilities.json atoms")
    instruction_path = Path(args.instruction).expanduser().resolve()
    if not instruction_path.is_file():
        raise ValueError(f"instruction JSON does not exist: {instruction_path}")
    instruction = _hydrate_instruction(
        _load_json_object(instruction_path, "instruction"), catalog, app_graphs)
    initial_app = str(args.initial_app or "")
    if initial_app and initial_app not in app_graphs:
        raise ValueError(f"--initial-app names unknown app {initial_app!r}")
    return PreparedCollection(
        instruction=instruction,
        app_graphs=app_graphs,
        graph_paths=graph_paths,
        node_dirs=node_dirs,
        launch_names=launch_names,
        capability_count=capability_count,
    )


def build_live_runtime(
    args: argparse.Namespace, prepared: PreparedCollection
) -> LiveRuntime:
    """Build the existing screenshot runtime; no action runs in this factory."""
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    from gui_rewalk.run_visual_traversal import _build_perception
    from gui_rewalk.src.core.scenario.live_visual_collection import EngineVisualAdapter
    from gui_rewalk.src.core.scenario.visual_collection_executor import (
        VLMCompletionVerifier,
        VisualCollectionExecutor,
    )
    from gui_rewalk.src.core.scenario.visual_prerequisite_agent import (
        VisualPrerequisiteAgent,
    )
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception

    agent = GUIGenAgent(
        model=args.model,
        model_version=args.model_version,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        enable_thinking=args.enable_thinking,
    )
    is_android = args.vm_provider == "android"
    if is_android:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_DEFAULT_AVD,
            ANDROID_NAV_BAR_CROP_PX,
            ANDROID_STATUS_BAR_CROP_PX,
        )
        from gui_rewalk.src.core.graph import state_graph as state_graph_module
        state_graph_module.set_visual_crop(
            ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        env = AndroidGUIGenEnv(
            avd_name=args.avd_name or ANDROID_DEFAULT_AVD,
            console_port=args.android_console_port,
            grpc_port=args.android_grpc_port,
            action_space=agent.action_space,
            headless=True,
        )
    else:
        from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
        from gui_rewalk.src.core.visual_traversal import visual_filter
        visual_filter.SYSTEM_UI_BAND_ENABLED = False
        env = DesktopGUIGenEnv(
            provider_name=args.vm_provider,
            path_to_vm=args.path_to_vm,
            action_space=agent.action_space,
            screen_size=(args.screen_width, args.screen_height),
            headless=args.headless,
            os_type="Ubuntu",
        )

    adapters: Dict[str, Any] = {}
    engines: Dict[str, Any] = {}
    try:
        agent.reset(logger)
        env.reset()
        if not is_android and args.startup_wait > 0:
            time.sleep(float(args.startup_wait))
        yolo, caption_mp = _build_perception(args)
        runtime_root = Path(args.output_root).expanduser().resolve() / \
            "_m13_runtime" / _safe_path_component(
                args.uid or str(os.getpid()), str(os.getpid()))
        runtime_root.mkdir(parents=True, exist_ok=True)

        from gui_rewalk.src.core.app_lifecycle import (
            DesktopWindowOwner,
            launch_app,
            wait_for_app,
        )

        for app_id, graph in prepared.app_graphs.items():
            perception = VisualPerception(
                yolo,
                agent=agent,
                caption_mp=caption_mp,
                box_threshold=args.box_threshold,
                iou_threshold=args.iou_threshold,
                use_ocr=not args.no_ocr,
                ocr_engine=args.ocr_engine,
                ocr_languages=[value for value in args.ocr_lang.split(",") if value],
            )
            perception.use_vlm_grounding = bool(args.vlm_grounding)
            launch_name = prepared.launch_names[app_id]
            desktop_window_owner = (
                None if is_android else DesktopWindowOwner(env))

            def activate(
                name: str = launch_name,
                owner: Any = desktop_window_owner,
            ) -> Any:
                # launch_app preserves application data. M13 must not clear the
                # resource state that prerequisite planning just established.
                launch_app(env, name, desktop_window_owner=owner)
                if not wait_for_app(
                        env, name, desktop_window_owner=owner):
                    raise RuntimeError(f"application {name!r} did not appear")
                return env._get_obs()

            engine = VisualTraversalEngine(
                env=env,
                agent=agent,
                perception=perception,
                app_name=launch_name,
                output_root=str(runtime_root / _safe_path_component(app_id, "app")),
                max_states=max(1, graph.graph.number_of_nodes()),
                max_actions=1,
                relaunch_fn=activate,
                focus_guard_enabled=False,
                desktop_window_owner=desktop_window_owner,
                scroll_aggregate=False,
                settle=True,
                preserve_initial_surface=True,
            )
            if not engine.resume_from_graph(graph):
                raise RuntimeError(
                    f"graph for {app_id!r} cannot rebuild the visual runtime")
            engines[app_id] = engine
            adapters[app_id] = EngineVisualAdapter(
                env,
                engine,
                app_id,
                activate_fn=activate,
                pause=args.settle_pause,
            )

        prerequisite_agent = VisualPrerequisiteAgent(
            agent, app_adapters=adapters)
        executor = VisualCollectionExecutor(
            prepared.app_graphs,
            adapters,
            VLMCompletionVerifier(agent),
            precondition_resolver=prerequisite_agent,
            max_replans=args.max_replans,
            stop_on_failure=True,
        )
        return LiveRuntime(
            env=env,
            executor=executor,
            prerequisite_agent=prerequisite_agent,
            adapters=adapters,
            engines=engines,
        )
    except Exception:
        for engine in engines.values():
            try:
                engine.review_debug.close()
            except Exception:
                pass
        try:
            env.close()
        except Exception:
            pass
        raise


def execute_prepared(
    args: argparse.Namespace,
    prepared: PreparedCollection,
    *,
    runtime_factory: Callable[[argparse.Namespace, PreparedCollection], LiveRuntime] =
        build_live_runtime,
) -> Dict[str, Any]:
    from gui_rewalk.src.core.scenario.collection_writer import CollectionWriter

    runtime = runtime_factory(args, prepared)
    try:
        result: Optional[Dict[str, Any]] = None
        execution_error: Optional[BaseException] = None
        try:
            result = runtime.executor.execute(
                prepared.instruction,
                initial_app_id=args.initial_app or None,
            )
        except BaseException as exc:
            execution_error = exc
        executor_cleanup = (
            dict(result.get("cleanup") or {})
            if isinstance(result, Mapping) and isinstance(result.get("cleanup"), Mapping)
            else {}
        )
        events_before_cleanup = len(runtime.prerequisite_agent.action_events)
        try:
            cleanup = runtime.prerequisite_agent.cleanup()
        except Exception as cleanup_exc:
            logger.exception("prerequisite cleanup raised unexpectedly")
            if execution_error is not None:
                raise execution_error from cleanup_exc
            raise
        if execution_error is not None:
            raise execution_error
        if result is None:
            raise RuntimeError("visual executor returned no result")
        # Current executors clean in _finish(). The second call is intentional
        # as an abnormal-exit safety net and must be idempotent; preserve the
        # first report/count instead of replacing it with "already_clean".
        second_cleanup_data = cleanup.to_dict()
        cleanup_data = executor_cleanup or second_cleanup_data
        result["cleanup_report"] = cleanup_data
        cleanup_events = list(
            runtime.prerequisite_agent.action_events[events_before_cleanup:])
        result["cleanup_action_events"] = cleanup_events
        for event in cleanup_events:
            step = dict(event)
            step.update({
                "step": len(result.get("trajectory") or []),
                "kind": "precondition_cleanup",
                "action_steps": int(event.get("action_steps", 0) or 0),
                "committed": bool(event.get("committed")),
                "graph_provenance": {
                    "kind": "precondition_cleanup",
                    "prerequisite_id": event.get("prerequisite_id", ""),
                },
            })
            result.setdefault("trajectory", []).append(step)
        cleanup_steps = int(
            result.get("cleanup_action_steps", cleanup_data.get("gui_action_count", 0))
            or 0)
        result["cleanup_action_steps"] = cleanup_steps
        result["total_episode_action_steps"] = int(
            result.get("total_action_steps", 0) or 0) + cleanup_steps
        if cleanup_data.get("status") not in (
                "", "complete", "completed", "already_clean",
                "nothing_to_clean", "not_required"):
            result["cleanup_failed"] = True
            result["success"] = False
            result["scenario_success"] = False
            if result.get("final_status") == "complete":
                result["final_status"] = "cleanup_failed"

        platform = args.platform or (
            "android" if args.vm_provider == "android" else "desktop")
        writer = CollectionWriter(
            args.output_root,
            _safe_path_component(platform, "desktop"),
            _safe_path_component(args.date, datetime.now().strftime("%Y%m%d")),
            _safe_path_component(args.collection_app, "federated"),
        )
        uid = args.uid or datetime.now().strftime("%H%M%S")
        episode_dir = writer.write_visual_episode(
            result, uid, instruction_meta=prepared.instruction)
        manifest = writer.finalize()
        result["episode_dir"] = episode_dir
        result["manifest"] = manifest
        return result
    finally:
        runtime.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        prepared = prepare_collection(args)
        if args.validate_only:
            print(json.dumps({
                "valid": True,
                "apps": list(prepared.app_graphs),
                "capabilities": prepared.capability_count,
                "refs": len(prepared.instruction["capability_refs"]),
            }, ensure_ascii=False))
            return 0
        result = execute_prepared(args, prepared)
        print(json.dumps({
            "success": bool(result.get("success")),
            "final_status": result.get("final_status", ""),
            "total_action_steps": result.get("total_action_steps", 0),
            "episode_dir": result.get("episode_dir", ""),
            "manifest": result.get("manifest", ""),
        }, ensure_ascii=False))
        return 0 if result.get("success") else 4
    except Exception as exc:
        logger.error("M13 collection failed closed: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
