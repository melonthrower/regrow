"""Fast, a11y-free element RE-LOCATION by OpenCV template matching.

Pairs with PageIdentityJudge (which answers "did I get back to this page?") to
answer the other half — "WHERE is the button I need to click, on the screen
right now?" — without re-running the slow VLM/YOLO perception or replaying
fragile fixed coordinates.

On first visit we already have each element's bbox; we crop its appearance and
keep it. On revisit/backtrack we ``cv2.matchTemplate`` that crop into the current
screenshot to find its current pixel position, then click there. Validated on
the dark Settings list: 14/14 self-relocate (0px), 11/11 ACROSS a relaunch
(score ~1.0), and clean separation from a different page (real buttons scored
0.25-0.64 there) — so a 0.8 threshold reliably tells "present" from "absent".
~80ms per match vs seconds for the VLM, so it is the fast path; the VLM stays as
the fallback when the score is below threshold.

Guardrails (learned from the prototype):
  * skip tiny crops and the status-bar band (clock/battery match everywhere);
  * a generic/near-uniform crop (low variance) is rejected — it false-matches;
  * below-the-fold targets must be scrolled into view first (caller's job).
"""

from __future__ import annotations

import io
import logging
from typing import List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# Match score (TM_CCOEFF_NORMED, -1..1) at/above which we trust the relocation.
MATCH_THRESHOLD = 0.80
# Ignore the top status-bar band (clock/battery/icons change & match anywhere).
STATUS_BAR_FRAC = 0.06
# A crop smaller than this (px) or flatter than this (pixel std) is unreliable.
MIN_CROP_PX = 10
MIN_CROP_STD = 12.0


def _bgr(shot) -> Optional["np.ndarray"]:
    """Accept PNG bytes / path / ndarray → BGR uint8 ndarray for cv2."""
    import cv2
    if isinstance(shot, np.ndarray):
        return shot if shot.ndim == 3 else cv2.cvtColor(shot, cv2.COLOR_GRAY2BGR)
    if isinstance(shot, (bytes, bytearray)):
        arr = cv2.imdecode(np.frombuffer(bytes(shot), np.uint8), cv2.IMREAD_COLOR)
        return arr
    if isinstance(shot, str):
        return cv2.imread(shot)
    return None


def is_reliable_template(crop: "np.ndarray", scene_h: int, top_y: int) -> bool:
    """Reject templates that would false-match (status bar / blank / generic)."""
    if crop is None or crop.size == 0:
        return False
    h, w = crop.shape[:2]
    if h < MIN_CROP_PX or w < MIN_CROP_PX:
        return False
    if top_y < scene_h * STATUS_BAR_FRAC:          # inside the status-bar band
        return False
    if float(crop.std()) < MIN_CROP_STD:           # near-uniform → matches anywhere
        return False
    return True


def relocate(template, scene, threshold: float = MATCH_THRESHOLD
             ) -> Optional[Tuple[int, int, float]]:
    """Find ``template`` in ``scene``. Return (center_x, center_y, score) if the
    best match scores >= threshold, else None. Inputs may be ndarray/bytes/path.
    """
    import cv2
    t = _bgr(template); s = _bgr(scene)
    if t is None or s is None:
        return None
    th, tw = t.shape[:2]; sh, sw = s.shape[:2]
    if th >= sh or tw >= sw or th < 1 or tw < 1:
        return None
    try:
        res = cv2.matchTemplate(s, t, cv2.TM_CCOEFF_NORMED)
        _minv, maxv, _minl, maxl = cv2.minMaxLoc(res)
    except Exception as e:
        logger.debug("template match failed: %s", e)
        return None
    if maxv < threshold:
        return None
    return maxl[0] + tw // 2, maxl[1] + th // 2, float(maxv)


def relocate_near(template, scene, expected_xy: Tuple[int, int],
                  radius: int = 160, threshold: float = MATCH_THRESHOLD
                  ) -> Optional[Tuple[int, int, float]]:
    """Like ``relocate`` but search ONLY a window of ``radius`` px around
    ``expected_xy`` (the element's last-known position).

    Essential on DESKTOP, where many controls are visually identical (a row of
    "On" toggles, repeated toolbar icons, colour swatches): a GLOBAL match picks
    the wrong instance ~1/3 of the time (measured), because all the duplicates
    score the same. After backtracking, the right instance is near where it was,
    so constraining the search to its old neighbourhood disambiguates it. On
    mobile this is a no-op-cost safety net. Returns (x, y, score) in FULL-image
    coords, or None.
    """
    import cv2
    t = _bgr(template); s = _bgr(scene)
    if t is None or s is None:
        return None
    th, tw = t.shape[:2]; sh, sw = s.shape[:2]
    ex, ey = int(expected_xy[0]), int(expected_xy[1])
    x0 = max(0, ex - radius); y0 = max(0, ey - radius)
    x1 = min(sw, ex + radius); y1 = min(sh, ey + radius)
    win = s[y0:y1, x0:x1]
    if win.shape[0] <= th or win.shape[1] <= tw:
        return None
    try:
        res = cv2.matchTemplate(win, t, cv2.TM_CCOEFF_NORMED)
        _mn, mv, _ml, ml = cv2.minMaxLoc(res)
    except Exception:
        return None
    if mv < threshold:
        return None
    return x0 + ml[0] + tw // 2, y0 + ml[1] + th // 2, float(mv)


def crop_element(screenshot, bbox_xywh: List[int]) -> Optional["np.ndarray"]:
    """Crop an element's appearance from a screenshot (for later relocation)."""
    s = _bgr(screenshot)
    if s is None:
        return None
    x, y, w, h = [int(v) for v in bbox_xywh[:4]]
    sh, sw = s.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(sw, x + w), min(sh, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return s[y0:y1, x0:x1].copy()


def save_template(screenshot, bbox_xywh: List[int]) -> Optional["np.ndarray"]:
    """Crop an element AND keep it only if it is a reliable template."""
    s = _bgr(screenshot)
    if s is None:
        return None
    crop = crop_element(s, bbox_xywh)
    if crop is None:
        return None
    if not is_reliable_template(crop, s.shape[0], int(bbox_xywh[1])):
        return None
    return crop
