"""Per-run content-addressed caches for the visual-traversal VLM roles.

Priority-4: per-action cost (~85s) is itself a coverage limiter — the budget
drains before the frontier does. The four VLM roles (perception naming,
PageIdentityJudge.same_page, AppFocusGuard.on_app, ExplorerAgent.decide) were
re-invoked with NO caching, and PageIdentityJudge alone was ~38% of all VLM
calls (355/921 in one run), fired up to 6x back-to-back against the wrong
candidates during a single register, and on_app fired on every scroll swipe.

Identical-pHash frames ARE the same screen, so a content-addressed cache is
CORRECT, not approximate:
  * single-frame roles (on_app, detect_and_name) key on one frame's pHash;
  * the pair role (same_page) keys on the ORDERED pair of pHashes.

These are small per-app-run LRUs; the engine clears them between app runs so a
stale verdict from a different app can never leak. A pHash bucket tolerates the
1-bit jitter of re-encoding the SAME screen (distance 0) without merging
genuinely different screens.
"""

from __future__ import annotations

import io
import logging
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


def frame_phash(shot: bytes) -> Optional[str]:
    """pHash hex of a PNG frame, or None on any decode error."""
    if not shot:
        return None
    try:
        import imagehash
        from PIL import Image
        return str(imagehash.phash(Image.open(io.BytesIO(shot)).convert("RGB")))
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("frame_phash failed: %s", e)
        return None


class LRU:
    """Tiny bounded LRU (key -> value)."""

    def __init__(self, capacity: int = 512):
        self.capacity = capacity
        self._d: "OrderedDict[Any, Any]" = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key, default=None):
        if key in self._d:
            self._d.move_to_end(key)
            self.hits += 1
            return self._d[key]
        self.misses += 1
        return default

    def put(self, key, value) -> None:
        self._d[key] = value
        self._d.move_to_end(key)
        while len(self._d) > self.capacity:
            self._d.popitem(last=False)

    def __contains__(self, key) -> bool:
        return key in self._d

    def clear(self) -> None:
        self._d.clear()
        self.hits = 0
        self.misses = 0


class VLMRoleCache:
    """Shared, per-run cache for the visual VLM roles, keyed by frame pHash.

    One instance is created per engine and shared with the agents. ``on_app`` and
    ``detect_and_name`` results are keyed by a single frame's pHash; ``same_page``
    by the ORDERED pair of pHashes (A=candidate, B=current). A pHash of ``None``
    (undecodable frame) short-circuits to a miss so the caller still calls the
    VLM.
    """

    def __init__(self, capacity: int = 512):
        self.on_app = LRU(capacity)
        self.same_page = LRU(capacity)
        self.naming = LRU(capacity)

    def clear(self) -> None:
        self.on_app.clear()
        self.same_page.clear()
        self.naming.clear()

    # ── on_app ──────────────────────────────────────────────────────────
    def get_on_app(self, shot: bytes, compute: Callable[[], bool]) -> bool:
        ph = frame_phash(shot)
        if ph is None:
            return compute()
        cached = self.on_app.get(ph, None)
        if cached is not None:
            return bool(cached)
        v = bool(compute())
        self.on_app.put(ph, v)
        return v

    # ── same_page ───────────────────────────────────────────────────────
    def get_same_page(self, cand: bytes, cur: bytes,
                      compute: Callable[[], bool]) -> bool:
        a, b = frame_phash(cand), frame_phash(cur)
        if a is None or b is None:
            return compute()
        key = (a, b)
        cached = self.same_page.get(key, None)
        if cached is not None:
            return bool(cached)
        v = bool(compute())
        self.same_page.put(key, v)
        return v
