"""Global cross-state exploration memory and smart pruning.

Implements:
- Semantic Element UID (``global_uid``) that is robust to window
  resize / move (Edge Case 1).
- Global visited-element tracking across all states so the explorer
  never re-clicks a semantically identical button even after a state
  change (Edge Cases 2, 3).
- System UI blacklist that drops dangerous window-chrome controls like
  Close / Minimize / Maximize (Edge Case 4).
- List isomorphism probing that distinguishes data lists (Contacts)
  from functional lists (Settings sidebar) and skips redundant data
  items (Edge Case 5).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("desktopenv.graph.memory")

# ── System UI blacklist (Edge Case 4) ────────────────────────────────────────
SYSTEM_UI_BLACKLIST_NAMES = [
    # Window chrome
    "close", "minimize", "maximize", "quit",
    "关闭", "最小化", "最大化",
    # Dangerous system actions
    "power off", "shut down", "shutdown", "restart", "reboot",
    "log out", "logout", "suspend", "hibernate",
    "关机", "重启", "注销", "休眠",
]

# Spatial threshold: top 5% and right 5% of window marks the danger zone
CORNER_THRESHOLD_PCT = 0.05

# ── List probing thresholds (Edge Case 5) ────────────────────────────────────
LIST_PROBE_MIN_SIZE = 5
LIST_PROBE_SAMPLE_COUNT = 2

# If a same-tag group exceeds this size, it is suspicious enough to trigger
# LLM reflection (or fallback heuristic when no LLM is available).
LIST_REFLECT_THRESHOLD = 15


# ═════════════════════════════════════════════════════════════════════════════
# Semantic global UID
# ═════════════════════════════════════════════════════════════════════════════

def compute_global_uid(
    app_name: str,
    role: str,
    name: str,
    text: str,
    screen_x: int,
    screen_y: int,
    width: int,
    height: int,
    window_rect: Optional[Tuple[int, int, int, int]] = None,
    container_chain: str = "",
) -> str:
    """Compute a coordinate-independent semantic UID for an element.

    ``global_uid = sha256(app_name | role | identity_or_quadrant)[:12]``

    Named elements use a coarse horizontal zone (3 columns) so that
    identically-named elements in different areas (e.g. sidebar "Security"
    vs content-area "Security") get distinct UIDs, while the same element
    survives small window shifts.

    Unnamed elements fall back to a fine window-relative quadrant for
    basic disambiguation.

    **Structural identity (D16)**: when *container_chain* is non-empty (the
    element lives inside one or more resource-id'd containers, as exposed by
    Android uiautomator), a named element's identity is anchored to its
    container chain + name instead of the screen *zone*.  This makes the UID
    immune to scrolling (vertical, horizontal, zoom) — a list row keeps the
    same UID no matter where it is scrolled on screen, fixing the same-page
    split documented in D16.  Platforms without resource-id (GTK desktop)
    always pass an empty chain and therefore keep the legacy zone behaviour
    unchanged — so this branch is a pure addition with zero desktop impact.
    """
    cx = screen_x + width // 2
    cy = screen_y + height // 2

    identity = name if name else text

    if identity and container_chain:
        # Structural, scroll-stable identity: anchor to the container the
        # element lives in, not its on-screen position. See D16.
        raw = f"{app_name}|{role}|{container_chain}|{identity}"
    elif identity:
        zone = _compute_coarse_zone(cx, cy, window_rect)
        raw = f"{app_name}|{role}|{identity}|z{zone}"
    else:
        # For unnamed elements, use a fine grid cell + coarse size bucket
        # so that distinct buttons at different positions get different UIDs,
        # while the same button survives small window shifts.
        quadrant = _compute_quadrant(cx, cy, window_rect)
        wb = _size_bucket(width)
        hb = _size_bucket(height)
        raw = f"{app_name}|{role}|{quadrant}|{wb}x{hb}"

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _compute_coarse_zone(
    cx: int,
    cy: int,
    window_rect: Optional[Tuple[int, int, int, int]],
    grid: int = 3,
) -> str:
    """Map element centre to a coarse NxN grid cell (e.g. '0_1').

    Window-relative so the result is stable across window moves/resizes.
    Default 3x3 grid distinguishes sidebar vs content area and top vs
    bottom, while remaining coarse enough that small layout shifts don't
    change the zone.
    """
    if window_rect:
        wx, wy, ww, wh = window_rect
    else:
        wx, wy, ww, wh = 0, 0, 1920, 1080
    col = min(grid - 1, max(0, (cx - wx) * grid // max(ww, 1)))
    row = min(grid - 1, max(0, (cy - wy) * grid // max(wh, 1)))
    return f"{row}_{col}"


def _compute_quadrant(
    cx: int,
    cy: int,
    window_rect: Optional[Tuple[int, int, int, int]],
    grid: int = 32,
) -> str:
    """Map element centre to an NxN grid cell string (e.g. '3_5').

    *grid=32* gives 1024 cells (~34px per cell on 1080p), fine enough
    to distinguish adjacent toolbar buttons (typical ~35px apart).
    Combined with size buckets in the UID, this prevents collisions
    for unnamed elements at different positions.
    """
    if window_rect:
        wx, wy, ww, wh = window_rect
    else:
        wx, wy, ww, wh = 0, 0, 1920, 1080

    col = min(grid - 1, max(0, (cx - wx) * grid // max(ww, 1)))
    row = min(grid - 1, max(0, (cy - wy) * grid // max(wh, 1)))
    return f"{row}_{col}"


def _size_bucket(px: int) -> int:
    """Coarse bucket for element width/height to tolerate minor resizes."""
    if px <= 20:
        return 20
    if px <= 40:
        return 40
    if px <= 80:
        return 80
    if px <= 150:
        return 150
    if px <= 300:
        return 300
    return 600


# ═════════════════════════════════════════════════════════════════════════════
# System UI blacklist (Edge Case 4)
# ═════════════════════════════════════════════════════════════════════════════

def is_system_ui_element(
    element: Dict[str, Any],
    window_rect: Optional[Tuple[int, int, int, int]] = None,
) -> bool:
    """Return True if *element* is a window-chrome control.

    1. Name matches blacklist (Close, Minimize, Maximize …).
    2. Nameless button in extreme top-right corner of the window.
    """
    name_lower = (element.get("name", "") or "").strip().lower()

    for keyword in SYSTEM_UI_BLACKLIST_NAMES:
        if keyword in name_lower:
            return True

    if not name_lower and window_rect:
        tag = (element.get("tag", "") or "").lower()
        if "button" in tag:
            wx, wy, ww, wh = window_rect
            cx = element.get("screen_x", 0) + element.get("width", 0) // 2
            cy = element.get("screen_y", 0) + element.get("height", 0) // 2
            right_edge = wx + ww
            top_edge = wy
            if (cx > right_edge - ww * CORNER_THRESHOLD_PCT
                    and cy < top_edge + wh * CORNER_THRESHOLD_PCT):
                return True

    return False


# ═════════════════════════════════════════════════════════════════════════════
# List isomorphism helpers (Edge Case 5)
# ═════════════════════════════════════════════════════════════════════════════

def compute_structure_hash(elements) -> str:
    """Structural state hash that ignores text / image content.

    Hashes only the *count of each tag type* so that two pages with the
    same widget layout (e.g. two contact-detail pages) produce the same
    hash, while pages with genuinely different UI structure differ.
    """
    tag_counts: Counter = Counter()
    for e in elements:
        tag = e.tag if hasattr(e, "tag") else e.get("tag", "")
        tag_counts[tag] += 1

    canonical = sorted(tag_counts.items())
    raw = json.dumps(canonical, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def detect_list_groups(
    elements: List[Dict[str, Any]],
) -> List[List[Dict[str, Any]]]:
    """Detect groups of consecutive same-tag elements that form a list.

    Returns groups of size >= ``LIST_PROBE_MIN_SIZE``.
    """
    if len(elements) < LIST_PROBE_MIN_SIZE:
        return []

    groups: List[List[Dict[str, Any]]] = []
    current_group: List[Dict[str, Any]] = []
    current_tag: Optional[str] = None

    for elem in elements:
        tag = elem.get("tag", "")
        if tag == current_tag:
            current_group.append(elem)
        else:
            if len(current_group) >= LIST_PROBE_MIN_SIZE:
                groups.append(current_group)
            current_group = [elem]
            current_tag = tag

    if len(current_group) >= LIST_PROBE_MIN_SIZE:
        groups.append(current_group)

    return groups


def needs_list_reflection(group: List[Dict[str, Any]]) -> bool:
    """Return True when a list group is large or uniform enough that an LLM
    should reflect on whether it is worth exploring.

    This is a lightweight gate — the actual skip decision is made by
    ``_llm_reflect_on_list_group`` in traversal.py (or by a cheap
    heuristic fallback when no LLM is available).
    """
    if not group:
        return False
    return len(group) >= LIST_REFLECT_THRESHOLD


def heuristic_skip_list_group(group: List[Dict[str, Any]]) -> tuple[bool, str]:
    """Cheap fallback when no LLM is available.

    Only triggers on very obvious patterns (name uniformity).
    Does NOT hardcode tag names — ambiguous cases should be probed.
    """
    if not group or len(group) < LIST_REFLECT_THRESHOLD:
        return False, ""

    names = [e.get("name", "").strip() for e in group]
    empty_count = sum(1 for n in names if not n)

    # >80% empty names + large group → almost certainly data grid
    if empty_count / len(group) > 0.8 and len(group) >= 30:
        return True, (f"{empty_count}/{len(group)} elements have empty names "
                      f"— likely data grid")

    unique_names = set(names)
    if len(unique_names) <= 2 and len(group) >= 20:
        return True, (f"only {len(unique_names)} unique names across "
                      f"{len(group)} elements — homogeneous data")

    return False, ""


# ═════════════════════════════════════════════════════════════════════════════
# Main memory class
# ═════════════════════════════════════════════════════════════════════════════

class ExplorationMemory:
    """Global cross-state memory for element visit tracking.

        Maintains separate UID sets across **all** states:
        - ``global_seen_uids``: elements observed/inherited across states.
        - ``global_explored_uids``: elements that have been truly explored
            (clicked / executed / intentionally skipped).

        Filtering uses ``global_explored_uids`` so newly arrived states are
        not prematurely exhausted by inheritance.
    """

    def __init__(self) -> None:
        self.global_seen_uids: Set[str] = set()
        self.global_explored_uids: Set[str] = set()
        self.probed_list_signatures: Set[str] = set()

        # Elements that caused navigation to a foreign app (e.g. login
        # dialogs, OAuth windows).  These are permanently skipped.
        self.foreign_app_uids: Set[str] = set()

        # Elements that triggered a system-level dialog (file picker, color
        # chooser, etc.) which had to be dismissed with Escape.  Permanently
        # skipped so VLM re-discovery cannot resurrect them via unmark_explored.
        self.system_dialog_uids: Set[str] = set()

        # Runtime-learned a11y <application> names for the target app.
        # Populated at startup from the initial a11y tree so that
        # foreign-app detection works even when the a11y application
        # name differs from the configured name (e.g. 'gjs' hosting
        # gnome-control-center).
        self.known_a11y_app_names: Set[str] = set()

        # Transition map: global_uid → (dst_state_id, element_label)
        # Records where clicking an element leads, so that cross-state
        # edges can be inferred without re-clicking.
        self.uid_transition_map: Dict[str, Tuple[str, str]] = {}

        # Cumulative stats
        self.total_filtered = 0
        self.total_blacklisted = 0
        self.total_list_skipped = 0
        self.total_foreign_app = 0

    # ── UID tracking ─────────────────────────────────────────────────────

    def mark_seen(self, global_uid: str) -> None:
        if global_uid:
            self.global_seen_uids.add(global_uid)

    def is_seen(self, global_uid: str) -> bool:
        return global_uid in self.global_seen_uids

    def mark_explored(self, global_uid: str) -> None:
        if global_uid:
            self.global_explored_uids.add(global_uid)
            self.global_seen_uids.add(global_uid)

    def unmark_explored(self, global_uid: str) -> None:
        """Revoke explored status (e.g. element was blocked by popup, not truly explored).

        Permanent skips (foreign app, system dialog) are never revoked, otherwise
        VLM rediscovery would resurrect dead-end elements every loop iteration.
        """
        if global_uid in self.foreign_app_uids or global_uid in self.system_dialog_uids:
            return
        self.global_explored_uids.discard(global_uid)

    def is_explored(self, global_uid: str) -> bool:
        return global_uid in self.global_explored_uids

    def mark_visited(self, global_uid: str) -> None:
        self.mark_explored(global_uid)

    def is_visited(self, global_uid: str) -> bool:
        return self.is_explored(global_uid)

    # ── Foreign-app blacklist ────────────────────────────────────────────

    def mark_foreign_app(self, global_uid: str) -> None:
        """Mark an element that leads to a foreign app window."""
        if global_uid:
            self.foreign_app_uids.add(global_uid)
            self.mark_explored(global_uid)  # also skip globally
            self.total_foreign_app += 1

    def is_foreign_app(self, global_uid: str) -> bool:
        return global_uid in self.foreign_app_uids

    # ── System-dialog blacklist ──────────────────────────────────────────

    def mark_system_dialog(self, global_uid: str) -> None:
        """Mark an element that triggered a dismissible system dialog."""
        if global_uid:
            self.system_dialog_uids.add(global_uid)
            self.mark_explored(global_uid)

    def is_system_dialog(self, global_uid: str) -> bool:
        return global_uid in self.system_dialog_uids

    # ── Runtime app-name learning ─────────────────────────────────────

    def register_a11y_app_name(self, raw_name: str) -> None:
        """Learn an a11y ``<application>`` name observed at runtime."""
        normalised = (raw_name or "").strip().lower()
        if normalised:
            self.known_a11y_app_names.add(normalised)
            logger.info("Learned a11y app name: '%s'", normalised)

    # ── Transition map (for cross-state edge inference) ────────────────

    def record_transition(
        self, global_uid: str, dst_state_id: str, element_label: str,
    ) -> None:
        """Record that clicking *global_uid* leads to *dst_state_id*."""
        if global_uid and dst_state_id:
            self.uid_transition_map[global_uid] = (dst_state_id, element_label)

    def get_transition(self, global_uid: str) -> Optional[Tuple[str, str]]:
        """Return ``(dst_state_id, element_label)`` or None."""
        return self.uid_transition_map.get(global_uid)

    # ── Filtering ────────────────────────────────────────────────────────

    def filter_unvisited(
        self,
        elements: List[Dict[str, Any]],
        window_rect: Optional[Tuple[int, int, int, int]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], int]:
        """Partition *elements* into (actionable, memory_filtered, blacklisted, unseen_count).

        1. Remove system-UI elements (blacklist — Edge Case 4).
        2. Remove elements whose ``global_uid`` is already explored
           (global memory — Edge Cases 1, 2, 3).
        3. Sort actionable elements: **unseen first, then seen-but-unexplored**.
           This ensures page-specific elements (unique to the current state)
           are explored before shared navigation elements (sidebar, toolbar)
           that appear across multiple states.

        Returns the number of unseen elements as the 4th value so the
        caller can detect dead/overlay states (D12).
        """
        unseen: List[Dict[str, Any]] = []
        seen_unexplored: List[Dict[str, Any]] = []
        memory_filtered: List[Dict[str, Any]] = []
        blacklisted: List[Dict[str, Any]] = []

        for elem in elements:
            uid = elem.get("global_uid", "")

            # System UI blacklist
            if is_system_ui_element(elem, window_rect):
                blacklisted.append(elem)
                self.total_blacklisted += 1
                continue

            # Global memory (only truly explored UIDs are filtered)
            if uid and self.is_explored(uid):
                memory_filtered.append(elem)
                self.total_filtered += 1
                continue

            # Separate unseen (page-specific) from seen (shared/inherited)
            if uid and self.is_seen(uid):
                seen_unexplored.append(elem)
            else:
                unseen.append(elem)

        # Unseen elements first — they are unique to this state
        actionable = unseen + seen_unexplored

        return actionable, memory_filtered, blacklisted, len(unseen)

    # ── List isomorphism ─────────────────────────────────────────────────

    def list_signature(self, group: List[Dict[str, Any]]) -> str:
        """Produce a signature for a list group so we don't re-probe."""
        tag = group[0].get("tag", "") if group else ""
        size = len(group)
        first_name = group[0].get("name", "") if group else ""
        return f"{tag}|{size}|{first_name}"

    def was_list_probed(self, group: List[Dict[str, Any]]) -> bool:
        return self.list_signature(group) in self.probed_list_signatures

    def record_list_probed(self, group: List[Dict[str, Any]]) -> None:
        self.probed_list_signatures.add(self.list_signature(group))

    def mark_data_list_visited(
        self, items: List[Dict[str, Any]], keep_first_n: int = 2,
    ) -> int:
        """Mark all items after the first *keep_first_n* as globally visited.

        Returns the number of items skipped.
        """
        skipped = 0
        for item in items[keep_first_n:]:
            uid = item.get("global_uid", "")
            if uid:
                self.mark_explored(uid)
                skipped += 1
        self.total_list_skipped += skipped
        return skipped
