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

# pHash Hamming distance within which two frames of the SAME page are treated as
# one cache bucket. Live data jitter on a single page — a battery %, the clock, a
# changing value, a blinking cursor — perturbs only a few of the 64 pHash bits, so
# an EXACT-pHash key forced a fresh VLM call on every such micro-change (the
# measured 10% hit rate). Bucketing within a few bits reuses the cached verdict
# across that jitter while staying FAR tighter than the genuinely-different-page
# distance (sibling pages measure >=16-20 apart; LOOSE_DISTANCE is 28), so two
# different screens cannot collide. Reuses the engine's VIEW_STABLE_DISTANCE (4):
# it is the same "this is the same view" tolerance the settle/scroll loops use, so
# the bucket is exactly "frames the engine already considers the same view".
PHASH_BUCKET_DISTANCE = 4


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


def _hamming_hex(a: str, b: str) -> Optional[int]:
    """Hamming distance between two equal-length pHash HEX strings, or None when
    they are not comparable (different length / non-hex). Pure int math — no
    imagehash import on the hot path."""
    if a is None or b is None or len(a) != len(b):
        return None
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return None


class LRU:
    """Tiny bounded LRU (key -> value).

    Keys may be plain pHash hex strings (single-frame roles) or tuples of them
    (the ordered same_page pair). When ``bucket`` > 0 a lookup additionally
    accepts the NEAREST stored key whose pHash Hamming distance is within
    ``bucket`` (per hex component for tuple keys) — so a same-page frame that
    differs only by live-data jitter (battery/clock/value) reuses the cached VLM
    result instead of missing on an exact-string mismatch. Non-string keys fall
    back to exact equality. The bucket is a few bits only, so genuinely different
    pages (distance >> bucket) never collide.
    """

    def __init__(self, capacity: int = 512, bucket: int = 0):
        self.capacity = capacity
        self.bucket = bucket
        self._d: "OrderedDict[Any, Any]" = OrderedDict()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _within(a, b, bucket: int) -> bool:
        """True iff key ``a`` matches key ``b`` within ``bucket`` pHash bits.

        Handles a bare hex string and an ordered tuple of hex strings (same_page).
        Every hex component must individually be within ``bucket`` — a tuple key
        matches only when BOTH frames of the pair are the same-page-jitter of the
        stored pair, so the candidate↔current orientation cannot be confused."""
        if isinstance(a, tuple) and isinstance(b, tuple):
            if len(a) != len(b):
                return False
            for xa, xb in zip(a, b):
                d = _hamming_hex(xa, xb) if isinstance(xa, str) and isinstance(xb, str) else None
                if d is None or d > bucket:
                    return False
            return True
        if isinstance(a, str) and isinstance(b, str):
            d = _hamming_hex(a, b)
            return d is not None and d <= bucket
        return False

    def get(self, key, default=None):
        if key in self._d:
            self._d.move_to_end(key)
            self.hits += 1
            return self._d[key]
        if self.bucket > 0:
            # nearest stored key within the bucket (most-recent-first so the
            # freshest same-page verdict wins on a tie).
            for k in reversed(self._d):
                if self._within(key, k, self.bucket):
                    self._d.move_to_end(k)
                    self.hits += 1
                    return self._d[k]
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

    def __init__(self, capacity: int = 512,
                 bucket: int = PHASH_BUCKET_DISTANCE):
        # All three roles bucket by pHash Hamming distance so live-data jitter
        # (battery %, clock, a changing value) on the SAME page reuses the cached
        # VLM verdict instead of forcing a fresh call on every micro-change. The
        # bucket is a few bits only (genuinely different pages are >> away), so it
        # cannot merge two different screens.
        self.on_app = LRU(capacity, bucket=bucket)
        self.same_page = LRU(capacity, bucket=bucket)
        self.naming = LRU(capacity, bucket=bucket)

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
