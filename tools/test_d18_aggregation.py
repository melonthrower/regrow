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
    """viewports: list of lists of element-names = what each DOWN-swipe dump
    returns (simulating jitter). The page is assumed already at the top, so
    up-swipes report the initial top viewport (no new rows) and the down
    sequence walks `viewports`. Returns the aggregated element names."""
    state = {"i": 0}
    top_viewport = ["A", "B"]

    def fake_obs(*a, **k):
        # default (no swipe yet) -> top
        d = state.get("last_dir")
        if d == "up":
            names = top_viewport
        else:
            i = min(state["i"], len(viewports) - 1)
            names = viewports[i]
            state["i"] += 1
        return {"accessibility_tree": "|".join(names)}

    class DirController:
        def execute_gui_action(self, action):
            state["last_dir"] = action.get("parameters", {}).get("direction")

    class DirEnv:
        def __init__(self):
            self.controller = DirController()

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
            DirEnv(), "android_settings", initial, max_scrolls=10,
        )
    finally:
        T._get_obs_resilient = orig_obs
        T.filter_nodes_for_app = orig_filter
    names = sorted({e.name for e in out})
    print(f"[{label}] aggregated = {names}")
    return set(names)


def run_case_midstart(full_list, start_idx, window=2, label="midstart"):
    """Model a real scrollable list where the initial viewport starts in the
    MIDDLE (start_idx), not at the top. A 'down' swipe moves the window toward
    the end; an 'up' swipe toward the start. Each dump shows `window` rows.

    The aggregator must end up with the WHOLE list regardless of where it
    started — which is impossible if it only scrolls down (rows above
    start_idx are never revealed). Returns aggregated names.
    """
    pos = {"i": start_idx}

    class DirController:
        def execute_gui_action(self, action):
            d = action.get("parameters", {}).get("direction")
            if d == "down":
                pos["i"] = min(pos["i"] + 1, len(full_list) - window)
            elif d == "up":
                pos["i"] = max(pos["i"] - 1, 0)

    class DirEnv:
        def __init__(self):
            self.controller = DirController()

    def fake_obs(*a, **k):
        i = pos["i"]
        names = full_list[i:i + window]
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
        initial = [mk(n) for n in full_list[start_idx:start_idx + window]]
        out = T._android_scroll_aggregate_elements(
            DirEnv(), "android_settings", initial, max_scrolls=20,
        )
    finally:
        T._get_obs_resilient = orig_obs
        T.filter_nodes_for_app = orig_filter
    names = sorted({e.name for e in out})
    print(f"[{label}] start_idx={start_idx} aggregated = {names}")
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

    # Case 4 (D20): initial viewport starts in the MIDDLE of the list. A list
    # A..H entered at index 3 (rows D,E). Down-only scrolling can never reveal
    # A,B,C above the start -> aggregation is incomplete AND start-position
    # dependent (different entry offset => different set => state_id unstable).
    # The fix must scroll UP to the top first (or otherwise cover above-start).
    full = ["A", "B", "C", "D", "E", "F", "G", "H"]
    r4 = run_case_midstart(full, start_idx=3, window=2, label="mid-start")
    ok4 = r4 == set(full)
    # determinism: entering at a different offset must yield the SAME full set
    r4b = run_case_midstart(full, start_idx=5, window=2, label="mid-start-2")
    ok4b = r4b == set(full)
    print(f"\nmid-start full set      : {ok4} (got {sorted(r4)})")
    print(f"mid-start (other offset): {ok4b} (got {sorted(r4b)})")
    print(f"start-offset INVARIANT  : {r4 == r4b}  <- D20: down-only FAILS this")

    if ok1 and ok2 and ok3 and r1 == r2 and ok4 and ok4b and r4 == r4b:
        print("PASS: converges to full set despite jitter, terminates at "
              "bottom, and is invariant to initial scroll position")
        return 0
    print("FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
