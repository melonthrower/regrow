"""Conservative engine-independent recognition of post-click revisit frames."""
from __future__ import annotations

from collections import Counter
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
                       *, limit: int = 5) -> List[Dict[str, Any]]:
    """Build a bounded current-order candidate list from durable text only."""
    payloads = []
    for sid in list(dict.fromkeys(str(item) for item in candidate_ids))[:limit]:
        descriptor = descriptor_fn(sid) or {}
        payloads.append({"sid": sid, "descriptor": descriptor})
    return payloads


def confirm_arrival(state_data: Dict[str, Dict[str, Any]], registry, reloc,
                    candidate_ids: Iterable[str], shot: bytes, judge,
                    descriptor_fn: Callable[[str], Optional[Dict[str, Any]]],
                    transition=None, *, max_candidates: int = 5
                    ) -> Tuple[Optional[str], str]:
    """Return a uniquely confirmed old state, or an explicit abstention reason."""
    candidate_ids = list(dict.fromkeys(
        str(item) for item in candidate_ids))[:max_candidates]
    if not shot or not candidate_ids:
        return None, "no-decision:empty candidate set or screenshot"

    common = set(getattr(registry, "common_buttons", lambda: frozenset())())
    name_counts = Counter()
    per_state = {}
    for sid in candidate_ids:
        elements = list((state_data.get(sid) or {}).get("elements") or [])
        names = {_name(element) for element in elements}
        names.discard("")
        per_state[sid] = elements
        name_counts.update(names)

    scores = []
    for sid in candidate_ids:
        hits = []
        for element in per_state.get(sid, []):
            name = _name(element)
            template = _template(element)
            if (not name or name in common or name_counts[name] != 1
                    or template is None):
                continue
            try:
                match = reloc.relocate_unique(template, shot)
            except Exception:
                match = None
            if match is not None:
                hits.append((name, float(match[2])))
        scores.append((len(hits), sum(score for _name, score in hits), sid, hits))
    scores.sort(key=lambda item: (-item[0], -item[1],
                                  candidate_ids.index(item[2])))
    # Two independent distinctive templates are required for local proof.
    if scores and scores[0][0] >= 2:
        runner_up = scores[1][0] if len(scores) > 1 else 0
        if scores[0][0] > runner_up:
            sid = scores[0][2]
            names = ", ".join(name for name, _score in scores[0][3][:4])
            return sid, f"template:unique support ({scores[0][0]}: {names})"

    payloads = candidate_payloads(
        candidate_ids, registry, descriptor_fn, limit=max_candidates)
    choice = judge.which_page(shot, payloads, transition=transition)
    reason = str(getattr(judge, "last_reason", "") or "")
    if choice == "NEW":
        return None, f"vlm:NEW:{reason}"
    if choice not in {item["sid"] for item in payloads}:
        return None, "vlm:NEW:invalid candidate choice"
    return choice, f"vlm:{choice}:{reason}"


__all__ = ["candidate_payloads", "confirm_arrival"]
