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


def main():
    cands = [
        Elem(0, "Display", "display", 3),
        Elem(1, "About phone", "navigation", 0),
        Elem(2, "Tips & support", "navigation", 0),
    ]

    # 1. done but two functional entries still unexplored (by the VLM's own list)
    agent = FakeAgent('{"action":"done","unexplored":[1,2],"reason":"r"}')
    ex = ExplorerAgent(agent, ExplorationMemory())
    d = ex.decide(_png(), cands)
    assert d["action"] == "done"
    unx = [e.id for e in d["unexplored"]]
    assert unx == [1, 2], unx
    print(f"[1] done + VLM-named unexplored={unx} -> engine can override")

    # 3. candidate block ordered by priority (nav 0 before display 3)
    prompt = agent.last_prompt
    i_about = prompt.index("About phone")
    i_display = prompt.index("Display")
    assert i_about < i_display, "nav row must be listed before display row"
    assert "优先级" in prompt, "priority hint must be shown to the VLM"
    print("[3] candidates shown nav-first with priority hint")

    # 2. genuinely done: empty unexplored
    agent2 = FakeAgent('{"action":"done","unexplored":[],"reason":"nothing left"}')
    ex2 = ExplorerAgent(agent2, ExplorationMemory())
    d2 = ex2.decide(_png(), cands)
    assert d2["action"] == "done" and d2["unexplored"] == [], d2
    print("[2] done + empty unexplored -> page truly done")

    # a normal click still works and carries unexplored=[]
    agent3 = FakeAgent('{"action":"click","button_id":1,"reason":"go"}')
    ex3 = ExplorerAgent(agent3, ExplorationMemory())
    d3 = ex3.decide(_png(), cands)
    assert d3["action"] == "click" and d3["button"].id == 1
    print("[click] click path intact")

    # 4. the forbidden _is_navigation rule is gone from the engine
    from gui_rewalk.src.core.visual_traversal import visual_engine
    assert not hasattr(visual_engine.VisualTraversalEngine, "_is_navigation"), \
        "_is_navigation whitelist must be removed (standing directive)"
    print("[4] engine._is_navigation removed (VLM 'done' now trusted)")

    print("ALL PASS — explorer 'done' is trusted; override is driven by the VLM's "
          "own unexplored list, not a name/category whitelist.")


if __name__ == "__main__":
    main()
