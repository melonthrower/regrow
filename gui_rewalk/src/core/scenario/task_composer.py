"""
Task Composer: combine subtask chains with branch conditions to produce
complex DAC-Bench-compatible Scenario objects.

Step 4 of the bottom-up task generation pipeline.

Composes two kinds of tasks:
  - **conditional**: a branch point picks one of two subtask chains
  - **sequential**: a single multi-action chain executed in order
"""

from __future__ import annotations

import logging
import random
from typing import Dict, List, Optional, Set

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
    ):
        self.chains = chains
        self.branches = branches
        self.agent = agent
        self.app_name = app_name
        self._counter = 0

    # ── public API ────────────────────────────────────────────────────

    def compose(
        self,
        num_tasks: int = 20,
        min_conditional: int = 6,
    ) -> List[Scenario]:
        scenarios: List[Scenario] = []

        # 1. Conditional tasks
        cond_target = min(min_conditional, num_tasks)
        conditional = self._compose_conditional(cond_target)
        scenarios.extend(conditional)
        logger.info("Conditional tasks: %d", len(conditional))

        # 2. Sequential tasks (fill the rest)
        remaining = num_tasks - len(scenarios)
        if remaining > 0:
            sequential = self._compose_sequential(remaining)
            scenarios.extend(sequential)
            logger.info("Sequential tasks: %d", len(sequential))

        # 3. LLM rewrite instructions to natural language
        if self.agent:
            scenarios = self._rewrite_instructions(scenarios)

        logger.info("Total composed: %d scenarios", len(scenarios))
        return scenarios

    @staticmethod
    def _step_instruction(step) -> str:
        text = getattr(step, "surface_instruction", "") or getattr(step, "canonical_task", "") or getattr(step, "description", "")
        return text or ""

    # ── conditional composition ──────────────────────────────────────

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

    # ── helpers ───────────────────────────────────────────────────────

    def _chains_near(self, node_id: str) -> List[SubtaskChain]:
        """Find chains whose node_path passes through *node_id*."""
        hits = [c for c in self.chains
                if node_id in c.node_path
                or any(s.node_id == node_id for s in c.steps)]
        random.shuffle(hits)
        return hits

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
