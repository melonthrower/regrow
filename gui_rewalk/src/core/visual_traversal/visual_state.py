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
    # [REGION-SCROLL CHANGE 5b] window controls are chrome, never page content —
    # drop them so a content-empty page's signature doesn't collapse to {min,max}
    # and falsely match another empty page.
    "minimize", "maximize", "restore", "unmaximize", "minimise", "maximise",
    "返回", "向上", "更多", "更多选项", "菜单", "关闭", "确定", "取消", "下一步", "搜索",
    "最小化", "最大化", "还原",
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


def signature_names(elements) -> list:
    """页面身份签名的名单 —— 把「内容重复单元(group)」折叠掉 (§1+§7).

    身份是页面**骨架**, 不是**内容**. 一组 group 成员(应用列表项 / 帖子 / 商品 /
    下拉展开的候选值)是"内容 / 控件展开的临时项": 列表滚动、数据刷新、换一批数据
    都会让逐项名变 —— 逐项进签名 => 同一页分裂成多个 state(长列表 D18 分裂、Default
    Apps 下拉展开拆 4 节点都是它). 折叠规则:
      * 非 group 元素(骨架: 导航项/标题/字段/当前值)   -> 保留原名;
      * group 成员 -> 每个 group 只折成一个 ``grp:<group>`` token(算"有这么一组",
        不看里面此刻是哪几项).
    于是"有哪些功能区 / 有几种列表"决定身份,"列表里此刻是哪几条数据"不再决定身份.
    ``elements`` 为 VisualElement(有 ``.name`` / ``.group``). 仅供**身份**用;
    覆盖账本另存全名(见 VisualStateRegistry.set_buttons)."""
    out = []
    seen_groups = set()
    for e in (elements or []):
        if isinstance(e, str):               # back-compat: a bare skeleton name
            n = e.strip()
            if n:
                out.append(n)
            continue
        g = (getattr(e, "group", "") or "").strip().lower()
        if g:
            if g not in seen_groups:
                seen_groups.add(g)
                out.append("grp:" + g)
        else:
            n = (getattr(e, "name", "") or "").strip()
            if n:
                out.append(n)
    return out


# ── Signature-based identity decider (2026-07-06 用户) ─────────────────────────
# The identity signature (discriminating button + CONTENT-TEXT names, chrome
# removed, group-folded) can decide MOST pages by itself — same page (high
# overlap), different page (low overlap), INCLUDING sparse pages (their content
# titles "Bluetooth Turned Off" vs "No Thunderbolt support" differ). The VLM
# page-identity judge is then only needed for the AMBIGUOUS MIDDLE band, where
# grounding non-determinism makes the overlap unreliable. Overlap coefficient
# |A∩B|/min(|A|,|B|) so a mid-scroll/small-window SUBSET (overlap 1.0) reads same.
SIG_SAME_OVERLAP = 0.70    # >= this: clearly the same page (no VLM)
SIG_DIFF_OVERLAP = 0.30    # <= this: clearly a different page (no VLM)
SIG_MIN_TERMS = 2          # need >= this many discriminating names each side to decide


def _region_set_id(rset) -> str:
    """[2026-07-07 用户] state_id 从【区块集】派生: 对 sorted(rset) 取稳定哈希。
    同一区块集恒得同 id, 不同区块集必不同 id —— 取代 pHash 派生(pHash 在同框架
    桌面页上恒撞, 让两个真不同页共享 id 前缀)。首次登记时区块集固定该 id。"""
    raw = "|".join(sorted(str(x) for x in (rset or ())))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _most_overlapping_rset(rs, known_sets, exclude=None):
    """[2026-07-07 用户 身份质检] 已登记节点里, 与 rs 区块集重叠最高的 (sid, Jaccard)。
    过度分裂质检用【区块集重叠】而非 pHash —— 独立于判定口径? 不: 判定看 verdict
    (相等/差1/差≥2), 质检看连续 Jaccard, 能抓到"差≥2 判不同、但其实大半区块共享"的
    可疑分裂(如 content 区块相同只是侧栏 seg 抖动多切一块)。None = 无可比。"""
    best = None
    a = set(rs or ())
    if not a:
        return None
    for sid, known in (known_sets or {}).items():
        if sid == exclude:
            continue
        b = set(known or ())
        if not b:
            continue
        jac = len(a & b) / len(a | b)
        if best is None or jac > best[1]:
            best = (sid, jac)
    return best


def region_set_verdict(set_a, set_b) -> str:
    """[2026-07-06 用户] Page identity by REGION-ID SET. Each region maps to a
    stable "role:rid" (RegionRegistry, shared across nodes); a page's identity is
    the SET of its regions. Returns 'same' / 'different' / 'ambiguous'.

      * equal sets                        -> same
      * symmetric difference of exactly 1 -> ambiguous (one region added/dropped:
                                             grounding jitter; let the VLM decide)
      * otherwise (>=2 regions differ, or a discriminating region swapped)
                                          -> different
    Empty on either side -> ambiguous (nothing segmented; cannot decide)."""
    a, b = set(set_a or ()), set(set_b or ())
    if not a or not b:
        return "ambiguous"
    if a == b:
        return "same"
    if len(a ^ b) == 1:
        return "ambiguous"
    return "different"


# [2026-07-07 用户 删除] signature_verdict(pHash 时代的按钮签名身份判定)已删 —
# 被 region-set 身份(region_set_verdict)取代,生产零调用。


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
        # state_id -> the node's IDENTITY signature name-set — group members are
        # FOLDED into a single ``grp:<group>`` token by signature_names. Used for
        # BUTTON-SET IDENTITY: a partial / mid-scroll viewport whose skeleton
        # buttons are a subset of a node's set IS that node (the top-frame pHash
        # can't see this — see identify_by_buttons). Folding keeps a list / dropdown
        # page from splitting when its data changes (§1+§7).
        self._buttons: Dict[str, frozenset] = {}
        # [§1+§7] state_id -> FULL element-name set for the COVERAGE ledger (every
        # meaningful button to click). SEPARATE from _buttons because identity
        # FOLDS group members while coverage must KEEP each app/item name so the
        # explorer can drain them (group collapse is the explorer's job, via its
        # _explored_groups ledger — not identity's).
        self._coverage: Dict[str, frozenset] = {}
        # state_id -> set of button names already clicked (the ledger's progress).
        self._clicked: Dict[str, set] = {}
        # [2026-07-07 用户: region-集合身份为唯一合并判据, pHash 退出] state_id -> its
        # REGION SET {"role:rid"} (RegionRegistry ids, computed by the engine). When
        # the caller supplies a non-empty region_set to register()/identify(), it is
        # the SOLE merge discriminator — pHash NEVER merges (it false-merged similar-
        # layout pages: Privacy≈Bluetooth pHash-dist 4 -> stranded-click desync).
        self._region_sets: Dict[str, set] = {}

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
    # [REGION-SCROLL CHANGE 5b] two frames are the SAME page iff their content-region
    # signatures overlap >= this by the overlap coefficient (subset-tolerant).
    SAME_OVERLAP = 0.6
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

    # [G1 identity-flip, 2026-07-03] the content-signature veto (CHANGE 5b) is
    # shared by register()'s tight path AND identify(): the button/content set is
    # the PRIMARY identity signal wherever names are available; pHash+SSIM only
    # NOMINATE candidates. Returns (overlap, comparable): comparable=False when
    # either side has no discriminating names (veto must then abstain).
    def _signature_overlap(self, button_names, cand_id):
        _common = self._common_buttons()
        _cur = frozenset(normalize_button_names(button_names or [])) - _common
        _cand = self._buttons.get(cand_id, frozenset()) - _common
        if not (_cur and _cand):
            return 1.0, False
        return len(_cur & _cand) / min(len(_cur), len(_cand)), True

    def region_set_of(self, sid: str) -> set:
        """[2026-07-07 用户 问题1] 某节点登记时的区块集(身份 rset)。空 = 无身份。"""
        return set(self._region_sets.get(sid, set()))

    def sid_for_region_set(self, rset):
        """[2026-07-07 用户 问题1] 用区块集反查匹配的已登记节点(verdict==same),
        找不到返回 None。串页自纠用它绕过可能出错的 replay/identify 落点,直接按当前
        帧真实区块集定位真实节点(rset-verdict 已验证可靠,fc20 0 假合并)。"""
        if not rset:
            return None
        for sid, known_rs in self._region_sets.items():
            if region_set_verdict(rset, known_rs) == "same":
                return sid
        return None

    def register(self, screenshot_bytes: bytes, screenshot_path: str,
                 judge=None, button_names=None, region_set=None) -> Tuple[str, bool]:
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

        # [2026-07-07 用户] REGION-SET IDENTITY = the SOLE merge discriminator; pHash
        # does NOT merge (it false-merged similar-layout pages — Privacy≈Bluetooth
        # pHash-dist 4 -> stranded-click desync). same set -> merge; ±1 region (seg
        # jitter) -> VLM arbitrates; all-different -> NEW. Empty region_set (modal /
        # sparse / touch) falls through to the legacy pHash+button+VLM path below.
        # revert: delete this whole `if region_set:` block.
        if region_set:
            rs = set(region_set)
            ambiguous_sids = []
            for sid, known_rs in self._region_sets.items():
                v = region_set_verdict(rs, known_rs)
                if v == "same":
                    self._region_sets[sid] = known_rs | rs          # grow shared regions
                    # [身份质检] 疑似过度合并: 判了同页, 但两帧视觉差异其实很大
                    _kp = self._states.get(sid, (None, None))[0]
                    if _kp is not None and (ph - _kp) >= 20:
                        logger.warning("[身份质检] 疑似过度合并: 本帧并入 %s 但视觉差异大"
                                       "(pHash=%d) —— 区块集可能误判同页", sid[:8], ph - _kp)
                    logger.info("[region-id] register: rset=%s SAME as %s -> MERGE",
                                sorted(rs), sid[:8])
                    return sid, False
                if v == "ambiguous":
                    ambiguous_sids.append(sid)
            if judge is not None:
                for sid in ambiguous_sids:
                    cand_path = self._states.get(sid, (None, None))[1]
                    if cand_path and os.path.exists(cand_path):
                        try:
                            if judge(sid, cand_path, screenshot_bytes):
                                self._region_sets[sid] = self._region_sets.get(sid, set()) | rs
                                return sid, False
                        except Exception as e:
                            logger.debug("region-set ambiguous judge errored: %s", e)
            # [2026-07-07 用户] state_id 从【区块集】派生, 不再用 pHash: 同一区块集恒
            # 同 id, 不同区块集必不同 id。修 pHash 撞车让两个【真不同页】(搜索/屏幕设置
            # pHash 近)共享 id 前缀 → 统计/质检误判。派生自 sorted(rset) 的稳定哈希。
            new_id = _region_set_id(rs)
            n = 2
            while new_id in self._states:
                new_id = f"{new_id}-{n}"
                n += 1
            self._states[new_id] = (ph, screenshot_path)
            if chrome_ph is not None:
                self._chrome[new_id] = chrome_ph
            self._region_sets[new_id] = rs
            # [身份质检] 疑似过度分裂: 判了新页, 但和某已有节点【区块集高度重叠】(共享
            # content 区块却判不同)→ 可能该合并。用【区块集重叠】而非 pHash(pHash 在同框架
            # 桌面页上恒近 → 系统性误报: 搜索 vs 屏幕设置 pHash=6 但 content 区块完全不同)。
            _susp = _most_overlapping_rset(rs, self._region_sets, exclude=new_id)
            if _susp is not None:
                _osid, _jac = _susp
                if _jac >= 0.6:
                    logger.warning("[身份质检] 疑似过度分裂: 新页 %s 与 %s 区块集高度重叠"
                                   "(Jaccard=%.2f)却判不同页 —— 可能该合并",
                                   new_id[:8], _osid[:8], _jac)
            logger.info("[region-id] register: rset=%s matched NO node -> NEW %s",
                        sorted(rs), new_id[:8])
            return new_id, True

        # [2026-07-07 用户 诊断] reached only when region_set was EMPTY (touch / modal /
        # sparse / _arrival_region_set failed): identity falls back to legacy pHash —
        # the exact path that pHash-false-matches Privacy sub-pages to the home page.
        logger.info("[region-id] register: EMPTY region_set -> legacy pHash identity")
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
                # [REGION-SCROLL CHANGE 5 — content-region identity gate]
                # A sparse content pane under a dominant UNCHANGED chrome (the
                # desktop Settings sidebar) fools BOTH pHash and SSIM: clicking a
                # sidebar item swaps only the content, most pixels (sidebar + white
                # space) stay, so SSIM stays >= threshold and the two DIFFERENT
                # pages blind-merge (About collapsed into Network). Guard: if the
                # arriving frame shows >= 2 DISCRIMINATING buttons (chrome deduped)
                # the candidate does NOT have, the content pane changed -> do NOT
                # blind-merge; fall through to the VLM page-identity judge (accurate,
                # 18/19). Buttons agree / current is a subset (revisit or mid-scroll)
                # -> fast-merge as before. Mobile is effectively unaffected: a tight
                # pHash frame there is near-identical, so no new buttons appear.
                # revert: replace this block with `return best_id, False`.
                # [REGION-SCROLL CHANGE 5b] Decide SAME-vs-DIFF by CONTENT-SIGNATURE
                # OVERLAP (validated: label+button set, subset-tolerant). Chrome (the
                # shared sidebar) is removed via _common_buttons; window controls / "+"
                # symbols are already dropped by normalize_button_names. Two frames are
                # the SAME page iff their content sets overlap >= SAME_OVERLAP by the
                # OVERLAP COEFFICIENT |A∩B|/min(|A|,|B|) — so a mid-scroll/small-window
                # SUBSET of the page (overlap 1.0) merges, while a genuinely different
                # content pane (Bluetooth vs Network, overlap ~0) is NOT blind-merged
                # and defers to the VLM subject judge. revert: `return best_id, False`.
                _merge = True
                if button_names:
                    _ov, _comparable = self._signature_overlap(button_names, best_id)
                    if _comparable and _ov < self.SAME_OVERLAP:
                        logger.info("content-identity: tight pHash+SSIM but content "
                                    "overlap %.2f (<%.2f) vs %s — deferring to VLM "
                                    "judge (not blind-merging)",
                                    _ov, self.SAME_OVERLAP, best_id[:8])
                        _merge = False
                    elif not _comparable:
                        # [G1] veto had to abstain (no signature on one side) —
                        # log it so the identity probe can quantify this hatch.
                        logger.debug("content-identity: veto abstained for %s "
                                     "(missing signature)", best_id[:8])
                if _merge:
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
        # [G1 identity-flip] UNIQUE id even under pHash collision: pixel-tight
        # SIBLINGS (sparse content under dominant chrome) legitimately share a
        # pHash — a raw-hash id then OVERWRITES the existing state's record and
        # silently re-merges exactly what the signature veto just kept apart
        # (the veto was defeasible all along; likely the real mechanism behind
        # the desktop-Settings 3-node collapse). Suffix until unique.
        new_id = phash_hex
        n = 2
        while new_id in self._states:
            new_id = f"{phash_hex}-{n}"
            n += 1
        self._states[new_id] = (ph, screenshot_path)
        if chrome_ph is not None:
            self._chrome[new_id] = chrome_ph
        return new_id, True

    # ── button-set identity + coverage ledger ────────────────────────────
    def set_buttons(self, state_id: str, elements) -> None:
        """Record a node's IDENTITY signature (group-FOLDED) AND its COVERAGE
        universe (FULL names) from its grounded ``elements`` (VisualElement with
        ``.name`` / ``.group``; bare name strings also accepted, for the revisit
        top-up path). Two SEPARATE ledgers (see __init__): identity folds group
        members so list data / dropdown expansion can't split the page (§1+§7);
        coverage keeps each name so the explorer can drain them. Call once the full
        element set is known (after scroll-aggregate / stitch)."""
        # [REGION-SCROLL CHANGE 3a] UNION, not overwrite: a revisit / later scroll
        # that reveals more rows must EXTEND both ledgers, never clobber them with a
        # partial viewport. First call seeds (empty | set = set); top-ups grow.
        sig = signature_names(elements)                              # identity (folded)
        full = [(e if isinstance(e, str) else getattr(e, "name", ""))
                for e in (elements or [])]                           # coverage (full)
        self._buttons[state_id] = (self._buttons.get(state_id, frozenset())
                                   | frozenset(normalize_button_names(sig)))
        self._coverage[state_id] = (self._coverage.get(state_id, frozenset())
                                    | frozenset(normalize_button_names(full)))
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
        # #43 chicken-and-egg: shared chrome (the Settings left sidebar) can only be
        # DEDUPED once enough nodes exist for _common_buttons to see it repeat. Below
        # that floor the common-set is empty, so the sidebar rows count as
        # DISCRIMINATING and every panel "contains" every other -> the first sub-pages
        # all collapse into the root, the graph never reaches the floor, and the
        # sidebar is never learned (desktop Settings stuck at 3 nodes). Until the
        # chrome is learnable, DON'T guess by buttons — defer to the VLM page-identity
        # judge, which decides Sound vs Power correctly. Mobile scroll re-id is
        # unaffected: long-list re-visits happen well after the first few nodes.
        if len(self._buttons) < 4:  # == _common_buttons min_nodes floor
            return None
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

    def coverage(self, state_id: str) -> Tuple[int, int]:
        """(#clicked, #total) PAGE-UNIQUE buttons for a node — shared chrome (the
        sidebar / toolbar, counted once globally) is excluded so a node's coverage
        reflects its own functions, not the sidebar repeated on every page."""
        total = self._coverage.get(state_id, frozenset()) - self._common_buttons()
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
                 screenshot_path: Optional[str] = None,
                 button_names=None, region_set=None) -> Optional[str]:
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
        # [2026-07-07 用户] REGION-SET identity for this read-only check (router hop /
        # pre-click "where am I"): when the caller supplies the frame's region set it
        # is the SOLE signal — pHash does NOT decide (it false-confirmed Privacy as
        # Bluetooth, pHash-dist 4 -> stranded-click desync). Return the node whose
        # region set is 'same'; None when nothing matches (frame is an other/unseen
        # page -> the router treats None as "NOT arrived" and hard-resets to root).
        # revert: delete this `if region_set:` block.
        if region_set:
            rs = set(region_set)
            for sid, known_rs in self._region_sets.items():
                if region_set_verdict(rs, known_rs) == "same":
                    return sid
            return None
        # all tight candidates, nearest first (pixel-tight SIBLINGS can tie)
        cands = []
        for sid, (known_ph, _path) in self._states.items():
            d = ph - known_ph
            if d <= self.phash_threshold:
                cands.append((d, sid))
        cands.sort(key=lambda t: t[0])
        if not cands:
            return None
        # [G1 identity-flip] names ARMED: the content signature OUTRANKS pixels.
        # Among the tight candidates keep those whose recorded signature AGREES
        # with the live frame's buttons; pick the nearest agreeing one. All
        # vetoed / none comparable while several tie -> not confident.
        if button_names is not None:
            agreeing = []
            incomparable = []
            for d, sid in cands:
                ov, comparable = self._signature_overlap(button_names, sid)
                if comparable and ov >= self.SAME_OVERLAP:
                    agreeing.append((d, sid))
                elif not comparable:
                    incomparable.append((d, sid))
                else:
                    logger.info("identify: pixel match to %s vetoed by content "
                                "signature (overlap %.2f < %.2f)", sid[:8], ov,
                                self.SAME_OVERLAP)
            pool = agreeing or (incomparable if len(incomparable) == 1 else [])
            if not pool:
                return None
            best_dist, best_id = pool[0]
        else:
            # [G1 identity-flip] AMBIGUITY GUARD for the names-less fast path:
            # >= 2 tight candidates = sibling-confusion territory (sparse content
            # under dominant shared chrome). Guessing compounds downstream (the
            # element-reuse hook would clone the wrong node's elements) — refuse;
            # callers fall back to real perception / the VLM judge, both safe.
            if len(cands) >= 2:
                logger.info("identify: ambiguous tight match (best=%d second=%d) "
                            "— refusing to guess between sibling states",
                            cands[0][0], cands[1][0])
                return None
            best_dist, best_id = cands[0]
        known_path = self._states[best_id][1]
        if screenshot_path and os.path.exists(known_path) and os.path.exists(screenshot_path):
            if self._ssim(known_path, screenshot_path) < self.ssim_threshold:
                return None
        return best_id
