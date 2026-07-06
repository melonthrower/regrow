"""Unit test: (c) out-of-region click guard (`_region_guard_reject`).

A below-fold retarget/re-perception can false-match a look-alike FAR from the
element (foldcheck5: Color's sidebar-row crop matched the "Network" TITLE ->
live_center [1123,48], off the sidebar) -> fly-click -> corrupt edge dst.

Rule (user, 2026-07-06): an element can only move WITHIN its own region — the
region bbox bounds BOTH vertical AND horizontal scroll/drag. live_center outside
the recorded region_bbox = mis-locate -> reject (engine then fail-closes the
click). Elements with no region_bbox are NOT guarded (zero false reject).

Offline, no VM / no API key.  Usage:  python tools/test_region_click_guard.py
"""
import sys

sys.path.insert(0, ".")

from gui_rewalk.src.core.visual_traversal.visual_engine import (  # noqa: E402
    _region_guard_reject)
from gui_rewalk.src.core.visual_traversal.visual_perception import (  # noqa: E402
    VisualElement)


def mk(name, center, region_bbox=None):
    e = VisualElement(id=1, name=name, bbox_xywh=[center[0] - 40, center[1] - 12, 80, 24],
                      center=list(center))
    if region_bbox is not None:
        e.region_bbox = list(region_bbox)
    return e


SIDEBAR = [0, 90, 375, 780]      # left nav_sidebar (foldcheck5 root)
WIDE_ROW = [0, 600, 1280, 720]   # a horizontally-scrolling carousel row

fails = 0


def check(desc, got, want):
    global fails
    ok = got == want
    print(("PASS" if ok else "FAIL"), desc, f"(got {got}, want {want})")
    if not ok:
        fails += 1


# 1. retarget stays inside the region -> accepted
check("in-region vertical move accepted",
      _region_guard_reject(mk("Sound", [187, 458], SIDEBAR), [187, 259]), False)

# 2. the real foldcheck5 fly: Color [187,761] -> [1123,48] (Network TITLE) -> rejected
check("out-of-region fly-click rejected (Color case)",
      _region_guard_reject(mk("Color", [187, 761], SIDEBAR), [1123, 48]), True)

# 3. horizontal drag inside a WIDE region: big x move but within bbox -> accepted
#    (this is why the guard is the REGION box, not the element's x-column)
check("in-region horizontal drag accepted",
      _region_guard_reject(mk("Card 7", [200, 660], WIDE_ROW), [1100, 660]), False)

# 4. no region_bbox recorded -> not guarded (fail-open, zero false reject)
check("unguarded element (no region_bbox) accepted",
      _region_guard_reject(mk("About", [500, 400]), [1123, 48]), False)

# 5. live_center None -> nothing to judge -> not rejected here
check("None live_center not rejected by guard",
      _region_guard_reject(mk("Color", [187, 761], SIDEBAR), None), False)

# 6. boundary landing exactly ON the region edge -> accepted (inclusive)
check("edge-inclusive landing accepted",
      _region_guard_reject(mk("Users", [187, 700], SIDEBAR), [375, 780]), False)

print("=" * 40)
if fails:
    print(f"{fails} FAILED")
    sys.exit(1)
print("ALL PASS")
