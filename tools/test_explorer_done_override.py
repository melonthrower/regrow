"""Priority-2 offline test: trust ExplorerAgent 'done'; override ONLY on the
VLM's own ``unexplored`` list (no _is_navigation string whitelist).

No emulator. A fake agent returns canned JSON. Validates:
  1. 'done' with a non-empty ``unexplored`` list resolves those ids to elements,
     so the engine can keep exploring (anti-premature-done WITHOUT a whitelist).
  2. 'done' with empty ``unexplored`` returns no entries -> page truly done.
  3. The candidate block is sorted by priority (nav rows shown first).
  4. _is_navigation is gone from the engine (the rule the directive forbids).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import cv2

from gui_rewalk.src.core.visual_traversal.visual_agents import (
    ExplorerAgent, ExplorationMemory)
from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


def _png():
    return cv2.imencode(".png", np.full((40, 40, 3), 128, np.uint8))[1].tobytes()


class Elem:
    def __init__(self, eid, name, category, priority):
        self.id = eid
        self.name = name
        self.category = category
        self.priority = priority


class FakeAgent:
    def __init__(self, resp):
        self.resp = resp
        self.last_prompt = None
    def predict_mm(self, prompt, images):
        self.last_prompt = prompt
        return self.resp, None


class _NoRegions:
    def shared_button_names(self):
        return frozenset()

    def is_clicked(self, _region_id, _name):
        return False


class _NoDebug:
    enabled = False


def _candidate_elements():
    def row(eid, name):
        elem = VisualElement(
            id=eid, name=name, bbox_xywh=[0, eid * 10, 100, 8],
            center=[50, eid * 10 + 4], el_type="link", interactive=True,
            category="navigation", uid=f"uid-{eid}")
        return elem
    return [
        row(1, "Settings"),
        row(2, "Import from file"),
        row(3, "Blocked numbers"),
        row(4, ""),
        row(5, "icon"),
    ]


def _candidate_names(state_id, elements, memory):
    engine = object.__new__(VisualTraversalEngine)
    engine._state_data = {state_id: {"elements": elements}}
    engine._visited_uids = set()
    engine._explored_groups = set()
    engine.region_registry = _NoRegions()
    engine.mem = memory
    engine.review_debug = _NoDebug()
    return {
        elem.name
        for elem in VisualTraversalEngine._unvisited_candidates(engine, state_id)
    }


def test_candidate_memory_is_page_scoped_for_non_chrome_rows():
    current, other = "fix-and-manage", "other-page"
    memory = ExplorationMemory()
    for name in ("Settings", "Import from file", "Blocked numbers"):
        memory.mark_explored(other, name, global_scope=False)

    names = _candidate_names(current, _candidate_elements(), memory)
    assert {"Settings", "Import from file", "Blocked numbers"} <= names
    assert "" not in names and "icon" not in names

    memory.mark_explored(current, "Settings", global_scope=False)
    names = _candidate_names(current, _candidate_elements(), memory)
    assert "Settings" not in names
    assert {"Import from file", "Blocked numbers"} <= names
    print("[scope] non-chrome rows dedupe per page; generic names are dropped")


def main():
    test_candidate_memory_is_page_scoped_for_non_chrome_rows()
    # NOTE: the VLM-shown button numbers are now POSITIONAL (a fresh per-call
    # index over the priority-ordered candidate list), NOT ``elem.id`` — that is
    # the mis-click fix (elem.id is not unique within a node after scroll-
    # aggregate, so an id-keyed map collided). So a "button_id" / "unexplored"
    # number i refers to the i-th row AS LISTED, which this test now reflects.
    cands = [
        Elem(7, "Display", "display", 3),       # ids deliberately non-positional
        Elem(3, "About phone", "navigation", 0),
        Elem(9, "Tips & support", "navigation", 0),
    ]
    # priority-ordered listing => [About(0), Tips(0), Display(3)] => shown 0,1,2

    # 1. done but two functional entries still unexplored (by the VLM's own list).
    #    The VLM names shown-numbers 0 and 1 (About, Tips) — must resolve to those
    #    exact elements regardless of their .id values.
    agent = FakeAgent('{"action":"done","unexplored":[0,1],"reason":"r"}')
    ex = ExplorerAgent(agent, ExplorationMemory())
    d = ex.decide(_png(), cands)
    assert d["action"] == "done"
    unx_names = [e.name for e in d["unexplored"]]
    assert unx_names == ["About phone", "Tips & support"], unx_names
    print(f"[1] done + VLM-named unexplored={unx_names} -> engine can override")

    # 3. candidate block ordered by priority (nav 0 before display 3)
    prompt = agent.last_prompt
    i_about = prompt.index("About phone")
    i_display = prompt.index("Display")
    assert i_about < i_display, "nav row must be listed before display row"
    assert "优先级" in prompt, "priority hint must be shown to the VLM"
    # the shown number for About must be [0] (positional), not its .id [3]
    assert "[0] About phone" in prompt, prompt
    print("[3] candidates shown nav-first with positional numbers + priority hint")

    # 2. genuinely done: empty unexplored
    agent2 = FakeAgent('{"action":"done","unexplored":[],"reason":"nothing left"}')
    ex2 = ExplorerAgent(agent2, ExplorationMemory())
    d2 = ex2.decide(_png(), cands)
    assert d2["action"] == "done" and d2["unexplored"] == [], d2
    print("[2] done + empty unexplored -> page truly done")

    # a normal click still works: shown-number 0 -> the first listed row (About)
    agent3 = FakeAgent('{"action":"click","button_id":0,"reason":"go"}')
    ex3 = ExplorerAgent(agent3, ExplorationMemory())
    d3 = ex3.decide(_png(), cands)
    assert d3["action"] == "click" and d3["button"].name == "About phone", d3
    print("[click] click path intact (positional id -> correct element)")

    # 4. the forbidden _is_navigation rule is gone from the engine
    from gui_rewalk.src.core.visual_traversal import visual_engine
    assert not hasattr(visual_engine.VisualTraversalEngine, "_is_navigation"), \
        "_is_navigation whitelist must be removed (standing directive)"
    print("[4] engine._is_navigation removed (VLM 'done' now trusted)")

    print("ALL PASS — explorer 'done' is trusted; override is driven by the VLM's "
          "own unexplored list, not a name/category whitelist.")


if __name__ == "__main__":
    main()
