"""Frontier-ordering test for _dequeue_with_work (no emulator).

Verifies the breadth-at-root fix: the engine must dequeue the SHALLOWEST node
with unvisited work (so a broad root's top-level categories are all expanded
before drilling a deep subtree), ties broken toward the most-recently-discovered
node at that depth (cheap BACK return). Exhausted / unreachable nodes are dropped.
"""
import os, sys
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine


class _G:
    def __init__(self, attrs): self.nodes = attrs
    def __contains__(self, sid): return sid in self.nodes
class _Graph:
    def __init__(self, attrs): self.graph = _G(attrs)


def _shim(queue, depths, workset, unreachable=()):
    s = type("Shim", (), {})()
    s._bfs_queue = deque(queue)
    s._state_data = {sid: {"path": [0] * depths[sid]} for sid in depths}
    s.graph = _Graph({sid: {"unreachable": sid in unreachable} for sid in queue})
    s._next_unvisited = lambda sid: (object() if sid in workset else None)
    s._dequeue_with_work = VisualTraversalEngine._dequeue_with_work.__get__(s)
    return s


def main():
    # 1) shallowest-first: root(d0) chosen over a deep node enqueued later.
    s = _shim(["root", "deepA", "deepB"],
              {"root": 0, "deepA": 3, "deepB": 4},
              workset={"root", "deepA", "deepB"})
    got = s._dequeue_with_work()
    assert got == "root", f"expected shallowest 'root', got {got}"
    assert set(s._bfs_queue) == {"root", "deepA", "deepB"}, "workable nodes kept"
    print("[1] shallowest-first OK (root before deep subtree)")

    # 2) tie at same depth -> most-recently-enqueued wins (cheap BACK).
    s = _shim(["a_old", "b_mid", "c_new"],
              {"a_old": 2, "b_mid": 2, "c_new": 2},
              workset={"a_old", "b_mid", "c_new"})
    got = s._dequeue_with_work()
    assert got == "c_new", f"expected most-recent 'c_new' at tie, got {got}"
    print("[2] tie -> most-recent OK")

    # 3) exhausted + unreachable nodes dropped; shallowest WORKABLE returned.
    s = _shim(["root", "child", "dead", "gone"],
              {"root": 0, "child": 1, "dead": 1, "gone": 2},
              workset={"child", "gone"},          # root exhausted (no work)
              unreachable={"dead"})
    got = s._dequeue_with_work()
    assert got == "child", f"expected 'child', got {got}"
    assert "root" not in s._bfs_queue, "exhausted root dropped"
    assert "dead" not in s._bfs_queue, "unreachable dropped"
    assert set(s._bfs_queue) == {"child", "gone"}, f"frontier={set(s._bfs_queue)}"
    print("[3] exhausted/unreachable dropped OK")

    # 4) empty / all-exhausted -> None.
    s = _shim(["x", "y"], {"x": 0, "y": 1}, workset=set())
    assert s._dequeue_with_work() is None, "no work -> None"
    assert len(s._bfs_queue) == 0, "all dropped"
    print("[4] no-work -> None OK")

    print("ALL PASS — breadth-at-root frontier: shallowest-first, tie->recent, "
          "drops exhausted/unreachable.")


if __name__ == "__main__":
    main()
