"""Visual filtering — the screenshot-only analogue of app_filter.py.

The a11y traversal restricts elements to the target app window and drops
non-interactive display labels using a11y signals (st:focusable, st:sensitive,
window rect, app subtree) that a screenshot-only pipeline does not have. We
rebuild two of those filters from VLM output instead:

  1. window crop  — drop elements whose center falls outside the active app
                    window bbox (removes Dock / top status bar / desktop).
  2. category drop — drop elements the VLM tagged as display-only "static"
                    text (the "clicked it, nothing happened" labels).

Both signals come from the SAME VLM naming call (no extra round-trip): the
naming prompt is extended to also return the window bbox and a per-element
category. See visual_perception._VLM_NAMING_PROMPT.
"""

from __future__ import annotations

import logging
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# Four-category model aligned with the a11y traversal (graph_prompts.py):
#   navigation = may reveal a new UI surface  -> CLICK (the only clickable class)
#   shallow    = predictable in-page action   -> skip, but record as node-local fn
#   dangerous  = terminates/commits/destroys  -> skip, never click
#   display    = read-only text               -> skip
NAVIGATION_CATEGORY = "navigation"
SHALLOW_CATEGORY = "shallow"
DANGEROUS_CATEGORY = "dangerous"
DISPLAY_CATEGORY = "display"
CLICKABLE_CATEGORIES = {NAVIGATION_CATEGORY}
# categories that are recorded but not clicked
SKIP_CATEGORIES = {SHALLOW_CATEGORY, DANGEROUS_CATEGORY, DISPLAY_CATEGORY}

# Hard safety net: names matching these are forced dangerous even if the VLM
# mis-classified them (defence in depth on top of the VLM category).
#
# NARROWED (priority-1): this net is now restricted to verbs that COMMIT
# IRREVERSIBLY THE INSTANT THEY ARE TAPPED — shutdown/reboot/log-out/factory-
# reset. The old net swept in reset/delete/remove/erase/format/uninstall, which
# wiped the WHOLE Reset/Erase/Delete-account subtree of Settings (0 such rows
# survived anywhere) even though tapping a row labelled "Reset options" or
# "Erase all data" only OPENS a sub-page with a confirm button — it does not
# destroy anything on the tap. Those rows are now handed to the ExplorerAgent,
# which looks at the screenshot and explores the sub-page WITHOUT pressing the
# final confirm (see _EXPLORER_PROMPT danger clause in visual_agents.py).
# NOTE: "cancel"/"取消"/"close-dialog" are intentionally NOT here — dismissing a
# dialog is safe and is the normal way back; those are handled by backtracking.
_DANGER_NAMES = (
    "shut down", "shutdown", "power off", "reboot", "restart", "log out",
    "logout", "sign out", "factory reset",
    "关机", "重启", "注销", "登出", "恢复出厂",
)

# Window-crop margin (fraction of screen) — keep elements slightly outside the
# reported window box, since VLM bbox is approximate.
WINDOW_MARGIN = 0.02


def center_in_window(center_px: List[int], window_xywh_px: Optional[List[int]],
                     screen_wh: Tuple[int, int]) -> bool:
    """True if the element center is inside the active window (with margin).

    When no window bbox is available, returns True (no cropping).
    """
    if not window_xywh_px:
        return True
    w, h = screen_wh
    mx, my = WINDOW_MARGIN * w, WINDOW_MARGIN * h
    wx, wy, ww, wh = window_xywh_px
    cx, cy = center_px
    return (wx - mx) <= cx <= (wx + ww + mx) and (wy - my) <= cy <= (wy + wh + my)


def effective_category(category: Optional[str], name: Optional[str]) -> str:
    """Resolve the final category, applying the name-based danger safety net.

    A VLM category is trusted unless the name clearly matches a destructive /
    window-control pattern, in which case it is forced to ``dangerous`` (defence
    in depth — the engine must never click these even on mis-classification).
    Empty/unknown category defaults to ``navigation`` (explore rather than miss),
    EXCEPT when the name trips the danger net.
    """
    low = (name or "").strip().lower()
    if low and any(kw in low for kw in _DANGER_NAMES):
        return DANGEROUS_CATEGORY
    cat = (category or "").strip().lower()
    if cat in (NAVIGATION_CATEGORY, SHALLOW_CATEGORY, DANGEROUS_CATEGORY, DISPLAY_CATEGORY):
        return cat
    return NAVIGATION_CATEGORY  # unknown -> explore


def should_click(category: Optional[str], name: Optional[str]) -> bool:
    """True only for navigation — the single clickable class (aligns a11y)."""
    return effective_category(category, name) == NAVIGATION_CATEGORY


# Priority ORDER hint (priority-1): instead of HARD-dropping display/shallow at
# perception time (the dominant silent, unrecoverable coverage loss — Settings
# home kept only 2/9, pages 2/10, 7/27, 1/30 because most real navigation rows
# get mis-tagged ``display``), every non-dangerous element is now KEPT and
# handed to the ExplorerAgent, which looks at the real screenshot. The cheap
# per-element category survives only as an ORDER hint so the explorer sees the
# likely-navigation rows first and the likely-display rows last. Lower number =
# explored first. ``dangerous`` is never enqueued (still dropped).
_CATEGORY_PRIORITY = {
    NAVIGATION_CATEGORY: 0,
    "": 1,            # unknown — treat as mid (explore, don't bury)
    SHALLOW_CATEGORY: 2,
    DISPLAY_CATEGORY: 3,
    DANGEROUS_CATEGORY: 99,
}


def candidate_priority(category: Optional[str], name: Optional[str]) -> int:
    """Lower = explore first. Cheap deterministic ORDER hint only — never a
    keep/drop decision (that is the ExplorerAgent's job, looking at the screen).
    """
    return _CATEGORY_PRIORITY.get(effective_category(category, name), 1)


def is_enqueueable(category: Optional[str], name: Optional[str]) -> bool:
    """True for every element the engine may hand to the ExplorerAgent.

    Priority-1 widening: this keeps navigation/shallow/display (the explorer
    decides from the screenshot whether a low-priority row actually does
    anything, and PageIdentityJudge.same_page retires it post-click if the
    screen didn't change). Only ``dangerous`` (truly-irreversible-on-tap) stays
    excluded from the click pool.
    """
    return effective_category(category, name) != DANGEROUS_CATEGORY


def should_record_node_local(category: Optional[str], name: Optional[str]) -> bool:
    """True for shallow — skipped during traversal but saved as a node-local
    function (aligns a11y's node_local_functions: discover, don't execute)."""
    return effective_category(category, name) == SHALLOW_CATEGORY


def window_ratio_to_px(window_ratio, screen_wh: Tuple[int, int]) -> Optional[List[int]]:
    """Convert a [x0,y0,x1,y1] (0-1) window box from the VLM to pixel xywh."""
    if not window_ratio or len(window_ratio) != 4:
        return None
    w, h = screen_wh
    try:
        x0, y0, x1, y1 = [float(v) for v in window_ratio]
    except (TypeError, ValueError):
        return None
    # tolerate either ratio (0-1) or already-pixel inputs
    if max(x0, y0, x1, y1) <= 1.5:
        x0, y0, x1, y1 = x0 * w, y0 * h, x1 * w, y1 * h
    px, py = int(min(x0, x1)), int(min(y0, y1))
    pw, ph = int(abs(x1 - x0)), int(abs(y1 - y0))
    if pw <= 0 or ph <= 0:
        return None
    return [px, py, pw, ph]
