"""Trajectory Quality Verifier.

Scores a collected trajectory along measurable dimensions, combining
industry practice (success signal, efficiency, effectiveness) with our
graph advantage (graph-distance progress, path alignment).

Two layers:
- Rule-based (no VLM): fast, objective. Computes a 0-1 quality score from
  the annotations the collection_writer already produced.
- Optional LLM judge: semantic coherence of instruction vs executed steps.

Design: see design/design_decisions.md D13.1 (industry survey).
Dimensions:
  completion   final_status complete + step_completed coverage
  efficiency   progress steps vs backtrack/recovery redundancy (graph distance)
  effectiveness had_effect ratio (fewer no-op clicks)
  alignment    monotonic graph-distance decrease toward sub-goals
  grounding    fraction of steps with a real grounded element
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("desktopenv.scenario.trajectory_verifier")

# step_type buckets
_PROGRESS = {"progress"}
_REDUNDANT = {"wrong_branch", "backtrack", "recovery", "exploration"}
_TERMINAL_BAD = {"impossible_stop"}


@dataclass
class QualityReport:
    instruction_id: str
    instruction: str
    final_status: str
    num_steps: int
    # per-dimension scores in [0,1]
    completion: float = 0.0
    efficiency: float = 0.0
    effectiveness: float = 0.0
    alignment: float = 0.0
    grounding: float = 0.0
    overall: float = 0.0
    vlm_score: Optional[int] = None       # 1-5 LLM trajectory reward (None=不评)
    vlm_reason: str = ""
    flags: List[str] = field(default_factory=list)
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "instruction_id": self.instruction_id,
            "instruction": self.instruction,
            "final_status": self.final_status,
            "num_steps": self.num_steps,
            "scores": {
                "completion": round(self.completion, 3),
                "efficiency": round(self.efficiency, 3),
                "effectiveness": round(self.effectiveness, 3),
                "alignment": round(self.alignment, 3),
                "grounding": round(self.grounding, 3),
                "overall": round(self.overall, 3),
                "vlm_score": self.vlm_score,
            },
            "vlm_reason": self.vlm_reason,
            "flags": self.flags,
            "detail": self.detail,
        }


# dimension weights for overall score
_WEIGHTS = {
    "completion": 0.30,
    "efficiency": 0.20,
    "effectiveness": 0.20,
    "alignment": 0.15,
    "grounding": 0.15,
}


class TrajectoryVerifier:
    """Rule-based + optional LLM trajectory quality scoring."""

    def __init__(self, agent: Any = None):
        self.agent = agent  # optional VLM/LLM for semantic judging

    # ── public ────────────────────────────────────────────────────────

    def verify_file(self, trajectory_path: str) -> QualityReport:
        with open(trajectory_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # screenshots live next to trajectory.json under screenshots/
        ss_dir = os.path.join(os.path.dirname(trajectory_path), "screenshots")
        return self.verify(data, screenshots_dir=ss_dir if os.path.isdir(ss_dir) else "")

    def verify(self, data: Dict[str, Any],
               screenshots_dir: str = "") -> QualityReport:
        meta = data.get("meta", {})
        steps = data.get("steps", [])
        rep = QualityReport(
            instruction_id=meta.get("instruction_id", ""),
            instruction=meta.get("instruction", ""),
            final_status=meta.get("final_status", ""),
            num_steps=len(steps),
        )
        if not steps:
            rep.flags.append("empty_trajectory")
            return rep

        self._score_completion(rep, meta, steps)
        self._score_efficiency(rep, steps)
        self._score_effectiveness(rep, steps)
        self._score_alignment(rep, steps)
        self._score_grounding(rep, steps)

        rep.overall = sum(getattr(rep, d) * w for d, w in _WEIGHTS.items())
        self._raise_flags(rep, steps)

        # Optional VLM trajectory reward (GUI-ReWalk style): semantic 1-5 score
        # over the whole trajectory (coherence + completion), judged from
        # screenshots + actions. Complements the rule-based score, which can be
        # fooled by pixel-changing-but-pointless actions (had_effect trap).
        if self.agent is not None:
            self._score_vlm(rep, meta, steps, screenshots_dir)
        return rep

    def _score_vlm(self, rep, meta, steps, screenshots_dir) -> None:
        """Whole-trajectory LLM reward via TrajectoryRewardEvaluator (1-5)."""
        try:
            from ..reward_evaluator import TrajectoryRewardEvaluator
        except Exception as e:
            logger.warning("reward evaluator unavailable: %s", e)
            return
        # adapt collection steps → evaluator format (needs action_json +
        # absolute screen_before/after paths; we store relative `frame`)
        adapted = []
        for s in steps:
            step = {"step": s.get("step", 0),
                    "action_json": s.get("action_json", "{}") or "{}"}
            frame = s.get("frame", "")
            if frame and screenshots_dir:
                step["screen_before"] = os.path.join(screenshots_dir, frame)
            adapted.append(step)
        try:
            score, reason, *_ = TrajectoryRewardEvaluator(self.agent).evaluate_trajectory(
                adapted, meta.get("instruction", ""))
            rep.vlm_score = int(score)
            rep.vlm_reason = str(reason)[:300]
            if rep.vlm_score <= 2:
                rep.flags.append("vlm_low_quality")
        except Exception as e:
            logger.warning("VLM trajectory scoring failed: %s", e)

    # ── dimensions ────────────────────────────────────────────────────

    def _score_completion(self, rep, meta, steps) -> None:
        status = (meta.get("final_status") or "").lower()
        completed = sum(1 for s in steps
                        if s.get("annotation", {}).get("step_completed"))
        # capability_refs ≈ intended sub-goals
        n_goals = max(len(meta.get("capability_refs", []) or []), 1)
        goal_cov = min(completed / n_goals, 1.0)
        if status == "complete":
            base = 1.0
        elif status == "impossible":
            # impossible is valid IF it ends with an evidence-backed stop
            base = 0.5 if any(s.get("annotation", {}).get("step_type")
                              in _TERMINAL_BAD for s in steps) else 0.3
        else:
            base = 0.2
        rep.completion = 0.6 * base + 0.4 * goal_cov
        rep.detail["sub_goals_completed"] = f"{completed}/{n_goals}"

    def _score_efficiency(self, rep, steps) -> None:
        types = [s.get("annotation", {}).get("step_type", "") for s in steps]
        prog = sum(1 for t in types if t in _PROGRESS)
        redun = sum(1 for t in types if t in _REDUNDANT)
        total = len(types)
        # efficiency = 1 - redundant fraction (capped), reward progress presence
        rep.efficiency = max(0.0, 1.0 - redun / total)
        rep.detail["progress_steps"] = prog
        rep.detail["redundant_steps"] = redun

    def _score_effectiveness(self, rep, steps) -> None:
        eff = sum(1 for s in steps
                  if s.get("annotation", {}).get("had_effect"))
        rep.effectiveness = eff / len(steps)
        rep.detail["effective_steps"] = f"{eff}/{len(steps)}"

    def _score_alignment(self, rep, steps) -> None:
        """Reward steps where graph distance to sub-goal decreased."""
        moves = 0
        good = 0
        for s in steps:
            a = s.get("annotation", {})
            db, da = a.get("graph_distance_before"), a.get("graph_distance_after")
            if db is None or da is None:
                continue
            moves += 1
            if da <= db:
                good += 1
        rep.alignment = (good / moves) if moves else 0.5  # neutral if no graph moves
        rep.detail["graph_moves"] = f"{good}/{moves} non-regressing"

    def _score_grounding(self, rep, steps) -> None:
        grounded = 0
        for s in steps:
            g = s.get("grounding", {})
            if g.get("element_name") or g.get("element_center"):
                grounded += 1
        rep.grounding = grounded / len(steps)
        rep.detail["grounded_steps"] = f"{grounded}/{len(steps)}"

    def _raise_flags(self, rep, steps) -> None:
        if rep.num_steps > 25:
            rep.flags.append("long_trajectory")
        types = [s.get("annotation", {}).get("step_type", "") for s in steps]
        if types.count("backtrack") >= 5:
            rep.flags.append("excessive_backtracking")
        if rep.effectiveness < 0.5:
            rep.flags.append("many_noop_actions")
        if rep.grounding < 0.5:
            rep.flags.append("weak_grounding")
        if rep.overall < 0.5:
            rep.flags.append("low_quality")
