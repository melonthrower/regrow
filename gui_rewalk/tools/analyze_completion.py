"""Offline completion analysis CLI.

Reads a saved ``graph.json`` and prints a CompletionReport without
running any exploration.  Also writes ``completion_report.json`` next
to the input graph (or at ``--output``) so the report is captured
alongside the data it describes.

Usage::

    python -m gui_rewalk.tools.analyze_completion <graph.json>
    python -m gui_rewalk.tools.analyze_completion <graph.json> --root <state_id>
    python -m gui_rewalk.tools.analyze_completion <graph.json> --json-only
    python -m gui_rewalk.tools.analyze_completion <graph.json> --output <dir-or-file.json>

The CLI is read-only with respect to the input graph.  The accompanying
report is intentionally written next to the source so future runs can
diff against historical reports.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from typing import Any, Dict

# Make ``gui_rewalk`` importable when run as a plain script.
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from gui_rewalk.src.core.graph.completion import (  # noqa: E402
    CompletionReport,
    evaluate_completion,
)
from gui_rewalk.src.core.graph.state_graph import StateGraph  # noqa: E402


# -- Pretty printer (plain stdout, no rich dependency) -----------------------

def _bar(label: str, value: int, total: int, width: int = 30) -> str:
    pct = (value / total) if total else 0.0
    filled = int(pct * width)
    bar = "#" * filled + "-" * max(0, width - filled)
    return f"  {label:<32} {value:>5} / {total:<5}  [{bar}]  {pct * 100:5.1f}%"


def print_report(report: CompletionReport) -> None:
    print()
    print("=" * 72)
    status_tag = report.status.upper()
    print(f"  Completion Status: {status_tag}")
    print(f"  Root state:        {report.root_state_id[:16] or '<none>'}")
    if report.root_selection_reason:
        print(f"  Root selection:    {report.root_selection_reason}")
    if report.status_reasons:
        print("  Reasons:")
        for r in report.status_reasons:
            print(f"    - {r}")
    print("=" * 72)

    # Root-candidate transparency: only show when there is genuine ambiguity
    # (more than one candidate).  Single-candidate cases need no commentary.
    if len(report.root_candidates) > 1:
        print("\n  Root candidates (executed_reachable count if used as root):")
        print(f"    sel  {'state_id':<14}{'in_deg':>8}{'visits':>8}"
              f"{'exec_reach':>12}  reason")
        for c in report.root_candidates:
            mark = " *  " if c.selected else "    "
            print(
                f"    {mark} {c.state_id[:12]:<14}{c.in_degree:>8}"
                f"{c.visit_count:>8}{c.executed_reachable_if_root:>12}  "
                f"{c.selection_reason}"
            )

    print("\n  Nodes:")
    total = report.graph_nodes
    print(_bar("executed_reachable",        report.executed_reachable_nodes, total))
    print(_bar("inferred_only_reachable",   report.inferred_only_reachable_nodes, total))
    print(_bar("unreachable",               report.unreachable_nodes, total))
    print(_bar("no_explore (explained)",    report.explained_no_explore_nodes, total))
    print(_bar("no_explore (unexplained)",  report.unexplained_no_explore_nodes, total))
    print(_bar("orphan",                    report.orphan_nodes, total))
    print(f"  {'-' * 70}")
    print(f"  {'graph_nodes (total)':<32} {total:>5}")

    print("\n  Edges:")
    te = report.total_edges
    print(_bar("executed", report.executed_edges, te))
    print(_bar("inferred", report.inferred_edges, te))
    print(_bar("other (schema warning)", report.other_edges, te))
    print(f"  inferred_edge_ratio: {report.inferred_edge_ratio:.3f}")
    if report.inferred_edge_ratio > 0.5:
        print(
            "  [!] >50% of edges are inferred -- graph reachability is "
            "largely speculative; treat verified_nodes accordingly."
        )

    if report.unreachable_reasons:
        print("\n  Unreachable reason breakdown:")
        for reason, n in sorted(
            report.unreachable_reasons.items(), key=lambda kv: -kv[1]
        ):
            print(f"    {reason:<32} {n}")

    if report.unexplained_no_explore_nodes:
        print("\n  Unexplained no_explore node IDs (first 20):")
        for sid in report.unexplained_no_explore_state_ids[:20]:
            print(f"    {sid}")
        if len(report.unexplained_no_explore_state_ids) > 20:
            print(
                f"    ... (+{len(report.unexplained_no_explore_state_ids) - 20} more)"
            )

    # -- Orphan breakdown -------------------------------------------------
    if report.orphan_nodes:
        print("\n  [!] Orphan breakdown "
              "(in graph, not reachable from selected root):")
        print(f"    disconnected_roots:   {report.disconnected_root_nodes}"
              f"   (other empty-path zero-indegree nodes; hard-reset siblings)")
        for sid in report.disconnected_root_state_ids[:10]:
            print(f"      - {sid}")
        if len(report.disconnected_root_state_ids) > 10:
            extra = len(report.disconnected_root_state_ids) - 10
            print(f"      ... (+{extra} more)")
        print(f"    blocked_descendants:  {report.blocked_descendant_nodes}"
              f"   (paths exist but every path goes through "
              f"unreach/no_explore)")
        for sid in report.blocked_descendant_state_ids[:10]:
            print(f"      - {sid}")
        if len(report.blocked_descendant_state_ids) > 10:
            extra = len(report.blocked_descendant_state_ids) - 10
            print(f"      ... (+{extra} more)")
        print(f"    true_orphans:         {report.true_orphan_nodes}"
              f"   (no path of any kind; genuine graph-integrity warning)")
        for sid in report.true_orphan_state_ids[:10]:
            print(f"      - {sid}")
        if len(report.true_orphan_state_ids) > 10:
            extra = len(report.true_orphan_state_ids) - 10
            print(f"      ... (+{extra} more)")

    print("\n  Pending work:")
    print(f"    verified_nodes:              {report.verified_nodes}")
    print(f"    pending_nodes:               {report.pending_nodes}")
    print(f"    unexplored_actionable_total: {report.unexplored_actionable_count}")
    if report.pending_breakdown:
        print("\n  Top pending pages:")
        print(f"    {'page':<42}{'via':<14}{'count':>6}  examples")
        for entry in report.pending_breakdown[:15]:
            page = entry.page_name[:40]
            via = entry.reachable_via
            examples = ", ".join(entry.example_labels[:3])
            print(
                f"    {page:<42}{via:<14}{entry.unexplored_count:>6}  "
                f"{examples}"
            )
        if len(report.pending_breakdown) > 15:
            print(f"    ... (+{len(report.pending_breakdown) - 15} more pages)")

    print("\n  Filter (offline analyzer):")
    print(f"    version: {report.filter.get('version')}")
    for rule in report.filter.get("rules", []):
        print(f"      - {rule}")
    print()


# -- Serialisation helper ----------------------------------------------------

def _report_to_dict(report: CompletionReport) -> Dict[str, Any]:
    """Convert report (with nested dataclasses) into plain JSON-safe dict."""
    d = asdict(report)
    return d


# -- Output-path resolution --------------------------------------------------

def _resolve_output_path(out_arg: str, graph_path: str) -> str:
    """Compute the absolute output path for the JSON report.

    Rules:
      * ``out_arg`` ending in ``.json`` -> treat as the full file path
        (relative or absolute).
      * ``out_arg`` without ``.json`` -> treat as a directory; the report
        is written as ``completion_report.json`` inside it.
      * Empty / None ``out_arg`` -> write next to ``graph_path``.
    """
    if out_arg:
        if out_arg.lower().endswith(".json"):
            return os.path.abspath(out_arg)
        return os.path.abspath(os.path.join(out_arg, "completion_report.json"))
    return os.path.join(
        os.path.dirname(os.path.abspath(graph_path)),
        "completion_report.json",
    )


# -- CLI ---------------------------------------------------------------------

def main(argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="analyze_completion",
        description=(
            "Compute a CompletionReport for a saved graph.json without "
            "running any live exploration."
        ),
    )
    parser.add_argument("graph_path", help="path to graph.json")
    parser.add_argument(
        "--root",
        default=None,
        help=(
            "Override the auto-detected root state_id.  Auto-detection "
            "prefers (1) zero-in-degree empty-path nodes with the "
            "highest visit_count, then (2) any empty-path node "
            "(relaxed), then (3) the first iterated node.  See the "
            "report's root_candidates table for the spread."
        ),
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Skip the pretty table and only emit the JSON report path.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Where to write completion_report.json.  Pass a directory to "
            "auto-name the file, or a path ending in .json to write to "
            "that exact filename.  Default is the directory containing "
            "graph_path."
        ),
    )
    args = parser.parse_args(argv)

    if not os.path.isfile(args.graph_path):
        print(f"error: graph file not found: {args.graph_path}", file=sys.stderr)
        return 2

    graph = StateGraph.load(args.graph_path)
    report = evaluate_completion(graph, root_state_id=args.root)

    if not args.json_only:
        print_report(report)

    out_path = _resolve_output_path(args.output, args.graph_path)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(_report_to_dict(report), f, ensure_ascii=False, indent=2)
    print(f"  -> Report written: {out_path}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
