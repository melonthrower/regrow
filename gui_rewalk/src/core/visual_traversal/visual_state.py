"""Visual state & element identity — replaces a11y-based state_id / global_uid.

* State identity:  pHash (reuse ``StateGraph.compute_visual_state_id``) with an
  SSIM second-check to merge near-duplicate screenshots into one node.
* Element identity: ``compute_element_uid`` = pHash of the element's cropped
  region + a coarse 3x3 grid zone, replacing the a11y geometry-based
  ``compute_global_uid``. Used to dedup "the same button" across visits.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
from typing import Dict, List, Optional, Tuple

import imagehash
from PIL import Image

logger = logging.getLogger(__name__)

# pHash Hamming distance <= this => same state (matches traversal default).
PHASH_DISTANCE_THRESHOLD = 5
# SSIM >= this confirms a pHash match is a true duplicate.
SSIM_CONFIRM_THRESHOLD = 0.85


def _to_pil(screenshot_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")


def _normalized_region_phash(img: Image.Image, bbox_xywh: List[int],
                             expand: float = 0.12, size: int = 64) -> str:
    """pHash of an element crop, made robust to YOLO/OCR box jitter.

    Two normalisations absorb the "this time the box is bigger, next time
    smaller" problem the user flagged:
      * expand the box by ``expand`` on each side (eat boundary wobble), then
      * resize the crop to a fixed ``size``x``size`` before hashing.
    Works for nameless icon buttons too — it is purely visual.
    """
    w, h = img.size
    x, y, bw, bh = bbox_xywh
    ex, ey = int(bw * expand), int(bh * expand)
    x0 = max(0, x - ex)
    y0 = max(0, y - ey)
    x1 = min(w, x + bw + ex)
    y1 = min(h, y + bh + ey)
    if x1 <= x0 or y1 <= y0:
        return "0" * 16
    crop = img.crop((x0, y0, x1, y1)).resize((size, size))
    return str(imagehash.phash(crop))


def compute_element_uid(screenshot_bytes: bytes, bbox_xywh: List[int],
                        occurrence: int = 0) -> str:
    """Scroll-invariant visual identity for one element.

    uid = normalised-appearance pHash (+ an occurrence index only when several
    same-looking elements coexist on one screen). It deliberately does NOT use
    absolute screen position, so scrolling a button up/down keeps its uid — the
    bug this replaces. ``occurrence`` disambiguates visually identical siblings
    and is assigned by :func:`assign_element_uids`.
    """
    img = _to_pil(screenshot_bytes)
    region_hash = _normalized_region_phash(img, bbox_xywh)
    raw = region_hash if occurrence == 0 else f"{region_hash}#{occurrence}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def assign_element_uids(screenshot_bytes: bytes, elements) -> None:
    """Assign a scroll-invariant ``uid`` to each element in-place.

    Elements sharing the same normalised appearance hash get an occurrence
    index in reading order (top→bottom, left→right) so a row of identical
    icons stays distinguishable, while a single button keeps a stable, position-
    free uid across scrolls. ``elements`` are objects with ``.bbox_xywh``,
    ``.center`` and a writable ``.uid`` (VisualElement).
    """
    img = _to_pil(screenshot_bytes)
    # reading order so occurrence indices are deterministic across visits
    order = sorted(range(len(elements)),
                   key=lambda i: (elements[i].center[1], elements[i].center[0]))
    seen: Dict[str, int] = {}
    for i in order:
        el = elements[i]
        ph = _normalized_region_phash(img, el.bbox_xywh)
        occ = seen.get(ph, 0)
        seen[ph] = occ + 1
        raw = ph if occ == 0 else f"{ph}#{occ}"
        el.uid = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


# Element appearance match threshold (pHash Hamming distance). Two crops within
# this distance are treated as the SAME element — absorbs YOLO/OCR box jitter
# (measured 6-26 bits under jitter, so精确相等 fails; approximate matching works).
ELEMENT_MATCH_DISTANCE = 12


class ElementMatcher:
    """Node-internal element identity by approximate appearance matching.

    Realises the user's insight: scrolling does NOT create a new page, so the
    question is never "what is this element's global id" but "within THIS page
    node, have I already seen this element?". We answer it by comparing the
    normalised-appearance pHash against the elements already recorded for the
    node, using Hamming distance <= ELEMENT_MATCH_DISTANCE (not string equality,
    which breaks under box jitter). Each node owns one matcher; scrolling feeds
    newly detected elements through ``match_or_add`` to accumulate only the
    genuinely new ones.
    """

    def __init__(self, distance: int = ELEMENT_MATCH_DISTANCE):
        self.distance = distance
        self._hashes: List[imagehash.ImageHash] = []  # one per known element
        self._uids: List[str] = []

    def _uid_for(self, ph_hex: str, slot: int) -> str:
        raw = f"{ph_hex}@{slot}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def match_or_add(self, screenshot_bytes: bytes, bbox_xywh: List[int]):
        """Return (uid, is_new) for an element on the current screen.

        is_new=False means it matches an element already seen in this node
        (e.g. the same button before/after a scroll) and should not be
        re-explored; True means it is genuinely new (freshly revealed).
        """
        img = _to_pil(screenshot_bytes)
        ph = imagehash.hex_to_hash(_normalized_region_phash(img, bbox_xywh))
        best_i, best_d = -1, 1 << 30
        for i, known in enumerate(self._hashes):
            d = ph - known
            if d < best_d:
                best_i, best_d = i, d
        if best_i >= 0 and best_d <= self.distance:
            return self._uids[best_i], False
        slot = len(self._hashes)
        uid = self._uid_for(str(ph), slot)
        self._hashes.append(ph)
        self._uids.append(uid)
        return uid, True

    def __len__(self) -> int:
        return len(self._hashes)


class VisualStateRegistry:
    """Maps screenshots to stable state_ids via pHash + SSIM confirmation.

    Keeps a screenshot path per known state so SSIM can re-check candidates.
    """

    def __init__(
        self,
        phash_threshold: int = PHASH_DISTANCE_THRESHOLD,
        ssim_threshold: float = SSIM_CONFIRM_THRESHOLD,
    ):
        self.phash_threshold = phash_threshold
        self.ssim_threshold = ssim_threshold
        # state_id -> (phash object, screenshot_path)
        self._states: Dict[str, Tuple[imagehash.ImageHash, str]] = {}

    def _ssim(self, path_a: str, path_b: str) -> float:
        try:
            from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim
            return float(get_image_ssim(path_a, path_b))
        except Exception as e:
            logger.debug("SSIM check failed (%s); skipping confirmation", e)
            return 1.0  # don't block merge if SSIM unavailable

    def register(self, screenshot_bytes: bytes, screenshot_path: str) -> Tuple[str, bool]:
        """Return (state_id, is_new).

        Computes the pHash, finds the nearest known state within the Hamming
        threshold, then confirms with SSIM. Falls back to a brand-new state id
        (the raw pHash hex) when nothing matches.
        """
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        phash_hex = StateGraph.compute_visual_state_id(screenshot_bytes)
        ph = imagehash.hex_to_hash(phash_hex)

        best_id, best_dist = None, 1 << 30
        for sid, (known_ph, _path) in self._states.items():
            d = ph - known_ph
            if d < best_dist:
                best_id, best_dist = sid, d

        if best_id is not None and best_dist <= self.phash_threshold:
            known_path = self._states[best_id][1]
            if os.path.exists(known_path) and os.path.exists(screenshot_path):
                if self._ssim(known_path, screenshot_path) >= self.ssim_threshold:
                    return best_id, False
            else:
                return best_id, False  # can't SSIM; trust pHash

        self._states[phash_hex] = (ph, screenshot_path)
        return phash_hex, True

    def known_path(self, state_id: str) -> Optional[str]:
        rec = self._states.get(state_id)
        return rec[1] if rec else None
