"""LLM cost tracking and per-phase timing for graph exploration."""

from __future__ import annotations

import datetime
import json
import logging
import os
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("desktopenv.graph.cost")


class CostTracker:
    """Records per-call LLM token costs and cumulative phase timings.

    Instantiated once per exploration run.  Call :meth:`save` at the end
    to write ``llm_calls.json`` and ``timing_summary.json`` to *output_dir*.
    """

    def __init__(self, output_dir: str) -> None:
        self.output_dir = output_dir
        self.llm_records: List[Dict[str, Any]] = []
        self.phase_timers: Dict[str, float] = defaultdict(float)
        self._phase_name: Optional[str] = None
        self._phase_t0: float = 0.0
        self._exploration_start: float = time.time()

    # ── LLM cost recording ───────────────────────────────────────────────

    def record_llm_call(
        self,
        caller: str,
        prompt_tokens: int,
        completion_tokens: int,
        retries: int = 0,
        action_index: int = 0,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append one LLM call record.

        Parameters
        ----------
        caller : str
            Descriptive tag, e.g. ``"unseen_candidates"``,
            ``"semantic_description"``, ``"vlm_back_button"``.
        """
        record: Dict[str, Any] = {
            "action_index": action_index,
            "caller": caller,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "retries": retries,
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        if meta:
            record["meta"] = meta
        self.llm_records.append(record)
        logger.debug(
            "[CostTracker] LLM call '%s': %d prompt + %d completion tokens",
            caller, prompt_tokens, completion_tokens,
        )

    # ── Phase timing ─────────────────────────────────────────────────────

    def start_phase(self, phase: str) -> None:
        """Start timing *phase*.  Auto-stops the previous phase."""
        if self._phase_name is not None:
            self._accumulate_current()
        self._phase_name = phase
        self._phase_t0 = time.time()

    def stop_phase(self) -> None:
        """Stop the current phase timer and accumulate its duration."""
        if self._phase_name is not None:
            self._accumulate_current()
            self._phase_name = None

    def _accumulate_current(self) -> None:
        elapsed = time.time() - self._phase_t0
        if self._phase_name:
            self.phase_timers[self._phase_name] += elapsed

    # ── Persistence ──────────────────────────────────────────────────────

    def save(self) -> None:
        """Write ``llm_calls.json`` and ``timing_summary.json``."""
        os.makedirs(self.output_dir, exist_ok=True)

        # llm_calls.json
        llm_path = os.path.join(self.output_dir, "llm_calls.json")
        with open(llm_path, "w", encoding="utf-8") as f:
            json.dump(self.llm_records, f, ensure_ascii=False, indent=2)

        # timing_summary.json
        total_seconds = time.time() - self._exploration_start
        phases: Dict[str, Dict[str, Any]] = {}
        for name, secs in sorted(self.phase_timers.items()):
            pct = (secs / total_seconds * 100) if total_seconds > 0 else 0.0
            phases[name] = {"seconds": round(secs, 2), "pct": round(pct, 1)}

        total_pt = sum(r.get("prompt_tokens", 0) for r in self.llm_records)
        total_ct = sum(r.get("completion_tokens", 0) for r in self.llm_records)

        summary = {
            "total_seconds": round(total_seconds, 2),
            "phases": phases,
            "llm_total": {
                "prompt_tokens": total_pt,
                "completion_tokens": total_ct,
                "total_tokens": total_pt + total_ct,
                "call_count": len(self.llm_records),
            },
        }
        timing_path = os.path.join(self.output_dir, "timing_summary.json")
        with open(timing_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

        logger.info(
            "[CostTracker] Saved %d LLM records + timing summary to %s",
            len(self.llm_records), self.output_dir,
        )
