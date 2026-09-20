# Unmodified scoring functions extracted from copied core/explore/regions.py.
# Only unused ledger imports removed; no Page/State dependency.
"""Cross-page canonical Region identity and reviewed operation reuse."""

from __future__ import annotations

from difflib import SequenceMatcher
import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple



def _key(value: str) -> str:
    return " ".join(str(value or "").casefold().replace("_", " ").split())


def _text_tokens(value: str) -> List[str]:
    return re.findall(
        r"[a-z0-9]+|[\u4e00-\u9fff]",
        str(value or "").casefold().replace("_", " "),
    )


def _text_similarity(left: str, right: str) -> float:
    left_tokens = _text_tokens(left)
    right_tokens = _text_tokens(right)
    if not left_tokens or not right_tokens:
        return 0.0
    return SequenceMatcher(None, left_tokens, right_tokens).ratio()


def _value(item: Any, name: str, default: str = "") -> str:
    if isinstance(item, Mapping):
        return str(item.get(name) or default)
    return str(getattr(item, name, default) or default)


def _operation_similarity(left: Any, right: Any) -> float:
    for field in ("action", "scope", "direction"):
        if _key(_value(left, field)) != _key(_value(right, field)):
            return 0.0
    left_target = _value(left, "target")
    right_target = _value(right, "target")
    similarity = _text_similarity(left_target, right_target)
    left_element, right_element = _value(left, "element"), _value(right, "element")
    if left_element and right_element:
        similarity = max(similarity, _text_similarity(left_element, right_element))
    left_tokens = _text_tokens(left_target)
    right_tokens = _text_tokens(right_target)
    if (left_tokens and right_tokens and left_tokens[0] != right_tokens[0]
            and left_tokens[1:] == right_tokens[1:]):
        similarity = min(similarity, 0.25)
    return similarity


def _operation_signature(item: Any) -> Tuple[str, str, str, str]:
    return (
        _key(_value(item, "action")),
        _key(_value(item, "scope")),
        _key(_value(item, "direction")),
        _key(_value(item, "target")),
    )


def _has_exact_operation_overlap(
    left_operations: Sequence[Any],
    right_operations: Sequence[Any],
) -> bool:
    left = {
        _operation_signature(item) for item in left_operations
    }
    right = {
        _operation_signature(item) for item in right_operations
    }
    return bool(left & right)


def _anchor_evidence(left_operations, right_operations):
    # Repeated labels and several gestures on one control are one anchor, not
    # several independent votes for component identity.
    def groups(operations):
        result = {}
        for operation in operations:
            key = (_key(_value(operation, "element") or _value(operation, "target")),
                   _key(_value(operation, "scope")))
            result.setdefault(key, []).append(operation)
        return list(result.values())

    left, right = groups(left_operations), groups(right_operations)

    def common_name_tokens(control_groups):
        # Words shared by every distinct control describe the group, not the
        # individual label. Infer them locally; no widget/app vocabulary.
        if len(control_groups) < 3:
            return set()
        names = [set(_text_tokens(_value(group[0], "element")))
                 for group in control_groups]
        return set.intersection(*names)

    left_common, right_common = common_name_tokens(left), common_name_tokens(right)

    def label_similarity(a, b):
        raw = _text_similarity(a, b)
        a_tokens = [t for t in _text_tokens(a) if t not in left_common]
        b_tokens = [t for t in _text_tokens(b) if t not in right_common]
        if a_tokens and b_tokens:
            return max(raw, SequenceMatcher(None, a_tokens, b_tokens).ratio())
        return raw

    def similarity(left, right):
        if any(_key(_value(left, field)) != _key(_value(right, field))
               for field in ("action", "scope", "direction")):
            return 0.0
        left_name, right_name = _value(left, "element"), _value(right, "element")
        if left_name and right_name:
            left_names = left.get("element_names", [left_name]) if isinstance(left, Mapping) else [left_name]
            right_names = right.get("element_names", [right_name]) if isinstance(right, Mapping) else [right_name]
            label_score = max((label_similarity(a, b) for a in left_names for b in right_names), default=0.0)
            return .75 * label_score + .25 * _operation_similarity(left, right)
        return _operation_similarity(left, right)

    edges = sorted(((max(similarity(a, b) for a in group_a for b in group_b), i, j)
                    for i, group_a in enumerate(left) for j, group_b in enumerate(right)), reverse=True)
    used_left, used_right, scores = set(), set(), []
    for value, i, j in edges:
        if value < .6:
            break
        if i not in used_left and j not in used_right:
            used_left.add(i); used_right.add(j); scores.append(value)
    denominator = max(len(left), len(right), 1)
    return sum(scores) / denominator, len(scores) / denominator, len(scores), len(left), len(right)


def _candidate_recall_score(
    *, left_name: str, left_summary: str, left_operations: Sequence[Any],
    right_name: str, right_summary: str, right_operations: Sequence[Any],
) -> float:
    _, coverage, matched, left_count, right_count = _anchor_evidence(left_operations, right_operations)
    if left_count or right_count:
        required = 1 if max(left_count, right_count) == 1 else 2
        if matched < required or coverage < .5:
            return 0.0
    return region_card_similarity(left_name=left_name, left_summary=left_summary,
        left_operations=left_operations, right_name=right_name,
        right_summary=right_summary, right_operations=right_operations)


def region_card_similarity(
    *, left_name: str, left_summary: str, left_operations: Sequence[Any],
    right_name: str, right_summary: str, right_operations: Sequence[Any],
) -> float:
    """Candidate ranking only: display names cannot dominate control evidence."""
    name_score = _text_similarity(left_name, right_name)
    summary_score = _text_similarity(left_summary, right_summary)
    if not left_operations and not right_operations:
        return .10 * name_score + .90 * summary_score
    anchors, _, _, _, _ = _anchor_evidence(left_operations, right_operations)
    return .05 * name_score + .20 * summary_score + .75 * anchors
