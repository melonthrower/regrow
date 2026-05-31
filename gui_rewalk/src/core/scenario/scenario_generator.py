"""
Scenario Generator: LLM generates graph-structured compositional tasks
based on the feature inventory and frontier predictions.

Follows DAC-Bench task taxonomy:
- Sequential: chain of atomic instructions (long-horizon)
- Conjunctive: multiple constraints that must all be satisfied (flexible order)
- Conditional: binary decision node with if/else branches
- Hierarchical: nested conditional branches (fallback/adaptive)

Action types (desktop adaptation of DAC-Bench):
  {CLICK, TYPE, SCROLL, HOTKEY, DRAG, NAVIGATE_BACK, COMPLETE, IMPOSSIBLE}
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from .feature_inventory import FeatureInventory

logger = logging.getLogger("desktopenv.scenario.generator")

# ── Action type definitions (desktop adaptation of DAC-Bench) ───────────

ACTION_TYPES = [
    "CLICK",           # Click a UI element
    "TYPE",            # Type text into an input field
    "SCROLL",          # Scroll a list or page
    "HOTKEY",          # Keyboard shortcut (Ctrl+C, Alt+F4, etc.)
    "DRAG",            # Drag a slider or element
    "NAVIGATE_BACK",   # Navigate to previous page (back button / Alt+Left)
    "COMPLETE",        # Task finished
    "IMPOSSIBLE",      # Task cannot be completed because target is absent
]

# ── Task structure types (from DAC-Bench) ───────────────────────────────

TASK_STRUCTURES = [
    "sequential",      # Chain of atomic instructions
    "conjunctive",     # Multiple constraints, flexible execution order
    "conditional",     # Binary decision node + if/else branches
    "hierarchical",    # Nested conditional branches
]

# ── Constraint types (from DAC-Bench) ───────────────────────────────────

CONSTRAINT_TYPES = [
    "boolean",         # Toggle on/off, checkbox checked/unchecked
    "threshold",       # Value >= or <= some limit
    "preference",      # User preference filter
    "temporal",        # Time-based condition
    "state",           # GUI state (enabled/disabled, visible/hidden)
]

# ── Prompt templates ────────────────────────────────────────────────────

SYS_SCENARIO_GENERATOR = """\
You are a scenario designer for Ubuntu desktop applications, following the
DAC-Bench compositional task framework.

Based on the [Feature Inventory], design {batch_size} graph-structured
compositional tasks. Each task has a high-level instruction and decomposed
low-level steps.

## Feature Inventory
{inventory_summary}

## Frontier Predictions
{frontier_summary}

## Already Generated (avoid duplication)
{existing_scenarios}

## Uncovered Pages
{uncovered_pages}

## Task Structure Types (must include a mix)

1. **Sequential**: A chain of atomic actions forming a long-horizon task.
   Example: "Open Sound settings, scroll to output device list, select
   headphones, then adjust volume to 75%."

2. **Conjunctive**: Multiple sub-goals that must all be completed, with
   flexible execution order.
   Example: "Configure the system for a presentation: set Do Not Disturb
   ON, set display scaling to 200%, and connect to the projector display."

3. **Conditional**: A task with a decision node and two branches (if/else)
   based on observable GUI state.
   Example: "Check if Bluetooth is enabled. If ON, search for nearby
   devices to pair headphones. If OFF, enable Bluetooth first, then pair."

4. **Hierarchical**: Nested conditional branches simulating fallback
   behavior.
   Example: "Try to connect to Wi-Fi 'Office-5G'. If not found, check if
   'Office-2.4G' is available. If neither is found, set up a wired
   connection instead."

## Design Rules

1. **Action types**: Use from {{CLICK, TYPE, SCROLL, HOTKEY, DRAG,
   NAVIGATE_BACK, COMPLETE, IMPOSSIBLE}}. Each normal task must use >= 2
   distinct executable action types.

2. **Two-level instructions**: Each task has:
   - `instruction`: high-level natural language goal (what the user wants)
   - `steps[].low_level_instruction`: step-level action description (what
     to do on current screen)

3. **Constraints on edges**: Decision nodes must specify a `constraint`
   with `constraint_type` (boolean / threshold / preference / state) and
   `observable_condition` (what to check on screen).

4. **Structure distribution**: Of {batch_size} tasks, include at least:
   - {min_conditional} conditional or hierarchical tasks
   - {min_cross_app} cross-application tasks

5. **Grounded**: Referenced navigation pages and app areas must exist in the
   inventory. For normal tasks, referenced target features must also exist.
   For impossible tasks only, the final requested object or option may be
   absent, but the task must still point to a real page where a user would
   naturally search for it.

6. **Feasibility**: 3-15 low-level actions per task. No login required.

7. **Conditional vs impossible**: Conditional tasks must branch on GUI or
   world state that could realistically be true or false in different runs.
   Do not encode missing-feature detection as an if/else condition. Impossible
   tasks should be phrased as normal user requests; do not tell the user-facing
   instruction to report impossible.

## Output Format (JSON array, no markdown fences)
[
  {{
    "scenario_id": "S001",
    "task_structure": "conditional",
    "instruction": "High-level user goal...",
    "apps_involved": ["setting"],
    "atomic_instructions": [
      {{
        "node_id": "A1",
        "instruction": "Check Bluetooth status"
      }},
      {{
        "node_id": "A2",
        "instruction": "Enable Bluetooth"
      }},
      {{
        "node_id": "A3",
        "instruction": "Pair with headphones"
      }}
    ],
    "edges": [
      {{
        "from": "START",
        "to": "A1",
        "constraint": null
      }},
      {{
        "from": "A1",
        "to": "A3",
        "constraint": {{
          "constraint_type": "boolean",
          "observable_condition": "Bluetooth toggle is ON",
          "branch": "true"
        }}
      }},
      {{
        "from": "A1",
        "to": "A2",
        "constraint": {{
          "constraint_type": "boolean",
          "observable_condition": "Bluetooth toggle is OFF",
          "branch": "false"
        }}
      }},
      {{
        "from": "A2",
        "to": "A3",
        "constraint": null
      }}
    ],
    "steps": [
      {{
        "step_number": 1,
        "node_id": "A1",
        "app_name": "setting",
        "low_level_instruction": "Click 'Bluetooth' in the Settings sidebar",
        "action_type": "CLICK",
        "target_page": "Bluetooth settings",
        "exploration_needed": false,
        "exploration_hint": ""
      }},
      {{
        "step_number": 2,
        "node_id": "A1",
        "app_name": "setting",
        "low_level_instruction": "Observe if the Bluetooth toggle is ON or OFF",
        "action_type": "CLICK",
        "target_page": "Bluetooth settings",
        "decision_point": true,
        "constraint": {{
          "constraint_type": "boolean",
          "observable_condition": "Bluetooth toggle is ON"
        }}
      }}
    ],
    "estimated_actions": 6,
    "covers_pages": ["Bluetooth"]
  }}
]
"""

SYS_TARGETED_SCENARIO = """\
Design {count} DAC-Bench-style tasks that naturally visit these uncovered pages.
Each normal task must use >= 2 action types from {{CLICK, TYPE, SCROLL,
HOTKEY, DRAG, NAVIGATE_BACK, COMPLETE}}.

Uncovered pages:
{page_descriptions}

Each task needs: scenario_id, task_structure (sequential/conjunctive/conditional/
hierarchical), instruction (high-level), atomic_instructions (node_id + instruction),
edges (with constraints for conditional/hierarchical), steps (step_number, node_id,
app_name, low_level_instruction, action_type, target_page), estimated_actions,
covers_pages. Output a JSON array (no markdown fences).
"""

SYS_CONDITION_EVALUATOR = """\
Observe the current screenshot and determine whether the following condition
is true or false:

Condition: "{condition}"

Judge based on visible UI elements (toggle states, list contents, text
presence, etc.).

Respond in JSON (no markdown fences):
{{"result": true, "reasoning": "your reasoning", "confidence": 0.85}}
"""


# ── Data structures ─────────────────────────────────────────────────────

@dataclass
class Constraint:
    """A constraint on an edge (decision condition)."""
    constraint_type: str = ""      # boolean / threshold / preference / state
    observable_condition: str = ""  # what to check on screen
    branch: str = ""               # "true" / "false" / ""


@dataclass
class AtomicInstruction:
    """A node in the task graph."""
    node_id: str = ""
    instruction: str = ""
    canonical_task: str = ""
    affordance_type: str = ""
    control_label: str = ""
    current_value: str = ""
    function_scope: str = ""


@dataclass
class Edge:
    """An edge in the task graph."""
    from_node: str = ""
    to_node: str = ""
    constraint: Optional[Constraint] = None


@dataclass
class ScenarioStep:
    """One low-level step in a scenario."""
    step_number: int = 0
    node_id: str = ""              # which atomic instruction this belongs to
    app_name: str = ""
    low_level_instruction: str = ""
    action_type: str = "CLICK"     # single action type per step (DAC-Bench style)
    target_page: str = ""
    decision_point: bool = False
    constraint: Optional[Constraint] = None
    exploration_needed: bool = False
    exploration_hint: str = ""
    graph_node_id: str = ""        # actual graph state node id (for screenshot)
    element_id: str = ""           # UI element id (for coordinate lookup)
    element_name: str = ""         # UI element name
    canonical_task: str = ""
    affordance_type: str = ""
    control_label: str = ""
    current_value: str = ""
    candidate_values: List[str] = field(default_factory=list)
    function_scope: str = ""


@dataclass
class Scenario:
    """A graph-structured compositional task (DAC-Bench style)."""
    scenario_id: str = ""
    task_structure: str = "sequential"  # sequential/conjunctive/conditional/hierarchical
    instruction: str = ""               # high-level instruction
    atomic_instructions: List[AtomicInstruction] = field(default_factory=list)
    edges: List[Edge] = field(default_factory=list)
    steps: List[ScenarioStep] = field(default_factory=list)
    apps_involved: List[str] = field(default_factory=list)
    estimated_actions: int = 0
    covers_pages: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)


# ── Main class ──────────────────────────────────────────────────────────

class ScenarioGenerator:
    """Generates DAC-Bench-style compositional tasks from feature inventory."""

    def __init__(
        self,
        agent,
        inventory: FeatureInventory,
        frontier_summary: str = "",
    ):
        self.agent = agent
        self.inventory = inventory
        self.frontier_summary = frontier_summary
        self._scenarios: List[Scenario] = []
        self._covered_pages: Set[str] = set()

    def generate_scenarios(
        self,
        num_scenarios: int = 20,
        batch_size: int = 5,
        min_conditional: int = 6,
        min_cross_app: int = 6,
    ) -> List[Scenario]:
        """Generate scenarios in batches, ensuring page coverage."""
        total_generated = 0
        max_rounds = (num_scenarios // batch_size) + 3

        for round_idx in range(max_rounds):
            if total_generated >= num_scenarios:
                break

            remaining = num_scenarios - total_generated
            current_batch = min(batch_size, remaining)

            cond_remaining = max(0, min_conditional - self._count_conditional())
            cross_remaining = max(0, min_cross_app - self._count_cross_app())

            scenarios = self._generate_batch(
                batch_size=current_batch,
                min_conditional=cond_remaining,
                min_cross_app=cross_remaining,
            )
            self._scenarios.extend(scenarios)
            total_generated += len(scenarios)

            for sc in scenarios:
                for cp in sc.covers_pages:
                    self._covered_pages.add(cp)
                    if "/" in cp:
                        self._covered_pages.add(cp.rsplit("/", 1)[-1])

            logger.info("Round %d: generated %d scenarios (total %d), "
                        "covered pages: %d",
                        round_idx + 1, len(scenarios), total_generated,
                        len(self._covered_pages))

        # Targeted generation for uncovered pages
        uncovered = self._get_uncovered_page_names()
        if uncovered:
            logger.info("Generating targeted scenarios for %d uncovered pages",
                        len(uncovered))
            targeted = self._generate_targeted(uncovered)
            self._scenarios.extend(targeted)
            for sc in targeted:
                self._covered_pages.update(sc.covers_pages)

        logger.info("Total scenarios: %d, covered pages: %d",
                     len(self._scenarios), len(self._covered_pages))
        return self._scenarios

    def _generate_batch(
        self,
        batch_size: int,
        min_conditional: int,
        min_cross_app: int,
    ) -> List[Scenario]:
        """Generate one batch of scenarios via LLM."""
        inventory_summary = self.inventory.get_prompt_summary(max_tokens=4000)
        uncovered = self._get_uncovered_page_names()

        existing_summaries = []
        for sc in self._scenarios[-10:]:
            existing_summaries.append(
                f"- {sc.scenario_id} [{sc.task_structure}]: {sc.instruction[:80]}")
        existing_str = "\n".join(existing_summaries) if existing_summaries else "None yet"
        uncovered_str = ", ".join(uncovered[:20]) if uncovered else "All covered"

        prompt = SYS_SCENARIO_GENERATOR.format(
            batch_size=batch_size,
            inventory_summary=inventory_summary,
            frontier_summary=self.frontier_summary or "No frontier predictions available",
            existing_scenarios=existing_str,
            uncovered_pages=uncovered_str,
            min_conditional=min_conditional,
            min_cross_app=min_cross_app,
        )

        response, *_ = self.agent.predict_mm(prompt, [])
        if not response or response.startswith("Error"):
            logger.warning("LLM call failed: %s", response)
            return []

        parsed = self._parse_json_array(response)
        if not parsed:
            logger.warning("Failed to parse scenarios. First 300 chars: %s",
                           response[:300])
            return []

        return [self._parse_scenario(item) for item in parsed]

    def _generate_targeted(
        self, uncovered_pages: List[str],
    ) -> List[Scenario]:
        """Generate targeted scenarios for uncovered pages in batches."""
        targeted: List[Scenario] = []
        batch_size = 5
        pages_to_cover = uncovered_pages[:15]

        for i in range(0, len(pages_to_cover), batch_size):
            batch = pages_to_cover[i:i + batch_size]
            page_descriptions = []
            for page_info in batch:
                app_name, state_id, page_name = self._find_page_info(page_info)
                if not app_name:
                    continue
                app = self.inventory.apps.get(app_name)
                if not app or state_id not in app.pages:
                    continue
                pf = app.pages[state_id]
                page_descriptions.append(
                    f"- {page_name} ({app_name}): "
                    f"features=[{', '.join(pf.element_names[:5])}], "
                    f"tasks=[{'; '.join(pf.possible_tasks[:2]) or 'N/A'}], "
                    f"affordances=[{'; '.join(pf.task_affordances[:3]) or 'N/A'}]"
                )

            if not page_descriptions:
                continue

            prompt = SYS_TARGETED_SCENARIO.format(
                count=len(page_descriptions),
                page_descriptions="\n".join(page_descriptions),
            )

            response, *_ = self.agent.predict_mm(prompt, [])
            if not response or response.startswith("Error"):
                continue

            parsed = self._parse_json_array(response)
            if not parsed:
                try:
                    obj = json.loads(response.strip())
                    if isinstance(obj, dict):
                        parsed = [obj]
                except (json.JSONDecodeError, ValueError):
                    continue

            if parsed:
                for item in parsed:
                    sc = self._parse_scenario(item)
                    if sc.steps:
                        targeted.append(sc)

        return targeted

    # ── Parsing helpers ─────────────────────────────────────────────────

    @staticmethod
    def _parse_constraint(data) -> Optional[Constraint]:
        """Parse a constraint dict."""
        if not data or not isinstance(data, dict):
            return None
        return Constraint(
            constraint_type=data.get("constraint_type", ""),
            observable_condition=data.get("observable_condition", ""),
            branch=data.get("branch", ""),
        )

    @classmethod
    def _parse_scenario(cls, data: Dict) -> Scenario:
        """Parse a scenario dict from LLM output."""
        # Parse atomic instructions
        atoms = []
        for a in data.get("atomic_instructions", []):
            atoms.append(AtomicInstruction(
                node_id=a.get("node_id", ""),
                instruction=a.get("instruction", ""),
                canonical_task=a.get("canonical_task", ""),
                affordance_type=a.get("affordance_type", ""),
                control_label=a.get("control_label", ""),
                current_value=a.get("current_value", ""),
                function_scope=a.get("function_scope", ""),
            ))

        # Parse edges
        edges = []
        for e in data.get("edges", []):
            edges.append(Edge(
                from_node=e.get("from", e.get("from_node", "")),
                to_node=e.get("to", e.get("to_node", "")),
                constraint=cls._parse_constraint(e.get("constraint")),
            ))

        # Parse steps
        steps = []
        for s in data.get("steps", []):
            # Handle action_type as string or list
            action_type = s.get("action_type", "CLICK")
            if isinstance(action_type, list):
                action_type = action_type[0] if action_type else "CLICK"
            # Also handle old format "expected_action_types"
            if not action_type or action_type == "CLICK":
                old_types = s.get("expected_action_types", [])
                if old_types:
                    action_type = old_types[0]
            # Normalize non-standard action types
            action_type = action_type.upper()
            if action_type not in ("CLICK", "TYPE", "SCROLL", "HOTKEY",
                                   "DRAG", "NAVIGATE_BACK", "COMPLETE",
                                   "IMPOSSIBLE"):
                action_type = "CLICK"

            steps.append(ScenarioStep(
                step_number=s.get("step_number", 0),
                node_id=s.get("node_id", ""),
                app_name=s.get("app_name", ""),
                low_level_instruction=s.get("low_level_instruction",
                                            s.get("description", "")),
                action_type=action_type,
                target_page=s.get("target_page", ""),
                decision_point=s.get("decision_point", False),
                constraint=cls._parse_constraint(s.get("constraint")),
                exploration_needed=s.get("exploration_needed", False),
                exploration_hint=s.get("exploration_hint", ""),
                graph_node_id=s.get("graph_node_id", ""),
                element_id=s.get("element_id", ""),
                element_name=s.get("element_name", ""),
                canonical_task=s.get("canonical_task", ""),
                affordance_type=s.get("affordance_type", ""),
                control_label=s.get("control_label", ""),
                current_value=s.get("current_value", ""),
                function_scope=s.get("function_scope", ""),
            ))

        return Scenario(
            scenario_id=data.get("scenario_id", "S???"),
            task_structure=data.get("task_structure", "sequential"),
            instruction=data.get("instruction", ""),
            atomic_instructions=atoms,
            edges=edges,
            steps=steps,
            apps_involved=data.get("apps_involved", []),
            estimated_actions=data.get("estimated_actions", 0),
            covers_pages=data.get("covers_pages", []),
            metadata=data.get("metadata", {}) if isinstance(data.get("metadata", {}), dict) else {},
        )

    @staticmethod
    def _parse_json_array(response: str) -> Optional[List[Dict]]:
        """Extract a JSON array from LLM output, with truncation recovery."""
        text = response.strip()

        # Direct parse
        try:
            result = json.loads(text)
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            pass

        # Try extracting from markdown code block
        match = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass

        # Try finding bare array
        match = re.search(r"\[[\s\S]*\]", text)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass

        # Truncation recovery: find last complete top-level object
        if text.startswith("["):
            depth = 0
            in_string = False
            escape_next = False
            top_level_ends = []

            for i, ch in enumerate(text):
                if escape_next:
                    escape_next = False
                    continue
                if ch == '\\' and in_string:
                    escape_next = True
                    continue
                if ch == '"' and not escape_next:
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if ch in '[{':
                    depth += 1
                elif ch in ']}':
                    depth -= 1
                    if depth == 1 and ch == '}':
                        top_level_ends.append(i)

            for end_pos in reversed(top_level_ends):
                candidate = text[:end_pos + 1] + "\n]"
                try:
                    result = json.loads(candidate)
                    if isinstance(result, list) and result:
                        logger.info(
                            "Recovered %d scenarios from truncated JSON "
                            "(used %d of %d chars)",
                            len(result), end_pos + 1, len(text))
                        return result
                except json.JSONDecodeError:
                    continue

        return None

    # ── Coverage tracking ───────────────────────────────────────────────

    def _get_uncovered_page_names(self) -> List[str]:
        uncovered = []
        for app_name, app in self.inventory.apps.items():
            for sid, pf in app.pages.items():
                full_key = f"{app_name}/{sid}/{pf.page_name}"
                if (pf.page_name not in self._covered_pages
                        and full_key not in self._covered_pages
                        and sid not in self._covered_pages):
                    uncovered.append(full_key)
        return uncovered

    def _find_page_info(self, page_str: str):
        parts = page_str.split("/", 2)
        if len(parts) >= 3:
            return parts[0], parts[1], parts[2]
        return None, None, None

    def _count_conditional(self) -> int:
        return sum(1 for sc in self._scenarios
                   if sc.task_structure in ("conditional", "hierarchical"))

    def _count_cross_app(self) -> int:
        return sum(1 for sc in self._scenarios
                   if len(sc.apps_involved) >= 2)

    # ── Querying ────────────────────────────────────────────────────────

    @property
    def scenarios(self) -> List[Scenario]:
        return self._scenarios

    @property
    def covered_pages(self) -> Set[str]:
        return self._covered_pages

    def to_json(self) -> List[Dict]:
        """Serialize all scenarios to JSON-serializable dicts."""
        result = []
        for sc in self._scenarios:
            atoms_data = [{"node_id": a.node_id, "instruction": a.instruction}
                          for a in sc.atomic_instructions]

            edges_data = []
            for e in sc.edges:
                ed = {"from": e.from_node, "to": e.to_node}
                if e.constraint:
                    ed["constraint"] = {
                        "constraint_type": e.constraint.constraint_type,
                        "observable_condition": e.constraint.observable_condition,
                        "branch": e.constraint.branch,
                    }
                else:
                    ed["constraint"] = None
                edges_data.append(ed)

            steps_data = []
            for s in sc.steps:
                sd = {
                    "step_number": s.step_number,
                    "node_id": s.node_id,
                    "app_name": s.app_name,
                    "low_level_instruction": s.low_level_instruction,
                    "action_type": s.action_type,
                    "target_page": s.target_page,
                }
                if s.decision_point:
                    sd["decision_point"] = True
                    if s.constraint:
                        sd["constraint"] = {
                            "constraint_type": s.constraint.constraint_type,
                            "observable_condition": s.constraint.observable_condition,
                        }
                if s.exploration_needed:
                    sd["exploration_needed"] = True
                    sd["exploration_hint"] = s.exploration_hint
                steps_data.append(sd)

            result.append({
                "scenario_id": sc.scenario_id,
                "task_structure": sc.task_structure,
                "instruction": sc.instruction,
                "atomic_instructions": atoms_data,
                "edges": edges_data,
                "steps": steps_data,
                "apps_involved": sc.apps_involved,
                "estimated_actions": sc.estimated_actions,
                "covers_pages": sc.covers_pages,
                "metadata": sc.metadata,
            })
        return result
