"""Unit test for the D18 deterministic scroll-aggregation fix.

No API key / no emulator needed. We drive _android_scroll_aggregate_elements
with a fake env whose a11y dumps simulate uiautomator jitter: the same logical
page, but one swipe transiently drops a row that the next swipe shows again.
The OLD logic (break on first added==0) would stop early and miss tail rows;
the NEW logic (patience + identical-viewport bottom detection) must aggregate
the full, stable set regardless of which swipe jittered.

Run: python tools/test_d18_aggregation.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gui_rewalk"))

from src.core.graph.app_filter import UIElement


def mk(name):
    return UIElement(id=name, tag="list-item", name=name, text="", role="",
                     screen_x=0, screen_y=100, width=200, height=50,
                     is_anchor=False, is_input_field=False)


# Build a fake module namespace to call the real aggregation function with
# our own filter_nodes_for_app / _get_obs_resilient stand-ins.
import src.core.graph.traversal as T


class FakeController:
    def execute_gui_action(self, action):
        pass


class FakeEnv:
    def __init__(self):
        self.controller = FakeController()


def run_case(viewports, label):
    """viewports: list of lists of element-names = what each post-swipe dump
    returns (simulating jitter). Returns the aggregated element names."""
    state = {"i": 0}

    def fake_obs(*a, **k):
        i = min(state["i"], len(viewports) - 1)
        names = viewports[i]
        state["i"] += 1
        # encode current viewport as a tiny marker the fake filter can read
        return {"accessibility_tree": "|".join(names)}

    def fake_filter(xml, app_name, **k):
        if not xml:
            return []
        return [mk(n) for n in xml.split("|") if n]

    orig_obs = T._get_obs_resilient
    orig_filter = T.filter_nodes_for_app
    T._get_obs_resilient = fake_obs
    T.filter_nodes_for_app = fake_filter
    try:
        initial = [mk("A"), mk("B")]
        out = T._android_scroll_aggregate_elements(
            FakeEnv(), "android_settings", initial, max_scrolls=10,
        )
    finally:
        T._get_obs_resilient = orig_obs
        T.filter_nodes_for_app = orig_filter
    names = sorted({e.name for e in out})
    print(f"[{label}] aggregated = {names}")
    return set(names)


def main():
    # Case 1: clean scroll, no jitter. Page has A B C D E F.
    #   swipe1 -> C D, swipe2 -> E F, swipe3 -> E F (bottom, identical), stop.
    r1 = run_case([["C", "D"], ["E", "F"], ["E", "F"]], "clean")

    # Case 2: jitter — swipe2 transiently dumps NOTHING new (dump glitch),
    # but swipe3 reveals the tail E F. OLD logic broke at swipe2 (added==0)
    # and would miss E F. NEW logic tolerates one empty pass.
    r2 = run_case([["C", "D"], ["C", "D"], ["E", "F"], ["E", "F"]], "jitter")

    expected = {"A", "B", "C", "D", "E", "F"}
    ok1 = r1 == expected
    ok2 = r2 == expected

    # Case 3: true bottom must terminate (not spin to max_scrolls). Page is
    # just A B C; swipe1 -> C, then nothing ever new. Must stop and return ABC.
    r3 = run_case([["C"], [], [], [], []], "true-bottom")
    ok3 = r3 == {"A", "B", "C"}

    print(f"\nclean  full set reached : {ok1}")
    print(f"jitter full set reached : {ok2}  <- OLD logic would FAIL here")
    print(f"true-bottom terminates  : {ok3} (got {sorted(r3)})")
    print(f"\nDETERMINISTIC (case1==case2): {r1 == r2}")
    if ok1 and ok2 and ok3 and r1 == r2:
        print("PASS: aggregation converges to same full set despite jitter, "
              "and terminates at true bottom")
        return 0
    print("FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
