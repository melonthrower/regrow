"""D18 reproduction: scroll non-determinism makes one Wi-Fi page hash to two
state_ids.

Read-only repro. Loads the bigbudget graph, reconstructs UIElement objects for
the Wi-Fi node c2ad6d49 (10 elements), recomputes its state_id via the real
``compute_a11y_state_id`` to confirm we can reproduce the stored id, then
simulates the "scroll stopped early" 6-element subset (the 4 shared anchors
documented in D18) and shows the two ids differ.

Run:
  python tools/repro_d18_state_id.py [path/to/0_graph.json]
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gui_rewalk"))

from src.core.graph.app_filter import UIElement
from src.core.graph.state_graph import StateGraph, _identity_name_for_state

DEFAULT_GRAPH = (
    ROOT
    / "result_android_d17_bigbudget"
    / "gen_data" / "Qwen" / "graphs" / "0_graph.json"
)

# The 4 elements D18 says are byte-identical across both Wi-Fi nodes
# (global_uid identical) -> the stable skeleton of the page.
SHARED_NAMES = {
    "Wi-Fi",
    "Network preferences",
    "Saved networks",
    "Non-carrier data usage",
}


def elem_from_dict(d: dict) -> UIElement:
    return UIElement(
        id=d.get("id", ""),
        tag=d.get("tag", ""),
        name=d.get("name", ""),
        text=d.get("text", ""),
        role=d.get("role", ""),
        screen_x=d.get("screen_x", 0),
        screen_y=d.get("screen_y", 0),
        width=d.get("width", 0),
        height=d.get("height", 0),
        is_anchor=d.get("is_anchor", False),
        is_input_field=d.get("is_input_field", False),
        visited=d.get("visited", False),
        global_uid=d.get("global_uid", ""),
        container_chain=d.get("container_chain", ""),
        extra=d.get("extra", {}) or {},
    )


def show_skeleton(els):
    """Print what each element contributes to the hash."""
    print(f"  {'tag':<14}{'name':<34}{'-> hash name contribution'}")
    for e in els:
        contrib = _identity_name_for_state(e)
        marker = "" if e.name in SHARED_NAMES else ""
        print(f"  {e.tag:<14}{e.name[:32]:<34}{contrib!r}{marker}")


def main():
    graph_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_GRAPH
    g = json.load(open(graph_path, encoding="utf-8"))
    node = next(n for n in g["nodes"] if n["state_id"].startswith("c2ad6d49"))
    stored_id = node["state_id"]
    els = [elem_from_dict(d) for d in node["elements"]]

    print(f"=== Loaded node {stored_id} ({len(els)} elements) ===\n")

    # 1) Reproduce stored id
    recomputed = StateGraph.compute_a11y_state_id(els)
    print(f"stored state_id    : {stored_id}")
    print(f"recomputed (10 els): {recomputed}")
    print(f"MATCH              : {recomputed == stored_id[:len(recomputed)]}\n")

    print("Full 10-element skeleton contributions:")
    show_skeleton(els)

    # 2) Simulate scroll-stopped-early subset.
    # 93273a2c had 6 elements; D18 says the 4 shared elements have identical
    # uid. We approximate the orphan by keeping the shared skeleton + the
    # always-on-screen top items (Navigate up, first list item) and dropping
    # the lower items that only appear after scrolling further.
    early_keep_names = SHARED_NAMES | {"Navigate up", "T-Mobile"}
    early = [e for e in els if e.name in early_keep_names]
    early_id = StateGraph.compute_a11y_state_id(early)
    print(f"\n=== Simulated 'scroll stopped early' subset ({len(early)} els) ===")
    show_skeleton(early)
    print(f"\nearly-subset state_id : {early_id}")
    print(f"full-page state_id    : {recomputed}")
    print(f"SAME PAGE, SAME ID?   : {early_id == recomputed}  "
          f"<- D18 bug: should be True, is {early_id == recomputed}")

    # 3) What a skeleton-only id (shared elements) would give for both
    shared_full = [e for e in els if e.name in SHARED_NAMES]
    shared_early = [e for e in early if e.name in SHARED_NAMES]
    id_full = StateGraph.compute_a11y_state_id(shared_full)
    id_early = StateGraph.compute_a11y_state_id(shared_early)
    print(f"\n=== Skeleton-only (4 shared elems) on both views ===")
    print(f"skeleton id (from full view) : {id_full}")
    print(f"skeleton id (from early view): {id_early}")
    print(f"STABLE ACROSS SCROLL?        : {id_full == id_early}")


if __name__ == "__main__":
    main()
