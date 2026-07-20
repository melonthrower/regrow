"""Canonical visual state registry and region-set reconciliation."""
from __future__ import annotations

import copy
import logging
import os
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import imagehash
from PIL import Image

from .identity import (
    _canonical_fact_value, _merge_observed_variant_facts, canonical_page_name,
    compute_page_id, compute_variant_id, observed_variant_facts,
    semantic_page_key, signature_names,
 )
from .matching import (
    PHASH_DISTANCE_THRESHOLD, SSIM_CONFIRM_THRESHOLD, _to_pil,
    normalize_button_names,
 )

logger = logging.getLogger(__name__)

from .regions import (
    _button_set_id, _most_overlapping_rset, _region_set_id, region_set_verdict,
)

class VisualStateRegistry:
    """Maps screenshots to stable state_ids via pHash + SSIM confirmation.

    Keeps a screenshot path per known state so SSIM can re-check candidates.
    """

    def __init__(
        self,
        phash_threshold: int = PHASH_DISTANCE_THRESHOLD,
        ssim_threshold: float = SSIM_CONFIRM_THRESHOLD,
        namespace: str = "",
    ):
        self.phash_threshold = phash_threshold
        self.ssim_threshold = ssim_threshold
        # Page ids must stay in one namespace through initial registration,
        # richer observation refinement and resume.  Letting engine call sites
        # alternate between an empty and app-qualified namespace makes the same
        # state oscillate between two page/variant hashes.
        self.namespace = str(namespace or "")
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
        # REGION SET {"region:<rid>"} (RegionRegistry ids, computed by the engine). When
        # the caller supplies a non-empty region_set to register()/identify(), it is
        # the SOLE merge discriminator — pHash NEVER merges (it false-merged similar-
        # layout pages: Privacy≈Bluetooth pHash-dist 4 -> stranded-click desync).
        self._region_sets: Dict[str, set] = {}
        # Page labels are supporting semantic evidence, not primary identity.
        # They are persisted in graph nodes and rebuilt on resume; the registry
        # uses them only to prevent an unconditional same-region merge.
        self._page_names: Dict[str, str] = {}
        # Two-level identity projection. Existing state ids remain executable
        # variant nodes; these maps only group them under stable semantic pages.
        self._state_page_ids: Dict[str, str] = {}
        self._state_variant_ids: Dict[str, str] = {}
        self._state_page_keys: Dict[str, str] = {}
        self._variant_facts: Dict[str, Dict[str, Any]] = {}
        self._page_states: Dict[str, set] = {}
        self._variant_states: Dict[str, set] = {}

    def record_page_variant(
        self,
        state_id: str,
        page_name: str,
        elements=None,
        observed_facts: Optional[Mapping[str, Any]] = None,
        *,
        semantic_page_key: str = "",
        namespace: str = "",
        persisted_page_id: str = "",
    ) -> Tuple[str, str]:
        """Record the semantic page and functional variant for an execution node.

        Page identity is assigned once. A known execution state keeps its existing
        Page id on every revisit; resume may install the already-persisted id. Page
        observations can enrich elements and variant facts, but can never re-hash
        the Page identity. New states still receive a deterministic initial id from
        their first semantic decision.
        """
        state_id = str(state_id or "")
        if not state_id:
            raise ValueError("state_id is required")

        supplied_key = canonical_page_name(
            semantic_page_key or globals()["semantic_page_key"](page_name, elements)
        )
        page_key = supplied_key or f"state:{state_id}"
        effective_namespace = str(namespace or self.namespace)
        candidate_page_id = compute_page_id(
            page_name,
            semantic_key=page_key,
            namespace=effective_namespace,
        )
        old_page_id = self._state_page_ids.get(state_id)
        old_page_key = self._state_page_keys.get(state_id, "")
        restored_page_id = str(persisted_page_id or "")

        if old_page_id:
            # Revisit observations can add controls and variant evidence, but the
            # graph/VLM identity decision for this execution state is immutable.
            page_id = old_page_id
            page_key = old_page_key
        else:
            page_id = restored_page_id or candidate_page_id
            self._state_page_ids[state_id] = page_id
            self._state_page_keys[state_id] = page_key
            self._page_states.setdefault(page_id, set()).add(state_id)

        old_variant_id = self._state_variant_ids.get(state_id)
        facts = observed_variant_facts(elements, observed_facts)
        if old_variant_id and old_page_id == page_id:
            facts = _merge_observed_variant_facts(
                self._variant_facts.get(old_variant_id, {}), facts)
        variant_id = compute_variant_id(page_id, facts)
        if old_variant_id and old_variant_id != variant_id:
            self._variant_states.get(old_variant_id, set()).discard(state_id)
        self._state_variant_ids[state_id] = variant_id
        self._variant_states.setdefault(variant_id, set()).add(state_id)
        self._variant_facts[variant_id] = facts

        # Keep reverse maps coherent for the stable-existing branch too.
        self._state_page_ids.setdefault(state_id, page_id)
        self._state_page_keys.setdefault(state_id, page_key)
        self._page_states.setdefault(page_id, set()).add(state_id)
        self._state_variant_ids[state_id] = variant_id
        self._variant_states.setdefault(variant_id, set()).add(state_id)
        self._variant_facts[variant_id] = facts
        return page_id, variant_id

    def _ensure_page_variant(self, state_id: str) -> None:
        if state_id in self._state_page_ids and state_id in self._state_variant_ids:
            return
        if state_id not in self._states and state_id not in self._page_names:
            return
        self.record_page_variant(
            state_id,
            self._page_names.get(state_id, ""),
            elements=sorted(self._buttons.get(state_id, frozenset())),
        )

    def page_id_of(self, state_id: str) -> Optional[str]:
        self._ensure_page_variant(state_id)
        return self._state_page_ids.get(state_id)

    def page_id_for_state(self, state_id: str) -> Optional[str]:
        return self.page_id_of(state_id)

    def variant_id_of(self, state_id: str) -> Optional[str]:
        self._ensure_page_variant(state_id)
        return self._state_variant_ids.get(state_id)

    def variant_id_for_state(self, state_id: str) -> Optional[str]:
        return self.variant_id_of(state_id)

    def variant_facts_of(self, state_id: str) -> Dict[str, Any]:
        variant_id = self.variant_id_of(state_id)
        if not variant_id:
            return {}
        return _canonical_fact_value(self._variant_facts.get(variant_id, {}))

    def observed_facts_of(self, state_id: str) -> Dict[str, Any]:
        return self.variant_facts_of(state_id)

    def states_for_page(self, page_id: str) -> Tuple[str, ...]:
        return tuple(sorted(self._page_states.get(str(page_id or ""), set())))

    def variants_for_page(self, page_id: str) -> Tuple[str, ...]:
        return tuple(sorted({
            self._state_variant_ids[state_id]
            for state_id in self._page_states.get(str(page_id or ""), set())
            if state_id in self._state_variant_ids
        }))

    def states_for_variant(self, variant_id: str) -> Tuple[str, ...]:
        return tuple(sorted(self._variant_states.get(str(variant_id or ""), set())))

    def unregister_state(self, state_id: str) -> bool:
        """Remove one provisional execution state from every registry index.

        Traversal registers a post-click frame before semantic verification so
        that the verifier can inspect structured page/variant facts.  When a
        stateful control is then *proven* to have had no effect, that provisional
        frame can be a cursor/annotation jitter duplicate of its source.  The
        engine may discard it only after the graph has independently confirmed
        that the node has no committed references; this method performs the
        registry half of that transaction.
        """
        state_id = str(state_id or "")
        if not state_id:
            return False
        present = any(
            state_id in mapping
            for mapping in (
                self._states,
                self._buttons,
                self._coverage,
                self._clicked,
                self._region_sets,
                self._page_names,
                self._state_page_ids,
                self._state_variant_ids,
                self._state_page_keys,
            )
        )
        if not present:
            return False

        page_id = self._state_page_ids.pop(state_id, None)
        variant_id = self._state_variant_ids.pop(state_id, None)
        self._state_page_keys.pop(state_id, None)
        for mapping in (
            self._states,
            self._buttons,
            self._coverage,
            self._clicked,
            self._region_sets,
            self._page_names,
        ):
            mapping.pop(state_id, None)

        if page_id:
            members = self._page_states.get(page_id)
            if members is not None:
                members.discard(state_id)
                if not members:
                    self._page_states.pop(page_id, None)
        else:
            for known_page, members in list(self._page_states.items()):
                members.discard(state_id)
                if not members:
                    self._page_states.pop(known_page, None)

        if variant_id:
            members = self._variant_states.get(variant_id)
            if members is not None:
                members.discard(state_id)
                if not members:
                    self._variant_states.pop(variant_id, None)
                    self._variant_facts.pop(variant_id, None)
        else:
            for known_variant, members in list(self._variant_states.items()):
                members.discard(state_id)
                if not members:
                    self._variant_states.pop(known_variant, None)
                    self._variant_facts.pop(known_variant, None)
        return True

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

    @staticmethod
    def _normal_page_name(value) -> str:
        return " ".join(str(value or "").lower().split())

    def _region_function_verdict(self, button_names, cand_id,
                                 page_name: str = "") -> str:
        """same/different/ambiguous functional surface under one region set.

        Region geometry is a candidate-retrieval signal.  Identity is the
        available function set: an identical layout with a different selected
        navigation item or substantially different controls is a different
        node.  A Jaccard comparison (rather than subset overlap) is deliberate:
        one gate value is often a strict subset of the other, but a change in
        reachable functions means the states must split.
        """
        common = self._common_buttons()
        current = frozenset(normalize_button_names(button_names or [])) - common
        known = self._buttons.get(cand_id, frozenset()) - common
        if not current or not known:
            return "ambiguous"

        selected_current = {x for x in current if x.startswith("selected:")}
        selected_known = {x for x in known if x.startswith("selected:")}
        if selected_current and selected_known \
                and selected_current != selected_known:
            return "different"

        def _state_modes(tokens):
            modes = {}
            for token in tokens:
                if not token.startswith("state:") or "=" not in token:
                    continue
                key, value = token[len("state:"):].split("=", 1)
                if key:
                    modes[key] = value
            return modes

        state_current = _state_modes(current)
        state_known = _state_modes(known)
        shared_state_keys = set(state_current) & set(state_known)
        if any(state_current[key] != state_known[key]
               for key in shared_state_keys):
            return "different"
        # A missing state token is schema/grounding uncertainty, never enough to
        # auto-merge a legacy node with a state-aware functional surface.
        if bool(state_current) != bool(state_known) \
                or set(state_current) != set(state_known):
            return "ambiguous"

        def _availability_modes(tokens):
            modes = {}
            for token in tokens:
                if not token.startswith("availability:") or "=" not in token:
                    continue
                key, value = token[len("availability:"):].split("=", 1)
                if key:
                    modes[key] = value
            return modes

        availability_current = _availability_modes(current)
        availability_known = _availability_modes(known)
        shared_availability = set(availability_current) & set(availability_known)
        if any(availability_current[key] != availability_known[key]
               for key in shared_availability):
            return "different"
        if bool(availability_current) != bool(availability_known) \
                or set(availability_current) != set(availability_known):
            return "ambiguous"

        # Selected mode is handled above; compare the remaining available
        # controls/content skeleton without letting one extra token dominate.
        current_core = current - selected_current - {
            x for x in current
            if x.startswith("state:") or x.startswith("availability:")}
        known_core = known - selected_known - {
            x for x in known
            if x.startswith("state:") or x.startswith("availability:")}
        if not current_core or not known_core:
            return "ambiguous"
        jaccard = len(current_core & known_core) / len(current_core | known_core)
        current_page = self._normal_page_name(page_name)
        known_page = self._normal_page_name(self._page_names.get(cand_id, ""))
        if current_page and known_page and current_page != known_page:
            if jaccard <= 0.70:
                return "different"
            return "ambiguous"
        if jaccard >= 0.78:
            return "same"
        if jaccard <= 0.45:
            return "different"
        return "ambiguous"

    def _exact_frame_region_recovery(self, ph, button_names, cand_id,
                                     page_name: str = "") -> bool:
        """Recover a known state when only its segmentation ids drifted."""
        known_ph = self._states.get(cand_id, (None, None))[0]
        if known_ph is None or (ph - known_ph) != 0:
            return False
        common = self._common_buttons()
        current = frozenset(normalize_button_names(button_names or [])) - common
        known = self._buttons.get(cand_id, frozenset()) - common
        selected = lambda tokens: {
            token for token in tokens if token.startswith("selected:")}
        states = lambda tokens: {
            token for token in tokens if token.startswith("state:")}
        if selected(current) != selected(known) or states(current) != states(known):
            return False
        ignored = lambda token: (
            token.startswith("selected:")
            or token.startswith("state:")
            or token.startswith("availability:")
        )
        current_core = {token for token in current if not ignored(token)}
        known_core = {token for token in known if not ignored(token)}
        if not current_core or not known_core:
            return False
        overlap = len(current_core & known_core) / min(
            len(current_core), len(known_core))
        if overlap < 0.78:
            return False
        return self._region_function_verdict(
            button_names, cand_id, page_name) != "different"

    def region_set_of(self, sid: str) -> set:
        """[2026-07-07 用户 问题1] 某节点登记时的区块集(身份 rset)。空 = 无身份。"""
        return set(self._region_sets.get(sid, set()))

    def sid_for_region_set(self, rset, button_names=None, page_name: str = ""):
        """[2026-07-07 用户 问题1] 用区块集反查匹配的已登记节点(verdict==same),
        找不到返回 None。串页自纠用它绕过可能出错的 replay/identify 落点,直接按当前
        帧真实区块集定位真实节点(rset-verdict 已验证可靠,fc20 0 假合并)。"""
        if not rset:
            return None
        for sid, known_rs in self._region_sets.items():
            if region_set_verdict(rset, known_rs) != "same":
                continue
            if button_names is None:
                return sid
            if self._region_function_verdict(
                    button_names, sid, page_name) == "same":
                return sid
        return None

    def register(self, screenshot_bytes: bytes, screenshot_path: str,
                 judge=None, button_names=None, region_set=None,
                 page_name: str = "",
                 region_set_authoritative: bool = True,
                 preferred_page_id: str = "") -> Tuple[str, bool]:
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

        def _result(state_id: str, is_new: bool) -> Tuple[str, bool]:
            if region_set:
                self._region_sets[state_id] = (
                    self._region_sets.get(state_id, set()) | set(region_set))
            self.record_page_variant(
                state_id,
                page_name,
                elements=button_names,
                persisted_page_id=str(preferred_page_id or ""),
            )
            return state_id, is_new

        # [2026-07-07 用户] REGION-SET IDENTITY = the SOLE merge discriminator; pHash
        # does NOT merge (it false-merged similar-layout pages — Privacy≈Bluetooth
        # pHash-dist 4 -> stranded-click desync). same set -> merge; ±1 region (seg
        # jitter) -> VLM arbitrates; all-different -> NEW. Empty region_set (modal /
        # sparse / touch) falls through to the legacy pHash+button+VLM path below.
        # revert: delete this whole `if region_set:` block.
        if region_set and region_set_authoritative:
            rs = set(region_set)
            ambiguous_sids = []
            for sid, known_rs in self._region_sets.items():
                v = region_set_verdict(rs, known_rs)
                if v == "same":
                    functional = self._region_function_verdict(
                        button_names, sid, page_name)
                    if functional == "different":
                        logger.info(
                            "[region-id] rset same as %s but available function "
                            "set differs -> SPLIT", sid[:8])
                        continue
                    if functional == "ambiguous" and judge is not None:
                        cand_path = self._states.get(sid, (None, None))[1]
                        try:
                            functional = (
                                "same" if cand_path and os.path.exists(cand_path)
                                and judge(sid, cand_path, screenshot_bytes)
                                else "different")
                        except Exception as e:
                            logger.debug("same-rset function judge errored: %s", e)
                            functional = "different"
                    # Backward-compatible callers without a function signature
                    # retain exact-region behavior; production always supplies
                    # grounded names and a judge.
                    if functional == "different":
                        continue
                    self._region_sets[sid] = known_rs | rs          # grow shared regions
                    if page_name and not self._page_names.get(sid):
                        self._page_names[sid] = page_name
                    # [身份质检] 疑似过度合并: 判了同页, 但两帧视觉差异其实很大
                    _kp = self._states.get(sid, (None, None))[0]
                    if _kp is not None and (ph - _kp) >= 20:
                        logger.warning("[身份质检] 疑似过度合并: 本帧并入 %s 但视觉差异大"
                                       "(pHash=%d) —— 区块集可能误判同页", sid[:8], ph - _kp)
                    logger.info("[region-id] register: rset=%s SAME as %s -> MERGE",
                                sorted(rs), sid[:8])
                    return _result(sid, False)
                if v == "ambiguous":
                    ambiguous_sids.append(sid)
            if judge is not None:
                for sid in ambiguous_sids:
                    cand_path = self._states.get(sid, (None, None))[1]
                    if cand_path and os.path.exists(cand_path):
                        try:
                            if judge(sid, cand_path, screenshot_bytes):
                                self._region_sets[sid] = self._region_sets.get(sid, set()) | rs
                                return _result(sid, False)
                        except Exception as e:
                            logger.debug("region-set ambiguous judge errored: %s", e)
            # A repeated frame can receive entirely new segmentation ids even
            # though its selected navigation, structured state and functions did
            # not change. Recover only exact visual duplicates; near pHash stays
            # excluded because sibling Settings pages can be visually similar.
            for sid, known_rs in self._region_sets.items():
                if self._exact_frame_region_recovery(
                        ph, button_names, sid, page_name):
                    self._region_sets[sid] = known_rs | rs
                    logger.info(
                        "[region-id] exact frame with rset drift=%s matches %s "
                        "-> MERGE", sorted(rs), sid[:8])
                    return _result(sid, False)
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
            self._page_names[new_id] = str(page_name or "")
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
            return _result(new_id, True)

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
                return _result(sid, False)

        # 2. 按钮集包含(内容判定, 无 VLM): 部分视口/滚动中的帧, 其按钮+标签是某节点全集
        #    的子集 -> 就是该节点。含内容标签, 稀疏页也能区分(用户: 内容标签就足够)。
        if button_names:
            bid = self.identify_by_buttons(button_names)
            if bid is not None:
                return _result(bid, False)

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
                    return _result(best_id, False)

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
                return _result(new_id, False)
        else:
            new_id = phash_hex
            n = 2
            while new_id in self._states:
                new_id = f"{phash_hex}-{n}"
                n += 1
        self._states[new_id] = (ph, screenshot_path)   # 存 pHash: 仅供诊断/全同判定, 不判身份
        self._page_names[new_id] = str(page_name or "")
        logger.info("[region-id] register: 内容身份无匹配 -> NEW %s", new_id[:8])
        return _result(new_id, True)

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
        selected_vp = {token for token in vp
                       if token.startswith("selected:")}
        scored = []
        for sid, node_set in self._buttons.items():
            node_disc = node_set - common
            selected_node = {token for token in node_disc
                             if token.startswith("selected:")}
            if (selected_vp and selected_node
                    and selected_vp != selected_node):
                continue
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
                 button_names=None, region_set=None, judge=None,
                 page_name: str = "") -> Optional[str]:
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
                    functional = self._region_function_verdict(
                        button_names, sid, page_name)
                    if functional == "same" or button_names is None:
                        return sid
                    if functional == "ambiguous":
                        ambiguous_sids.append(sid)
                    continue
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
