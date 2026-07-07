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

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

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


class RegionRegistry:
    """Maps a (role, name-set) region to a stable region id, shared across nodes."""

    def __init__(self, overlap_threshold: float = 0.6, min_names: int = 2):
        self.overlap_threshold = overlap_threshold
        self.min_names = min_names
        self._regions: Dict[str, Region] = {}
        self._n = 0

    def _match(self, role: str, names: Set[str]) -> Optional[str]:
        """Existing region of the same role whose name-set overlaps enough.
        Overlap coefficient = |A∩B| / min(|A|,|B|) — a subset (scrolled viewport)
        of a known region scores 1.0, so partial views still match."""
        if len(names) < self.min_names:
            return None
        best, best_ov = None, 0.0
        for rid, r in self._regions.items():
            if r.role != role or not r.names:
                continue
            inter = len(names & r.names)
            denom = min(len(names), len(r.names)) or 1
            ov = inter / denom
            if ov >= self.overlap_threshold and ov > best_ov:
                best, best_ov = rid, ov
        return best

    def register(self, role: str, names, scrollable: bool = False,
                 node_id: str = "") -> Tuple[str, bool]:
        """Return (region_id, is_new). is_new False => this region was already seen
        on another node; caller should NOT re-scroll / re-explore it (reference it)."""
        ns = norm_names(names)
        rid = self._match(role, ns)
        if rid is not None:
            self._regions[rid].names |= ns          # union: grow the known set
            self._regions[rid].scrollable = self._regions[rid].scrollable or scrollable
            if node_id:
                self._regions[rid].seen_on.add(node_id)
            return rid, False
        self._n += 1
        rid = f"r{self._n}"
        self._regions[rid] = Region(id=rid, role=role, names=set(ns),
                                    scrollable=scrollable,
                                    seen_on={node_id} if node_id else set())
        return rid, True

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

    def buttons(self, region_id: str) -> Set[str]:
        r = self._regions.get(region_id)
        return set(r.names) if r else set()

    def unclicked(self, region_id: str) -> Set[str]:
        """A region's still-to-explore buttons — drained ONCE globally, so a shared
        region is not re-explored on every node that references it."""
        r = self._regions.get(region_id)
        return (r.names - r.clicked) if r else set()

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

    def summary(self) -> List[dict]:
        return [{"id": r.id, "role": r.role, "name": r.name, "n_buttons": len(r.names),
                 "scrollable": r.scrollable, "seen_on_nodes": len(r.seen_on),
                 "shared": len(r.seen_on) > 1} for r in self._regions.values()]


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
