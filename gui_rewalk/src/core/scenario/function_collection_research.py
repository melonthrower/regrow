"""Shortest-function planning and collection-state helpers for research.

This module intentionally performs no GUI action.  It validates VLM-selected
Region functions, plans an unweighted directed route, and exposes the two VLM
judges and state transitions needed by a separate collector.
"""

from __future__ import annotations

import itertools
import json
import re
from collections import deque
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import networkx as nx


_JSON_OBJECT = re.compile(r"\{.*\}", re.S)
MAX_SELECTED_FUNCTIONS = 5


class FunctionPlanError(ValueError):
    """The requested function set cannot be validated or routed."""


def _vlm_json(vlm: Any, prompt: str, images: Sequence[Any]) -> Mapping[str, Any]:
    raw = vlm.predict_mm(prompt, list(images))
    if isinstance(raw, tuple):
        raw = raw[0] if raw else ""
    if isinstance(raw, Mapping):
        return raw
    text = str(raw or "").strip()
    match = _JSON_OBJECT.search(text)
    parsed = json.loads(match.group(0) if match else text)
    if not isinstance(parsed, Mapping):
        raise ValueError("VLM output is not a JSON object")
    return parsed


def _inventory_index(functions: Iterable[Mapping[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    index: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in functions:
        if not isinstance(item, Mapping):
            continue
        region_id = str(item.get("region_id") or "").strip()
        name = str(item.get("name") or "").strip()
        locations = item.get("locations") or []
        if region_id and name and isinstance(locations, list):
            index[(region_id, name)] = dict(item)
    return index


def _valid_parameter_value(spec: Mapping[str, Any], value: Any) -> bool:
    if "values" in spec:
        values = spec.get("values")
        return isinstance(values, list) and value in values
    kind = str(spec.get("type") or "").casefold()
    if kind in {"bool", "boolean"}:
        return isinstance(value, bool)
    if kind in {"number", "float", "integer", "int"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, (str, int, float, bool)) and value is not None


def validate_selected_capabilities(
    selected: Any, functions: Iterable[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Validate 1--5 Region/name references and their parameter values."""

    if (
        not isinstance(selected, list)
        or not 1 <= len(selected) <= MAX_SELECTED_FUNCTIONS
    ):
        raise FunctionPlanError(
            f"a task must select 1 to {MAX_SELECTED_FUNCTIONS} functions"
        )
    index = _inventory_index(functions)
    normalised: List[Dict[str, Any]] = []
    seen = set()
    for raw in selected:
        if not isinstance(raw, Mapping):
            raise FunctionPlanError("function reference must be an object")
        key = (str(raw.get("region_id") or "").strip(),
               str(raw.get("name") or "").strip())
        if key not in index:
            raise FunctionPlanError(f"unknown function reference: {key}")
        if key in seen:
            raise FunctionPlanError(f"duplicate function reference: {key}")
        seen.add(key)
        parameters = raw.get("parameters") or {}
        if not isinstance(parameters, Mapping):
            raise FunctionPlanError("parameters must be an object")
        specs = index[key].get("parameters") or []
        spec_by_name = {
            str(item.get("name")): item for item in specs if isinstance(item, Mapping)
        }
        if set(parameters) != set(spec_by_name):
            raise FunctionPlanError(f"parameter names do not match function {key}")
        for name, value in parameters.items():
            if not _valid_parameter_value(spec_by_name[name], value):
                raise FunctionPlanError(f"illegal value for parameter {name!r}")
        normalised.append({
            "region_id": key[0],
            "name": key[1],
            "parameters": dict(parameters),
        })
    return normalised


def _ref_key(ref: Mapping[str, Any]) -> str:
    return f"{ref.get('region_id')}::{ref.get('name')}"


def _constraint_ref(value: Any, selected: Sequence[Mapping[str, Any]]) -> str:
    if isinstance(value, Mapping):
        return f"{value.get('region_id')}::{value.get('name')}"
    text = str(value or "")
    if "::" in text:
        return text
    matches = [_ref_key(item) for item in selected if str(item.get("name")) == text]
    if len(matches) != 1:
        raise FunctionPlanError(f"ambiguous or unknown order reference: {text}")
    return matches[0]


def _normalise_order_constraints(
    raw_constraints: Optional[Sequence[Mapping[str, Any]]],
    selected: Sequence[Mapping[str, Any]],
) -> List[Tuple[str, str]]:
    constraints: List[Tuple[str, str]] = []
    for item in raw_constraints or []:
        if not isinstance(item, Mapping):
            raise FunctionPlanError("order constraint must be an object")
        before = _constraint_ref(item.get("before"), selected)
        after = _constraint_ref(item.get("after"), selected)
        if before == after:
            raise FunctionPlanError("order constraint cannot reference one function twice")
        constraints.append((before, after))
    return constraints


def _stable_shortest_path(graph: nx.DiGraph, source: str, target: str) -> List[str]:
    if source not in graph or target not in graph:
        raise nx.NodeNotFound
    if source == target:
        return [source]
    queue = deque([source])
    parent: Dict[Any, Any] = {source: None}
    while queue:
        node = queue.popleft()
        for neighbor in sorted(graph.successors(node), key=str):
            if neighbor in parent:
                continue
            parent[neighbor] = node
            if neighbor == target:
                path = [target]
                while parent[path[-1]] is not None:
                    path.append(parent[path[-1]])
                return list(reversed(path))
            queue.append(neighbor)
    raise nx.NetworkXNoPath


def _execution_steps(function: Mapping[str, Any]) -> int:
    value = function.get("execution_steps", 1)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise FunctionPlanError("execution_steps must be a positive integer")
    return value


class ShortestFunctionPlanner:
    """Enumerate orders and locations, minimizing directed completion cost."""

    def __init__(self, graph: nx.DiGraph, functions: Iterable[Mapping[str, Any]]):
        if not graph.is_directed():
            raise FunctionPlanError("routing graph must be directed")
        self.graph = graph
        self.functions = list(functions)
        self.index = _inventory_index(self.functions)

    def start_node(self, explicit: Optional[str] = None) -> str:
        if explicit is not None:
            if explicit not in self.graph:
                raise FunctionPlanError(f"unknown start node: {explicit}")
            return explicit
        roots = [
            node for node, attrs in self.graph.nodes(data=True)
            if attrs.get("action_path_from_root") == []
        ]
        if len(roots) != 1:
            raise FunctionPlanError("exactly one empty action_path_from_root is required")
        return roots[0]

    def plan(
        self,
        selected: Any,
        *,
        start_node: Optional[str] = None,
        order_constraints: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        selected = validate_selected_capabilities(selected, self.functions)
        start = self.start_node(start_node)
        constraints = _normalise_order_constraints(order_constraints, selected)
        execution_steps = {
            _ref_key(ref): _execution_steps(
                self.index[(ref["region_id"], ref["name"])])
            for ref in selected
        }

        best: Optional[Tuple[Any, Dict[str, Any]]] = None
        for order in itertools.permutations(selected):
            positions = {_ref_key(item): index for index, item in enumerate(order)}
            if any(positions[before] >= positions[after] for before, after in constraints):
                continue
            location_sets = []
            for ref in order:
                locations = sorted({
                    str(value) for value in
                    self.index[(ref["region_id"], ref["name"])].get("locations", [])
                    if str(value) in self.graph
                })
                if not locations:
                    location_sets = []
                    break
                location_sets.append(locations)
            if not location_sets:
                continue

            for locations in itertools.product(*location_sets):
                cursor = start
                total_hops = 0
                total_completion_cost = 0
                legs = []
                execution_order = []
                possible = True
                for ref, location in zip(order, locations):
                    try:
                        route = _stable_shortest_path(self.graph, cursor, location)
                    except (nx.NetworkXNoPath, nx.NodeNotFound):
                        possible = False
                        break
                    access_distance = len(route) - 1
                    function_steps = execution_steps[_ref_key(ref)]
                    completion_cost = access_distance + function_steps
                    total_hops += access_distance
                    total_completion_cost += completion_cost
                    legs.append({
                        "source_node": cursor,
                        "target_node": location,
                        "route_nodes": route,
                        "access_distance": access_distance,
                    })
                    execution_order.append({
                        **dict(ref),
                        "node_id": location,
                        "access_distance": access_distance,
                        "execution_steps": function_steps,
                        "completion_cost": completion_cost,
                    })
                    cursor = location
                if not possible:
                    continue
                tie = (
                    total_completion_cost,
                    total_hops,
                    tuple(_ref_key(item) for item in order),
                    tuple(locations),
                    tuple(tuple(leg["route_nodes"]) for leg in legs),
                )
                result = {
                    "start_node": start,
                    "execution_order": execution_order,
                    "legs": legs,
                    "total_hops": total_hops,
                    "total_completion_cost": total_completion_cost,
                }
                if best is None or tie < best[0]:
                    best = (tie, result)
        if best is None:
            raise FunctionPlanError("no directed route covers the selected functions")
        return best[1]


class FunctionInstructionDesigner:
    """Two-call VLM wrapper: select functions, then word the planned order."""

    def __init__(self, vlm: Any):
        self.vlm = vlm

    def select(
        self,
        functions: Iterable[Mapping[str, Any]],
        *,
        branch_taken: Optional[bool] = None,
    ) -> Dict[str, Any]:
        functions = list(functions)
        prompt = (
            "Select 1 to 5 functions from this inventory and fill legal parameter "
            "values. Reference each function only by region_id and name. Return "
            "either {\"selected_capabilities\":[...],\"order_constraints\":["
            "{\"before\":{region_id,name},\"after\":{region_id,name}}]} or a "
            "conditional object with condition, true_branch, false_branch, and "
            "optional order_constraints. Do not write the final instruction yet.\n"
            f"Inventory: {json.dumps(functions, ensure_ascii=False)}"
        )
        if branch_taken is not None:
            chosen = "true" if branch_taken else "false"
            prompt += (
                f"\nThis rollout collects only the {chosen} branch; any "
                "order_constraints must refer only to functions in that branch."
            )
        raw = _vlm_json(self.vlm, prompt, [])
        if "selected_capabilities" in raw:
            selected = validate_selected_capabilities(raw["selected_capabilities"], functions)
            return {
                "selected_capabilities": selected,
                "order_constraints": list(raw.get("order_constraints") or []),
            }
        if branch_taken is None:
            raise FunctionPlanError("conditional selection requires branch_taken")
        true_branch = validate_selected_capabilities(raw.get("true_branch"), functions)
        false_branch = validate_selected_capabilities(raw.get("false_branch"), functions)
        selected = true_branch if branch_taken else false_branch
        return {
            "selected_capabilities": selected,
            "order_constraints": list(raw.get("order_constraints") or []),
            "condition": str(raw.get("condition") or ""),
            "branch_taken": bool(branch_taken),
            "true_branch": true_branch,
            "false_branch": false_branch,
        }

    def write_instruction(
        self, selection: Mapping[str, Any], plan: Mapping[str, Any]
    ) -> str:
        ordered = plan.get("execution_order") or []
        conditional = {
            key: selection[key]
            for key in ("condition", "true_branch", "false_branch", "branch_taken")
            if key in selection
        }
        prompt = (
            "Write one natural user instruction for these functions. Follow the "
            "given execution order, express the requested outcomes rather than UI "
            "mechanics, and do not invent functions or values. If conditional "
            "context is present, write the complete if/else instruction; the ordered "
            "functions are the branch collected in this rollout. Return only JSON "
            "{\"instruction\":\"...\"}.\n"
            f"Ordered functions: {json.dumps(ordered, ensure_ascii=False)}\n"
            f"Conditional context: {json.dumps(conditional, ensure_ascii=False)}"
        )
        raw = _vlm_json(self.vlm, prompt, [])
        instruction = raw.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise FunctionPlanError("instruction VLM returned no instruction")
        return instruction.strip()

    def design(
        self,
        functions: Iterable[Mapping[str, Any]],
        planner: ShortestFunctionPlanner,
        *,
        start_node: Optional[str] = None,
        branch_taken: Optional[bool] = None,
    ) -> Dict[str, Any]:
        functions = list(functions)
        selection = self.select(functions, branch_taken=branch_taken)
        plan = planner.plan(
            selection["selected_capabilities"],
            start_node=start_node,
            order_constraints=selection.get("order_constraints"),
        )
        instruction = self.write_instruction(selection, plan)
        return {**selection, "plan": plan, "instruction": instruction}


class PageArrivalJudge:
    def __init__(self, vlm: Any):
        self.vlm = vlm

    def arrived(self, live_screenshot: Any, target_screenshot: Any) -> bool:
        try:
            result = _vlm_json(
                self.vlm,
                "Has the current live screenshot arrived at the target page? "
                "Return only JSON {\"arrived\":true|false}.",
                [live_screenshot, target_screenshot],
            )
            return result.get("arrived") if isinstance(result.get("arrived"), bool) else False
        except Exception:
            return False


class GoalCompletionJudge:
    def __init__(self, vlm: Any):
        self.vlm = vlm

    def complete(self, name: str, parameters: Mapping[str, Any], screenshot: Any) -> bool:
        try:
            result = _vlm_json(
                self.vlm,
                "Is this target function complete on the current page? Return only "
                "JSON {\"complete\":true|false}.\n"
                f"Function: {name}\nParameters: {json.dumps(parameters, ensure_ascii=False)}",
                [screenshot],
            )
            return result.get("complete") if isinstance(result.get("complete"), bool) else False
        except Exception:
            return False


class FunctionCollectionCoordinator:
    """Small navigation/execution state machine around injected judges."""

    def __init__(
        self,
        planner: ShortestFunctionPlanner,
        selected_capabilities: Sequence[Mapping[str, Any]],
        target_screenshots: Mapping[str, Any],
        arrival_judge: PageArrivalJudge,
        goal_judge: GoalCompletionJudge,
        *,
        start_node: Optional[str] = None,
        order_constraints: Optional[Sequence[Mapping[str, Any]]] = None,
        state_locator: Optional[Any] = None,
    ):
        self.planner = planner
        self.remaining = validate_selected_capabilities(
            list(selected_capabilities), planner.functions)
        self.target_screenshots = dict(target_screenshots)
        self.arrival_judge = arrival_judge
        self.goal_judge = goal_judge
        self.state_locator = state_locator
        self.order_constraints = [
            {"before": before, "after": after}
            for before, after in _normalise_order_constraints(
                order_constraints, self.remaining)
        ]
        self.phase = "navigation"
        self.error = ""
        self.completed: List[Dict[str, Any]] = []
        self.plan = planner.plan(
            self.remaining,
            start_node=start_node,
            order_constraints=self.order_constraints,
        )

    def locate_start_state(
        self,
        live_screenshot: Any,
        candidates: Sequence[Mapping[str, Any]],
        *,
        page_ref: str,
    ) -> Optional[str]:
        if self.state_locator is None:
            return None
        try:
            state_ref = self.state_locator.locate(
                live_screenshot, candidates, page_ref=page_ref)
        except Exception:
            return None
        return state_ref if isinstance(state_ref, str) and state_ref else None

    @property
    def current_target(self) -> Optional[Dict[str, Any]]:
        if self.phase in {"complete", "failed"}:
            return None
        order = self.plan.get("execution_order") or []
        return dict(order[0]) if order else None

    @property
    def navigation_guidance(self) -> Optional[Dict[str, Any]]:
        if self.phase != "navigation":
            return None
        target = self.current_target
        legs = self.plan.get("legs") or []
        return {
            "target_node": target.get("node_id") if target else None,
            "route_nodes": list(legs[0].get("route_nodes") or []) if legs else [],
        }

    def check_arrival(self, live_screenshot: Any) -> bool:
        if self.phase != "navigation":
            return self.phase == "execution"
        target = self.current_target
        target_image = self.target_screenshots.get(target.get("node_id")) if target else None
        if target_image is None:
            self._fail("missing target-node screenshot")
            return False
        if self.arrival_judge.arrived(live_screenshot, target_image):
            self.phase = "execution"
            return True
        return False

    def check_goal(self, current_screenshot: Any, *, current_node: Optional[str] = None) -> bool:
        if self.phase != "execution":
            return False
        target = self.current_target
        if not target or not self.goal_judge.complete(
            target["name"], target.get("parameters") or {}, current_screenshot
        ):
            return False

        completed_key = (target["region_id"], target["name"])
        completed = next(
            item for item in self.remaining
            if (item["region_id"], item["name"]) == completed_key
        )
        self.completed.append(completed)
        self.remaining.remove(completed)
        if not self.remaining:
            self.phase = "complete"
            return True
        if current_node is None or current_node not in self.planner.graph:
            self._fail("current node is missing or unknown after function completion")
            return True
        try:
            remaining_keys = {_ref_key(item) for item in self.remaining}
            remaining_constraints = [
                item for item in self.order_constraints
                if item["before"] in remaining_keys and item["after"] in remaining_keys
            ]
            self.plan = self.planner.plan(
                self.remaining,
                start_node=current_node,
                order_constraints=remaining_constraints,
            )
        except FunctionPlanError as exc:
            self._fail(str(exc))
            return True
        self.phase = "navigation"
        return True

    def _fail(self, reason: str) -> None:
        self.phase = "failed"
        self.error = reason


__all__ = [
    "RegionGuidedCollector", "design_region_instruction", "validate_region_instruction",
    "build_region_model_agent", "FunctionCollectionCoordinator",
    "FunctionInstructionDesigner",
    "FunctionPlanError",
    "GoalCompletionJudge",
    "PageArrivalJudge",
    "ShortestFunctionPlanner",
    "validate_selected_capabilities",
]


# The live Region consumer shares the existing model transport and episode writer.
_REGION_GOAL = {"type": "object", "properties": {
    "region_ref": {"type": "string"}, "goal": {"type": "string"}},
    "required": ["region_ref", "goal"], "additionalProperties": False}
REGION_INSTRUCTION_SCHEMA = {"type": "object", "properties": {
    "instruction": {"type": "string"},
    "condition": {"anyOf": [_REGION_GOAL, {"type": "null"}]},
    **{key: {"type": "array", "items": _REGION_GOAL}
       for key in ("before", "if_true", "if_false", "after")}},
    "required": ["instruction", "before", "condition", "if_true", "if_false", "after"],
    "additionalProperties": False}


def validate_region_instruction(task, ledger):
    if not isinstance(task, Mapping) or not str(task.get("instruction") or "").strip():
        raise ValueError("Region task needs an instruction")
    goals = []
    for key in ("before", "if_true", "if_false", "after"):
        if not isinstance(task.get(key), list):
            raise ValueError(f"Region task {key} must be a list")
        goals.extend(task[key])
    if task.get("condition") is not None:
        goals.append(task["condition"])
    elif task["if_true"] or task["if_false"]:
        raise ValueError("Branch goals require a condition")
    if not goals:
        raise ValueError("Region task has no goals")
    for goal in goals:
        if (not isinstance(goal, Mapping) or goal.get("region_ref") not in ledger.regions
                or not str(goal.get("goal") or "").strip()):
            raise ValueError("Every goal needs a known Region ref and a nonempty goal")
    return dict(task)


def design_region_instruction(ledger, agent, request=""):
    from .region_function_research import region_function_inventory
    inventory = region_function_inventory(ledger)
    if not inventory:
        raise ValueError("No discovered Region functions")
    task = agent._call(
        role="region_instruction", response_schema=REGION_INSTRUCTION_SCHEMA, screenshots=[],
        system_prompt=("根据已发现功能设计一个有共同目的的用户任务。无需历史成功或完整点击配方。"
                       "只使用目录中的功能、参数依据和Region引用，不把推测写成已验证。"
                       "before是条件前的目标，condition是执行时要看图判断的问题和所在Region；"
                       "if_true/if_false互斥，after是共同后续。普通任务condition=null且分支为空。"
                       "每个goal写该区块要实现的结果与必要对象/参数，不写历史坐标。"
                       "不枚举导航目标不等于禁止导航；不要添加请求中没有的起始页面或导航限制。"
                       "instruction用自然用户目标表达，必要导航和输入实现细节由实时执行处理。"
                       "如要求3至5个子操作，按逻辑目标组织，不枚举导航点击；不生成无授权的危险任务。"),
        user_prompt=json.dumps({"request": request, "regions": inventory}, ensure_ascii=False),
    )
    return validate_region_instruction(task, ledger)


class RegionGuidedCollector:
    """Let the Agent execute goals on fresh screens; the graph supplies guidance."""

    def __init__(self, ledger, agent, env, scope, *, platform="desktop", max_turns=40, visual_guard=None):
        self.ledger, self.agent, self.env, self.scope = ledger, agent, env, scope
        self.platform, self.max_turns = platform, max_turns
        self.visual_guard = visual_guard

    def _guidance(self, visible, target):
        from ..explore.region_routes import region_relations
        if target in visible:
            return []
        relations = region_relations(self.ledger)
        graph = nx.DiGraph()
        for edge in relations:
            for revealed in edge["revealed_region_refs"]:
                graph.add_edge(edge["source_region_ref"], revealed)
        paths = []
        for region in visible:
            try:
                paths.append(nx.shortest_path(graph, region, target))
            except (nx.NodeNotFound, nx.NetworkXNoPath):
                pass
        if not paths:
            return [edge for edge in relations if target in edge["revealed_region_refs"]]
        path = min(paths, key=len)
        return [edge for source, dest in zip(path, path[1:]) for edge in relations
                if edge["source_region_ref"] == source and dest in edge["revealed_region_refs"]]

    def execute(self, instruction, initial_observation=None):
        from copy import deepcopy
        from ..explore.actions import action_dict, execute_action, validate_for_platform
        from ..explore.contracts import _parse_action
        from ..explore.prompts import RESPONSE_SCHEMA
        task = validate_region_instruction(instruction, self.ledger)
        schema = {"type": "object", "properties": {
            "app_scope": {"type": "string", "enum": ["target_app", "external_app", "uncertain"]},
            "visible_region_refs": {"type": "array", "items": {"type": "string"}},
            "region_visible": {"type": "boolean"}, "complete": {"type": "boolean"},
            "condition_value": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
            "previous_action_outcome": {"type": "string", "enum": ["none", "success", "no_effect", "uncertain"]},
            "reason": {"type": "string"}, "action": RESPONSE_SCHEMA["properties"]["action"]},
            "required": ["app_scope", "visible_region_refs", "region_visible", "complete",
                         "condition_value", "previous_action_outcome", "reason", "action"],
            "additionalProperties": False}
        if self.visual_guard is not None:
            schema["properties"].update({
                "visual_target_ref": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "action_intent": {"type": "string"},
                "previous_action_observation": {"type": "string"},
                "previous_action_matches_intent": {"anyOf": [{"type": "boolean"}, {"type": "null"}]}})
            schema["required"].extend(["visual_target_ref", "action_intent",
                                       "previous_action_observation", "previous_action_matches_intent"])
        grounding_feedback = None
        pending_schema = deepcopy(schema)
        pending_schema["properties"]["previous_action_outcome"]["enum"] = ["success", "no_effect", "uncertain"]
        schema["properties"]["previous_action_outcome"]["enum"] = ["none"]
        queue = [("goal", goal) for goal in task["before"]]
        if task["condition"] is not None:
            queue.append(("condition", task["condition"]))
        else:
            queue.extend(("goal", goal) for goal in task["after"])
        observation = initial_observation or self.env._get_obs()
        trajectory, completed, decisions, goal_frames = [], [], [], []
        visible, branch, errors, success = [], None, [], False
        calls = 0
        try:
            for _ in range(self.max_turns):
                if not queue:
                    break
                if self.scope.check() != "target":
                    errors.append("target app foreground unavailable")
                    break
                kind, goal = queue[0]
                frame = observation["screenshot"]
                context = {"instruction": task["instruction"], "current_goal": goal,
                           "condition_check": kind == "condition", "branch_taken": branch,
                           "completed_goals": [{"region_ref": x["region_ref"], "goal": x["goal"]}
                                               for x in completed],
                           "regions": [{"region_ref": r.region_id, "name": r.name}
                                       for r in self.ledger.regions.values()],
                           "region_memory": self.ledger.regions[goal["region_ref"]].memory,
                           "historical_guidance": self._guidance(visible, goal["region_ref"]),
                           "recent_actions": [{"action": x["action_spec"], "verification": x.get("verification")}
                                              for x in trajectory[-3:]]}
                if self.visual_guard is not None:
                    context["known_visual_controls"] = self.visual_guard.catalog()
                    context["grounding_feedback"] = grounding_feedback
                    context["previous_action_intent"] = trajectory[-1].get("action_intent") if trajectory else None
                images = [frame]
                pending_receipt = bool(trajectory and trajectory[-1].get("verification") is None)
                if pending_receipt:
                    images.insert(0, trajectory[-1]["observation_before"]["screenshot"])
                decision = self.agent._call(
                    role="region_collection", response_schema=pending_schema if pending_receipt else schema, screenshots=images,
                    system_prompt=("根据最新截图执行当前目标。图只提供功能区块与带上下文的历史路线；"
                                   "路径不是必执行脚本。目标区块已可操作时自行完成对象、参数和按钮操作，"
                                   "未知中间页面不阻止继续，不创建或猜测图State。历史返回落点不可跨上下文套用。"
                                   "有两张图时第一张是上一步before，最后一张为当前图；报告上一步真实结果。"
                                   "导航和恢复也是真实GUI动作，有上一步时不得填none；只有没有待回填动作时才填none。"
                                   "外部事件不当成动作效果。condition_check时只在看清条件后填true/false，"
                                   "不确定填null并继续观察，不通过切换被检查控件来判断条件。"
                                   "本轮只执行current_goal，instruction仅说明整体目的，不能自行提前或重复执行其他阶段。"
                                   "completed_goals是已确认完成的阶段目标，应保持其结果，不能因最近动作没有它们就重做或撤销。"
                                   "若current_goal是定位、展开或观察准备，达到其要求的可见状态即可complete；"
                                   "若是业务目标，须实现所写结果。当前目标完成立即complete=true、action=null，将控制交回框架。"
                                   "完成后来源区块可消失或变为结果区块，按真实结果确认complete，不为保持旧区块可见而回退。"
                                   "所有点击用当前图0至1000坐标；采集中的新控件owner_ref可为空。"
                                   "不能用未显示的功能、输入凭据或执行超出用户目标的危险动作。"
                                   "完成目标或条件时action=null；否则至多一个动作。"
                                   + ("已知目标visual_target_ref复制known_visual_controls中的ref，未登记目标填null；"
                                      "不能把目标换成坐标附近的其他控件来通过核对。已知目标action.target复制该ref的name，未知目标写实际控件和必要对象。"
                                      "action_intent写这一个动作期待的直接可见效果；无动作填空。"
                                      "grounding_feedback拒绝的提议未执行，不是上一动作，不要报告它的结果；"
                                      "根据最新截图重新定位，不盲重发。反馈box为像素，动作仍用0..1000。"
                                      "previous_action_observation只写实际观察，previous_action_matches_intent说明是否实现上一步意图。"
                                      "success仅指预期直接效果已发生；误碰别的开关不是success或no_effect，应填uncertain并描述副作用。"
                                      "无待结算动作时observation为空、matches_intent=null。"
                                      if self.visual_guard is not None else "")),
                    user_prompt=json.dumps(context, ensure_ascii=False))
                calls += 1
                if pending_receipt:
                    outcome = decision.get("previous_action_outcome", "uncertain")
                    trajectory[-1]["verification"] = {"outcome": outcome, "reason": decision.get("reason", "")}
                    if self.visual_guard is not None:
                        receipt = trajectory[-1]["verification"]
                        receipt.update(reported_outcome=outcome,
                                       observation=decision.get("previous_action_observation", ""),
                                       matches_intent=decision.get("previous_action_matches_intent"))
                        if outcome == "success" and (receipt["matches_intent"] is not True or not receipt["observation"].strip()):
                            receipt["outcome"] = "uncertain"
                    trajectory[-1]["committed"] = trajectory[-1]["verification"]["outcome"] == "success"
                    if outcome not in {"success", "no_effect", "uncertain"}:
                        errors.append("Missing explicit previous GUI action outcome")
                        break
                if decision.get("app_scope") != "target_app":
                    errors.append("Agent cannot confirm target app surface")
                    break
                visible = [ref for ref in decision.get("visible_region_refs", []) if ref in self.ledger.regions]
                value = decision.get("condition_value")
                if kind == "condition" and type(value) is bool and decision.get("region_visible"):
                    branch = value
                    goal_frames.append(frame)
                    decisions.append({"condition": goal, "value": value, "reason": decision.get("reason", ""),
                                      "observation": observation})
                    queue.pop(0)
                    queue[:0] = [("goal", x) for x in task["if_true" if value else "if_false"] + task["after"]]
                    continue
                if kind == "goal" and decision.get("complete") is True:
                    completed.append({**goal, "complete": True, "reason": decision.get("reason", ""),
                                      "observation": observation})
                    if trajectory and trajectory[-1].get("committed"):
                        before_confirmation = trajectory[-1]["observation_before"].get("screenshot")
                        if before_confirmation and before_confirmation not in goal_frames:
                            goal_frames.append(before_confirmation)
                    goal_frames.append(frame)
                    queue.pop(0)
                    continue
                action = _parse_action(decision.get("action"))
                if action is None:
                    observation = self.env._get_obs()
                    continue
                issue = validate_for_platform(action, platform=self.platform)
                if issue:
                    raise ValueError(issue)
                grounding = None
                if self.visual_guard is not None:
                    grounding = self.visual_guard.check(action, decision, frame, self.agent)
                    if not grounding["allowed"]:
                        grounding_feedback = grounding
                        observation = self.env._get_obs()
                        continue
                    grounding_feedback = None
                before = observation
                primitives = []
                trajectory.append({"kind": "region_goal", "app_id": self.scope.app_name,
                                   "ref_id": goal["region_ref"], "action_steps": 1, "committed": False,
                                   "observation_before": before, "observation_after": None,
                                   "grounding": {"primitive_actions": primitives, "visual_check": grounding},
                                   "action_intent": decision.get("action_intent"),
                                   "context_node_id": None, "arrived_node_id": None,
                                   "action_spec": action_dict(action), "verification": None,
                                   "graph_provenance": {"target_region_ref": goal["region_ref"],
                                                        "goal": goal["goal"], "branch_taken": branch}})
                observation = execute_action(self.env, action, screenshot=frame, platform=self.platform,
                                             executed_actions=primitives)
                trajectory[-1]["observation_after"] = observation
                if observation.get("action_error"):
                    errors.append(str(observation["action_error"]))
                    break
            verification = {}
            if not queue and not errors:
                verification = self.agent._call(
                    role="region_collection_final", screenshots=goal_frames + [observation["screenshot"]],
                    response_schema={"type": "object", "properties": {
                        "complete": {"type": "boolean"}, "reason": {"type": "string"}},
                        "required": ["complete", "reason"], "additionalProperties": False},
                    system_prompt="检查所选分支和共同目标是否有实际截图证据。图按条件和目标完成顺序排列，含最近成功动作的提交前帧和完成帧，最后一图是最新画面。提交前参数需结合动作后结果判断，历史完成不保证仍成立，核对后续是否撤销了目标；预期不是事实。",
                    user_prompt=json.dumps({"instruction": task["instruction"], "branch_taken": branch, "condition": task["condition"],
                                            "observed_goals": [{key: value for key, value in item.items() if key != "observation"}
                                                               for item in completed]}, ensure_ascii=False))
                calls += 1
                success = verification.get("complete") is True
        except Exception as exc:
            errors.append(str(exc))
            verification = {}
        for step in trajectory:
            step["action_steps"] = len(step["grounding"]["primitive_actions"])
        return {"executor": "RegionGuidedCollector",
                "instruction_id": task.get("instruction_id", "REGION"), "instruction": task["instruction"],
                "success": success, "final_status": "complete" if success else "partial",
                "grounding_checks": self.visual_guard.checks if self.visual_guard is not None else [],
                "trajectory": trajectory, "ref_results": completed, "branch_taken": branch,
                "branch_decisions": decisions, "final_verification": verification,
                "final_observation": observation,
                "total_action_steps": sum(x["action_steps"] for x in trajectory), "model_calls": calls + (self.visual_guard.model_calls if self.visual_guard is not None else 0), "errors": errors}


def build_region_model_agent(backend, model, output_root):
    from ..explore.agent import CodexExplorerAgent, OpenAIAPIExplorerAgent, QwenExplorerAgent
    if backend == "openai_api":
        from ..explore.api_config import load_explore_api_config, local_explore_api_config_path
        cfg = load_explore_api_config(local_explore_api_config_path())
        return OpenAIAPIExplorerAgent(base_url=cfg.base_url, api_key=cfg.api_key,
                                      model=model or cfg.model, reasoning_effort=cfg.reasoning_effort,
                                      timeout=cfg.timeout_seconds, output_root=output_root)
    if backend == "codex_cli":
        return CodexExplorerAgent(model=model or "gpt-5.6-luna", output_root=output_root)
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    chosen = model or "qwen3.7-plus"
    return QwenExplorerAgent(transport=GUIGenAgent(model="Qwen", model_version=chosen),
                             model=chosen, output_root=output_root)
