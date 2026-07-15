"""Visual-traversal agent role implementation."""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import numpy as np

from .common import _img_arr, _norm_fn, _parse_json
from ..prompts.navigation import (
    CLICK_EFFECT_PROMPT,
    STATEFUL_RISK_PROMPT,
)
logger = logging.getLogger(__name__)

class ClickEffectVerifier:
    """Production navigation gate: did clicking element
    ``elem_name`` on BEFORE correctly produce AFTER? Catches the geometric guard's
    blind spot — an adjacent-row mis-click (clicked 'Network', landed on the
    'Bluetooth' page) stays inside the sidebar region so the out-of-region guard
    can't see it; only a semantic before+action+after judge catches it. Verdicts:
    no_effect / transitioned_consistent / blocked /
    transitioned_inconsistent / uncertain.
    One before/after VLM call judges effect and semantic consistency together;
    ``no_effect`` and inconsistent landings are quarantined by the engine.
    Returns ``uncertain`` on any transport/parse error.  The traversal records
    that attempt but does not expose it through the verified routing view."""

    def __init__(self, agent, same_page_fn=None, ledger=None):
        self.agent = agent
        self.same_page_fn = same_page_fn
        self.ledger = ledger

    def verify(self, before_bytes: bytes, elem_name: str,
               after_bytes: bytes) -> Dict[str, Any]:
        # The VLM judges the ACTION EFFECT (did clicking `elem_name` take effect +
        # is the result what it should be) — NOT decided by registry state-id. This
        # is the whole point: a click can leave the same NODE yet mean two very
        # different things — the action took effect in-page (tab switched, toggle
        # flipped) OR the action had NO effect at all (clicked the IPv4 tab but the
        # dialog stayed on Identity = dead click). Verdicts:
        #   no_effect                 -> effect="no": 死点, 该变没变 (ANOMALY)
        #   transitioned_consistent   -> effect="yes" + consistent: 生效且对
        #   transitioned_inconsistent -> effect="yes" + not consistent: 生效但点偏
        #   uncertain                 -> agent missing / VLM error / unparseable
        if self.agent is None:
            return {"verdict": "uncertain", "note": "no agent"}
        try:
            prompt = CLICK_EFFECT_PROMPT.replace("{elem}", str(elem_name or ""))
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "click_effect", prompt,
                [_img_arr(before_bytes), _img_arr(after_bytes)], self.ledger)
        except Exception as e:
            logger.debug("click-verify VLM failed: %s", e)
            return {"verdict": "uncertain", "note": "vlm error"}
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict) or "effect" not in parsed:
            return {"verdict": "uncertain", "note": "unparseable"}
        note = str(parsed.get("note", ""))[:120]
        if str(parsed.get("effect", "")).strip().lower() == "no":
            return {"verdict": "no_effect", "note": note}
        if parsed.get("blocked") is True:
            return {"verdict": "blocked", "note": note}
        verdict = ("transitioned_consistent" if bool(parsed.get("consistent"))
                   else "transitioned_inconsistent")
        return {"verdict": verdict, "note": note}

class StatefulRiskGuard:
    """Independent full-screen semantic gate before a function-set mutation.

    Grounding is optimized for element discovery and can still understate risk
    (observed live: Network/Wired was labelled risk=none).  This second VLM role
    sees the action in page context and fails closed; it runs only for a proposed
    safe stateful probe, never for ordinary navigation or the required inverse.
    """

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    def assess(self, screenshot_bytes: bytes, element: Any) -> Dict[str, Any]:
        denied = {"allow": False, "risk": "unknown", "reason": "risk guard unavailable"}
        if self.agent is None or not screenshot_bytes:
            return denied
        description = {
            "name": getattr(element, "name", ""),
            "type": getattr(element, "el_type", ""),
            "state_key": getattr(element, "state_key", ""),
            "state_value": getattr(element, "state_value", ""),
            "effect_scope": getattr(element, "effect_scope", ""),
            "upstream_risk": getattr(element, "risk", ""),
        }
        prompt = STATEFUL_RISK_PROMPT.replace(
            "{element}", json.dumps(description, ensure_ascii=False))
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "stateful_risk_guard", prompt,
                [_img_arr(screenshot_bytes)], self.ledger)
        except Exception as exc:
            logger.warning("stateful risk guard failed: %s", exc)
            return denied
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return denied
        risk = str(parsed.get("risk") or "unknown").strip().lower()
        if risk not in {
                "none", "connectivity", "destructive", "authentication",
                "permission", "unknown"}:
            risk = "unknown"
        # allow=True is accepted only with an explicit risk=none pair; the string
        # "false" must never become truthy through Python's generic bool().
        allow_raw = parsed.get("allow")
        allow_claim = (allow_raw is True) or (
            isinstance(allow_raw, str)
            and allow_raw.strip().lower() in {"true", "yes", "1"})
        allow = allow_claim and risk == "none"
        return {
            "allow": allow,
            "risk": risk,
            "reason": str(parsed.get("reason") or "")[:160] or
                      ("explicitly safe" if allow else "risk not cleared"),
        }
