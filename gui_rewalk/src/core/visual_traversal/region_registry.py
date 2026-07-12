"""Region registry — cross-node region identity + coverage (node→region→button).

[REGION-SCROLL CHANGE 7 — NEW FILE, additive. Nothing imports it yet, so it
cannot affect existing behaviour. revert: delete this file.]

A GUI window is a set of REGIONS (nav sidebar / content / toolbar / dialog panels).
Chrome regions (the Settings left sidebar) are IDENTICAL across many nodes, so they
should be captured + explored ONCE and shared, not re-scrolled/re-clicked per page.

Region IDENTITY is by (role, button-NAME set) with OVERLAP matching — size / scroll
/ window-state invariant (names don't change with pixels), and overlap (not exact)
tolerates partial viewports (a scrolled sidebar shows a subset). When a newly-seen
region matches a known one, the caller SKIPS re-scrolling and re-exploring it.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

_log = logging.getLogger(__name__)
# [2026-07-08] 区块匹配逐条打点(新块全名集/候选重叠分/命中者全名集/交集)—— 诊断
# 主从布局塌缩/区块误配的利器。默认关,GUIWALK_REGION_MATCH_DEBUG=1 开。
_MATCH_DEBUG = os.environ.get("GUIWALK_REGION_MATCH_DEBUG", "0") not in ("0", "", "false", "False")

_TOK = re.compile(r"[0-9a-z一-鿿]+")


def _norm(s: str) -> str:
    return " ".join(_TOK.findall((s or "").lower()))


def norm_names(names) -> Set[str]:
    out = set()
    for n in names or []:
        k = _norm(n)
        if k:
            out.add(k)
    return out


def _canonical_bbox(bbox, container_xywh=None):
    """Return a comparable x0/y0/x1/y1 box.

    When an active-window/modal ``container_xywh`` is available the box is stored
    relative to it (0..1000).  This lets a confirmed region survive window moves
    and resize jitter while still giving singleton observations a geometry gate.
    """
    if not bbox or len(bbox) != 4:
        return None, False
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None, False
    if x1 <= x0 or y1 <= y0:
        return None, False
    if container_xywh and len(container_xywh) == 4:
        try:
            cx, cy, cw, ch = (float(v) for v in container_xywh)
        except (TypeError, ValueError):
            cw = ch = 0.0
        if cw > 0 and ch > 0:
            return (
                1000.0 * (x0 - cx) / cw,
                1000.0 * (y0 - cy) / ch,
                1000.0 * (x1 - cx) / cw,
                1000.0 * (y1 - cy) / ch,
            ), True
    return (x0, y0, x1, y1), False


def _bbox_overlap(a, b) -> float:
    """Intersection over the smaller box; a tight partial box can match its parent."""
    if not a or not b:
        return 0.0
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ab = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(min(aa, ab), 1.0)


def _bbox_to_pixels(bbox, relative: bool, container_xywh=None):
    if not bbox:
        return None
    if not relative:
        return [int(round(v)) for v in bbox]
    if not container_xywh or len(container_xywh) != 4:
        return None
    try:
        cx, cy, cw, ch = (float(v) for v in container_xywh)
    except (TypeError, ValueError):
        return None
    if cw <= 0 or ch <= 0:
        return None
    return [
        int(round(cx + bbox[0] * cw / 1000.0)),
        int(round(cy + bbox[1] * ch / 1000.0)),
        int(round(cx + bbox[2] * cw / 1000.0)),
        int(round(cy + bbox[3] * ch / 1000.0)),
    ]


@dataclass
class Region:
    id: str
    role: str
    names: Set[str]                     # full known button-name set (grows by union)
    scrollable: bool = False
    clicked: Set[str] = field(default_factory=set)
    seen_on: Set[str] = field(default_factory=set)   # node ids that contain this region
    name: str = ""                      # VLM display label (region-seg `note`), cosmetic
                                        # only — identity is the button-name set, so name
                                        # drift is harmless. Set once (first-wins).
    bbox: Optional[Tuple[float, float, float, float]] = None
    bbox_relative: bool = False
    observations: int = 1
    confirmed: bool = True
    pending_names: Dict[str, int] = field(default_factory=dict)


class RegionRegistry:
    """Maps a (role, name-set) region to a stable region id, shared across nodes."""

    def __init__(self, overlap_threshold: float = 0.6, min_names: int = 2):
        self.overlap_threshold = overlap_threshold
        self.min_names = min_names
        self._regions: Dict[str, Region] = {}
        self._n = 0

    def _match(self, role: str, names: Set[str], bbox=None,
               bbox_relative: bool = False) -> Optional[str]:
        """Existing region of the same role whose name-set overlaps enough.
        Overlap coefficient = |A∩B| / min(|A|,|B|) — a subset (scrolled viewport)
        of a known region scores 1.0, so partial views still match."""
        if not names:
            return None
        partial = len(names) < self.min_names
        best, best_rank = None, None
        scores = []          # [诊断] (rid, ov, inter, |known|) for every same-role candidate
        for rid, r in self._regions.items():
            if r.role != role or not r.names:
                continue
            # A one-item tab observation is allowed to RECOGNISE an established
            # multi-tab strip, but a historical one-item ghost is never a target.
            if role == "tab_bar" and not r.confirmed:
                continue
            inter = len(names & r.names)
            denom = min(len(names), len(r.names)) or 1
            ov = inter / denom
            union = len(names | r.names) or 1
            jaccard = inter / union
            geom = (_bbox_overlap(bbox, r.bbox)
                    if bbox is not None and r.bbox is not None
                    and bbox_relative == r.bbox_relative else 0.0)
            scores.append((rid, ov, inter, len(r.names), geom, jaccard))
            if partial:
                # This is the asymmetry missing from the old code: sparse input may
                # match a confirmed prototype, but needs both containment and a
                # geometry witness.  It may not create a new tab region below.
                if not names.issubset(r.names) or geom < 0.50:
                    continue
            elif ov < self.overlap_threshold:
                continue
            rank = (ov, geom, jaccard, r.observations, len(r.names))
            if best_rank is None or rank > best_rank:
                best, best_rank = rid, rank
        if _MATCH_DEBUG and scores:
            hit = self._regions.get(best) if best else None
            _log.info(
                "[region-match] role=%s new(%d)=%s | cands=%s | -> %s%s",
                role, len(names), sorted(names),
                [(rid, round(ov, 3), f"inter={i}", f"|known|={k}",
                  f"geom={g:.2f}", f"J={j:.2f}")
                 for rid, ov, i, k, g, j in scores],
                best or "NEW/REJECT",
                (" | HIT∩=" + str(sorted(names & hit.names))) if hit else "",
            )
        return best

    def register(self, role: str, names, scrollable: bool = False,
                 node_id: str = "", bbox=None,
                 container_bbox=None) -> Tuple[str, bool]:
        """Return (region_id, is_new). is_new False => this region was already seen
        on another node; caller should NOT re-scroll / re-explore it (reference it)."""
        ns = norm_names(names)
        obs_bbox, bbox_relative = _canonical_bbox(bbox, container_bbox)
        rid = self._match(role, ns, obs_bbox, bbox_relative)
        if rid is not None:
            r = self._regions[rid]
            r.observations += 1
            if role == "tab_bar":
                # A stable tab strip is a prototype, not a permanent union of every
                # hallucinated label.  New members need two matching observations;
                # subsets merely re-identify the prototype and never shrink it.
                for name in ns - r.names:
                    r.pending_names[name] = r.pending_names.get(name, 0) + 1
                    if r.pending_names[name] >= 2:
                        r.names.add(name)
                        r.pending_names.pop(name, None)
            else:
                r.names |= ns
            r.scrollable = r.scrollable or scrollable
            if obs_bbox is not None and (r.bbox is None or len(ns) >= self.min_names):
                r.bbox, r.bbox_relative = obs_bbox, bbox_relative
            if node_id:
                r.seen_on.add(node_id)
            return rid, False
        if role == "tab_bar" and len(ns) < self.min_names:
            _log.info("region-dedup: reject tentative tab_bar names=%s (need >=%d "
                      "or geometry-backed match to a confirmed strip)",
                      sorted(ns), self.min_names)
            return "", False
        self._n += 1
        rid = f"r{self._n}"
        self._regions[rid] = Region(id=rid, role=role, names=set(ns),
                                    scrollable=scrollable,
                                    seen_on={node_id} if node_id else set(),
                                    bbox=obs_bbox, bbox_relative=bbox_relative,
                                    confirmed=(role != "tab_bar"
                                               or len(ns) >= self.min_names))
        return rid, True

    def is_confirmed(self, region_id: str) -> bool:
        r = self._regions.get(region_id)
        return bool(r is not None and r.confirmed)

    def confirmed_layouts(self, role: str, container_bbox=None) -> List[dict]:
        """Confirmed cached layouts projected into the current window/modal."""
        out = []
        for rid, r in self._regions.items():
            if r.role != role or not r.confirmed:
                continue
            px = _bbox_to_pixels(r.bbox, r.bbox_relative, container_bbox)
            if not px:
                continue
            out.append({"id": rid, "role": role, "bbox": px,
                        "scrollable": r.scrollable, "note": r.name,
                        "names": set(r.names), "cached": True})
        return out

    def extend(self, region_id: str, names) -> None:
        """Union more names into a region (after scroll-aggregating it in full)."""
        if region_id in self._regions:
            self._regions[region_id].names |= norm_names(names)

    def set_name(self, region_id: str, name: str) -> None:
        """Attach a VLM display label (region-seg `note`) to a region. First-wins:
        only sets if still empty, so later-visit drift never overwrites. Cosmetic —
        does NOT affect identity (button-name set)."""
        r = self._regions.get(region_id)
        if r and not r.name and (name or "").strip():
            r.name = " ".join(str(name).split())[:40]

    def name_of(self, region_id: str) -> str:
        r = self._regions.get(region_id)
        return r.name if r else ""

    def regions_of(self, node_id: str) -> Set[str]:
        """[2026-07-06 用户] The node's REGION-ID SET = {"role:rid"} for every region
        seen on it. This IS the page's structural identity: two nodes with the same
        set are the same page (region-set identity). Empty until the node's regions
        have been registered (post scroll-dedup)."""
        return {f"{r.role}:{rid}" for rid, r in self._regions.items()
                if node_id in r.seen_on}

    def unregister_state(self, node_id: str) -> None:
        """Remove provisional-node membership from the shared-region index."""
        node_id = str(node_id or "")
        if not node_id:
            return
        for region_id, region in list(self._regions.items()):
            region.seen_on.discard(node_id)
            # A region observed only on a discarded provisional node has no live
            # graph provenance.  Numeric ids remain monotonic; they need not be
            # reused.
            if not region.seen_on:
                self._regions.pop(region_id, None)

    def buttons(self, region_id: str) -> Set[str]:
        r = self._regions.get(region_id)
        return set(r.names) if r else set()

    def unclicked(self, region_id: str) -> Set[str]:
        """A region's still-to-explore buttons — drained ONCE globally, so a shared
        region is not re-explored on every node that references it."""
        r = self._regions.get(region_id)
        return (r.names - r.clicked) if r else set()

    def mark_clicked(self, region_id: str, name: str) -> None:
        """[2026-07-08 用户 三层框架第2层] Record that ``name`` was explored in this
        region. This is the REGION-KEYED coverage ledger — the fix for the shared-
        sidebar re-click: a sidebar button clicked on page A is recorded against its
        region id (stable from first registration, matched back on page B by overlap),
        so ``is_clicked`` drops it on B WITHOUT waiting for the ``seen_on>1`` warm-up
        that the name-based global dedup needed. No-op when region_id is unknown."""
        r = self._regions.get(region_id)
        n = _norm(name)
        if r is not None and n:
            r.clicked.add(n)

    def is_clicked(self, region_id: str, name: str) -> bool:
        """True iff ``name`` was already explored anywhere this region was seen."""
        r = self._regions.get(region_id)
        n = _norm(name)
        return bool(r is not None and n and n in r.clicked)

    def shared_button_names(self) -> Set[str]:
        """[2026-07-07 用户 三层框架] Normalised names of every button living in a
        SHARED region (seen_on > 1) — the region-based replacement for the button-
        frequency ``common_buttons`` (which needed 4 nodes). A sidebar region is
        recognised as shared the moment a 2nd page overlaps it (≥0.6), so its
        entries are globally deduped from candidates without the 4-node warm-up
        that made the engine re-click the sidebar on the first few pages."""
        out: Set[str] = set()
        for r in self._regions.values():
            if len(r.seen_on) > 1:
                out |= r.names
        return out

    def rebuild_region(self, region_id: str, role: str, names, seen_on,
                       clicked) -> None:
        """[2026-07-08 用户 断点续跑] Reinstate a Region from persisted facts (graph
        rebuild), preserving its ORIGINAL id so region-set tokens ("role:rid") still
        match what the graph stored. Names/clicked are normalised here so identity
        and the click ledger behave exactly as in a live run. Bumps the id counter
        past any numeric rid ("r7"->_n>=7) so freshly-registered regions never
        collide with a reinstated id."""
        r = self._regions.get(region_id) or Region(id=region_id, role=role, names=set())
        r.role = r.role or role
        r.names |= norm_names(names)
        r.clicked |= norm_names(clicked)
        r.seen_on |= set(seen_on or set())
        r.confirmed = bool(r.role != "tab_bar" or len(r.names) >= self.min_names)
        self._regions[region_id] = r
        m = re.match(r"r(\d+)$", region_id or "")
        if m:
            self._n = max(self._n, int(m.group(1)))

    def summary(self) -> List[dict]:
        return [{"id": r.id, "role": r.role, "name": r.name, "n_buttons": len(r.names),
                 "scrollable": r.scrollable, "seen_on_nodes": len(r.seen_on),
                 "shared": len(r.seen_on) > 1, "confirmed": r.confirmed,
                 "observations": r.observations} for r in self._regions.values()]


def assign_elements_to_regions(elements, regions_px):
    """Map each element to the region whose pixel bbox contains its center.
    ``regions_px`` = [{'role','bbox':[x0,y0,x1,y1]px,'scrollable'}]. Returns
    {region_index -> [elements]}; unassigned go to key -1."""
    out: Dict[int, list] = {}
    for e in elements:
        cx, cy = e.center
        best_i, best_area = -1, None
        for i, r in enumerate(regions_px):
            x0, y0, x1, y1 = r["bbox"]
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                area = (x1 - x0) * (y1 - y0)
                # smallest containing region wins (dialog panel over background)
                if best_area is None or area < best_area:
                    best_i, best_area = i, area
        out.setdefault(best_i, []).append(e)
    return out
