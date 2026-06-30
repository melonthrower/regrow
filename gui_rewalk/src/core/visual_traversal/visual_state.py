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


# Fractions of the frame (from top / from bottom) that hold the PERSISTENT app
# chrome — status+title/nav bar at the top, FAB / bottom tab bar at the bottom.
# The middle band is the scrollable CONTENT region and is deliberately excluded:
# on an infinite-scroll list (Calendar Schedule, contact/message lists) the
# content dominates the full-frame pHash, so two scroll positions of the SAME
# page score a huge full-frame distance (measured 34-36) and never reach the
# page-identity judge — the page over-splits into two nodes. A pHash over just
# the chrome bands stays small across scroll positions (measured 26) so the
# candidate DOES reach the judge, which then makes the same/different call.
CHROME_TOP_FRAC = 0.16
CHROME_BOT_FRAC = 0.16


def chrome_band_phash(screenshot_bytes: bytes,
                      top_frac: float = CHROME_TOP_FRAC,
                      bot_frac: float = CHROME_BOT_FRAC) -> "imagehash.ImageHash":
    """pHash of ONLY the stable top+bottom chrome bands (content middle dropped).

    Used as a SECOND, content-insensitive distance for loose-candidate selection
    so a scrollable list page whose middle changed (different rows on screen)
    still reaches the VLM page-identity judge instead of forking a new node. It
    NEVER decides identity on its own — it only widens who the judge is asked
    about; the judge keeps the final same/different verdict (no over-merge)."""
    img = _to_pil(screenshot_bytes)
    w, h = img.size
    th = max(1, int(h * top_frac))
    bh = max(1, int(h * bot_frac))
    top = img.crop((0, 0, w, th))
    bot = img.crop((0, max(th, h - bh), w, h))
    strip = Image.new("RGB", (w, top.height + bot.height))
    strip.paste(top, (0, 0))
    strip.paste(bot, (0, top.height))
    return imagehash.phash(strip)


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


# Ubiquitous chrome labels that appear on MANY pages — too weak to identify a
# node by, so they are dropped from the button-set identity / coverage universe.
_GENERIC_BUTTONS = frozenset({
    "back", "navigate up", "up", "more options", "more", "menu", "close", "ok",
    "cancel", "done", "next", "search",
    "返回", "向上", "更多", "更多选项", "菜单", "关闭", "确定", "取消", "下一步", "搜索",
})


def normalize_button_names(names) -> set:
    """Normalise grounded element NAMES into a comparable identity set.

    Lower-case, collapse whitespace, drop empties / 1-char fragments / ubiquitous
    chrome (Back/Search/…). The result is the page's *discriminating* button set —
    used both for button-containment state identity and as the coverage ledger's
    universe. Clean grounding names (no OCR garbage) make this set reliable."""
    out = set()
    for n in (names or []):
        s = " ".join(str(n or "").lower().split())
        if len(s) < 2 or s in _GENERIC_BUTTONS:
            continue
        out.add(s)
    return out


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
        # state_id -> chrome-band pHash (content-insensitive). Parallel to
        # ``_states`` so the engine's existing (phash, path) tuple re-pointing
        # stays untouched. Used only to widen loose-candidate selection so a
        # scrollable-list page reaches the page-identity judge (see register).
        self._chrome: Dict[str, "imagehash.ImageHash"] = {}
        # state_id -> FULL discriminating button-name set of the node (from the
        # node's grounded elements). Two uses, one structure:
        #   * BUTTON-SET IDENTITY: a partial / mid-scroll viewport whose buttons
        #     are a subset of a node's set IS that node (pHash on the top frame
        #     can't see this — see identify_by_buttons).
        #   * COVERAGE LEDGER: the universe of buttons that must each be clicked.
        self._buttons: Dict[str, frozenset] = {}
        # state_id -> set of button names already clicked (the ledger's progress).
        self._clicked: Dict[str, set] = {}

    def _ssim(self, path_a: str, path_b: str) -> float:
        try:
            from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim
            return float(get_image_ssim(path_a, path_b))
        except Exception as e:
            logger.debug("SSIM check failed (%s); skipping confirmation", e)
            return 1.0  # don't block merge if SSIM unavailable

    # Loose pHash distance: candidates within this (but beyond the tight
    # threshold / SSIM-failed) are "maybe the same functional page with
    # different data / a transient overlay" and handed to the VLM page-identity
    # judge. Raised from 18 -> 28 because a TRANSIENT OVERLAY changes pixels
    # globally — a modal that dims the whole background, a full-width tooltip/
    # snackbar, or an animation mid-frame can push pHash to ~20-26 from the same
    # underlying page (measured), beyond the old 18 cutoff, so those duplicates
    # never even reached the judge and over-split into new nodes (reviewer #2).
    LOOSE_DISTANCE = 28
    # Cap how many candidates we hand the judge so a dense graph doesn't fire a
    # VLM call per existing node. Nearest-first, so the most likely match wins.
    LOOSE_TOPK = 4

    def _loose_candidates(self, ph, chrome_ph=None, k: int = LOOSE_TOPK):
        """Existing states similar-ish to the current frame (nearest-first), for
        the VLM 'same functional page?' judge — catches the 1-alarm vs 2-alarm
        data case, the transient-overlay/animation/background-dim case, AND the
        scrollable-list case (Calendar Schedule / contact / message lists).

        A candidate qualifies if EITHER distance is within ``LOOSE_DISTANCE``:
          * the full-frame pHash (``ph``), or
          * the content-insensitive CHROME-band pHash (``chrome_ph``).
        The chrome band is the second gate: on an infinite-scroll list the
        content middle blows up the full-frame distance (measured 34-36) past the
        cutoff so the same page never reached the judge and forked into a 2nd
        node; the chrome bands (top bar + FAB/tab bar) stay close across scroll
        positions (measured 26 <= 28), so the candidate reaches the judge, which
        keeps the final say (no over-merge — Day/Week/Month, Search, Onboarding
        chrome may also be near, but the judge rejects those as same=False).
        Ranked by the SMALLER of the two distances so the best match wins the
        topk budget."""
        scored = []
        for sid, (known_ph, path) in self._states.items():
            d_full = ph - known_ph
            d_chrome = (chrome_ph - self._chrome[sid]
                        if chrome_ph is not None and sid in self._chrome
                        else 1 << 30)
            d = min(d_full, d_chrome)
            if d <= self.LOOSE_DISTANCE:
                scored.append((d, sid, path))
        scored.sort(key=lambda t: t[0])
        return [(sid, path) for _d, sid, path in scored[:k]]

    def register(self, screenshot_bytes: bytes, screenshot_path: str,
                 judge=None, button_names=None) -> Tuple[str, bool]:
        """Return (state_id, is_new).

        Layered identity (cheap → expensive):
          1. Tight pHash match + SSIM confirm → merge (fast, no VLM).
          2. BUTTON-SET containment: when ``button_names`` (the current frame's
             grounded buttons) are a subset of a known node's full button set,
             that node IS the match — re-identifies a partial / mid-scroll
             viewport whose top-frame pHash differs but whose buttons ⊆ the page
             (see ``identify_by_buttons``). No VLM.
          3. Else, if a ``judge(candidate_state_id, candidate_path,
             current_bytes) -> bool`` is given, ask whether the current screen is
             the SAME FUNCTIONAL page as any loose visual candidate (ignoring
             data/content; the state_id lets the judge fetch that node's known
             function set and weigh FUNCTION over pixel appearance) → merge.
          4. Else a brand-new state id (the raw pHash hex).
        """
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        phash_hex = StateGraph.compute_visual_state_id(screenshot_bytes)
        ph = imagehash.hex_to_hash(phash_hex)
        try:
            chrome_ph = chrome_band_phash(screenshot_bytes)
        except Exception as e:
            logger.debug("chrome-band pHash failed (%s); loose-gate full-frame only", e)
            chrome_ph = None

        best_id, best_dist = None, 1 << 30
        for sid, (known_ph, _path) in self._states.items():
            d = ph - known_ph
            if d < best_dist:
                best_id, best_dist = sid, d

        # 1. tight visual duplicate (no VLM)
        if best_id is not None and best_dist <= self.phash_threshold:
            known_path = self._states[best_id][1]
            if not (os.path.exists(known_path) and os.path.exists(screenshot_path)):
                return best_id, False  # can't SSIM; trust pHash
            if self._ssim(known_path, screenshot_path) >= self.ssim_threshold:
                return best_id, False

        # 2. button-set containment (no VLM): a partial / mid-scroll viewport
        #    whose grounded buttons are a subset of a known node's full button
        #    set IS that node. This is the re-identification the top-frame pHash
        #    cannot do — a middle viewport hashes differently, but its buttons
        #    (Storage / Sound / Display …) are a subset of the page's full set.
        if button_names:
            bid = self.identify_by_buttons(button_names)
            if bid is not None:
                return bid, False

        # 3. semantic same-functional-page (1 vs 2 alarms, OR a scrollable list
        #    showing different rows): VLM judge on loose candidates. Pixels differ
        #    (data/scroll changed) so pHash/SSIM miss it; the chrome-band distance
        #    lets a scrolled list page through to the judge (see _loose_candidates).
        if judge is not None:
            for sid, cand_path in self._loose_candidates(ph, chrome_ph):
                if os.path.exists(cand_path):
                    try:
                        if judge(sid, cand_path, screenshot_bytes):
                            return sid, False
                    except Exception as e:
                        logger.debug("page-identity judge errored: %s", e)

        # 4. genuinely new
        self._states[phash_hex] = (ph, screenshot_path)
        if chrome_ph is not None:
            self._chrome[phash_hex] = chrome_ph
        return phash_hex, True

    # ── button-set identity + coverage ledger ────────────────────────────
    def set_buttons(self, state_id: str, names) -> None:
        """Record a node's FULL discriminating button-name set (its grounded
        element names). Used for button-containment identity AND as the coverage
        ledger's universe. Call once the node's full element set is known (after
        scroll-aggregate / stitch)."""
        self._buttons[state_id] = frozenset(normalize_button_names(names))
        self._clicked.setdefault(state_id, set())

    def _common_buttons(self, min_frac: float = 0.5, min_nodes: int = 4) -> frozenset:
        """Button names shared across MANY nodes — app chrome that carries NO page
        identity: the desktop Settings LEFT SIDEBAR (Network / Bluetooth / Sound /
        Display / … repeated on every panel), a persistent top toolbar, a bottom
        nav bar. A name is common when it appears in >= max(min_nodes, min_frac *
        #nodes) nodes. Empty until enough nodes exist; mobile pages (which share no
        sidebar — each page's rows are its own) never accumulate a common set, so
        this is a no-op there and only kicks in on shared-chrome apps."""
        n = len(self._buttons)
        if n < min_nodes:
            return frozenset()
        thresh = max(min_nodes, int(min_frac * n + 0.999))
        counts: Dict[str, int] = {}
        for node_set in self._buttons.values():
            for name in node_set:
                counts[name] = counts.get(name, 0) + 1
        return frozenset(name for name, c in counts.items() if c >= thresh)

    def identify_by_buttons(self, names, min_overlap: float = 0.6,
                            min_hits: int = 2) -> Optional[str]:
        """Identify a node by DISCRIMINATING button-set containment.

        A partial / mid-scroll viewport whose page-unique buttons are a subset of a
        node's page-unique set IS that node — the re-identification pHash on the top
        frame can't do (a middle viewport hashes differently).

        **Shared chrome is deduplicated first** (the user's desktop-Settings case):
        buttons appearing across many nodes — the left sidebar's Network / Bluetooth
        / Sound / … rows present on EVERY panel — carry no page identity, so they
        are removed from BOTH the viewport and the node sets before matching.
        Otherwise every panel (all carrying the same 22 sidebar rows) would contain
        the viewport equally well and the ambiguity guard would refuse to decide.
        After de-duping, only the panel content distinguishes Sound from Display.

        Returns the best UNAMBIGUOUS container, or None (only shared chrome visible,
        no confident match, or a tie)."""
        common = self._common_buttons()
        vp = normalize_button_names(names) - common
        if len(vp) < min_hits:
            return None  # only shared chrome visible -> cannot disambiguate
        scored = []
        for sid, node_set in self._buttons.items():
            node_disc = node_set - common
            hits = len(vp & node_disc)
            if hits >= min_hits and hits / len(vp) >= min_overlap:
                scored.append((hits, hits / len(vp), sid))
        if not scored:
            return None
        scored.sort(reverse=True)
        # ambiguity guard: a tie on hit count means >1 node contains the viewport
        # equally well -> don't guess (caller falls back to the VLM page-judge).
        if len(scored) >= 2 and scored[1][0] == scored[0][0]:
            return None
        return scored[0][2]

    def mark_clicked(self, state_id: str, name) -> None:
        """Ledger: record that a button was clicked on this node (for coverage)."""
        n = " ".join(str(name or "").lower().split())
        if n:
            self._clicked.setdefault(state_id, set()).add(n)

    def unclicked_buttons(self, state_id: str) -> set:
        """The node's PAGE-UNIQUE buttons not yet clicked — its own per-node
        coverage frontier. Shared chrome (the sidebar repeated on every page) is
        excluded: it is one navigation structure, explored once across the graph
        (every sidebar row is already an edge to its own node), not re-drained on
        each page."""
        common = self._common_buttons()
        return (set(self._buttons.get(state_id, frozenset())) - common) - \
            self._clicked.get(state_id, set())

    def coverage(self, state_id: str) -> Tuple[int, int]:
        """(#clicked, #total) PAGE-UNIQUE buttons for a node — shared chrome (the
        sidebar / toolbar, counted once globally) is excluded so a node's coverage
        reflects its own functions, not the sidebar repeated on every page."""
        total = self._buttons.get(state_id, frozenset()) - self._common_buttons()
        clicked = self._clicked.get(state_id, set()) & total
        return len(clicked), len(total)

    def common_buttons(self) -> frozenset:
        """The shared-chrome button set (sidebar / toolbar) deduped out of identity
        and per-node coverage — exposed for the engine's global coverage view."""
        return self._common_buttons()

    def known_path(self, state_id: str) -> Optional[str]:
        rec = self._states.get(state_id)
        return rec[1] if rec else None

    def identify(self, screenshot_bytes: bytes,
                 screenshot_path: Optional[str] = None) -> Optional[str]:
        """Read-only state lookup: which EXISTING state is this frame, if any?

        Unlike :meth:`register`, this NEVER mutates the registry (no new id is
        minted) and NEVER calls a VLM judge — it only reports a tight visual
        duplicate (pHash Hamming <= ``phash_threshold`` AND, when both files
        exist, SSIM >= ``ssim_threshold``). Returns the matched ``state_id`` or
        ``None`` when the frame is not a confident match to any known state.

        Used by the engine to VERIFY where it actually is before recording an
        edge: the backtracker's SSIM-only arrival check false-positives across
        visually near-identical sibling pages (e.g. a Clock app's Alarm / Timer /
        Stopwatch tabs all share the dark chrome + bottom tab bar and score SSIM
        ~0.90 against each other, above the 0.85 arrival threshold), so it can
        report "arrived" at the parent while the live screen is a different tab.
        The pHash GATE here does not confuse those tabs (their pHash distance is
        >> the tight threshold), so it is the reliable identity signal.
        """
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        phash_hex = StateGraph.compute_visual_state_id(screenshot_bytes)
        ph = imagehash.hex_to_hash(phash_hex)
        best_id, best_dist = None, 1 << 30
        for sid, (known_ph, _path) in self._states.items():
            d = ph - known_ph
            if d < best_dist:
                best_id, best_dist = sid, d
        if best_id is None or best_dist > self.phash_threshold:
            return None
        known_path = self._states[best_id][1]
        if screenshot_path and os.path.exists(known_path) and os.path.exists(screenshot_path):
            if self._ssim(known_path, screenshot_path) < self.ssim_threshold:
                return None
        return best_id
