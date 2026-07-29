"""Visual-traversal agent role implementation."""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from .common import _img_arr, _norm_fn, _parse_json
from ..action_space import (
    action_is_targeted, is_android, normalize_native_action,
)
from ..prompts.navigation import (
    build_return_path_prompt,
)
from ..prompts.identity_candidates import (
    build_region_correspondence_prompt,
    build_region_partition_mapping_prompt,
    build_page_candidate_selection_prompt,
    build_page_name_disambiguation_prompt,
    build_pair_page_identity_prompt,
)
logger = logging.getLogger(__name__)


class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'.

    Priority-4: a shared per-run cache (keyed by the ordered exact-frame pair) wraps the
    call so the identical (candidate, current) pair — fired up to 6x back-to-back
    during a single register, and again on every backtrack arrival check — costs
    one VLM call, not six.
    """

    def __init__(self, agent, cache=None, ledger=None):
        self.agent = agent
        self.cache = cache
        self.ledger = ledger
        self.last_reason = ""
        self.last_choice = "NEW"
        self.last_candidate_choice = "NEW"
        self.last_candidate_reason = ""
        self.last_name_disambiguation_response = ""
        self.last_comparison_status = "unresolved"

    def _judge_relationship(
        self, candidate_bytes: bytes, current_bytes: bytes,
        cand_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        if self.agent is None:
            self.last_comparison_status = "unresolved"
            self.last_reason = "page identity unavailable"
            return None
        prompt = build_pair_page_identity_prompt()
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "page_identity", prompt,
                [_img_arr(candidate_bytes), _img_arr(current_bytes)], self.ledger)
        except Exception as e:
            logger.warning("page-identity judge failed: %s", e)
            self.last_comparison_status = "unresolved"
            self.last_reason = f"page identity call failed: {e}"[:200]
            return None
        parsed = _parse_json(resp)
        allowed_relationships = {
            "same_state", "same_page_variant", "different_page",
        }
        relationship = str((parsed or {}).get("relationship") or "").strip()
        if relationship not in allowed_relationships:
            relationship = (
                "same_state" if parsed["same"] else "different_page"
            ) if isinstance(parsed, dict) and isinstance(
                parsed.get("same"), bool) else ""
        if relationship in allowed_relationships:
            self.last_verdict = relationship != "different_page"
            self.last_reason = str(parsed.get("reason", ""))[:200]
            self.last_comparison_status = relationship
            logger.info("page-identity: relationship=%s (%s)", relationship,
                        str(parsed.get("reason", ""))[:60])
            return relationship
        self.last_comparison_status = "unresolved"
        self.last_reason = "invalid page identity response"
        return None

    def compare_relationship(
        self, candidate_bytes: bytes, current_bytes: bytes,
        cand_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Return the three-way relationship, or None when unresolved."""
        self.last_comparison_status = "unresolved"
        if self.cache is not None and hasattr(
                self.cache, "get_page_relationship_result"):
            result = self.cache.get_page_relationship_result(
                candidate_bytes, current_bytes,
                lambda: self._judge_relationship(
                    candidate_bytes, current_bytes, cand_meta))
            if result is not None and self.last_comparison_status == "unresolved":
                self.last_comparison_status = str(result)
                self.last_reason = "cached page identity relationship"
            return result
        return self._judge_relationship(
            candidate_bytes, current_bytes, cand_meta)

    def compare_page(self, candidate_bytes: bytes, current_bytes: bytes,
                     cand_meta: Optional[Dict[str, Any]] = None
                     ) -> Optional[bool]:
        """Return True/False for evidence, or None when identity is unresolved."""
        relationship = self.compare_relationship(
            candidate_bytes, current_bytes, cand_meta)
        if relationship is None:
            return None
        return relationship != "different_page"

    def same_page(self, candidate_bytes: bytes, current_bytes: bytes,
                  cand_meta: Optional[Dict[str, Any]] = None) -> bool:
        # Page identity sees only the two full screenshots, so their exact ordered
        # pair is the complete cache key. cand_meta remains a compatibility input.
        return bool(self.compare_page(
            candidate_bytes, current_bytes, cand_meta))

    def which_page(self, current_bytes: bytes, candidates,
                   transition=None, current_observation=None) -> str:
        """Shortlist by text and verify candidates one full pair at a time."""
        self.last_choice = "NEW"
        self.last_reason = ""
        self.last_candidate_choice = "NEW"
        self.last_candidate_reason = ""
        if self.agent is None or not current_bytes or not candidates:
            self.last_reason = "page identity unavailable"
            return "UNRESOLVED"
        remaining = list(candidates)
        valid_comparisons = 0
        missing_evidence = 0
        variant_choice = ""
        variant_reason = ""
        while remaining:
            # Identity-first callers intentionally provide no semantic
            # observation: compare the supplied full screenshots directly in
            # candidate order instead of paying for a whole-page inventory just
            # to build a text shortlist.
            selected = (
                remaining[0]
                if len(remaining) == 1 or current_observation is None
                else None)
            if selected is None:
                labels = {}
                descriptions = []
                for index, candidate in enumerate(remaining, 1):
                    label = f"C{index}"
                    labels[label] = candidate
                    descriptions.append({
                        "candidate": label,
                        "description": candidate.get("descriptor") or {},
                    })
                current_description = dict(current_observation or {})
                transition = transition or {}
                source_name = str(transition.get("source_name") or "").strip()
                clicked_label = str(transition.get("clicked_label") or "").strip()
                if source_name:
                    current_description["arrived_from"] = source_name
                if clicked_label:
                    current_description["opening_action"] = clicked_label
                prompt = build_page_candidate_selection_prompt(
                    current_description, descriptions)
                try:
                    from ..visual_cache import predict_mm_role
                    response, *_ = predict_mm_role(
                        self.agent, "page_identity_candidate_selection", prompt,
                        [], self.ledger)
                except Exception as exc:
                    logger.warning("page candidate selection failed: %s", exc)
                    self.last_reason = "candidate selection failed"
                    return "NEW"
                parsed = _parse_json(response)
                label = str((parsed or {}).get("candidate") or "").strip().upper() \
                    if isinstance(parsed, dict) else ""
                self.last_reason = str((parsed or {}).get("reason") or "")[:200] \
                    if isinstance(parsed, dict) else "invalid candidate selection"
                self.last_candidate_choice = label or "NEW"
                self.last_candidate_reason = self.last_reason
                selected = labels.get(label)
                if selected is None:
                    return "NEW"
            sid = str(selected.get("sid") or "")
            path = str(selected.get("screenshot_path") or "")
            if not sid or not path:
                remaining.remove(selected)
                missing_evidence += 1
                continue
            try:
                with open(path, "rb") as stream:
                    candidate_bytes = stream.read()
            except OSError:
                remaining.remove(selected)
                missing_evidence += 1
                continue
            relationship = self.compare_relationship(
                candidate_bytes, current_bytes)
            if relationship is None:
                return "UNRESOLVED"
            valid_comparisons += 1
            if relationship == "same_state":
                self.last_choice = sid
                return sid
            if relationship == "same_page_variant":
                if not variant_choice:
                    variant_choice = f"VARIANT:{sid}"
                    variant_reason = self.last_reason
            remaining.remove(selected)
        if variant_choice:
            self.last_choice = variant_choice
            self.last_reason = variant_reason
            self.last_comparison_status = "same_page_variant"
            return variant_choice
        if not valid_comparisons and missing_evidence:
            self.last_reason = "candidate screenshots unavailable"
            return "UNRESOLVED"
        self.last_reason = self.last_reason or "all shortlisted screenshots differ"
        return "NEW"

    def distinguish_names(self, image1: bytes, image2: bytes, *,
                          shared_name: str, reserved_names=()):
        """Return two distinct display labels without changing stable ids."""
        self.last_name_disambiguation_response = ""
        if self.agent is None or not image1 or not image2:
            return None
        prompt = build_page_name_disambiguation_prompt(
            shared_name, reserved_names=reserved_names)
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "page_name_disambiguation", prompt,
                [_img_arr(image1), _img_arr(image2)], self.ledger)
        except Exception as exc:
            logger.warning("page-name disambiguation failed: %s", exc)
            return None
        self.last_name_disambiguation_response = str(response or "")
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            return None
        first = " ".join(str(parsed.get("image1_name") or "").split())
        second = " ".join(str(parsed.get("image2_name") or "").split())
        if not first or not second or _norm_fn(first) == _norm_fn(second):
            return None
        return first, second

    def choose_return(self, source_bytes: bytes, current_bytes: bytes, *,
                      source_name: str, target_name: str,
                      transition: str, candidates,
                      platform: str = "desktop") -> Dict[str, object]:
        """Choose one native platform action or defer the return probe."""
        deferred = {
            "decision": "DEFER", "action": {}, "choice_id": "",
            "reason": "return decision unavailable",
        }
        if self.agent is None or not source_bytes or not current_bytes:
            return deferred
        allowed = {str(item.get("choice_id") or "") for item in candidates}
        allowed.discard("")
        prompt = build_return_path_prompt(
            source_name, target_name, transition, candidates,
            platform=platform)
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "return_path", prompt,
                [_img_arr(source_bytes), _img_arr(current_bytes)], self.ledger)
        except Exception as exc:
            logger.warning("return-path judge failed: %s", exc)
            return {**deferred, "reason": f"judge failed: {exc}"[:200]}
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return {**deferred, "reason": "invalid judge response"}
        decision = str(parsed.get("decision") or "").strip().upper()
        raw_action = parsed.get("action")
        choice = str(parsed.get("choice_id") or "").strip()
        reason = str(parsed.get("reason") or "")[:200]
        if isinstance(raw_action, dict):
            raw_action = dict(raw_action)
            nested_choice = str(raw_action.pop("choice_id", "") or "").strip()
            if not choice:
                choice = nested_choice
        # Read historical cached replies while the new native-action contract
        # rolls out. They are normalized immediately and never persisted as the
        # judge's public result shape.
        if isinstance(raw_action, str):
            legacy = raw_action.strip().upper()
            if legacy == "DEFER":
                return {**deferred, "reason": reason or "model deferred"}
            if legacy == "BACK":
                raw_action = ({"action_type": "navigate_back"}
                              if is_android(platform)
                              else {"action_type": "PRESS",
                                    "parameters": {"key": "esc"}})
                decision = "EXECUTE"
            elif legacy == "CLICK":
                raw_action = {"action_type": (
                    "click" if is_android(platform)
                    else "CLICK")}
                decision = "EXECUTE"
        if decision == "DEFER":
            return {**deferred, "reason": reason or "model deferred"}
        if decision == "NO_ACTION":
            return {
                "decision": "NO_ACTION", "action": {}, "choice_id": "",
                "reason": reason or "the observed transition already returned",
            }
        if decision != "EXECUTE" or not isinstance(raw_action, dict):
            return {**deferred, "reason": reason or "invalid return decision"}
        action, error = normalize_native_action(
            raw_action, platform=platform)
        if action is None:
            return {**deferred, "reason": reason or "invalid platform action"}
        normalized_type = str(action.get("action_type") or "")
        targeted = action_is_targeted(platform, normalized_type)
        if choice and choice not in allowed:
            return {**deferred, "reason": reason or "invalid return control"}
        if targeted and not choice:
            params = action.get("parameters") if isinstance(
                action.get("parameters"), dict) else action
            if params.get("x") is None or params.get("y") is None:
                return {**deferred,
                        "reason": reason or "targeted action lacks control or coordinates"}
        return {
            "decision": "EXECUTE", "action": action,
            "choice_id": choice,
            "reason": reason,
        }


class BlockIdentityJudge:
    """Text alignment of the recorded region tables of two known interfaces."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger
        self.last_raw_response = ""

    def align_regions(self, interface_a: str, regions_a,
                      interface_b: str, regions_b) -> Optional[Dict[str, Any]]:
        """Return a validated request-local correspondence between two tables."""
        self.last_raw_response = ""
        if self.agent is None or not regions_a or not regions_b:
            return None
        prompt = build_region_correspondence_prompt(
            interface_a, regions_a, interface_b, regions_b)
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "region_identity", prompt, [],
                self.ledger, max_attempts=1)
        except Exception as exc:
            logger.warning("region correspondence failed: %s", exc)
            return None
        self.last_raw_response = str(response or "")
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            return None
        a_labels = {str(row.get("region") or "") for row in regions_a}
        b_labels = {str(row.get("region") or "") for row in regions_b}
        pairs = parsed.get("same_regions")
        final_a = parsed.get("interface_a_final_regions")
        final_b = parsed.get("interface_b_final_regions")
        if not isinstance(pairs, list) or not isinstance(final_a, list) \
                or not isinstance(final_b, list):
            return None
        used_a, used_b, shared = set(), set(), set()
        clean_pairs = []
        for row in pairs:
            if not isinstance(row, dict):
                return None
            shared_label = str(row.get("same_region") or "")
            a_label = str(row.get("interface_a_region") or "")
            b_label = str(row.get("interface_b_region") or "")
            if (not shared_label.startswith("S") or shared_label in shared
                    or a_label not in a_labels or b_label not in b_labels
                    or a_label in used_a or b_label in used_b):
                return None
            shared.add(shared_label)
            used_a.add(a_label)
            used_b.add(b_label)
            clean_pairs.append({
                "same_region": shared_label,
                "interface_a_region": a_label,
                "interface_b_region": b_label,
            })
        expected_a = (a_labels - used_a) | shared
        expected_b = (b_labels - used_b) | shared
        if (len(final_a) != len(set(map(str, final_a)))
                or len(final_b) != len(set(map(str, final_b)))
                or set(map(str, final_a)) != expected_a
                or set(map(str, final_b)) != expected_b):
            return None
        return {
            "same_regions": clean_pairs,
            "interface_a_final_regions": list(map(str, final_a)),
            "interface_b_final_regions": list(map(str, final_b)),
        }

    def align_region_partitions(
        self, interface_a: str, regions_a, interface_b: str, regions_b,
        screenshots=None, triggering_action: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Return a validated set-to-set mapping for one fresh PageMap."""
        self.last_raw_response = ""
        if self.agent is None or not regions_b:
            return None
        screenshot_bytes = list(screenshots or [])
        images = []
        if len(screenshot_bytes) == 2 and all(screenshot_bytes):
            images = [_img_arr(value) for value in screenshot_bytes]
        prompt = build_region_partition_mapping_prompt(
            interface_a, regions_a, interface_b, regions_b,
            has_screenshots=bool(images),
            triggering_action=triggering_action)
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "region_partition_mapping", prompt, images,
                self.ledger, max_attempts=1)
        except Exception as exc:
            logger.warning("region partition mapping failed: %s", exc)
            return None
        self.last_raw_response = str(response or "")
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            return None
        a_labels = {str(row.get("region") or "") for row in regions_a}
        b_labels = {str(row.get("region") or "") for row in regions_b}
        matches = parsed.get("matches")
        new_current = parsed.get("new_current_regions")
        unresolved = parsed.get("unresolved_current_regions")
        if not isinstance(matches, list) or not isinstance(new_current, list) \
                or not isinstance(unresolved, list):
            return None
        used_a, used_b = set(), set()
        clean_matches = []
        for row in matches:
            if not isinstance(row, dict):
                return None
            known = [str(value) for value in row.get("known_regions") or []]
            current = [str(value) for value in row.get("current_regions") or []]
            if (not known or not current or len(known) != len(set(known))
                    or len(current) != len(set(current))
                    or not set(known) <= a_labels
                    or not set(current) <= b_labels
                    or used_a.intersection(known)
                    or used_b.intersection(current)):
                return None
            used_a.update(known)
            used_b.update(current)
            clean_matches.append({
                "known_regions": known,
                "current_regions": current,
                "reason": str(row.get("reason") or "")[:240],
            })
        clean_new = [str(value) for value in new_current]
        clean_unresolved = [str(value) for value in unresolved]
        if (len(clean_new) != len(set(clean_new))
                or len(clean_unresolved) != len(set(clean_unresolved))
                or set(clean_new).intersection(clean_unresolved)
                or used_b.intersection(clean_new)
                or used_b.intersection(clean_unresolved)
                or used_b | set(clean_new) | set(clean_unresolved) != b_labels):
            return None
        return {
            "matches": clean_matches,
            "new_current_regions": clean_new,
            "unresolved_current_regions": clean_unresolved,
            "unmatched_known_regions": sorted(a_labels - used_a),
        }

# ── App-focus guard ───────────────────────────────────────────────────────

# 通用 app-focus：只问"是否还在目标应用内",**不描述任何系统类型**(安卓/Linux)。系统是
# 固定的(一个 VM 一个系统、不会中途变)、跟"在不在 app 内"无关;之前分两套 + is_touch 选择,
# docker 桌面被 is_touch 判成 True → 套了安卓版"这是安卓手机截图"→ VLM 顺着把 Ubuntu 桌面
# 说成"安卓桌面"→ 误 OFF-APP。一套通用 prompt 通吃桌面/移动,不给 VLM 错的系统前提。
