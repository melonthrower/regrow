"""VLM choice of one click-only exploration target."""

from __future__ import annotations

import logging
from typing import Any, Dict

from .common import _img_arr, _parse_json
from ..action_space import is_android, normalize_native_action
from ..prompts.exploration import (
    build_explorer_prompt,
    build_explorer_repair_prompt,
)

logger = logging.getLogger(__name__)


def _choice_name(context: Dict[str, Any], choice_id: str) -> str:
    for item in context.get("pending_buttons") or []:
        if str(item.get("choice_id") or "") == str(choice_id or ""):
            return str(item.get("name") or choice_id)
    return str(choice_id or "button")


class ExplorerAgent:
    """Choose one prompt-local click; durable identities stay framework-owned."""

    def __init__(self, agent, ledger=None, coverage_reviewer=None):
        self.agent = agent
        self.ledger = ledger
        self.coverage_reviewer = coverage_reviewer
        self.last_reason = ""
        self.last_raw_responses = []

    def _call(self, screenshot_bytes: bytes, prompt: str, *, use_cache: bool):
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "explorer", prompt, [_img_arr(screenshot_bytes)],
                self.ledger, max_attempts=1, use_response_cache=use_cache)
        except Exception as exc:
            logger.warning("explorer decision failed: %s", exc)
            self.last_reason = f"explorer failed: {exc}"[:200]
            return None
        self.last_raw_responses.append(str(response or ""))
        parsed = _parse_json(response)
        return parsed if isinstance(parsed, dict) else None

    def _validate(
            self, parsed: Dict[str, Any] | None, context: Dict[str, Any], *,
            platform: str) -> tuple[Dict[str, Any], list[str]]:
        pending = {
            str(item.get("choice_id") or ""): item
            for item in context.get("pending_buttons") or []
            if isinstance(item, dict) and str(item.get("choice_id") or "")
        }
        verified_rows = [
            *(context.get("verified_buttons") or []),
            *(context.get("shared_verified_buttons") or []),
        ]
        verified = {
            str(item.get("verified_id") or ""): item
            for item in verified_rows
            if isinstance(item, dict) and str(item.get("verified_id") or "")
        }
        errors: list[str] = []
        decision: Dict[str, Any] = {
            "covered": [], "semantic_only": [], "next_action": None,
        }
        if not isinstance(parsed, dict):
            return decision, ["The response was not a valid JSON object."]
        if "finished_buttons" in parsed:
            errors.append(
                "finished_buttons is unavailable in the current click-only "
                "exploration mode.")
        if "decision" in parsed or "next" in parsed:
            errors.append(
                "Do not return EXECUTE or DONE; the framework computes area "
                "completion from the button results.")

        resolved: set[str] = set()
        for item in parsed.get("covered") or []:
            if not isinstance(item, dict):
                errors.append("Each covered result must be an object.")
                continue
            representative = str(item.get("by_verified") or "")
            reason = str(item.get("reason") or "").strip()
            choices = [str(value) for value in item.get("choice_ids") or []]
            item_errors = []
            if not reason:
                item_errors.append("covered is missing a reason")
            if representative not in verified:
                item_errors.append(
                    f"covered references unknown verified_id {representative!r}")
            invalid = [choice for choice in choices if choice not in pending]
            if not choices or invalid:
                item_errors.append(
                    f"covered contains unknown or empty choice_ids {invalid!r}")
            representative_choice = str(
                (verified.get(representative) or {}).get("choice_id") or "")
            if representative_choice and representative_choice in choices:
                item_errors.append(
                    "covered cannot use the same button as its own representative")
            overlap = resolved.intersection(choices)
            if overlap:
                item_errors.append(
                    f"choice_ids {sorted(overlap)!r} were classified more than once")
            if item_errors:
                errors.extend(
                    f"{_choice_name(context, choices[0] if choices else '')}: {error}."
                    for error in item_errors)
                continue
            resolved.update(choices)
            decision["covered"].append({
                "choice_ids": choices,
                "by_verified": representative,
                "reason": reason,
            })

        for item in parsed.get("semantic_only") or []:
            if not isinstance(item, dict):
                errors.append(
                    "Each semantic_only result must contain choice_id and reason.")
                continue
            choice = str(item.get("choice_id") or "")
            reason = str(item.get("reason") or "").strip()
            item_errors = []
            if choice not in pending:
                item_errors.append(f"unknown choice_id {choice!r}")
            if not reason:
                item_errors.append("semantic_only is missing a reason")
            if choice in resolved:
                item_errors.append("the button was classified more than once")
            if item_errors:
                errors.extend(
                    f"{_choice_name(context, choice)}: {error}."
                    for error in item_errors)
                continue
            resolved.add(choice)
            decision["semantic_only"].append({
                "choice_id": choice, "reason": reason,
            })

        raw_action = parsed.get("next_action")
        remaining = set(pending) - resolved
        if raw_action is None:
            if remaining:
                errors.append(
                    "next_action is null but unresolved buttons remain: "
                    + ", ".join(
                        f"{choice} ({_choice_name(context, choice)})"
                        for choice in sorted(remaining)))
            return decision, errors
        if not isinstance(raw_action, dict):
            errors.append("next_action must be an object or null.")
            return decision, errors
        choice = str(raw_action.get("choice_id") or "")
        reason = str(raw_action.get("reason") or "").strip()
        expected = "click" if is_android(platform) else "CLICK"
        action_type = str(raw_action.get("action_type") or "")
        action_errors: list[str] = []
        if not reason:
            action_errors.append(
                f"{_choice_name(context, choice)}: next_action is missing a reason.")
        if action_type != expected:
            action_errors.append(
                f"next_action must use the only available action {expected}.")
        if choice not in pending:
            action_errors.append(
                f"next_action references unknown choice_id {choice!r}.")
        elif choice in resolved:
            action_errors.append(
                f"{_choice_name(context, choice)} was classified and selected again.")
        normalized, action_error = normalize_native_action(
            {"action_type": expected}, platform=platform)
        if action_error:
            action_errors.append(action_error)
        errors.extend(action_errors)
        if action_errors:
            return decision, errors
        decision["next_action"] = {
            "action": normalized,
            "choice_id": choice,
            "reason": reason,
        }
        return decision, errors

    def _review_coverage(
            self, decision: Dict[str, Any], context: Dict[str, Any],
            screenshot_bytes: bytes) -> tuple[Dict[str, Any], list[str]]:
        """Require independent agreement for any source-local coverage claim."""
        pending = {
            str(item.get("choice_id") or ""): item
            for item in context.get("pending_buttons") or []
            if isinstance(item, dict)
        }
        verified_rows = [
            *(context.get("verified_buttons") or []),
            *(context.get("shared_verified_buttons") or []),
        ]
        verified = {
            str(item.get("verified_id") or ""): item
            for item in verified_rows if isinstance(item, dict)
        }
        accepted = []
        errors = []
        for item in decision.get("covered") or []:
            representative = verified.get(str(item.get("by_verified") or "")) or {}
            accepted_choices = []
            for choice_id in item.get("choice_ids") or []:
                target = pending.get(str(choice_id)) or {}
                name = _choice_name(context, str(choice_id))
                if not callable(self.coverage_reviewer):
                    accepted_choices.append(str(choice_id))
                    continue
                actual_results = []
                for attempt in representative.get("attempts") or []:
                    if not isinstance(attempt, dict) or not attempt.get("verified"):
                        continue
                    result = (
                        attempt.get("actual_result")
                        or attempt.get("target_page_name")
                        or attempt.get("outcome")
                    )
                    if result:
                        actual_results.append(str(result))
                review = self.coverage_reviewer(screenshot_bytes, {
                    "current_interface": context.get("current_interface"),
                    "pending_control": target.get("name"),
                    "pending_purpose": target.get("description"),
                    "pending_expected_effect": "",
                    "representative_control": representative.get("name"),
                    "representative_actual_results": actual_results,
                })
                if str((review or {}).get("verdict") or "") == "same_result":
                    accepted_choices.append(str(choice_id))
                else:
                    reason = str((review or {}).get("reason") or
                                 "equivalence was not established")
                    errors.append(
                        f"{name}: independent coverage review rejected this "
                        f"claim ({reason}).")
            if accepted_choices:
                accepted.append({
                    "choice_ids": accepted_choices,
                    "by_verified": str(item.get("by_verified") or ""),
                    "reason": str(item.get("reason") or ""),
                })
        reviewed = dict(decision)
        reviewed["covered"] = accepted
        return reviewed, errors

    @staticmethod
    def _combine(first: Dict[str, Any], repair: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "covered": list(first.get("covered") or [])
            + list(repair.get("covered") or []),
            "semantic_only": list(first.get("semantic_only") or [])
            + list(repair.get("semantic_only") or []),
            "next_action": (
                ({
                    "action_type": str(
                        (repair.get("next_action") or {}).get("action", {}).get(
                            "action_type") or ""),
                    "choice_id": str(
                        (repair.get("next_action") or {}).get("choice_id") or ""),
                    "reason": str(
                        (repair.get("next_action") or {}).get("reason") or ""),
                }) if repair.get("next_action") else None),
        }

    def choose(self, screenshot_bytes: bytes, context: Dict[str, Any], *,
               platform: str) -> Dict[str, Any]:
        self.last_reason = ""
        self.last_raw_responses = []
        pending = [
            item for item in context.get("pending_buttons") or []
            if isinstance(item, dict) and str(item.get("choice_id") or "")
        ]
        if self.agent is None or not screenshot_bytes or not pending:
            self.last_reason = "explorer unavailable"
            return {}

        parsed = self._call(
            screenshot_bytes, build_explorer_prompt(context, platform=platform),
            use_cache=True)
        first, errors = self._validate(parsed, context, platform=platform)
        first, coverage_errors = self._review_coverage(
            first, context, screenshot_bytes)
        errors.extend(coverage_errors)
        if not errors:
            return first
        # A bad coverage reference must not discard an independently valid
        # executable action. Invalid classifications were already omitted by
        # _validate, so their buttons remain pending on the next visit.
        if first.get("next_action"):
            self.last_reason = "; ".join(errors)[:400]
            return first

        resolved = {
            choice for item in first.get("covered") or []
            for choice in item.get("choice_ids") or []
        } | {
            str(item.get("choice_id") or "")
            for item in first.get("semantic_only") or []
        }
        repair_pending = [
            item for item in pending
            if str(item.get("choice_id") or "") not in resolved
        ]
        repair_context = dict(context)
        repair_context["pending_buttons"] = repair_pending
        repaired_raw = self._call(
            screenshot_bytes,
            build_explorer_repair_prompt(
                context, platform=platform, errors=errors,
                pending_buttons=repair_pending),
            use_cache=False)
        repaired, repair_errors = self._validate(
            repaired_raw, repair_context, platform=platform)
        repaired, repaired_coverage_errors = self._review_coverage(
            repaired, repair_context, screenshot_bytes)
        repair_errors.extend(repaired_coverage_errors)
        if repair_errors:
            self.last_reason = "; ".join(repair_errors)[:400]
            # Keep independently valid classifications from the first response.
            # They have already passed the framework validator; discarding them
            # makes the next visit repeat resolved work merely because a separate
            # button still lacked an executable decision.
            if first.get("covered") or first.get("semantic_only"):
                return first
            return {}
        combined_raw = self._combine(first, repaired)
        combined, combined_errors = self._validate(
            combined_raw, context, platform=platform)
        combined, combined_coverage_errors = self._review_coverage(
            combined, context, screenshot_bytes)
        combined_errors.extend(combined_coverage_errors)
        if combined_errors:
            self.last_reason = "; ".join(combined_errors)[:400]
            if combined.get("covered") or combined.get("semantic_only"):
                return combined
            return {}
        return combined


__all__ = ["ExplorerAgent"]
