"""Conservative engine-independent recognition of post-click revisit frames."""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _name(element: Any) -> str:
    return _norm(element.get("name") if isinstance(element, dict)
                 else getattr(element, "name", ""))


def _template(element: Any):
    if isinstance(element, dict):
        return element.get("_template") or element.get("template")
    return getattr(element, "_template", None)


def candidate_payloads(candidate_ids: Iterable[str], registry,
                       descriptor_fn: Callable[[str], Optional[Dict[str, Any]]],
                       *, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Build ordered text candidates with separately held visual evidence."""
    payloads = []
    candidate_ids = list(dict.fromkeys(str(item) for item in candidate_ids))
    if limit is not None:
        candidate_ids = candidate_ids[:max(0, int(limit))]
    for sid in candidate_ids:
        descriptor = descriptor_fn(sid) or {}
        known_path = getattr(registry, "known_path", None)
        screenshot_path = known_path(sid) if callable(known_path) else None
        payloads.append({
            "sid": sid,
            "descriptor": descriptor,
            "screenshot_path": str(screenshot_path or ""),
        })
    return payloads


def confirm_arrival(state_data: Dict[str, Dict[str, Any]], registry, reloc,
                    candidate_ids: Iterable[str], shot: bytes, judge,
                    descriptor_fn: Callable[[str], Optional[Dict[str, Any]]],
                    transition=None, current_observation=None, *,
                    fallback_candidate_ids: Optional[Iterable[str]] = None
                    ) -> Tuple[Optional[str], str]:
    """Judge every local candidate, then expand to all supplied pages on NEW."""
    candidate_ids = list(dict.fromkeys(
        str(item) for item in candidate_ids))
    fallback_ids = list(dict.fromkeys(
        [*candidate_ids, *(str(item) for item in
                           (fallback_candidate_ids or []))]))
    if not candidate_ids:
        candidate_ids = list(fallback_ids)
    if not shot or not candidate_ids:
        return None, "no-decision:empty candidate set or screenshot"

    payloads = candidate_payloads(candidate_ids, registry, descriptor_fn)
    try:
        choice = judge.which_page(
            shot, payloads, transition=transition,
            current_observation=current_observation)
    except TypeError as exc:
        if "current_observation" not in str(exc):
            raise
        choice = judge.which_page(shot, payloads, transition=transition)
    reason = str(getattr(judge, "last_reason", "") or "")
    if choice in {item["sid"] for item in payloads}:
        return choice, f"vlm:{choice}:{reason}"

    if fallback_ids != candidate_ids:
        expanded = candidate_payloads(fallback_ids, registry, descriptor_fn)
        try:
            choice = judge.which_page(
                shot, expanded, transition=transition,
                current_observation=current_observation)
        except TypeError as exc:
            if "current_observation" not in str(exc):
                raise
            choice = judge.which_page(shot, expanded, transition=transition)
        reason = str(getattr(judge, "last_reason", "") or "")
        if choice in {item["sid"] for item in expanded}:
            return choice, f"global-vlm:{choice}:{reason}"
        return None, f"vlm:NEW:all-pages:{reason}"
    return None, f"vlm:NEW:{reason or 'invalid candidate choice'}"


__all__ = ["candidate_payloads", "confirm_arrival"]
