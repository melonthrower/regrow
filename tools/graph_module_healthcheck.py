#!/usr/bin/env python3
"""Graph exploration module health checks.

This script validates core graph-exploration utilities with deterministic,
synthetic fixtures so issues can be localized quickly.

Coverage focuses on:
- global_uid stability
- system UI blacklist detection
- unvisited-element partitioning
- list-group detection
- structure-hash isomorphism checks
- data-list skip bookkeeping
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from gui_rewalk.src.core.graph.exploration_memory import (
    ExplorationMemory,
    compute_global_uid,
    compute_structure_hash,
    detect_list_groups,
    is_system_ui_element,
)


@dataclass
class CheckResult:
    name: str
    passed: bool
    details: Dict[str, Any]


def _make_elem(
    *,
    elem_id: str,
    tag: str,
    name: str = "",
    text: str = "",
    x: int = 0,
    y: int = 0,
    w: int = 100,
    h: int = 30,
    uid: str = "",
) -> Dict[str, Any]:
    return {
        "id": elem_id,
        "tag": tag,
        "name": name,
        "text": text,
        "screen_x": x,
        "screen_y": y,
        "width": w,
        "height": h,
        "global_uid": uid,
    }


def check_uid_stability_named() -> CheckResult:
    uid1 = compute_global_uid(
        app_name="setting",
        role="push-button",
        name="Network",
        text="",
        screen_x=120,
        screen_y=180,
        width=140,
        height=30,
        window_rect=(100, 100, 1200, 800),
    )
    uid2 = compute_global_uid(
        app_name="setting",
        role="push-button",
        name="Network",
        text="",
        screen_x=420,
        screen_y=520,
        width=140,
        height=30,
        window_rect=(80, 80, 1600, 900),
    )
    passed = uid1 == uid2
    return CheckResult(
        name="uid_stability_named_element",
        passed=passed,
        details={"uid1": uid1, "uid2": uid2},
    )


def check_uid_quadrant_unnamed() -> CheckResult:
    uid_tl = compute_global_uid(
        app_name="setting",
        role="button",
        name="",
        text="",
        screen_x=120,
        screen_y=120,
        width=30,
        height=30,
        window_rect=(0, 0, 1000, 1000),
    )
    uid_br = compute_global_uid(
        app_name="setting",
        role="button",
        name="",
        text="",
        screen_x=880,
        screen_y=880,
        width=30,
        height=30,
        window_rect=(0, 0, 1000, 1000),
    )
    passed = uid_tl != uid_br
    return CheckResult(
        name="uid_quadrant_change_unnamed_element",
        passed=passed,
        details={"uid_tl": uid_tl, "uid_br": uid_br},
    )


def check_system_ui_blacklist() -> CheckResult:
    close_btn = _make_elem(elem_id="a", tag="push-button", name="Close", x=960, y=10)
    corner_btn = _make_elem(elem_id="b", tag="button", name="", x=955, y=5, w=30, h=30)
    normal_btn = _make_elem(elem_id="c", tag="push-button", name="Save", x=100, y=200)

    close_hit = is_system_ui_element(close_btn, window_rect=(0, 0, 1000, 700))
    corner_hit = is_system_ui_element(corner_btn, window_rect=(0, 0, 1000, 700))
    normal_hit = is_system_ui_element(normal_btn, window_rect=(0, 0, 1000, 700))

    passed = close_hit and corner_hit and (not normal_hit)
    return CheckResult(
        name="system_ui_blacklist_detection",
        passed=passed,
        details={
            "close_hit": close_hit,
            "corner_hit": corner_hit,
            "normal_hit": normal_hit,
        },
    )


def check_filter_unvisited_partition() -> CheckResult:
    memory = ExplorationMemory()

    visited_uid = "visited_123"
    memory.mark_visited(visited_uid)

    elems = [
        _make_elem(elem_id="1", tag="push-button", name="Close", uid="close_uid", x=990, y=5),
        _make_elem(elem_id="2", tag="label", name="Network", uid=visited_uid, x=100, y=120),
        _make_elem(elem_id="3", tag="push-button", name="Wi-Fi", uid="new_uid", x=120, y=220),
    ]

    actionable, memory_filtered, blacklisted = memory.filter_unvisited(
        elems, window_rect=(0, 0, 1000, 700)
    )

    passed = (
        len(actionable) == 1
        and len(memory_filtered) == 1
        and len(blacklisted) == 1
        and actionable[0]["id"] == "3"
        and memory.total_filtered == 1
        and memory.total_blacklisted == 1
    )

    return CheckResult(
        name="filter_unvisited_partition",
        passed=passed,
        details={
            "actionable_ids": [e["id"] for e in actionable],
            "memory_filtered_ids": [e["id"] for e in memory_filtered],
            "blacklisted_ids": [e["id"] for e in blacklisted],
            "total_filtered": memory.total_filtered,
            "total_blacklisted": memory.total_blacklisted,
        },
    )


def check_detect_list_groups() -> CheckResult:
    elems: List[Dict[str, Any]] = []
    for i in range(6):
        elems.append(_make_elem(elem_id=f"row_{i}", tag="label", name=f"item_{i}"))
    elems.append(_make_elem(elem_id="x", tag="push-button", name="Apply"))

    groups = detect_list_groups(elems)
    passed = len(groups) >= 1 and len(groups[0]) == 6

    return CheckResult(
        name="detect_list_groups_consecutive",
        passed=passed,
        details={
            "group_count": len(groups),
            "group_sizes": [len(g) for g in groups],
        },
    )


def _mock_struct(tag_counts: List[Tuple[str, int]]) -> List[Dict[str, Any]]:
    output: List[Dict[str, Any]] = []
    idx = 0
    for tag, count in tag_counts:
        for _ in range(count):
            output.append({"tag": tag, "name": f"n{idx}", "text": f"t{idx}"})
            idx += 1
    return output


def check_structure_hash_isomorphism() -> CheckResult:
    page_a = _mock_struct([("label", 6), ("push-button", 2), ("icon", 1)])
    page_b = _mock_struct([("label", 6), ("push-button", 2), ("icon", 1)])
    page_c = _mock_struct([("label", 4), ("push-button", 3), ("icon", 1)])

    hash_a = compute_structure_hash(page_a)
    hash_b = compute_structure_hash(page_b)
    hash_c = compute_structure_hash(page_c)

    passed = (hash_a == hash_b) and (hash_a != hash_c)

    return CheckResult(
        name="structure_hash_isomorphism",
        passed=passed,
        details={"hash_a": hash_a, "hash_b": hash_b, "hash_c": hash_c},
    )


def check_mark_data_list_visited() -> CheckResult:
    memory = ExplorationMemory()
    items = [
        _make_elem(elem_id=f"i{i}", tag="label", name=f"item{i}", uid=f"uid{i}")
        for i in range(6)
    ]

    skipped = memory.mark_data_list_visited(items, keep_first_n=2)

    expected_visited = {"uid2", "uid3", "uid4", "uid5"}
    passed = skipped == 4 and memory.total_list_skipped == 4 and expected_visited.issubset(
        memory.global_visited_uids
    )

    return CheckResult(
        name="mark_data_list_visited",
        passed=passed,
        details={
            "skipped": skipped,
            "total_list_skipped": memory.total_list_skipped,
            "visited_tail": sorted(expected_visited),
        },
    )


def run_all_checks() -> Dict[str, Any]:
    checks = [
        check_uid_stability_named(),
        check_uid_quadrant_unnamed(),
        check_system_ui_blacklist(),
        check_filter_unvisited_partition(),
        check_detect_list_groups(),
        check_structure_hash_isomorphism(),
        check_mark_data_list_visited(),
    ]

    passed = [c for c in checks if c.passed]
    failed = [c for c in checks if not c.passed]

    return {
        "summary": {
            "total": len(checks),
            "passed": len(passed),
            "failed": len(failed),
            "all_passed": len(failed) == 0,
        },
        "checks": [
            {
                "name": c.name,
                "passed": c.passed,
                "details": c.details,
            }
            for c in checks
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run graph exploration module health checks")
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Print JSON report only",
    )
    args = parser.parse_args()

    try:
        report = run_all_checks()
        if args.json_only:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["summary"]["all_passed"] else 1

        print("=" * 72)
        print("Graph Exploration Module Health Check")
        print("=" * 72)
        print(
            f"Total: {report['summary']['total']} | "
            f"Passed: {report['summary']['passed']} | "
            f"Failed: {report['summary']['failed']}"
        )
        print("-" * 72)

        for item in report["checks"]:
            status = "PASS" if item["passed"] else "FAIL"
            print(f"[{status}] {item['name']}")
            print(f"       details: {json.dumps(item['details'], ensure_ascii=False)}")

        print("-" * 72)
        print("JSON report:")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["summary"]["all_passed"] else 1

    except Exception:
        print("Health check execution failed with exception:")
        print(traceback.format_exc())
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
