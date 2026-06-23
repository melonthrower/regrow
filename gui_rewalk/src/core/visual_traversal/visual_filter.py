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
# NOTE: "cancel"/"取消"/"close-dialog" are intentionally NOT here — dismissing a
# dialog is safe and is the normal way back; those are handled by backtracking.
_DANGER_NAMES = (
    "shut down", "shutdown", "power off", "reboot", "restart", "log out",
    "logout", "sign out", "format", "factory reset", "erase", "delete",
    "remove", "reset", "uninstall", "empty trash", "discard",
    "minimize", "maximize", "quit",
    "关机", "重启", "注销", "登出", "格式化", "恢复出厂", "清空回收站", "删除",
    "移除", "重置", "卸载", "丢弃", "最小化", "最大化", "退出",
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
