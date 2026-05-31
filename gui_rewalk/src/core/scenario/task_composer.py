"""
Task Composer: combine subtask chains with branch conditions to produce
complex DAC-Bench-compatible Scenario objects.

Step 4 of the bottom-up task generation pipeline.

Composes two kinds of tasks:
  - **conditional**: a branch point picks one of two subtask chains
  - **sequential**: a single multi-action chain executed in order
  - **impossible**: navigate to a real feature area, then ask for an absent
    target so the executor can stop with an IMPOSSIBLE action
"""

from __future__ import annotations

import logging
import random
from typing import Any, Dict, List, Optional, Set

from .branch_node_finder import BranchPoint
from .subtask_chain_builder import SubtaskChain
from .scenario_generator import (
    Scenario, ScenarioStep, Constraint, AtomicInstruction, Edge,
)

logger = logging.getLogger("desktopenv.scenario.composer")


class TaskComposer:
    """Composes complex tasks from subtask chains and branch conditions."""

    def __init__(
        self,
        chains: List[SubtaskChain],
        branches: List[BranchPoint],
        agent=None,                     # optional LLM for instruction polish
        app_name: str = "setting",
        graph_context: Any = None,
    ):
        self.chains = chains
        self.branches = branches
        self.agent = agent
        self.app_name = app_name
        self.graph_context = graph_context
        self._counter = 0

    # ── public API ────────────────────────────────────────────────────

    def compose(
        self,
        num_tasks: int = 20,
        min_conditional: int = 6,
        num_impossible: int = 0,
        num_backtrack: int = 0,
        num_scroll: int = 0,
    ) -> List[Scenario]:
        scenarios: List[Scenario] = []

        # 1. Recovery/backtracking tasks from graph sibling branches
        if num_backtrack > 0:
            backtrack = self._compose_backtrack(num_backtrack)
            scenarios.extend(backtrack)
            logger.info("Backtracking tasks: %d", len(backtrack))

        # 2. Viewport-boundary scroll tasks from offscreen a11y targets
        if num_scroll > 0:
            scroll = self._compose_scroll(num_scroll)
            scenarios.extend(scroll)
            logger.info("Scroll-boundary tasks: %d", len(scroll))

        # 3. Conditional tasks
        normal_budget = max(
            0,
            num_tasks
            - max(0, num_impossible)
            - len(scenarios),
        )
        cond_target = min(min_conditional, normal_budget)
        conditional = self._compose_conditional(cond_target)
        scenarios.extend(conditional)
        logger.info("Conditional tasks: %d", len(conditional))

        # 4. Sequential tasks (fill the normal-task rest)
        remaining = max(0, num_tasks - max(0, num_impossible) - len(scenarios))
        if remaining > 0:
            sequential = self._compose_sequential(remaining)
            scenarios.extend(sequential)
            logger.info("Sequential tasks: %d", len(sequential))

        # 5. Impossible tasks: normal-looking request with an absent target.
        if num_impossible > 0:
            impossible = self._compose_impossible(num_impossible)
            scenarios.extend(impossible)
            logger.info("Impossible tasks: %d", len(impossible))

        # 6. LLM rewrite instructions to natural language
        if self.agent:
            scenarios = self._rewrite_instructions(scenarios)
            # 6b. Pin a concrete value for free-text TYPE steps so rollout is
            #     reproducible (discrete controls are clicked, so unaffected).
            scenarios = self._fill_freetext_values(scenarios)

        logger.info("Total composed: %d scenarios", len(scenarios))
        return scenarios

    @staticmethod
    def _step_instruction(step) -> str:
        text = getattr(step, "surface_instruction", "") or getattr(step, "canonical_task", "") or getattr(step, "description", "")
        return text or ""

    # ── conditional composition ──────────────────────────────────────

    def _compose_backtrack(self, count: int) -> List[Scenario]:
        results: List[Scenario] = []
        cases = getattr(self.graph_context, "backtrack_cases", []) or []
        used: Set[tuple] = set()
        for case in cases:
            if len(results) >= count:
                break
            key = (case.source_node, case.wrong_node, case.target_node)
            if key in used:
                continue
            sc = self._build_backtrack(case)
            if sc:
                results.append(sc)
                used.add(key)
        return results

    def _build_backtrack(self, case) -> Optional[Scenario]:
        self._counter += 1
        sid = f"TASK-{self._counter:03d}"
        source_page = case.source_page or "the current page"
        wrong_label = case.wrong_label
        target_label = case.target_label
        wrong_page = case.wrong_page or "the wrong page"
        target_page = case.target_page or target_label
        instruction = (
            f"Find the settings area for {target_label}. "
            f"If you first open {wrong_label} and it does not contain the "
            f"needed controls, go back and choose {target_label} instead."
        )
        atoms = [
            AtomicInstruction(
                node_id="A1", instruction=f"Open {wrong_label} from {source_page}",
                canonical_task=f"Probe distractor branch {wrong_label}",
                affordance_type="backtrack_wrong_branch",
                control_label=wrong_label,
                function_scope="graph-backtrack-probe"),
            AtomicInstruction(
                node_id="A2", instruction=f"Observe that {wrong_page} is not the target page",
                canonical_task="Detect wrong branch",
                affordance_type="negative_evidence",
                control_label=target_label,
                function_scope="graph-negative-evidence"),
            AtomicInstruction(
                node_id="A3", instruction=f"Recover to {source_page}",
                canonical_task="Backtrack to previous decision point",
                affordance_type="recovery_action",
                control_label=case.recovery_action.label,
                function_scope="graph-recovery"),
            AtomicInstruction(
                node_id="A4", instruction=f"Open {target_label}",
                canonical_task=f"Choose target branch {target_label}",
                affordance_type="backtrack_target_branch",
                control_label=target_label,
                function_scope="graph-target-branch"),
        ]
        steps = [
            ScenarioStep(
                step_number=1, node_id="A1", app_name=self.app_name,
                low_level_instruction=f"Open {wrong_label}.",
                action_type="CLICK", target_page=source_page,
                graph_node_id=case.source_node,
                element_id=case.wrong_element_id,
                element_name=wrong_label,
                canonical_task=f"Probe distractor branch {wrong_label}",
                affordance_type="backtrack_wrong_branch",
                control_label=wrong_label,
                function_scope="graph-backtrack-probe"),
            ScenarioStep(
                step_number=2, node_id="A2", app_name=self.app_name,
                low_level_instruction=(
                    f"Check whether this page contains controls for "
                    f"{target_label}; if not, prepare to go back."),
                action_type="CLICK", target_page=wrong_page,
                graph_node_id=case.wrong_node,
                canonical_task="Detect wrong branch",
                affordance_type="negative_evidence",
                control_label=target_label,
                function_scope="graph-negative-evidence"),
            ScenarioStep(
                step_number=3, node_id="A3", app_name=self.app_name,
                low_level_instruction=f"Go back from {wrong_page} to {source_page}.",
                action_type="NAVIGATE_BACK", target_page=source_page,
                graph_node_id=case.wrong_node,
                canonical_task="Backtrack to previous decision point",
                affordance_type="recovery_action",
                control_label=case.recovery_action.label,
                function_scope="graph-recovery"),
            ScenarioStep(
                step_number=4, node_id="A4", app_name=self.app_name,
                low_level_instruction=f"Open {target_label}.",
                action_type="CLICK", target_page=source_page,
                graph_node_id=case.source_node,
                element_id=case.target_element_id,
                element_name=target_label,
                canonical_task=f"Choose target branch {target_label}",
                affordance_type="backtrack_target_branch",
                control_label=target_label,
                function_scope="graph-target-branch"),
        ]
        return Scenario(
            scenario_id=sid,
            task_structure="backtracking",
            instruction=instruction,
            atomic_instructions=atoms,
            edges=[
                Edge(from_node="START", to_node="A1"),
                Edge(from_node="A1", to_node="A2"),
                Edge(from_node="A2", to_node="A3"),
                Edge(from_node="A3", to_node="A4"),
            ],
            steps=steps,
            apps_involved=[self.app_name],
            estimated_actions=len(steps),
            covers_pages=list({source_page, wrong_page, target_page}),
            metadata={
                "task_family": "recoverable_backtracking",
                "source_node": case.source_node,
                "wrong_node": case.wrong_node,
                "target_node": case.target_node,
                "metrics": dict(case.metrics),
                "reason": case.reason,
            },
        )

    def _compose_scroll(self, count: int) -> List[Scenario]:
        results: List[Scenario] = []
        targets = getattr(self.graph_context, "offscreen_targets", []) or []
        used: Set[tuple] = set()
        for target in targets:
            if len(results) >= count:
                break
            key = (target.node_id, target.element_id)
            if key in used:
                continue
            sc = self._build_scroll(target)
            if sc:
                results.append(sc)
                used.add(key)
        return results

    def _build_scroll(self, target) -> Optional[Scenario]:
        if not target.element_id:
            return None
        self._counter += 1
        sid = f"TASK-{self._counter:03d}"
        page = target.page_name or "the current page"
        label = target.label
        direction = target.scroll_direction or "down"
        instruction = (
            f"On {page}, find the offscreen control {label}. "
            f"Scroll {direction} until it is visible, then activate it."
        )
        return Scenario(
            scenario_id=sid,
            task_structure="viewport_boundary",
            instruction=instruction,
            atomic_instructions=[
                AtomicInstruction(
                    node_id="A1",
                    instruction=f"Scroll {direction} to reveal {label}",
                    canonical_task=f"Materialize offscreen target {label}",
                    affordance_type="offscreen_materialization",
                    control_label=label,
                    function_scope="graph-offscreen-target"),
                AtomicInstruction(
                    node_id="A2",
                    instruction=f"Activate {label}",
                    canonical_task=f"Click visible target {label}",
                    affordance_type="offscreen_target_click",
                    control_label=label,
                    function_scope="graph-offscreen-target"),
            ],
            edges=[
                Edge(from_node="START", to_node="A1"),
                Edge(from_node="A1", to_node="A2"),
            ],
            steps=[
                ScenarioStep(
                    step_number=1, node_id="A1", app_name=self.app_name,
                    low_level_instruction=(
                        f"Scroll {direction} on {page} until {label} becomes visible."),
                    action_type="SCROLL", target_page=page,
                    graph_node_id=target.node_id,
                    canonical_task=f"Materialize offscreen target {label}",
                    affordance_type="offscreen_materialization",
                    control_label=label,
                    function_scope="graph-offscreen-target",
                    exploration_hint=label),
                ScenarioStep(
                    step_number=2, node_id="A2", app_name=self.app_name,
                    low_level_instruction=f"Click {label}.",
                    action_type="CLICK", target_page=page,
                    graph_node_id=target.node_id,
                    element_id=target.element_id,
                    element_name=label,
                    canonical_task=f"Click visible target {label}",
                    affordance_type="offscreen_target_click",
                    control_label=label,
                    function_scope="graph-offscreen-target"),
            ],
            apps_involved=[self.app_name],
            estimated_actions=2,
            covers_pages=[page],
            metadata={
                "task_family": "offscreen_scroll",
                "source_node": target.node_id,
                "target_element_id": target.element_id,
                "scroll_direction": direction,
                "distance_px": target.distance_px,
                "target_bbox": dict(target.bbox),
            },
        )

    def _compose_conditional(self, count: int) -> List[Scenario]:
        results: List[Scenario] = []
        used_branches: set = set()

        for branch in self.branches:
            if len(results) >= count:
                break
            bkey = (branch.node_id, branch.observable_element)
            if bkey in used_branches:
                continue

            nearby = self._chains_near(branch.node_id)
            pair = self._select_diverse_pair(nearby)
            if not pair:
                continue

            true_chain, false_chain = pair
            sc = self._build_conditional(branch, true_chain, false_chain)
            if sc:
                results.append(sc)
                used_branches.add(bkey)
        return results

    # ── sequential composition ───────────────────────────────────────

    def _compose_sequential(self, count: int) -> List[Scenario]:
        results: List[Scenario] = []
        used: set = set()
        covered_pages: set = set()  # track pages already covered

        # prefer chains with diverse action types, then longer
        ranked = sorted(self.chains,
                        key=lambda c: (len(c.action_types), len(c.steps)),
                        reverse=True)

        for chain in ranked:
            if len(results) >= count:
                break
            if chain.chain_id in used or len(chain.steps) < 2:
                continue

            # Penalise chains whose pages overlap heavily with already-selected
            chain_pages = {s.page_name for s in chain.steps}
            if covered_pages:
                overlap = len(chain_pages & covered_pages) / max(len(chain_pages), 1)
                if overlap > 0.5 and len(results) >= 2:
                    continue  # skip chains too similar to existing selections

            sc = self._build_sequential(chain)
            if sc:
                results.append(sc)
                used.add(chain.chain_id)
                covered_pages.update(chain_pages)

        # If we still haven't filled the quota, relax the overlap constraint
        if len(results) < count:
            for chain in ranked:
                if len(results) >= count:
                    break
                if chain.chain_id in used or len(chain.steps) < 2:
                    continue
                sc = self._build_sequential(chain)
                if sc:
                    results.append(sc)
                    used.add(chain.chain_id)

        return results

    # impossible composition

    def _compose_impossible(self, count: int) -> List[Scenario]:
        results: List[Scenario] = []
        templates = self._impossible_templates()
        if not templates:
            return results

        used_pages: Set[str] = set()
        for template in templates:
            if len(results) >= count:
                break
            chain = self._best_chain_for_page(template["page"])
            if not chain:
                continue
            page_key = template["page"].lower()
            if page_key in used_pages and len(templates) > count:
                continue
            sc = self._build_impossible(chain, template)
            if sc:
                results.append(sc)
                used_pages.add(page_key)
        return results

    # ── scenario builders ────────────────────────────────────────────

    def _build_conditional(
        self,
        branch: BranchPoint,
        true_chain: SubtaskChain,
        false_chain: SubtaskChain,
    ) -> Optional[Scenario]:
        self._counter += 1
        sid = f"TASK-{self._counter:03d}"

        # ── high-level instruction ──
        instruction = self._make_instruction(branch, true_chain, false_chain)

        # ── atomic instructions ──
        atoms: List[AtomicInstruction] = []
        aid = 0

        # check condition
        aid += 1
        check_id = f"A{aid}"
        atoms.append(AtomicInstruction(
            node_id=check_id,
            instruction=f"Check: {branch.condition}",
        ))

        # true branch atoms
        true_ids: List[str] = []
        for step in true_chain.steps:
            aid += 1
            step_text = self._step_instruction(step)
            atoms.append(AtomicInstruction(
                node_id=f"A{aid}",
                instruction=step_text,
                canonical_task=getattr(step, "canonical_task", "") or step_text,
                affordance_type=getattr(step, "affordance_type", ""),
                control_label=getattr(step, "control_label", ""),
                current_value=getattr(step, "current_value", ""),
                function_scope=getattr(step, "function_scope", ""),
            ))
            true_ids.append(f"A{aid}")

        # false branch atoms
        false_ids: List[str] = []
        for step in false_chain.steps:
            aid += 1
            step_text = self._step_instruction(step)
            atoms.append(AtomicInstruction(
                node_id=f"A{aid}",
                instruction=step_text,
                canonical_task=getattr(step, "canonical_task", "") or step_text,
                affordance_type=getattr(step, "affordance_type", ""),
                control_label=getattr(step, "control_label", ""),
                current_value=getattr(step, "current_value", ""),
                function_scope=getattr(step, "function_scope", ""),
            ))
            false_ids.append(f"A{aid}")

        # ── edges ──
        edges: List[Edge] = [Edge(from_node="START", to_node=check_id)]

        if true_ids:
            edges.append(Edge(
                from_node=check_id, to_node=true_ids[0],
                constraint=Constraint(
                    constraint_type=branch.condition_type,
                    observable_condition=(
                        f"{branch.observable_element} is "
                        f"{branch.possible_values[0]}"),
                    branch="true",
                ),
            ))
            for i in range(len(true_ids) - 1):
                edges.append(Edge(from_node=true_ids[i],
                                  to_node=true_ids[i + 1]))

        if false_ids:
            edges.append(Edge(
                from_node=check_id, to_node=false_ids[0],
                constraint=Constraint(
                    constraint_type=branch.condition_type,
                    observable_condition=(
                        f"{branch.observable_element} is "
                        f"{branch.possible_values[1]}"),
                    branch="false",
                ),
            ))
            for i in range(len(false_ids) - 1):
                edges.append(Edge(from_node=false_ids[i],
                                  to_node=false_ids[i + 1]))

        # ── linear step list (for executor) ──
        steps: List[ScenarioStep] = []
        sn = 0

        # decision step
        sn += 1
        steps.append(ScenarioStep(
            step_number=sn, node_id=check_id, app_name=self.app_name,
            low_level_instruction=f"Observe: {branch.condition}",
            action_type="CLICK", target_page=branch.page_name,
            decision_point=True,
            constraint=Constraint(
                constraint_type=branch.condition_type,
                observable_condition=branch.condition),
            graph_node_id=branch.node_id,
        ))

        # true branch steps
        for i, atom_step in enumerate(true_chain.steps):
            sn += 1
            step_text = self._step_instruction(atom_step)
            steps.append(ScenarioStep(
                step_number=sn,
                node_id=true_ids[i] if i < len(true_ids) else check_id,
                app_name=self.app_name,
                low_level_instruction=(
                    f"[If {branch.possible_values[0]}] "
                    f"{step_text}"),
                action_type=atom_step.action_type,
                target_page=atom_step.page_name,
                graph_node_id=atom_step.node_id,
                element_id=atom_step.element_id,
                element_name=atom_step.element_name,
                canonical_task=getattr(atom_step, "canonical_task", "") or step_text,
                affordance_type=getattr(atom_step, "affordance_type", ""),
                control_label=getattr(atom_step, "control_label", ""),
                current_value=getattr(atom_step, "current_value", ""),
                candidate_values=getattr(atom_step, "candidate_values", []),
                function_scope=getattr(atom_step, "function_scope", ""),
                exploration_needed=not getattr(atom_step, "executable", True),
                exploration_hint=step_text if not getattr(atom_step, "executable", True) else "",
            ))

        # false branch steps
        for i, atom_step in enumerate(false_chain.steps):
            sn += 1
            step_text = self._step_instruction(atom_step)
            steps.append(ScenarioStep(
                step_number=sn,
                node_id=false_ids[i] if i < len(false_ids) else check_id,
                app_name=self.app_name,
                low_level_instruction=(
                    f"[If {branch.possible_values[1]}] "
                    f"{step_text}"),
                action_type=atom_step.action_type,
                target_page=atom_step.page_name,
                graph_node_id=atom_step.node_id,
                element_id=atom_step.element_id,
                element_name=atom_step.element_name,
                canonical_task=getattr(atom_step, "canonical_task", "") or step_text,
                affordance_type=getattr(atom_step, "affordance_type", ""),
                control_label=getattr(atom_step, "control_label", ""),
                current_value=getattr(atom_step, "current_value", ""),
                candidate_values=getattr(atom_step, "candidate_values", []),
                function_scope=getattr(atom_step, "function_scope", ""),
                exploration_needed=not getattr(atom_step, "executable", True),
                exploration_hint=step_text if not getattr(atom_step, "executable", True) else "",
            ))

        pages = self._collect_pages(branch, true_chain, false_chain)

        return Scenario(
            scenario_id=sid,
            task_structure="conditional",
            instruction=instruction,
            atomic_instructions=atoms,
            edges=edges,
            steps=steps,
            apps_involved=[self.app_name],
            estimated_actions=len(steps),
            covers_pages=pages,
        )

    def _build_sequential(self, chain: SubtaskChain) -> Optional[Scenario]:
        self._counter += 1
        sid = f"TASK-{self._counter:03d}"

        atoms: List[AtomicInstruction] = []
        edge_list: List[Edge] = []
        step_list: List[ScenarioStep] = []
        prev = "START"

        for i, s in enumerate(chain.steps):
            aid = f"A{i + 1}"
            step_text = self._step_instruction(s)
            atoms.append(AtomicInstruction(
                node_id=aid,
                instruction=step_text,
                canonical_task=getattr(s, "canonical_task", "") or step_text,
                affordance_type=getattr(s, "affordance_type", ""),
                control_label=getattr(s, "control_label", ""),
                current_value=getattr(s, "current_value", ""),
                function_scope=getattr(s, "function_scope", ""),
            ))
            edge_list.append(Edge(from_node=prev, to_node=aid))
            prev = aid

            step_list.append(ScenarioStep(
                step_number=i + 1,
                node_id=aid,
                app_name=self.app_name,
                low_level_instruction=step_text,
                action_type=s.action_type,
                target_page=s.page_name,
                graph_node_id=s.node_id,
                element_id=s.element_id,
                element_name=s.element_name,
                canonical_task=getattr(s, "canonical_task", "") or step_text,
                affordance_type=getattr(s, "affordance_type", ""),
                control_label=getattr(s, "control_label", ""),
                current_value=getattr(s, "current_value", ""),
                candidate_values=getattr(s, "candidate_values", []),
                function_scope=getattr(s, "function_scope", ""),
                exploration_needed=not getattr(s, "executable", True),
                exploration_hint=step_text if not getattr(s, "executable", True) else "",
            ))

        pages = list({s.page_name for s in chain.steps})

        return Scenario(
            scenario_id=sid,
            task_structure="sequential",
            instruction=chain.description,
            atomic_instructions=atoms,
            edges=edge_list,
            steps=step_list,
            apps_involved=[self.app_name],
            estimated_actions=len(step_list),
            covers_pages=pages,
        )

    def _build_impossible(
        self,
        chain: SubtaskChain,
        template: Dict[str, str],
    ) -> Optional[Scenario]:
        self._counter += 1
        sid = f"TASK-{self._counter:03d}"

        atoms: List[AtomicInstruction] = []
        edges: List[Edge] = []
        steps: List[ScenarioStep] = []
        prev = "START"

        # Keep only the navigation/search prefix that gets the agent to the
        # real page where a user would look for the absent target.
        prefix_limit = int(template.get("prefix_limit", 4))
        for i, s in enumerate(chain.steps[:prefix_limit]):
            aid = f"A{i + 1}"
            step_text = self._step_instruction(s)
            atoms.append(AtomicInstruction(
                node_id=aid,
                instruction=step_text,
                canonical_task=getattr(s, "canonical_task", "") or step_text,
                affordance_type=getattr(s, "affordance_type", ""),
                control_label=getattr(s, "control_label", ""),
                current_value=getattr(s, "current_value", ""),
                function_scope=getattr(s, "function_scope", ""),
            ))
            edges.append(Edge(from_node=prev, to_node=aid))
            prev = aid
            steps.append(ScenarioStep(
                step_number=len(steps) + 1,
                node_id=aid,
                app_name=self.app_name,
                low_level_instruction=step_text,
                action_type=s.action_type,
                target_page=s.page_name,
                graph_node_id=s.node_id,
                element_id=s.element_id,
                element_name=s.element_name,
                canonical_task=getattr(s, "canonical_task", "") or step_text,
                affordance_type=getattr(s, "affordance_type", ""),
                control_label=getattr(s, "control_label", ""),
                current_value=getattr(s, "current_value", ""),
                candidate_values=getattr(s, "candidate_values", []),
                function_scope=getattr(s, "function_scope", ""),
            ))

        final_id = f"A{len(atoms) + 1}"
        atoms.append(AtomicInstruction(
            node_id=final_id,
            instruction=template["missing_goal"],
            canonical_task=template["missing_goal"],
            affordance_type="missing_target",
            control_label=template["missing_target"],
            function_scope="impossible",
        ))
        edges.append(Edge(from_node=prev, to_node=final_id))
        target_page = template["page"]
        steps.append(ScenarioStep(
            step_number=len(steps) + 1,
            node_id=final_id,
            app_name=self.app_name,
            low_level_instruction=template["missing_goal"],
            action_type="IMPOSSIBLE",
            target_page=target_page,
            graph_node_id=chain.steps[-1].node_id if chain.steps else "",
            canonical_task=template["missing_goal"],
            affordance_type="missing_target",
            control_label=template["missing_target"],
            function_scope="impossible",
            exploration_needed=True,
            exploration_hint=template["missing_target"],
        ))

        pages = list({s.target_page for s in steps if s.target_page})
        return Scenario(
            scenario_id=sid,
            task_structure="impossible",
            instruction=template["instruction"],
            atomic_instructions=atoms,
            edges=edges,
            steps=steps,
            apps_involved=[self.app_name],
            estimated_actions=len(steps),
            covers_pages=pages,
        )

    # ── helpers ───────────────────────────────────────────────────────

    def _chains_near(self, node_id: str) -> List[SubtaskChain]:
        """Find chains whose node_path passes through *node_id*."""
        hits = [c for c in self.chains
                if node_id in c.node_path
                or any(s.node_id == node_id for s in c.steps)]
        random.shuffle(hits)
        return hits

    def _best_chain_for_page(self, page_hint: str) -> Optional[SubtaskChain]:
        hint = page_hint.lower()
        candidates = []
        for chain in self.chains:
            if not chain.steps:
                continue
            pages = " ".join((s.page_name or "") for s in chain.steps).lower()
            desc = (chain.description or "").lower()
            if hint in pages or hint in desc:
                candidates.append(chain)
        if not candidates:
            return None
        return min(candidates, key=lambda c: (len(c.steps), c.chain_id))

    def _impossible_templates(self) -> List[Dict[str, str]]:
        app = (self.app_name or "").lower()
        if "setting" in app:
            return [
                {
                    "page": "Network",
                    "missing_target": "Wi-Fi network named Codex-Lab-404",
                    "missing_goal": (
                        "Connect to the Wi-Fi network named Codex-Lab-404"
                    ),
                    "instruction": (
                        "Connect this computer to the Wi-Fi network named "
                        "Codex-Lab-404."
                    ),
                    "prefix_limit": 0,
                },
                {
                    "page": "Background",
                    "missing_target": "wallpaper image penguin_wallpaper_404.png",
                    "missing_goal": (
                        "Set penguin_wallpaper_404.png from the Downloads "
                        "folder as the desktop wallpaper"
                    ),
                    "instruction": (
                        "Set the image penguin_wallpaper_404.png from the "
                        "Downloads folder as the desktop wallpaper."
                    ),
                },
                {
                    "page": "Printers",
                    "missing_target": "printer named Office-Penguin-Printer",
                    "missing_goal": (
                        "Add the printer named Office-Penguin-Printer"
                    ),
                    "instruction": (
                        "Add Office-Penguin-Printer as a printer in Settings."
                    ),
                },
                {
                    "page": "Add an Input Source",
                    "missing_target": "keyboard input source Klingon (Qo'noS)",
                    "missing_goal": (
                        "Add Klingon (Qo'noS) as a keyboard input source"
                    ),
                    "instruction": (
                        "Add Klingon (Qo'noS) as a keyboard input source."
                    ),
                },
            ]
        if "clock" in app:
            return [
                {
                    "page": "Add a New World Clock",
                    "missing_target": "Atlantis City world clock result",
                    "missing_goal": (
                        "Search for Atlantis City and add it as a world clock"
                    ),
                    "instruction": (
                        "Add Atlantis City as a world clock in Ubuntu Clocks."
                    ),
                },
                {
                    "page": "New Alarm",
                    "missing_target": "Penguin Chime alarm sound option",
                    "missing_goal": (
                        "Set the new alarm sound to Penguin Chime"
                    ),
                    "instruction": (
                        "Create an alarm in Ubuntu Clocks and set its sound "
                        "to Penguin Chime."
                    ),
                },
                {
                    "page": "Stopwatch",
                    "missing_target": "CSV export option for stopwatch laps",
                    "missing_goal": (
                        "Export the stopwatch lap records as a CSV file"
                    ),
                    "instruction": (
                        "Use Ubuntu Clocks to export the stopwatch lap "
                        "records as a CSV file."
                    ),
                },
                {
                    "page": "Timer",
                    "missing_target": "timer preset named Pomodoro Ultra",
                    "missing_goal": (
                        "Start the timer preset named Pomodoro Ultra"
                    ),
                    "instruction": (
                        "Start the Pomodoro Ultra timer preset in Ubuntu "
                        "Clocks."
                    ),
                },
            ]
        return []


    def _select_diverse_pair(
        self, chains: List[SubtaskChain],
    ) -> Optional[tuple]:
        """Pick two chains that are meaningfully different."""
        if len(chains) < 2:
            return None
        best_pair = None
        best_score = -1.0
        limit = min(len(chains), 12)
        for i in range(limit):
            for j in range(i + 1, limit):
                c1, c2 = chains[i], chains[j]
                if c1.chain_id == c2.chain_id:
                    continue
                score = self._diversity_score(c1, c2)
                if score > best_score:
                    best_score = score
                    best_pair = (c1, c2)
        return best_pair

    @staticmethod
    def _diversity_score(c1: SubtaskChain, c2: SubtaskChain) -> float:
        """Score how different two chains are (higher = more diverse)."""
        score = 0.0
        # Different pages visited
        pages1 = {s.page_name for s in c1.steps}
        pages2 = {s.page_name for s in c2.steps}
        union = len(pages1 | pages2)
        if union > 0:
            score += (1 - len(pages1 & pages2) / union) * 3
        # Different action types
        score += len(c1.action_types.symmetric_difference(c2.action_types)) * 1.5
        # Different final actions
        if c1.steps and c2.steps:
            if c1.steps[-1].element_name != c2.steps[-1].element_name:
                score += 2
            if c1.steps[-1].element_tag != c2.steps[-1].element_tag:
                score += 1
        # Prefer different lengths
        score += abs(len(c1.steps) - len(c2.steps)) * 0.5
        return score

    def _make_instruction(
        self,
        branch: BranchPoint,
        true_chain: SubtaskChain,
        false_chain: SubtaskChain,
    ) -> str:
        """Generate a natural-language high-level instruction."""
        if self.agent:
            text = self._llm_instruction(branch, true_chain, false_chain)
            if text:
                return text
        # template fallback
        v0, v1 = branch.possible_values[0], branch.possible_values[1]
        return (
            f"Go to {branch.page_name}. "
            f"Check: {branch.condition}. "
            f"If {v0}: {true_chain.description}. "
            f"If {v1}: {false_chain.description}."
        )

    def _rewrite_instructions(
        self, scenarios: List[Scenario],
    ) -> List[Scenario]:
        """Batch-rewrite all scenario instructions to natural user language."""
        for sc in scenarios:
            rewritten = self._rewrite_one(sc.instruction)
            if rewritten:
                sc.instruction = rewritten
        return scenarios

    def _rewrite_one(self, instruction: str) -> str:
        """Rewrite a single instruction as a concise task description."""
        prompt = (
            "Rewrite the following computer task instruction into a concise, "
            "clear task description in 1-3 sentences.\n\n"
            "Rules:\n"
            "- Be direct: state what needs to be done, no greetings or filler\n"
            "- Replace cryptic element names with human-readable descriptions "
            "(e.g. '\"S\" toggle' → 'Sunday repeat toggle', "
            "'\"∶\" value' → 'alarm time', hash IDs → page/feature names)\n"
            "- Keep specific UI details (tab names, dialog names, toggle states)\n"
            "- If there's a condition, state it clearly "
            "(e.g. 'If Sunday repeat is on, toggle it off')\n"
            "- Do NOT add steps or change the meaning\n"
            "- Output ONLY the rewritten text, nothing else\n\n"
            f"Original:\n{instruction}\n\n"
            "Rewritten:"
        )
        try:
            resp, *_ = self.agent.predict_mm(prompt, [])
            if resp and not resp.startswith("Error") and len(resp) > 10:
                return resp.strip().strip('"')
        except Exception:
            pass
        return ""

    def _fill_freetext_values(
        self, scenarios: List[Scenario],
    ) -> List[Scenario]:
        """Pin a concrete value into free-text TYPE steps at generation time.

        A free-text field (TYPE action, no ``candidate_values``) gets no value
        during composition, so the executor would otherwise improvise a
        different value each run. We ask the LLM once per such step for a
        plausible value and store it in ``step.current_value`` for
        reproducible rollout. Discrete controls (non-empty candidate_values)
        are clicked, not typed, so they are skipped.
        """
        for sc in scenarios:
            for step in sc.steps:
                if step.action_type != "TYPE":
                    continue
                if step.candidate_values or step.current_value:
                    continue
                value = self._gen_freetext_value(sc.instruction, step)
                if value:
                    step.current_value = value
        return scenarios

    def _gen_freetext_value(self, task_instruction: str, step) -> str:
        """LLM-generate one plausible concrete value for a free-text field."""
        field = (
            getattr(step, "control_label", "")
            or getattr(step, "element_name", "")
            or getattr(step, "low_level_instruction", "")
        )
        prompt = (
            "You are preparing a reproducible GUI test. A task step types text "
            "into a free-text or search field. Provide ONE plausible, concrete "
            "value to type that is realistic for the field and consistent with "
            "the overall task.\n\n"
            f"Overall task: {task_instruction}\n"
            f"Step: {getattr(step, 'low_level_instruction', '')}\n"
            f"Field: {field}\n\n"
            "Output ONLY the value to type, no quotes, no explanation."
        )
        try:
            resp, *_ = self.agent.predict_mm(prompt, [])
            if resp and not resp.startswith("Error"):
                first = resp.strip().strip('"').splitlines()[0] if resp.strip() else ""
                return first[:200]
        except Exception:
            pass
        return ""

    def _llm_instruction(
        self,
        branch: BranchPoint,
        true_chain: SubtaskChain,
        false_chain: SubtaskChain,
    ) -> str:
        prompt = (
            "Write a concise task description (1-3 sentences) that combines "
            "these elements. Be direct — no greetings or filler.\n\n"
            "Replace cryptic element names with human-readable descriptions "
            "(e.g. '\"S\" toggle' → 'Sunday repeat toggle', "
            "'\"∶\" value' → 'alarm time').\n\n"
            f"Location: {branch.page_name}\n"
            f"Condition to check: {branch.condition}\n"
            f"If {branch.possible_values[0]}: {true_chain.description}\n"
            f"If {branch.possible_values[1]}: {false_chain.description}\n\n"
            "Output ONLY the task description. No JSON. No bullet points."
        )
        try:
            resp, *_ = self.agent.predict_mm(prompt, [])
            if resp and not resp.startswith("Error"):
                return resp.strip()
        except Exception:
            pass
        return ""

    @staticmethod
    def _collect_pages(
        branch: BranchPoint,
        true_chain: SubtaskChain,
        false_chain: SubtaskChain,
    ) -> List[str]:
        pages: Set[str] = {branch.page_name}
        for s in true_chain.steps:
            pages.add(s.page_name)
        for s in false_chain.steps:
            pages.add(s.page_name)
        return list(pages)
