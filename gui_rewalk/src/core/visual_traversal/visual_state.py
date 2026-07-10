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


# [方向1 2026-07-08] REMOVED chrome_band_phash + CHROME_TOP/BOT_FRAC: the
# content-insensitive chrome-band pHash only fed the removed loose-candidate →
# VLM-judge merge path. Identity is now region-set / button-set content, so the
# chrome band has no consumer. revert: restore from git with _loose_candidates.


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


def _button_set_id(names) -> str:
    """[方向1] 空-region(触屏/模态/稀疏)时 state_id 从【按钮+内容标签集】派生, 与
    _region_set_id 同法: 对归一化后 sorted 名字集取稳定哈希。同一内容集恒同 id, 不同
    必不同 —— 全程不碰 pHash 判异同。names 为空时调用方回退 phash_hex(无内容可派生)。"""
    norm = normalize_button_names(names) if names else set()
    raw = "|".join(sorted(str(x) for x in norm))
    return "b" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:11]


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
        # state_id -> (phash object, screenshot_path). pHash is stored ONLY for
        # diagnostics + the dist==0 exact-identical merge; it does NOT decide
        # same-vs-different identity (region-set / button-set do — 方向1).
        self._states: Dict[str, Tuple[imagehash.ImageHash, str]] = {}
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

    # [方向1 2026-07-08] REMOVED: LOOSE_DISTANCE / LOOSE_TOPK + _loose_candidates.
    # These drove the old pHash-LOOSE-gate (dist<=28) → VLM page-identity-judge
    # merge path — the over-merge病灶 — now superseded by region-set (desktop) and
    # button-set (empty-region) content identity. pHash no longer nominates loose
    # candidates. RETAINED: the TIGHT pHash tier (dist<=phash_threshold + SSIM) is a
    # RELIABLE same-page signal (data-drift merge; test_edge_attribution) and its
    # content veto below. revert: restore _loose_candidates from git.

    # >= this content-signature OVERLAP (coefficient |A∩B|/min(|A|,|B|), chrome
    # deduped) = SAME page. Guards the tight pHash tier: a sparse content pane under
    # UNCHANGED chrome (desktop Settings sidebar; empty vs code editor pHash=4) fools
    # pHash+SSIM, but its buttons differ -> overlap < this -> DON'T blind-merge.
    SAME_OVERLAP = 0.6

    def _signature_overlap(self, button_names, cand_id):
        """(overlap, comparable) of the current frame's discriminating button set
        vs candidate ``cand_id``'s, shared chrome removed. comparable=False when
        either side has no discriminating names (the veto must then abstain — a
        buttonless frame like a Clock sibling-tab can't be content-judged)."""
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
            self._region_sets[new_id] = rs
            # [身份质检] 疑似过度分裂: 判了新页, 但和某已有节点【区块集高度重叠】(共享
            # content 区块却判不同)→ 可能该合并。用【区块集重叠】而非 pHash(pHash 在同框架
            # 桌面页上恒近 → 系统性误报: 搜索 vs 屏幕设置 pHash=6 但 content 区块完全不同)。
            _susp = _most_overlapping_rset(rs, self._region_sets, exclude=new_id)
            if _susp is not None:
                _osid, _jac = _susp
                _known_rs = self._region_sets.get(_osid, set())
                _sel = {x for x in rs if str(x).startswith("tab_selected:")}
                _known_sel = {x for x in _known_rs
                              if str(x).startswith("tab_selected:")}
                # Sibling tab states intentionally share almost their entire
                # region set.  A different explicit active-tab token is strong
                # evidence of a real state transition, not suspicious splitting.
                _intentional_tab_sibling = (
                    bool(_sel) and bool(_known_sel) and _sel != _known_sel)
                if _jac >= 0.6 and not _intentional_tab_sibling:
                    logger.warning("[身份质检] 疑似过度分裂: 新页 %s 与 %s 区块集高度重叠"
                                   "(Jaccard=%.2f)却判不同页 —— 可能该合并",
                                   new_id[:8], _osid[:8], _jac)
            logger.info("[region-id] register: rset=%s matched NO node -> NEW %s",
                        sorted(rs), new_id[:8])
            return new_id, True

        # [方向1 2026-07-08 用户] region_set 为空(触屏 mobile / 模态 / 稀疏 / seg 失败)。
        # pHash 不再判"异同/近似"—— 只保留【完全相同】(dist==0)这一条: 同一帧完全没变
        # (动作没生效 / 精确重访)当然是同一节点, 这是用户明确允许的 pHash 用法。其余
        # 一律用【内容】判身份: 按钮+内容标签集(signature_names 已含 CONTENT-TEXT),
        # 与 desktop 的区块集判据同源。都不中 -> 从内容集派生新 id(无像素参与)。
        logger.info("[region-id] register: EMPTY region_set -> 内容(按钮+标签)身份")

        # 1. 完全相同帧(pHash dist==0)= 同节点。唯一允许的 pHash 判定, 只判"全同"不判"近似"。
        for sid, (known_ph, _path) in self._states.items():
            if (ph - known_ph) == 0:
                logger.info("[region-id] register: 帧与 %s 完全相同(pHash=0)-> MERGE",
                            sid[:8])
                return sid, False

        # 2. 按钮集包含(内容判定, 无 VLM): 部分视口/滚动中的帧, 其按钮+标签是某节点全集
        #    的子集 -> 就是该节点。含内容标签, 稀疏页也能区分(用户: 内容标签就足够)。
        if button_names:
            bid = self.identify_by_buttons(button_names)
            if bid is not None:
                return bid, False

        # 2.5 紧邻 pHash(dist<=phash_threshold)+ SSIM 确认 -> 同页(数据轻微漂移)。
        #    这【不是】被砍掉的 LOOSE 门(dist<=28 喂 VLM)—— 只认 TIGHT(<=5)近邻, 且当
        #    两帧按钮集【可比且重叠< SAME_OVERLAP】时【否决】合并(内容变了, 如桌面 Settings
        #    侧栏不变只换内容面板: 空编辑器 vs 有码编辑器 pHash=4 却按钮集不同 -> 不并)。
        #    无按钮可比时(如 Clock 兄弟 tab、纯图形页)否决弃权, 纯靠 pHash+SSIM: 同 tab
        #    数据漂移(pHash~4)合并, 兄弟 tab(pHash~36 远)根本进不来。修 test_edge_attribution。
        best_id, best_dist = None, 1 << 30
        for sid, (known_ph, _p) in self._states.items():
            d = ph - known_ph
            if d < best_dist:
                best_id, best_dist = sid, d
        if best_id is not None and best_dist <= self.phash_threshold:
            kpath = self._states[best_id][1]
            ssim_ok = (not (os.path.exists(kpath) and os.path.exists(screenshot_path))
                       or self._ssim(kpath, screenshot_path) >= self.ssim_threshold)
            if ssim_ok:
                _veto = False
                if button_names:
                    _ov, _cmp = self._signature_overlap(button_names, best_id)
                    if _cmp and _ov < self.SAME_OVERLAP:
                        _veto = True
                        logger.info("[region-id] register: tight pHash=%d 但内容重叠 %.2f"
                                    "(<%.2f) vs %s —— 内容变了, 不并", best_dist, _ov,
                                    self.SAME_OVERLAP, best_id[:8])
                if not _veto:
                    logger.info("[region-id] register: 紧邻 pHash=%d + SSIM 确认 -> MERGE %s",
                                best_dist, best_id[:8])
                    return best_id, False

        # 3. 都不中 -> 内容集派生 id(_button_set_id, 与 _region_set_id 同法)。
        #    关键: 内容集派生的 id 若【已存在】= 同内容集 = 同页 -> MERGE(不加后缀分裂)。
        #    这补上 identify_by_buttons 因 <4 节点门槛 / 判别按钮不足而漏判的【确定性全等】
        #    匹配 —— 稀疏/早期 mobile 页(Calendar 翻月、同页不同列表数据)重访也能合并,
        #    否则同一内容集会被后缀成 X / X-2 分裂(正是本次要修的 Calendar fork 病灶)。
        #    内容集为空(纯模态/无任何名字)才回退 phash_hex: 无内容可派生的绝境, 用像素
        #    保唯一(dist==0 已在步骤1 合并过, 这里剩下的必是不同帧)。
        if button_names:
            new_id = _button_set_id(button_names)
            if new_id in self._states:
                logger.info("[region-id] register: 内容集与 %s 全等 -> MERGE", new_id[:8])
                return new_id, False
        else:
            new_id = phash_hex
            n = 2
            while new_id in self._states:
                new_id = f"{phash_hex}-{n}"
                n += 1
        self._states[new_id] = (ph, screenshot_path)   # 存 pHash: 仅供诊断/全同判定, 不判身份
        logger.info("[region-id] register: 内容身份无匹配 -> NEW %s", new_id[:8])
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
                 button_names=None, region_set=None, judge=None) -> Optional[str]:
        """Read-only state lookup: which EXISTING state is this frame, if any?

        Unlike :meth:`register`, this NEVER mutates the registry (no new id is
        minted). It MAY call the optional ``judge`` VLM to arbitrate a region-set
        that is 'ambiguous' (±1 region seg jitter) against a known node — the SAME
        asymmetry-fix register already has (用户 2026-07-08 根因C): without it a
        back-navigation that lands on a known page whose seg flickered by one
        region returned None -> the router thought it was lost -> hard-reset.
        Returns the matched ``state_id`` or ``None`` when nothing confidently
        matches.

        Used by the engine and router to VERIFY where the app actually is before
        recording an edge or accepting a route hop. This replaced the historical
        SSIM-only arrival rule that confused near-identical sibling tabs.

        IDENTITY SIGNAL (see the branches below — keep this in sync when editing):
          * region_set NON-EMPTY (desktop / segmented pages): the REGION SET is
            the SOLE judge (``region_set_verdict`` == 'same'). pHash does NOT
            decide here — it false-confirmed Privacy as Bluetooth (pHash-dist 4)
            and caused stranded-click desync, which is exactly what this replaced.
          * region_set EMPTY (touch / modal / sparse): fall back to content —
            an EXACT pHash duplicate (dist==0), OR a tight-neighbour pHash that
            ALSO passes SSIM and a button/label content-overlap veto, OR button-
            set containment. This tier is NOT loose pHash gating; pHash alone
            never nominates a near-match.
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
            ambiguous_sids = []
            for sid, known_rs in self._region_sets.items():
                v = region_set_verdict(rs, known_rs)
                if v == "same":
                    return sid
                if v == "ambiguous":
                    ambiguous_sids.append(sid)
            # [2026-07-08 用户 根因C] ±1 区块抖动 = ambiguous:register 会交 VLM judge
            # 仲裁, identify 从前直接 return None -> back 落到抖了一格的已知页却认不出 ->
            # 误判迷路 -> hard-reset。这里补上同一个 judge(只读, 不改 registry, 不 mint),
            # judge 说是同页就认回。judge=None(无 VLM / 兜底) -> 仍 return None(旧行为)。
            # revert: 删掉这个 `if judge is not None:` 块, 保留上面的 same-only 循环。
            if judge is not None:
                for sid in ambiguous_sids:
                    cand_path = self._states.get(sid, (None, None))[1]
                    if cand_path and os.path.exists(cand_path):
                        try:
                            if judge(sid, cand_path, screenshot_bytes):
                                return sid
                        except Exception as e:
                            logger.debug("identify ambiguous judge errored: %s", e)
            return None
        # [方向1 2026-07-08 用户] region_set 为空(触屏 / 模态 / 稀疏)的只读身份查询。
        # pHash 不再判"近似"—— 只用【完全相同】(dist==0)+【按钮/标签内容集】。
        # 1. 完全相同帧 = 同节点(允许的 pHash 用法, 只判全同)。
        for sid, (known_ph, _path) in self._states.items():
            if (ph - known_ph) == 0:
                return sid
        # 1.5 紧邻 pHash(<=phash_threshold)+ SSIM 确认 -> 同页数据漂移。只读, 不 mint。
        #     与 register 同一层: 兄弟 tab(pHash 远)进不来, 同 tab 漂移(pHash~4)命中。
        #     有按钮且内容重叠不足 -> 否决(内容变了)。修 test_edge_attribution 的 identify。
        best_id, best_dist = None, 1 << 30
        for sid, (known_ph, _p) in self._states.items():
            d = ph - known_ph
            if d < best_dist:
                best_id, best_dist = sid, d
        if best_id is not None and best_dist <= self.phash_threshold:
            kpath = self._states[best_id][1]
            ssim_ok = (not (screenshot_path and os.path.exists(kpath)
                            and os.path.exists(screenshot_path))
                       or self._ssim(kpath, screenshot_path) >= self.ssim_threshold)
            if ssim_ok:
                if button_names:
                    _ov, _cmp = self._signature_overlap(button_names, best_id)
                    if _cmp and _ov < self.SAME_OVERLAP:
                        return None            # content changed -> not this node
                return best_id
        # 2. 按钮集包含(内容判定, 含内容标签): 子集视口 -> 该节点。匹配不上 -> None
        #    (router 视 None 为"未到达", 硬回退 root —— 安全)。
        if button_names:
            return self.identify_by_buttons(button_names)
        return None
