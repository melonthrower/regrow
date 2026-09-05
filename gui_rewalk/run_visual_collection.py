"""Run M13 capability instructions against independent visual app graphs.

The entry point is intentionally fail-closed: every application needs both a
resumable graph and a capability directory, every instruction reference must
resolve to that catalog, and live construction must succeed before any action
is executed. API credentials are read only by the existing model client from
its environment; this CLI has no credential arguments.
"""
from __future__ import annotations

import argparse
import hashlib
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
    scenario_delta: Any = None
    seed_plan: Any = None


@dataclass
class LiveRuntime:
    env: Any
    executor: Any
    prerequisite_agent: Any
    adapters: Dict[str, Any]
    engines: Dict[str, Any]
    scenario_delta: Any = None
    scenario_setup: Optional[Dict[str, Any]] = None
    scenario_device: Any = None
    seed_plan: Any = None
    seed_setup: Optional[Dict[str, Any]] = None
    seed_plan_path: str = ""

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
        "--graph", action="append", default=[], metavar="APP_ID=GRAPH_JSON",
        help="Independent app graph; repeat once per application.")
    parser.add_argument(
        "--node-dir", action="append", default=[], metavar="APP_ID=NODE_DIR",
        help="Directory containing */page_capabilities.json; repeat per app.")
    parser.add_argument(
        "--capability-graph", action="append", default=[],
        metavar="APP_ID=CAPABILITY_GRAPH_JSON",
        help="Independent evidence-backed capability graph; when supplied it is "
             "the capability authority for that app.")
    parser.add_argument(
        "--launch-name", action="append", default=[], metavar="APP_ID=APP_NAME",
        help="Lifecycle launch name when it differs from APP_ID.")
    parser.add_argument("--initial-app", default="")
    parser.add_argument("--region-ledger", default="", help="Use Region guidance and live goal execution")
    parser.add_argument("--max-turns", type=int, default=40)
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
        "--android-snapshot-name", default="",
        help="Boot Android from this named read-only whole-AVD snapshot.")
    parser.add_argument(
        "--scenario-delta", default="", metavar="DELTA_JSON",
        help="Typed per-task Android setup/evaluator delta applied after reset.")
    parser.add_argument(
        "--seed-manifest", default="", metavar="V2_MANIFEST_YAML",
        help="Build an exact on-demand v2 SeedPlan from immutable capability bindings.")
    parser.add_argument(
        "--startup-wait", type=float, default=60.0,
        help="Desktop seconds to wait after env.reset (0 for an already-ready VM).")

    parser.add_argument("--model", default="Qwen")
    parser.add_argument("--model-version", default=None)
    parser.add_argument(
        "--model-backend", choices=("qwen_api", "codex_cli", "openai_api"),
        default="qwen_api",
        help="VLM transport for collection (default: qwen_api).",
    )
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


def _android_environment_kwargs(
    args: argparse.Namespace, action_space: str,
) -> Dict[str, Any]:
    from gui_rewalk.src.config.config import ANDROID_DEFAULT_AVD

    snapshot_name = str(getattr(args, "android_snapshot_name", "") or "")
    return {
        "avd_name": args.avd_name or ANDROID_DEFAULT_AVD,
        "console_port": args.android_console_port,
        "grpc_port": args.android_grpc_port,
        "action_space": action_space,
        "headless": True,
        "snapshot_name": snapshot_name or "init_state",
        "boot_from_snapshot": bool(snapshot_name),
    }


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

def _load_capability_graph_authority(path: Path, app_id: str) -> Dict[str, Any]:
    from gui_rewalk.src.core.scenario.capability_induction import (
        CAPABILITY_GRAPH_SCHEMA,
    )

    payload = _load_json_object(path, "capability graph")
    if payload.get("schema_version") != CAPABILITY_GRAPH_SCHEMA:
        raise ValueError(f"unsupported capability graph schema: {path}")
    claimed_app = str(payload.get("app_id") or "").strip()
    if claimed_app and claimed_app != app_id:
        raise ValueError(
            f"capability graph app_id {claimed_app!r} conflicts with {app_id!r}")
    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, list):
        raise ValueError(f"capability graph capabilities must be a list: {path}")
    by_id: Dict[str, Dict[str, Any]] = {}
    for raw in capabilities:
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"capability graph capabilities must contain objects: {path}")
        capability_id = str(raw.get("capability_id") or "").strip()
        if not capability_id or capability_id in by_id:
            raise ValueError(
                f"capability graph needs unique non-empty capability_id values: {path}")
        by_id[capability_id] = dict(raw)
    source_graph_digest = str(payload.get("source_graph_digest") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", source_graph_digest):
        raise ValueError(
            f"capability graph needs a sha256 source_graph_digest: {path}")
    return {
        "path": str(path),
        "source_graph_digest": source_graph_digest,
        "by_id": by_id,
    }


def _semantic_key(value: Any) -> str:
    return re.sub(
        r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").casefold())


def _stable_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parameter_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _runtime_from_slot(value: Any, label: str) -> str:
    if not isinstance(value, Mapping) or "from_slot" not in value:
        return ""
    if set(value) != {"from_slot"}:
        raise ValueError(f"{label} runtime binding must contain only from_slot")
    slot = value.get("from_slot")
    if not isinstance(slot, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", slot):
        raise ValueError(f"{label} from_slot must be a stable ASCII identifier")
    return slot


def _validate_runtime_instruction_refs(
    refs: Sequence[Mapping[str, Any]],
) -> None:
    producers: Dict[str, str] = {}
    for index, ref in enumerate(refs):
        output_slot = ref.get("output_slot") or ""
        if output_slot:
            if not isinstance(output_slot, str) or not re.fullmatch(
                    r"[a-z][a-z0-9_]*", output_slot):
                raise ValueError(
                    f"capability_refs[{index}].output_slot must be a stable ASCII identifier")
            if output_slot in producers:
                raise ValueError(f"duplicate output_slot {output_slot!r}")
            producers[output_slot] = str(ref.get("ref_id") or "")

    for index, ref in enumerate(refs):
        params = ref.get("params") or {}
        if not isinstance(params, Mapping):
            continue
        dependencies = ref.get("depends_on") or []
        if isinstance(dependencies, str):
            dependencies = [dependencies]
        dependency_ids = {str(value) for value in dependencies}
        for name, value in params.items():
            slot = _runtime_from_slot(
                value, f"capability_refs[{index}].params[{name!r}]")
            if not slot:
                continue
            producer = producers.get(slot)
            if not producer:
                raise ValueError(
                    f"capability_refs[{index}] from_slot {slot!r} has no producer")
            if producer not in dependency_ids:
                raise ValueError(
                    f"capability_refs[{index}] must depends_on producer {producer!r} "
                    f"for from_slot {slot!r}")


def _validate_scenario_delta_binding(
    scenario_delta: Any,
    instruction: Mapping[str, Any],
    snapshot_name: str,
) -> None:
    if str(getattr(scenario_delta, "base_snapshot", "") or "") != snapshot_name:
        raise ValueError(
            "scenario delta base_snapshot does not match "
            "--android-snapshot-name")
    instruction_id = str(instruction.get("instruction_id") or "").strip()
    if not instruction_id or str(
            getattr(scenario_delta, "task_id", "") or "") != instruction_id:
        raise ValueError(
            "scenario delta task_id does not match instruction_id")


def _build_collection_seed_plan(
    args: argparse.Namespace,
    instruction: Mapping[str, Any],
    scenario_delta: Any,
) -> Any:
    """Freeze Android setup provenance before the visual runtime is built."""
    manifest = str(getattr(args, "seed_manifest", "") or "").strip()
    if not manifest:
        return None
    if args.vm_provider != "android":
        raise ValueError("--seed-manifest is supported only for Android")
    snapshot_name = str(
        getattr(args, "android_snapshot_name", "") or "").strip()
    if not snapshot_name:
        raise ValueError("--seed-manifest requires --android-snapshot-name")
    from tools.guitraverse_seed.v2_runtime import build_collection_seed_plan
    return build_collection_seed_plan(
        manifest,
        base_snapshot=snapshot_name,
        capability_refs=instruction["capability_refs"],
        scenario_delta=scenario_delta,
    )


def _mapping_list(value: Any, label: str, *, non_empty: bool = False) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or (non_empty and not value):
        requirement = "a non-empty list" if non_empty else "a list"
        raise ValueError(f"{label} must be {requirement}")
    if not all(isinstance(item, Mapping) for item in value):
        raise ValueError(f"{label} must contain objects")
    return [dict(item) for item in value]


def _validate_collection_surface(
    app_graph: Any,
    node_id: str,
    surface: Mapping[str, Any],
    capability_id: str,
) -> None:
    node = app_graph.graph.nodes[node_id]
    for field in ("page_id", "variant_id"):
        declared = str(surface.get(field) or "").strip()
        actual = str(node.get(field) or "").strip()
        if declared and declared != actual:
            raise ValueError(
                f"capability {capability_id!r} {field} {declared!r} "
                f"conflicts with entry State {node_id!r}")

    region_ref = str(surface.get("region_ref") or "").strip()
    if not region_ref:
        raise ValueError(
            f"capability {capability_id!r} entry surface needs region_ref")
    elements = [
        item for item in (node.get("elements") or [])
        if isinstance(item, Mapping)
    ]
    blocks = [
        item for item in (node.get("semantic_blocks") or [])
        if isinstance(item, Mapping)
    ]
    if not any(
            str(item.get("region_id") or "") == region_ref
            for item in [*elements, *blocks]):
        raise ValueError(
            f"collection graph State {node_id!r} lacks source Region "
            f"{region_ref!r} for capability {capability_id!r}")

    element_uid = str(surface.get("element_uid") or "").strip()
    if element_uid:
        element_matches = [
            item for item in elements
            if str(item.get("region_id") or "") == region_ref
            and str(item.get("uid") or "") == element_uid
        ]
        if len(element_matches) != 1:
            raise ValueError(
                f"collection graph State {node_id!r} does not uniquely "
                f"project Element {element_uid!r} for capability "
                f"{capability_id!r}")

    entry_id = str(surface.get("entry_id") or "").strip()
    if not entry_id:
        return
    selector = surface.get("selector")
    label = (
        str(selector.get("element_label") or "").strip()
        if isinstance(selector, Mapping) else "")
    if not label:
        raise ValueError(
            f"capability {capability_id!r} Entry {entry_id!r} needs a selector")
    matches = [
        item for item in elements
        if str(item.get("region_id") or "") == region_ref
        and _semantic_key(item.get("name")) == _semantic_key(label)
    ]
    if str(node.get("perception_mode") or "") in {
            "autonomous_vlm", "luna_autonomous"}:
        from gui_rewalk.src.core.scenario.capability_induction import (
            AUTONOMOUS_ENTRY_UID_PREFIX,
        )
        expected_uid = AUTONOMOUS_ENTRY_UID_PREFIX + entry_id
        if element_uid and element_uid != expected_uid:
            raise ValueError(
                f"capability {capability_id!r} Entry {entry_id!r} "
                "references a different Element UID")
        matches = [
            item for item in matches
            if str(item.get("uid") or "")
            == expected_uid
        ]
    if len(matches) != 1:
        raise ValueError(
            f"collection graph State {node_id!r} does not uniquely project "
            f"Entry {entry_id!r} for capability {capability_id!r}")


def _hydrate_capability_graph_ref(
    raw: Mapping[str, Any],
    index: int,
    app_id: str,
    authority: Mapping[str, Any],
    app_graph: Any,
) -> Dict[str, Any]:
    from gui_rewalk.src.core.scenario.capability_instruction_gen import (
        TASK_ELIGIBLE_VERIFICATION_LEVELS,
    )

    capability_id = str(raw.get("capability_id") or "").strip()
    identifier = capability_id
    if identifier.startswith(f"{app_id}::"):
        identifier = identifier.split("::", 1)[1]
    if not identifier:
        raise ValueError(
            f"capability_refs[{index}] needs capability_id for capability-graph resolution")
    capability = (authority.get("by_id") or {}).get(identifier)
    if capability is None:
        raise ValueError(
            f"capability_refs[{index}] does not resolve in {app_id!r}: "
            f"unknown capability_id {identifier!r}")
    if "seed_objects" in raw:
        raise ValueError(
            "instruction capability refs cannot choose seed_objects; "
            "they must come from immutable capability authority")
    verification_level = str(
        capability.get("verification_level") or "").strip().casefold()
    if verification_level not in TASK_ELIGIBLE_VERIFICATION_LEVELS:
        raise ValueError(
            f"capability_refs[{index}] resolves to {verification_level or 'unknown'} "
            f"capability {identifier!r}; formal collection requires "
            "a recognized discovery status")

    surfaces = _mapping_list(
        capability.get("entry_surfaces"),
        f"capability {identifier!r} entry_surfaces",
        non_empty=True,
    )
    surface_by_state = {
        str(surface.get("state_id") or "").strip(): surface
        for surface in surfaces
        if str(surface.get("state_id") or "").strip()
    }
    graph = app_graph.graph
    reachable_states = [
        state_id for state_id in surface_by_state if state_id in graph
    ]
    if not reachable_states:
        raise ValueError(
            f"capability {identifier!r} has no entry surface in app graph {app_id!r}")
    supplied_node = str(raw.get("node_id") or "").strip()
    if supplied_node:
        if supplied_node not in surface_by_state:
            raise ValueError(
                f"capability_refs[{index}] node {supplied_node!r} is not a "
                f"declared entry surface of {identifier!r}")
        if supplied_node not in graph:
            raise ValueError(
                f"capability_refs[{index}] entry node {supplied_node!r} "
                f"is absent from {app_id!r}")
        node_id = supplied_node
    else:
        node_id = reachable_states[0]
    surface = surface_by_state[node_id]
    _validate_collection_surface(app_graph, node_id, surface, identifier)

    parameter_specs = _mapping_list(
        capability.get("parameters") or [],
        f"capability {identifier!r} parameters",
    )
    params = raw.get("params") or {}
    if not isinstance(params, Mapping):
        raise ValueError(f"capability_refs[{index}].params must be an object")
    params = dict(params)
    parameter_names = set()
    parameter_domains: Dict[str, List[Any]] = {}
    runtime_param_types: Dict[str, str] = {}
    for parameter in parameter_specs:
        name = str(parameter.get("name") or "").strip()
        domain = parameter.get("domain")
        values = domain.get("values") if isinstance(domain, Mapping) else None
        if not name or name in parameter_names or not isinstance(values, list) or not values:
            raise ValueError(
                f"capability {identifier!r} has an invalid confirmed parameter domain")
        parameter_names.add(name)
        parameter_domains[name] = list(values)
        if name not in params:
            raise ValueError(
                f"capability_refs[{index}] is missing parameter {name!r}")
        from_slot = _runtime_from_slot(
            params[name], f"capability_refs[{index}].params[{name!r}]")
        if from_slot:
            if len(parameter_specs) != 1 or len(set(map(_stable_json, values))) < 2 \
                    or any(not isinstance(value, str) for value in values):
                raise ValueError(
                    f"capability_refs[{index}] runtime parameter {name!r} "
                    "requires one string parameter with two observed values")
            runtime_param_types[name] = "string"
            continue
        if _stable_json(params[name]) not in {_stable_json(value) for value in values}:
            raise ValueError(
                f"capability_refs[{index}] parameter {name!r} is outside its "
                "confirmed domain")
    unknown_params = sorted(set(str(key) for key in params) - parameter_names)
    if unknown_params:
        raise ValueError(
            f"capability_refs[{index}] has unknown parameters: {unknown_params}")


    raw_examples = capability.get("parameter_examples")
    if raw_examples is not None or len(parameter_names) > 1:
        if not isinstance(raw_examples, list) or not raw_examples:
            raise ValueError(
                f"capability {identifier!r} needs non-empty parameter_examples "
                "for its multi-parameter contract")
        examples: List[Dict[str, Any]] = []
        for raw_example in raw_examples:
            if (not isinstance(raw_example, Mapping)
                    or {str(key) for key in raw_example} != parameter_names):
                raise ValueError(
                    f"capability {identifier!r} parameter_examples must bind "
                    "every declared parameter exactly")
            example = {
                str(key): value for key, value in raw_example.items()}
            if any(
                _stable_json(example[name]) not in {
                    _stable_json(value)
                    for value in parameter_domains[name]}
                for name in parameter_names
            ):
                raise ValueError(
                    f"capability {identifier!r} parameter_examples contains "
                    "a value outside its confirmed domain")
            examples.append(example)
        if not runtime_param_types and _stable_json(params) not in {
                _stable_json(example) for example in examples}:
            raise ValueError(
                f"capability_refs[{index}] params are not an observed "
                "parameter combination")
    recipe = _mapping_list(
        capability.get("execution_recipe"),
        f"capability {identifier!r} execution_recipe",
        non_empty=True,
    )
    recipe_text = json.dumps(recipe, ensure_ascii=False, sort_keys=True)
    for name in runtime_param_types:
        if f"{{{{{name}}}}}" not in recipe_text:
            raise ValueError(
                f"capability {identifier!r} runtime parameter {name!r} "
                "is not used by its execution recipe")
    effects = _mapping_list(
        capability.get("effects"),
        f"capability {identifier!r} effects",
        non_empty=True,
    )
    predicate = capability.get("success_predicate")
    if not isinstance(predicate, Mapping) or not predicate.get("all"):
        raise ValueError(
            f"capability {identifier!r} needs a structured success_predicate")
    preconditions = _mapping_list(
        capability.get("preconditions") or [],
        f"capability {identifier!r} preconditions",
    )
    depends_on = raw.get("depends_on") or []
    if isinstance(depends_on, str):
        depends_on = [depends_on]
    if not isinstance(depends_on, list):
        raise ValueError(f"capability_refs[{index}].depends_on must be a list")

    slot = next(iter(parameter_names)) if len(parameter_names) == 1 else ""
    value = "<runtime>" if runtime_param_types else (
        _parameter_text(params[slot]) if slot else "")
    hydrated = {
        "ref_id": str(raw.get("ref_id") or identifier),
        "app_id": app_id,
        "capability_id": identifier,
        "node_id": node_id,
        "target_node": "",
        "page_name": str(surface.get("page_id") or node_id),
        "region": str(surface.get("region_ref") or ""),
        "name": str(capability.get("name") or "").strip(),
        "param_type": "enum" if parameter_names else "none",
        "slot": slot,
        "value": value,
        "runtime": bool(runtime_param_types),
        "runtime_param_types": runtime_param_types,
        "params": params,
        "requires": preconditions,
        "depends_on": [str(value) for value in depends_on],
        "effects": effects,
        "success_predicate": dict(predicate),
        "execution_recipe": recipe,
        "availability_status": ("verified" if verification_level in {
            "effect_verified", "composable"} else verification_level),
        "verification_level": verification_level,
        "action_steps": len(recipe),
        "entry_surfaces": surfaces,
        "evidence_refs": _mapping_list(
            capability.get("evidence_refs") or [],
            f"capability {identifier!r} evidence_refs"),
        "effect_refs": _mapping_list(
            capability.get("effect_refs") or [],
            f"capability {identifier!r} effect_refs"),
        "source_path": str(authority.get("path") or ""),
        "source_graph_digest": str(authority.get("source_graph_digest") or ""),
    }
    capability_seed_objects = capability.get("seed_objects")
    if (
        any(str(item.get("kind") or "").casefold() == "resource"
            for item in preconditions)
        and capability_seed_objects is None
    ):
        raise ValueError(
            f"capability {identifier!r} has a resource precondition and needs "
            "authoritative seed_objects")
    if capability_seed_objects is not None:
        if (
            not isinstance(capability_seed_objects, list)
            or not capability_seed_objects
            or not all(isinstance(item, str) and item for item in capability_seed_objects)
        ):
            raise ValueError(
                f"capability {identifier!r} seed_objects must be a non-empty string list")
        hydrated["seed_objects"] = list(capability_seed_objects)
    output_slot = raw.get("output_slot") or ""
    if output_slot:
        hydrated["output_slot"] = output_slot
    if "desired_outcome" in raw:
        hydrated["desired_outcome"] = raw.get("desired_outcome")
    return hydrated



def _hydrate_instruction(
    instruction: Mapping[str, Any],
    catalog: Any,
    app_graphs: Mapping[str, Any],
    capability_graphs: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    capability_graphs = capability_graphs or {}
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
        if app_id in capability_graphs:
            hydrated.append(_hydrate_capability_graph_ref(
                raw,
                index,
                app_id,
                capability_graphs[app_id],
                app_graphs[app_id],
            ))
            continue
        if "seed_objects" in raw:
            raise ValueError(
                "legacy capability refs cannot choose seed_objects; "
                "use an immutable capability graph binding")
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
        if availability_status not in {"discovered", "executable", "verified"}:
            raise ValueError(
                f"capability_refs[{index}] resolves to "
                f"{availability_status or 'unknown'} capability "
                f"{atom.capability_id!r}; formal collection requires "
                "a recognized discovery status")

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

    _validate_runtime_instruction_refs(hydrated)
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
    capability_graph_paths = _assignment_map(
        getattr(args, "capability_graph", []) or [],
        "--capability-graph",
        path_kind="file",
    )
    unknown_capability_graphs = sorted(set(capability_graph_paths) - set(graph_paths))
    if unknown_capability_graphs:
        raise ValueError(
            "--capability-graph contains unknown apps: "
            f"{unknown_capability_graphs}")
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
        screenshot_root = node_dirs[app_id] / "screenshots"
        for _state_id, node in graph.graph.nodes(data=True):
            recorded = Path(str(node.get("screenshot_path") or ""))
            if not recorded.name:
                continue
            evidence_path = recorded
            if not evidence_path.is_file():
                local = screenshot_root / recorded.name
                if local.is_file():
                    evidence_path = local.resolve()
                    node["screenshot_path"] = str(evidence_path)
            fingerprint = node.get("visual_fingerprint") or {}
            if evidence_path.is_file() and not fingerprint.get("phash"):
                node["visual_fingerprint"] = \
                    StateGraph.compute_visual_fingerprint(
                        evidence_path.read_bytes())
        app_graphs[app_id] = graph

    capability_graphs = {
        app_id: _load_capability_graph_authority(path, app_id)
        for app_id, path in capability_graph_paths.items()
    }
    for app_id, authority in capability_graphs.items():
        expected = str(authority["source_graph_digest"])
        try:
            actual = hashlib.sha256(graph_paths[app_id].read_bytes()).hexdigest()
        except OSError as exc:
            raise ValueError(
                f"cannot digest graph for {app_id!r}: {exc}") from exc
        if actual != expected:
            raise ValueError(
                f"capability graph for {app_id!r} was induced from a different "
                "collection graph")
    legacy_node_dirs = {
        app_id: path for app_id, path in node_dirs.items()
        if app_id not in capability_graphs
    }
    catalog = FederatedCapabilityCatalog.from_node_dirs(legacy_node_dirs)
    capability_count = len(catalog.all_atoms()) + sum(
        len(authority["by_id"]) for authority in capability_graphs.values())
    if capability_count == 0:
        raise ValueError("capability inputs contain no capability records")
    instruction_path = Path(args.instruction).expanduser().resolve()
    if not instruction_path.is_file():
        raise ValueError(f"instruction JSON does not exist: {instruction_path}")
    instruction = _hydrate_instruction(
        _load_json_object(instruction_path, "instruction"),
        catalog,
        app_graphs,
        capability_graphs,
    )
    scenario_delta = None
    delta_path_value = str(getattr(args, "scenario_delta", "") or "").strip()
    if delta_path_value:
        if args.vm_provider != "android":
            raise ValueError("--scenario-delta is supported only for Android")
        snapshot_name = str(
            getattr(args, "android_snapshot_name", "") or "").strip()
        if not snapshot_name:
            raise ValueError(
                "--scenario-delta requires --android-snapshot-name")
        from gui_rewalk.src.core.scenario.collection_scenario_delta import (
            load_scenario_delta,
        )
        scenario_delta = load_scenario_delta(
            Path(delta_path_value).expanduser().resolve())
        _validate_scenario_delta_binding(
            scenario_delta, instruction, snapshot_name)
    initial_app = str(args.initial_app or "")
    if initial_app and initial_app not in app_graphs:
        raise ValueError(f"--initial-app names unknown app {initial_app!r}")
    seed_plan = _build_collection_seed_plan(args, instruction, scenario_delta)
    return PreparedCollection(
        instruction=instruction,
        app_graphs=app_graphs,
        graph_paths=graph_paths,
        node_dirs=node_dirs,
        launch_names=launch_names,
        capability_count=capability_count,
        scenario_delta=scenario_delta,
        seed_plan=seed_plan,
    )


def _build_collection_model_agent(args: argparse.Namespace) -> Any:
    if args.model_backend == "codex_cli":
        from gui_rewalk.env.codex_gui_gen_agent import CodexGUIGenAgent
        return CodexGUIGenAgent(
            model_version=args.model_version or "gpt-5.6-luna",
            output_root=args.output_root,
            action_space="gen_data",
        )
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    return GUIGenAgent(
        model=args.model,
        model_version=args.model_version or "qwen3.7-plus",
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        enable_thinking=args.enable_thinking,
    )


def _load_collection_perception_models(
    args: argparse.Namespace,
) -> tuple[Any, Any]:
    if args.vlm_grounding:
        yolo = None
    else:
        from gui_rewalk.env.utils import get_yolo_model
        yolo = get_yolo_model(args.ocr_model_path)
    caption_mp = None
    if args.caption_weights and os.path.isdir(args.caption_weights):
        from gui_rewalk.env.utils import get_caption_model_processor
        caption_mp = get_caption_model_processor(
            model_path=args.caption_weights)
    return yolo, caption_mp


def build_live_runtime(
    args: argparse.Namespace, prepared: PreparedCollection
) -> LiveRuntime:
    """Build the existing screenshot runtime; no action runs in this factory."""
    from gui_rewalk.src.core.scenario.live_visual_collection import EngineVisualAdapter
    from gui_rewalk.src.core.scenario.live_state_locator import (
        KnownPageStateLocator,
    )
    from gui_rewalk.src.core.scenario.visual_collection_executor import (
        VLMCollectionWorkflowAgent,
        VLMCompletionVerifier,
        VisualCollectionExecutor,
    )
    from gui_rewalk.src.core.scenario.visual_prerequisite_agent import (
        VisualPrerequisiteAgent,
    )
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception

    agent = _build_collection_model_agent(args)
    is_android = args.vm_provider == "android"
    if is_android:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_NAV_BAR_CROP_PX,
            ANDROID_STATUS_BAR_CROP_PX,
        )
        from gui_rewalk.src.core.graph import state_graph as state_graph_module
        state_graph_module.set_visual_crop(
            ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        env = AndroidGUIGenEnv(**_android_environment_kwargs(
            args, agent.action_space))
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
    scenario_setup: Dict[str, Any] = {}
    seed_setup: Dict[str, Any] = {}
    scenario_device = None
    runtime_root = Path(args.output_root).expanduser().resolve() / \
        "_m13_runtime" / _safe_path_component(
            args.uid or str(os.getpid()), str(os.getpid()))
    runtime_root.mkdir(parents=True, exist_ok=True)
    seed_plan_path = ""
    try:
        agent.reset(logger)
        env.reset()
        if prepared.seed_plan is not None:
            if not is_android:
                raise RuntimeError("seed plan requires Android")
            from tools.guitraverse_seed.adb import AdbClient
            from tools.guitraverse_seed.v2_runtime import (
                apply_seed_plan,
                write_seed_plan,
            )
            seed_plan_file = write_seed_plan(
                runtime_root / "seed_plan.json", prepared.seed_plan)
            seed_plan_path = str(seed_plan_file)
            scenario_device = AdbClient(env.adb_path, env.serial)
            seed_setup = apply_seed_plan(
                prepared.seed_plan,
                scenario_device,
                expected_snapshot=str(args.android_snapshot_name),
                environment=env,
            )
            if not seed_setup.get("ok"):
                raise RuntimeError("seed plan setup verification failed")
        if prepared.scenario_delta is not None:
            if not is_android:
                raise RuntimeError("scenario delta requires Android")
            from tools.guitraverse_seed.adb import AdbClient
            from gui_rewalk.src.core.scenario.collection_scenario_delta import (
                apply_scenario_delta,
            )
            if scenario_device is None:
                scenario_device = AdbClient(env.adb_path, env.serial)
            scenario_setup = apply_scenario_delta(
                prepared.scenario_delta,
                scenario_device,
                expected_snapshot=str(args.android_snapshot_name),
            )
            if not scenario_setup.get("ok"):
                raise RuntimeError("scenario delta setup verification failed")
        if not is_android and args.startup_wait > 0:
            time.sleep(float(args.startup_wait))
        yolo, caption_mp = _load_collection_perception_models(args)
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
                state_locator=KnownPageStateLocator(agent),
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
            workflow_agent=VLMCollectionWorkflowAgent(
                agent, timeout=int(getattr(agent, "timeout", 120))),
        )
        return LiveRuntime(
            env=env,
            executor=executor,
            prerequisite_agent=prerequisite_agent,
            adapters=adapters,
            engines=engines,
            scenario_delta=prepared.scenario_delta,
            scenario_setup=scenario_setup,
            scenario_device=scenario_device,
            seed_plan=prepared.seed_plan,
            seed_setup=seed_setup,
            seed_plan_path=seed_plan_path,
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


def _declared_output_bindings(
    instruction: Mapping[str, Any], blackboard: Mapping[str, Any],
) -> Dict[str, Any]:
    slots = []
    for ref in instruction.get("capability_refs") or []:
        if not isinstance(ref, Mapping):
            continue
        slot = str(ref.get("output_slot") or "").strip()
        if slot and slot not in slots:
            slots.append(slot)
    return {slot: blackboard[slot] for slot in slots if slot in blackboard}


def execute_prepared(
    args: argparse.Namespace,
    prepared: PreparedCollection,
    *,
    runtime_factory: Callable[[argparse.Namespace, PreparedCollection], LiveRuntime] =
        build_live_runtime,
    scenario_evaluator: Optional[Callable[[Any, Any, Mapping[str, Any]], Dict[str, Any]]] = None,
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
        setup_report = dict(getattr(runtime, "scenario_setup", None) or {})
        if setup_report:
            result["scenario_setup"] = setup_report
        blackboard = result.get("blackboard") or {}
        if not isinstance(blackboard, Mapping):
            blackboard = {}
        data_bindings = _declared_output_bindings(
            prepared.instruction, blackboard)
        result["data_bindings"] = data_bindings
        scenario_delta = getattr(runtime, "scenario_delta", None)
        if scenario_delta is not None:
            if scenario_evaluator is None:
                from gui_rewalk.src.core.scenario.collection_scenario_delta import (
                    evaluate_scenario_delta,
                )
                scenario_evaluator = evaluate_scenario_delta
            try:
                evaluation = scenario_evaluator(
                    scenario_delta,
                    getattr(runtime, "scenario_device", None),
                    data_bindings,
                )
            except Exception as exc:
                evaluation = {
                    "schema": "guitraverse.scenario_evaluation.v1",
                    "task_id": str(
                        getattr(scenario_delta, "task_id", "") or ""),
                    "digest": str(
                        getattr(scenario_delta, "digest", "") or ""),
                    "ok": False,
                    "items": [],
                    "error": str(exc),
                }
            result["scenario_evaluation"] = dict(evaluation)
            if not evaluation.get("ok"):
                result["success"] = False
                result["scenario_success"] = False
                result["final_status"] = "scenario_assertion_failed"
                result.setdefault("errors", []).append(
                    "scenario delta assertions failed")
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



def run_region_collection(args):
    from gui_rewalk.src.core.explore.ledger import ExplorationLedger
    from gui_rewalk.src.core.explore.scope import ScopeGuard
    from gui_rewalk.src.core.app_lifecycle import DesktopWindowOwner, launch_app, wait_for_app
    from gui_rewalk.src.core.scenario.function_collection_research import (
        RegionGuidedCollector, build_region_model_agent, validate_region_instruction)
    from gui_rewalk.src.core.scenario.collection_writer import CollectionWriter
    if args.scenario_delta or args.seed_manifest:
        raise ValueError("Region collection does not apply scenario delta or seed setup")
    ledger = ExplorationLedger.load(Path(args.region_ledger))
    instruction = validate_region_instruction(
        _load_json_object(Path(args.instruction), "instruction"), ledger)
    digest = hashlib.sha256(Path(args.region_ledger).read_bytes()).hexdigest()
    if instruction.get("source_ledger_digest") not in (None, digest):
        raise ValueError("Region instruction belongs to a different exploration ledger")
    if args.validate_only:
        print(json.dumps({"valid": True, "mode": "region_guided", "regions": len(ledger.regions)}))
        return 0
    app = args.initial_app
    if not app:
        raise ValueError("Region collection requires --initial-app")
    agent = build_region_model_agent(args.model_backend, args.model_version, args.output_root)
    mobile = args.vm_provider == "android"
    if mobile:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        env = AndroidGUIGenEnv(**_android_environment_kwargs(args, "gen_data"))
    else:
        from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
        env = DesktopGUIGenEnv(provider_name=args.vm_provider, path_to_vm=args.path_to_vm,
                               action_space="gen_data", headless=args.headless,
                               screen_size=(args.screen_width, args.screen_height), os_type="Ubuntu")
    try:
        owner = None if mobile else DesktopWindowOwner(env)
        launch_app(env, app, desktop_window_owner=owner)
        if not wait_for_app(env, app, desktop_window_owner=owner):
            raise RuntimeError("Target application did not appear")
        scope = ScopeGuard(env=env, app_name=app, platform="android" if mobile else "desktop",
                           desktop_window_owner=owner)
        result = RegionGuidedCollector(ledger, agent, env, scope,
                                       platform="android" if mobile else "desktop",
                                       max_turns=args.max_turns).execute(instruction)
        result["graph_provenance"] = [{"source_ledger": str(Path(args.region_ledger).resolve()),
                                       "source_ledger_digest": digest}]
        writer = CollectionWriter(args.output_root, "android" if mobile else "desktop", args.date,
                                  _safe_path_component(app, "app"))
        episode = writer.write_visual_episode(result, args.uid or datetime.now().strftime("%H%M%S"),
                                              instruction_meta=instruction)
        writer.finalize()
        print(json.dumps({"success": result["success"], "final_status": result["final_status"],
                          "branch_taken": result["branch_taken"], "episode_dir": episode,
                          "errors": result["errors"]}, ensure_ascii=False))
        return 0 if result["success"] else 4
    finally:
        env.close()

def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.region_ledger:
            return run_region_collection(args)
        if args.model_backend == "openai_api":
            raise ValueError("openai_api collection currently requires --region-ledger")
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
