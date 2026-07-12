"""Visual BFS traversal engine — the a11y-free main loop.

Mirrors the high-level shape of the existing a11y traversal but every decision
is made from screenshots:

  register state (pHash+SSIM) -> perceive & name elements (YOLO+VLM) ->
  enqueue clickable elements (dedup by visual uid) -> click pixel center ->
  observe -> register new/loop state + add edge -> when current state is
  exhausted, dequeue next state with unvisited elements and backtrack to it.

Reuses ``StateGraph`` (add_state/add_transition/save) with ``state_type=
"visual"``. Writes StateGraph-compatible artifacts via ``ArtifactWriter``.
"""

from __future__ import annotations

import copy
import logging
import re
import tempfile
import os
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..app_lifecycle import _get_app_window_bbox, _surface_app_window
from .visual_perception import (
    ACTIVE_OVERLAY_SURFACE_KINDS,
    ACTIVE_SURFACE_PAGE,
    ACTIVE_SURFACE_POPUP_MENU,
    VisualPerception,
    VisualElement,
    _bbox_sufficiently_inside_surface,
    _normalize_surface_kind,
)
from .visual_state import (VisualStateRegistry, ElementMatcher,
                           assign_element_uids, compute_variant_signature,
                           signature_names)
from .capability_discovery import discover_capabilities
# (VisualBacktracker removed 2026-07-05 — the graph router is the sole backtrack
#  mechanism; route_to self-handles no-path via hard-reset-to-root.)
from .artifacts import ArtifactWriter
from . import visual_relocate as _reloc
# [REGION-SCROLL CHANGE 8] region-dedup (node→region→button). Only used when the
# region_dedup flag is on; import is harmless otherwise. revert: remove this import.
from .region_registry import RegionRegistry, assign_elements_to_regions, norm_names
from .visual_resume import (
    VisualResumeRebuilder,
    abnormal_button_key as resume_abnormal_button_key,
    element_from_dict as resume_element_from_dict,
    region_set_from_elements as resume_region_set_from_elements,
    sync_live_to_graph as resume_sync_live_to_graph,
)

logger = logging.getLogger(__name__)


class PerceptionUnavailable(RuntimeError):
    """The live frame produced no trustworthy visual elements.

    This is a transient rollout failure, not a valid empty UI state. Callers
    must preserve the last good graph and leave the triggering candidate
    uncommitted so a later resume can retry it.
    """

DEFAULT_PAUSE = 2.0
GRAPH_SAVE_INTERVAL = 10

# ── In-node scroll-aggregate (settings-class long lists) ────────────────────
# Most apps a11y crashed on (settings, clock, contacts, messaging) hide the bulk
# of their functional rows BELOW the fold. A single perception only sees the top
# viewport, so BFS never queues the lower rows. We swipe down, re-perceive, and
# accumulate only genuinely-new clickable elements (deduped by ElementMatcher),
# until the viewport stops changing for SCROLL_PATIENCE swipes — mirroring the
# a11y traversal's D18/D20 aggregation but purely visual. Each newly-revealed
# element remembers how many swipes from the top it took, so it can be scrolled
# back into view before being clicked.
SCROLL_PATIENCE = 2          # consecutive no-new-element swipes => bottom reached
MAX_SCROLL_STEPS = 8         # hard cap so a runaway/infinite list can't hang
# [REGION-SCROLL CHANGE 10] desktop lists (long Settings sidebar in a small window)
# may need more small wheel steps than the mobile fling cap to reach the true bottom.
DESKTOP_MAX_SCROLL_STEPS = 16
# [REGION-SCROLL CHANGE 11] Do NOT VLM-ground every scroll frame. Track movement with
# the CHEAP crop-pHash each step; only run a (costly) VLM grounding when the region
# view has changed by >= this pHash distance since the LAST grounding (~one page of
# new rows), plus once at the true bottom. Cuts grounding from per-step to ~per-page.
GROUND_STRIDE_DISTANCE = 12
DESKTOP_WHEEL_CLICKS = 8     # desktop per-step vertical wheel amount (pyautogui.vscroll
                             # units; negative=down). Parked over content, this is one
                             # viewport-ish scroll; the patience loop stops at the bottom.
# Template correlation is unstable on mostly blank Settings panels: the white
# footer strip can match anywhere with a high score and fabricate a large shift.
# Require a small but real fraction of region pixels to change before accepting
# any estimated shift.  Cursor movement is far below this threshold; a genuine
# list scroll moves text/rows across substantially more of the panel.
REGION_SCROLL_MIN_CHANGED_FRACTION = 0.005
# When the cap is hit WITHOUT a bottom/patience signal the list is non-
# terminating (Calendar's infinite agenda, a long contact/message feed). Its row
# COUNT then varies by visit (measured 103 vs 114 on the same Schedule page),
# which both bloats the node and — together with the differing captured frame —
# was forking the page into two state ids. On a runaway list we KEEP the full top
# viewport (step 0 — identical across visits, both register from the settled top)
# plus at most ``MAX_BELOW_FOLD_ON_RUNAWAY`` below-the-fold rows in scroll order,
# and DISCARD the rest. A fixed COUNT (not a swipe-depth) makes the kept set
# deterministic despite non-deterministic fling distance, so the node's element
# set reproduces across visits. (Identity no longer depends on this — lever (a)'s
# chrome-band judge merges the page regardless — but a stable, un-bloated element
# set keeps the node clean and the per-node work bounded.)
MAX_BELOW_FOLD_ON_RUNAWAY = 12
# pHash Hamming distance below which two consecutive frames are "the same view"
# (settle check + scroll-stuck detection).
VIEW_STABLE_DISTANCE = 4
SETTLE_MAX_POLLS = 4         # frames to poll for a stable canonical screenshot
INTERRUPTION_MAX_ROUNDS = 3  # bounded dismiss->re-observe rounds for stacked popups
SETTLE_PAUSE = 0.6

# ── Full-page STITCH (STITCH_NODE_IMAGE flag) ────────────────────────────────
# When stitching the node image, the scroll-aggregate uses a SMALLER, SLOWER swipe
# than the production amount=1 fling so consecutive frames overlap generously
# (the validated demo: a ~0.4-screen, 750ms swipe gives a clean composite, whereas
# the big fling advances ~1/3 screen with momentum -> ~1 ambiguous row of overlap).
STITCH_SCROLL_FRAC = 0.42    # finger-swipe span as a fraction of screen height
# A stitch capture needs MORE steps than the fling path (each small swipe reveals
# less), so the cap is raised only for the stitch path — the per-viewport path's
# MAX_SCROLL_STEPS is untouched.
STITCH_MAX_SCROLL_STEPS = 14
# Max composite height (px) the VLM may be asked to name in ONE pass. The live A/B
# found a VERY tall composite (settings home = 5 frames / ~5077px) gets DOWNSCALED
# by the VLM (Qwen) when named in one shot, so small below-fold rows drop out
# (~17 named vs the ~25+ real rows). Composites <= ~3 frames / ~3500px named in one
# pass have recall EQUAL to per-viewport. So a composite TALLER than this is TILED
# into vertical chunks each <= this cap (split on FRAME boundaries) and each chunk
# is named at full resolution; a composite <= this cap stays a SINGLE naming call.
STITCH_VLM_MAX_H = 3500
# Overlap (px) between consecutive tiled chunks so a row sitting exactly on a chunk
# SEAM appears WHOLE in at least one chunk and is not clipped/lost. The duplicate
# copies a seam row then makes in both chunks are deduped by appearance pHash
# (ElementMatcher) when the chunks' element sets are merged. ~one tall list row.
STITCH_TILE_OVERLAP_PX = 140

# ── [SCROLL-MAP CHANGE 18] map-based desktop goto (flag-guarded, default OFF) ──
# design/modules/scroll_scheme.md: the region is scrolled ONCE into a pixel-exact
# tall MAP; later gotos MEASURE the live viewport's offset inside the map instead
# of counting wheel steps (fling/animation displacement is not reproducible).
# Validated standalone: _scratch/_scrollmap_probe.py run8 = 5/5 landings,
# _scrollmap_sound_demo.py ALL PASS (incl. stale-map auto-rebuild).
# revert: set env GUIWALK_SCROLL_MAP=0 (default) — every _map_* path is dormant.
SCROLL_MAP_ENABLED = os.environ.get("GUIWALK_SCROLL_MAP", "0") == "1"
SCROLL_MAP_WHEEL_STEP = 3      # small capture step => generous stitch overlap
SCROLL_MAP_MAX_FRAMES = 24     # map-build frame cap
SCROLL_MAP_SERVO_BUDGET = 18   # measure->step fixes per goto
SCROLL_MAP_STRIP_SCORE = 0.75  # localize strip acceptance (0.6 let wallpaper through)
SCROLL_MAP_STRIPS_AGREE = 3    # strips that must agree (±3px) on the offset


# Names that carry no discriminating function — perception emits these for
# blank/icon/number boxes. They poison the cross-page name-dedup (root cause #3:
# clicking one 'icon'/'' anywhere would prune every same-named row everywhere) and
# never represent a real navigation target, so they are dropped from the global
# function-dedup and never count as a navigation candidate. All lower-cased.
_GENERIC_NAMES = frozenset({
    "", "icon", "image", "button", "text", "label", "grid", "menu", "more",
    "无名", "图标", "按钮", "未知", "unknown", "n/a", "...", "…",
})

# Genuinely cross-page shared CHROME controls — the same Back/Home/Close/Up
# navigation arrow that legitimately repeats on every page. ONLY these are deduped
# GLOBALLY by name; ordinary list rows are deduped per-(state_id, name) so a
# 'Settings'/'Search'/duplicate row on page A never prunes the same-named row on
# page B (root cause #3). All lower-cased; substring match.
_CHROME_NAMES = (
    "back", "返回", "上一步", "navigate up", "go back", "close", "关闭", "dismiss",
    "home", "主页", "首页", "up", "返回上级", "返回上一页",
)


def _scroll_action(direction: str, amount: int = 1,
                   frac: Optional[float] = None,
                   slow: bool = False) -> Dict[str, Any]:
    """A SCROLL step. ``frac`` (0..1) requests a SHORTER finger swipe spanning that
    fraction of the screen instead of the default ~2/3 fling, and ``slow`` requests
    a longer-duration (low-momentum) gesture — together they give a small,
    well-overlapping scroll for full-page STITCHING (the production amount=1 fling
    advances ~1/3 the screen with momentum, leaving only ~1 ambiguous row of
    overlap). Both are additive params the Android controller honours; omitting
    them (the default) reproduces today's exact behaviour."""
    params: Dict[str, Any] = {"direction": direction, "amount": amount}
    if frac is not None:
        params["frac"] = float(frac)
    if slow:
        params["slow"] = True
    return {"action_type": "SCROLL", "parameters": params}


def _region_scroll_moved(
    previous: Any,
    current: Any,
    step_shift: int,
    step_score: float,
    *,
    min_shift: int,
    min_score: float,
) -> bool:
    """Accept a desktop region shift only with non-trivial pixel evidence."""
    try:
        import numpy as np
        if previous is None or current is None \
                or previous.shape != current.shape or previous.size == 0:
            return False
        delta = np.abs(
            previous.astype(np.int16) - current.astype(np.int16))
        changed_fraction = float((delta.max(axis=2) > 15).mean())
    except Exception:
        return False
    return bool(
        changed_fraction >= REGION_SCROLL_MIN_CHANGED_FRACTION
        and int(step_shift) >= int(min_shift)
        and float(step_score) >= float(min_score)
    )


# [REGION-SCROLL CHANGE 6 helpers] name normalisation for OCR name-verify.
_NAME_TOK = re.compile(r"[0-9a-z一-鿿]+")


def _norm_name(s: str) -> str:
    """Lowercase, keep alnum + CJK tokens, collapse whitespace."""
    return " ".join(_NAME_TOK.findall((s or "").lower()))


def _name_match(target: str, got: str) -> bool:
    """True if OCR/live text ``got`` plausibly IS the ``target`` label.
    Substring hit, or >=60% of the target's tokens present in ``got``."""
    if not target or not got:
        return False
    if target in got:
        return True
    tt = set(_NAME_TOK.findall(target))
    gg = set(_NAME_TOK.findall(got))
    return bool(tt) and (len(tt & gg) / len(tt)) >= 0.6


# [REGION-SCROLL CHANGE 8] modal-aware region segmentation prompt (validated in
# _scratch/_modal_regseg_probe.py). Used only when region_dedup is on.
# [G2 fix 2026-07-03] The modal-aware rewrite dropped the §7 prompt's two load-
# bearing constraints — (a) "app window ONLY, exclude the desktop / system tray /
# left Dock launcher" and (b) a concrete role glossary — and regressed hard on a
# FULL-SCREEN shot: the content region swallowed the Ubuntu Dock icons (VLC/Sheets
# polluted the content signature -> false "shared" skip) and the whole nav sidebar
# collapsed into a single toolbar item. The §7 wording, re-verified live on the
# EXACT failing frame, segments it perfectly (nav_sidebar tight around all 22 rows,
# content starts at the sidebar edge, Dock excluded). Restore those constraints;
# keep the modal branch. revert: git-diff this block back to the terser version.
# [2026-07-07 用户: 身份质检根因] 纯 window-chrome 区块(标题栏/菜单栏/状态栏)每页都一样,
# 对【区分页面】零贡献,却因 VLM seg 不稳定而时有时无地被切出来 -> 混进区块集身份 -> 同一页
# rset 抖动 -> 过度分裂(实证: 蓝牙同图 pHash=0 却因 titlebar 时切时不切建了两个节点)。身份
# 只取【有语义、能区分页面】的区块; chrome 排除。revert: 清空这个集合。
_IDENTITY_CHROME_ROLES = frozenset({"titlebar", "menubar", "statusbar"})

_REGION_SEG_PROMPT = (
    "这是一张桌面 GUI 截图。请把**当前活动应用窗口**划分成功能区块(region/panel),用于 UI 遍历。\n"
    "**只划分应用窗口内部**;**务必排除**屏幕最左侧的系统 Dock/启动器图标、桌面背景、"
    "顶部/底部系统任务栏——它们不属于应用窗口,绝不能并入任何区块(尤其不能并入 content)。\n"
    "先判断是否存在**模态对话框/弹窗**(居中浮层、背景通常变暗、需先处理它):\n"
    "- **若有 modal**:以**对话框内部结构**为准划分,role 只能取 "
    "dialog_titlebar / tab_bar / form_body / action_bar / other;"
    "背景(其后的侧栏/主内容)只给一个 role=background 的大框。\n"
    "  · tab_bar 只用于包含**至少两个同级页面标签**的横向标签栏;多个标签应大致同一 y、"
    "相邻排列(如 Identity/IPv4/IPv6/Security)。单个表单字段、字段标题、输入框、复选框"
    "绝不是 tab_bar;不确定时宁可不输出 tab_bar,归入 form_body。tab_bar 的 bbox 必须覆盖"
    "整条标签栏和全部标签,不能只框当前选中的一个标签。\n"
    "- **若无 modal**:role 只能取以下之一——\n"
    "  · titlebar:窗口标题栏(最小化/最大化/关闭)\n"
    "  · menubar:顶部菜单栏(File/Edit…)\n"
    "  · nav_sidebar:**左侧完整的导航分类列表**(设置类应用常有 10~25 个分类项:"
    "Network/Bluetooth/Sound/Displays… 一直到底部),框要**竖向框住整列所有项**\n"
    "  · toolbar:工具/操作按钮条(通常在标题栏下或内容区顶部,项目少)\n"
    "  · content:右侧当前分类的详情面板;左边界必须紧贴 nav_sidebar 右缘,不得覆盖侧栏\n"
    "  · statusbar:底部状态栏\n"
    "每个区块给:role, bbox=[x0,y0,x1,y1](**0~1000 归一化整数**,左上原点), "
    "scrollable(true/false), note(一句话)。\n"
    "只输出一个 JSON,无解释无 markdown:\n"
    '{"is_modal":false,"regions":[{"role":"nav_sidebar","bbox":[40,80,250,1000],'
    '"scrollable":true,"note":"左侧设置分类列表(全部项)"},{"role":"content",'
    '"bbox":[250,80,1000,1000],"scrollable":false,"note":"当前分类详情"}]}'
)


def _click_action(elem: VisualElement) -> Dict[str, Any]:
    return {
        "action_type": "CLICK",
        "parameters": {"x": int(elem.center[0]), "y": int(elem.center[1]), "button": "left"},
    }


def reconcile_verdict(cur_rset, believed_rset, verdict_fn, thrash_count, thrash_limit):
    """[2026-07-07 用户 问题1] 串页自纠决策核心 — 纯函数, 完整性优先.

    在原地点候选前(或回溯落点后)核对 "引擎以为的页" 与 "当前帧真实区块集":
      cur_rset      当前帧几何区块集 (role:rid)
      believed_rset current_id 的存储区块集 (region_registry.regions_of)
      verdict_fn    region_set_verdict(a,b) -> "same"/"different"/"ambiguous"
      thrash_count  这条 (believed→cur) 串页边已触发过的次数
      thrash_limit  达此次数才隔离该边 (默认 3)

    返回:
      "ok"         放行 — 自洽, 或无法判定则不误伤 (交下游像素兜底)
      "resync"     串页 — 只重定位 current_id, 候选留在原页账本, 绝不标死页
      "quarantine" 同一串页边反复 >= thrash_limit — 隔离这条边 (是边不是页)

    fail-open: cur_rset 为空 (几何切分失败 / 模态弹窗) -> "ok", 不误伤。
    below-fold 不影响: 比的是区块集 rid 身份, 滚动不改 rid, 所以首屏没滚全也不误伤。
    """
    if not cur_rset or not believed_rset:             # 几何失败/模态/无身份 -> 放行
        return "ok"
    v = verdict_fn(cur_rset, believed_rset)
    if v in ("same", "ambiguous"):                    # 自洽 / 不确定 -> 放行
        return "ok"
    if thrash_count + 1 >= thrash_limit:              # 反复横跳同一边 -> 隔离边
        return "quarantine"
    return "resync"                                   # 首次串页 -> 只重定位


def _region_guard_reject(elem: VisualElement,
                         live_center: Optional[List[int]]) -> bool:
    """[2026-07-06 (c) 用户: 出区块就 fail] True iff a retargeted click point
    landed OUTSIDE the element's recorded region bbox — a mis-locate.

    The retarget/re-perception can false-match a look-alike FAR from the
    element (Color's sidebar-row crop matched the "Network" TITLE ->
    live_center [1123,48], off the sidebar). An element can only move WITHIN
    its own region — the region bbox bounds BOTH vertical AND horizontal
    scroll/drag (the REGION box, not the element's x-column, so a
    horizontally-scrolling region does not false-reject a valid move).
    Elements with no region_bbox (not from a region scroll) are not guarded
    (zero false reject). Caller drops the center -> fail-closed click skip.
    """
    rb = getattr(elem, "region_bbox", None)
    if live_center is None or not rb:
        return False
    return not (rb[0] <= live_center[0] <= rb[2]
                and rb[1] <= live_center[1] <= rb[3])


class VisualTraversalEngine:
    def __init__(
        self,
        env,
        agent,
        perception: VisualPerception,
        app_name: str,
        output_root: str,
        max_states: int = 50,
        max_actions: int = 200,
        relaunch_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        focus_guard_enabled: bool = True,
        scroll_aggregate: bool = True,
        settle: bool = True,
        stitch_node_image: bool = False,
        region_dedup: bool = False,
        preserve_initial_surface: bool = False,
        verify_navigation_effect: bool = True,
        discovery_precondition_resolver: Optional[Any] = None,
        cleanup_discovery_resources: bool = True,
    ):
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim

        self.env = env
        self.agent = agent
        self.perception = perception
        self.app_name = app_name
        self.max_states = max_states
        self.max_actions = max_actions
        # Scroll-aggregate reveals below-the-fold elements. Touch (Android) uses a
        # SWIPE; desktop uses MOVE-cursor-to-content + wheel SCROLL (the desktop
        # wheel scrolls whatever sits under the cursor, so the cursor must be parked
        # over the scrollable content first — see _scroll_aggregate). The re-perceive
        # + viewport-unchanged patience loop is platform-agnostic, so enabling it on
        # desktop only requires swapping the scroll action + restore. Full-page
        # STITCH stays touch-only (its small-swipe overlap capture is Android-tuned).
        try:
            is_touch = str(getattr(env, "vm_platform", "")).lower() == "android"
        except Exception:
            is_touch = False
        self._is_touch = is_touch
        self._scroll_aggregate_enabled = scroll_aggregate
        # [REGION-SCROLL CHANGE 8] region-dedup: when ON (desktop), node registration
        # segments regions (VLM), registers each in a shared RegionRegistry, scrolls
        # only NEW scrollable regions to full, and SKIPS re-scroll/re-explore of a
        # region already seen on another node. Default OFF = existing behaviour.
        self._region_dedup = bool(region_dedup)
        # An attached/live run may intentionally start on a functional dialog.
        # In that mode the current surface is the traversal root, so startup
        # popup cleanup must not dismiss it before registration.  Keep the
        # historical cleanup behaviour as the default for cold app launches.
        self._preserve_initial_surface = bool(preserve_initial_surface)
        self._verify_navigation_effect = bool(verify_navigation_effect)
        # Compatibility-only prerequisite hook retained for collection adapters.
        # Capability traversal itself never invokes it: Create/Add controls are
        # ordinary frontier actions and domain prerequisite planning belongs to
        # later capability composition.
        self.discovery_precondition_resolver = discovery_precondition_resolver
        self._cleanup_discovery_resources_enabled = bool(
            cleanup_discovery_resources)
        self._discovery_cleanup_action_count = 0
        self._discovery_setup_reports: List[Dict[str, Any]] = []
        self.region_registry = RegionRegistry()
        self._settle_enabled = settle
        # STITCH_NODE_IMAGE (flag, default OFF = exactly today's per-viewport
        # behaviour). When ON, _scroll_aggregate captures its scroll frames with
        # SMALLER swipes, the engine stitches them into one tall full-page composite
        # (visual_stitch), perceives that composite ONCE for naming (instead of N
        # per-viewport naming calls), uses it as the node's canonical screenshot,
        # and maps each composite-detected element back to its (scroll_step,
        # in-viewport y) so it can still be scrolled-into-view + clicked. Identity is
        # UNCHANGED (element-set / chrome-band — never the composite pixels), so the
        # fling-varying frame-set can't re-introduce scroll-splits. Only meaningful
        # on a touch surface where scroll-aggregate runs.
        self._stitch_node_image = bool(stitch_node_image) and self._scroll_aggregate_enabled
        # Filled by _scroll_aggregate on the most recent call when stitching is ON:
        # the ordered scroll frames (PNG bytes) and per-frame element-anchored
        # content offsets (frame i-1 -> i shift in px, or None). Read by _register
        # immediately after the aggregate call, then cleared.
        self._last_scroll_frames: List[bytes] = []
        self._last_scroll_offsets: List[Optional[float]] = []

        self.graph = StateGraph(app_name)
        # [2026-07-08 用户] 落盘前把 live 元素状态回填进节点(见 _sync_live_to_graph)。
        self.graph._live_sync = self._sync_live_to_graph
        self.registry = VisualStateRegistry(namespace=app_name)
        self.writer = ArtifactWriter(output_root)
        self.graph_save_path = os.path.join(output_root, "graph.json")

        # Shared per-run cache + role ledger.  The ledger is observational and
        # persists logical calls, transport attempts, latency/tokens and cache
        # hits to ``vlm_calls.json`` for cost/quality A/B runs.
        from .visual_cache import VLMCallLedger, VLMRoleCache
        self.vlm_ledger = VLMCallLedger(
            os.path.join(output_root, "vlm_calls.json"))
        self.vlm_cache = VLMRoleCache(ledger=self.vlm_ledger)

        # In-traversal VLM agent roles (a11y-free): semantic page identity,
        # cross-page explored-function memory, and the next-button explorer.
        from .visual_agents import (
            PageIdentityJudge, ExplorationMemory, ExplorerAgent, AppFocusGuard,
            InterruptionDismisser, AnnotationReviewer, ReviewDebugSink,
            classify_edge_consistency, classify_scroll_waste, ClickEffectVerifier,
            StatefulRiskGuard)
        self._classify_edge_consistency = classify_edge_consistency
        self._classify_scroll_waste = classify_scroll_waste
        # Production semantic click-effect gate: one before/after call for each
        # navigation click; no-effect and wrong landings are quarantined.
        self.click_verifier = ClickEffectVerifier(
            agent, ledger=self.vlm_ledger)
        self.stateful_risk_guard = StatefulRiskGuard(
            agent, ledger=self.vlm_ledger)
        self.page_judge = PageIdentityJudge(
            agent, cache=self.vlm_cache, ledger=self.vlm_ledger)
        self.mem = ExplorationMemory()
        # Resume rehydration is built entirely on fresh temporary objects.  The
        # factories clone the live registry configuration so a later resume does
        # not silently reset tuned identity/region thresholds to class defaults.
        self._resume_rebuilder = VisualResumeRebuilder(
            registry_factory=lambda: VisualStateRegistry(
                phash_threshold=self.registry.phash_threshold,
                ssim_threshold=self.registry.ssim_threshold,
                namespace=self.registry.namespace,
            ),
            region_registry_factory=lambda: RegionRegistry(
                overlap_threshold=self.region_registry.overlap_threshold,
                min_names=self.region_registry.min_names,
            ),
            memory_factory=ExplorationMemory,
            element_type=VisualElement,
            identity_chrome_roles=_IDENTITY_CHROME_ROLES,
            normalize_name=_norm_name,
            is_chrome_name=self._is_chrome_name,
        )
        self.explorer = ExplorerAgent(
            agent, self.mem, ledger=self.vlm_ledger)
        # Exception-handling agent (two-layer, 用户 2026-07-05): grounding flags
        # is_interruption on a frame (boot wizard / cookie / update / permission /
        # ad popup); this VLM agent then picks the control that closes it so we
        # register the REAL page, not the popup (task #42). No hard-coded close-word
        # list — the VLM decides, so non-standard keys / multi-step / decline cases
        # all work.
        self.interruption = InterruptionDismisser(
            agent, ledger=self.vlm_ledger)
        self._dismiss_enabled = True
        # [2026-07-06] Annotation QA: after a node is grounded, a reviewer VLM checks
        # the boxes like a human (wrong / missing / duplicate). Log-only wiring for
        # now (safe, fails open) — surfaces grounding quality per node; the dedup /
        # re-ground / stop-scroll consumption is a follow-up.
        self.reviewer = AnnotationReviewer(agent, ledger=self.vlm_ledger)
        # [2026-07-06] DEBUG-agent mode: with env GUIWALK_REVIEW_DEBUG=1, persist
        # every node's reviewer verdict + engine mis-click/retarget events to
        # <output_root>/_review_debug.jsonl (structured, UTF-8) so a run's grounding
        # quality + fly-clicks are inspectable without grepping the log. No-op when
        # the env is unset (production default).
        _dbg_path = (os.path.join(output_root, "_review_debug.jsonl")
                     if os.environ.get("GUIWALK_REVIEW_DEBUG") else None)
        self.review_debug = ReviewDebugSink(_dbg_path)
        # [spec B] (src, button-name) -> first dst, for non-deterministic edge detect
        self._edge_dsts: Dict[Any, Any] = {}
        # [2026-07-06 用户] region-集合身份 (observer): node_id -> {"role:rid"} set
        from .visual_state import region_set_verdict as _rsv
        self._region_set_verdict = staticmethod(_rsv).__func__
        if self.review_debug.enabled:
            logger.info("review DEBUG sink ON -> %s", _dbg_path)
        # Let perception reuse the same pHash cache for its naming call so a
        # re-perceived identical frame (route/reconcile re-observe) isn't re-named.
        try:
            self.perception.cache = self.vlm_cache
            self.perception.vlm_ledger = self.vlm_ledger
        except Exception:
            pass
        # [2026-07-07 用户 删除] 感知 state-reuse(pHash 抄近路)已删:它在 grounding
        # 之前用 pHash 判身份、绕过 region-set,GNOME Settings 框架相似的子页被误判成
        # 已见帧 → 复用旧元素 → content 区块永不更新 → 全部假合并进 Network(暗坑)。
        # 每帧都真感知,region-set 身份才能生效。
        # App-focus guard: keep traversal inside the target app; relaunch if a
        # click/crash kicks us out to the launcher, recents, power menu, a crash
        # dialog, or a different app — so off-app screens never become nodes.
        self.relaunch_fn = relaunch_fn
        self.focus_guard = (
            AppFocusGuard(
                agent, app_name, cache=self.vlm_cache,
                is_touch=self._is_touch, ledger=self.vlm_ledger)
            if focus_guard_enabled else None)
        self._relaunch_attempts = 0

        # [2026-07-05 用户决定] The legacy VisualBacktracker (blind BACK / raw path
        # replay / hard reset) was REMOVED — the graph router below is the SOLE
        # backtrack mechanism. Its route_to() self-handles the no-path case by
        # hard-resetting to root and re-routing, so no separate backtracker is
        # needed; the old blind BACK is exactly what thrashed into the sibling-page
        # retry storms (settings run 2026-07-05).

        # state_id -> {"elements": [VisualElement], "path": [action dicts]}
        self._state_data: Dict[str, Dict[str, Any]] = {}
        self._bfs_queue: deque[str] = deque()
        self._visited_uids: set[str] = set()
        # Failed live-target / semantic-effect attempts are retried once.  The
        # second failure retires only this node-local candidate (without marking
        # the shared region ledger), preventing an infinite retry while allowing
        # the same shared button to be resolved from another stable page.
        self._click_failures: Dict[Tuple[str, str], int] = {}
        # Terminal button failures. Shared desktop regions use region_id+name;
        # pages without a stable region fall back to state_id+uid/name.
        self._abnormal_buttons: set[tuple[str, str, str]] = set()
        self._last_off_app_kind = ""
        self._last_off_app_reason = ""
        # [2026-07-07 用户 问题1] 串页自纠状态: 上一帧真实区块集(自检免费复用)、
        # 每条串页边触发计数、隔离边集(router 规划绕开)。
        self._last_arrival_rset: set = set()
        self._reconcile_counts: dict = {}
        self._quarantined_edges: set = set()
        self.RECONCILE_THRASH_LIMIT = 3
        # [homogeneous-group cross-frame dedup] (state_id, group) pairs whose ONE
        # representative was already explored. Survives re-detection, so a
        # same-kind list (app-notification items backups/files/…, alarms, songs)
        # is NOT re-entered from its first item every time we return to the page.
        # The per-frame seen_groups collapse only dedups within one detection;
        # this makes "explore one representative" persist across frames — the fix
        # for the backups dialog spin (stale uid/name that live-dedup misses).
        self._explored_groups: set[tuple[str, str]] = set()
        # Functional-state controls are explored one axis at a time.  While a
        # reversible mutation is active, shared navigation and independent state
        # axes are held back until the newly exposed local functions are drained,
        # then the inverse control is executed and verified.  This avoids the 2^N
        # product of unrelated switches and prevents a run from casually leaving
        # the sandbox in a mutated state.
        self._active_state_mutation: Optional[Dict[str, Any]] = None
        self._stateful_inflight: Optional[Dict[str, Any]] = None
        self._stateful_probe_count = 0
        self._stateful_probe_sources: set[tuple[str, str, str]] = set()
        # Zero means no separate stateful cap: the global action budget and the
        # mandatory one-axis-at-a-time restore transaction already bound work.
        # A finite opt-in cap is fail-closed at traversal end; it may never make
        # the frontier look complete while safe controls remain unexecuted.
        self._stateful_probe_limit = max(
            0, int(os.environ.get("GUIWALK_MAX_STATEFUL_PROBES", "0")))
        self._stateful_per_node_limit = max(
            0, int(os.environ.get("GUIWALK_MAX_STATEFUL_PROBES_PER_NODE", "0")))
        self._stateful_budget_blocked = False
        self._action_count = 0
        # [M1 graph router, §11] ALWAYS ON (2026-07-05 用户决定: sole backtrack
        # mechanism; the GUIWALK_GRAPH_ROUTER flag + its off-path were removed). A
        # frontier backtrack routes by GRAPH PATH (region-inherited edges, Q2) —
        # sidebar edges are inherited by every page, so returning to any node is a
        # shortest hop sequence, not a sibling-page-confusing blind BACK. route_to
        # self-handles no-path by hard-resetting to root + re-routing. Router holds
        # only graph/plan logic; the execution primitives are engine-provided.
        from .visual_router import VisualRouter
        self.router = VisualRouter(
            graph=self.graph, region_registry=self.region_registry,
            state_data=self._state_data,
            identify_fn=self._router_identify,
            click_button_fn=self._router_click_button,
            back_fn=self._router_back,
            hard_reset_root_fn=self._router_hard_reset_root,
            quarantined_edges=self._quarantined_edges)   # [问题1] 绕开串页隔离边
        logger.info("[M1] graph router ACTIVE (sole backtrack mechanism)")
        # Global failed-backtrack budget. The contacts run looped ~60min with 56
        # failed backtracks (each fires a slow kill+clear+relaunch that the app
        # increasingly didn't survive) and never even flushed graph.json. Cap the
        # TOTAL number of failed backtracks across the whole run: once exceeded,
        # the BFS frontier is effectively unreachable from here, so stop cleanly
        # (and we always flush the graph) instead of burning the wall-clock cap.
        self._backtrack_fail_count = 0
        # Thrash guard. Backtrack work (BACK presses, pm-clear relaunches, replay)
        # does NOT increment _action_count, so a run that SUCCEEDS at each
        # backtrack but never registers a new node (re-exploring the same handful
        # of pages, each move a slow hard-reset) is invisible to the max_actions
        # budget and can spin for HOURS (observed: settings breadth-first did 1546
        # hard-resets / 7 nodes / ~7h before the wall clock). Count consecutive
        # frontier MOVES (dequeue+backtrack) that produce no new node; once the
        # graph stops growing for this many moves the frontier is unproductive
        # here — end cleanly with whatever was collected.
        self._moves_without_new = 0
        self._last_node_count = 0

    # Consecutive backtrack-moves with ZERO new nodes before we declare the
    # frontier unproductive and stop (each move can be a slow relaunch, so this
    # bounds a thrash to minutes, not hours).
    MAX_MOVES_WITHOUT_NEW = 25

    # ── helpers ──────────────────────────────────────────────────────────
    def _screenshot_to_tmp(self, shot: bytes) -> str:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.write(shot)
        tmp.close()
        return tmp.name

    @staticmethod
    def _screen_wh(obs: Dict[str, Any]) -> Tuple[int, int]:
        """(w, h) of the current screenshot — the pixel space the element boxes
        and centers live in. Read from the screenshot itself so it matches the
        coordinates exactly (avoids any logical-vs-physical resolution mismatch).
        Falls back to a phone-portrait default if the obs has no usable shot."""
        import io as _io
        from PIL import Image
        shot = obs.get("screenshot") if isinstance(obs, dict) else None
        if shot:
            try:
                return Image.open(_io.BytesIO(shot)).size  # (w, h)
            except Exception:
                pass
        return (1080, 2400)

    @staticmethod
    def _frame_phash(shot: bytes):
        """pHash of a frame for cheap same-view comparison (settle / scroll)."""
        import io as _io
        import imagehash
        from PIL import Image
        return imagehash.phash(Image.open(_io.BytesIO(shot)).convert("RGB"))

    def _frame_state_id(self, obs: Optional[Dict[str, Any]],
                        elements: Optional[List["VisualElement"]] = None
                        ) -> Optional[str]:
        """Read-only identity of ``obs``'s frame: which EXISTING state is it?

        Thin wrapper over ``registry.identify`` (VLM-free, no mutation) that
        handles the SSIM temp-file. Returns the matched state_id or None when the
        frame is not a confident match to any known state. Used only to VERIFY the
        engine's believed position before recording an edge (transition-
        attribution fix) — never to register or rename a state.

        IDENTITY SIGNAL: this passes BOTH the frame's REGION SET (``_arrival_
        region_set``, geometric) and its element name signature to identify().
        When the region set is non-empty (desktop / segmented pages) it is the
        SOLE signal inside identify() — pHash does NOT decide, so a pixel-near but
        structurally-different sibling (Privacy≈Bluetooth, Search≈Screen) can no
        longer false-confirm and corrupt the edge dst. Only an empty region set
        (touch / modal / sparse) falls back to identify()'s content tier
        (exact-pHash / tight-pHash+SSIM+overlap-veto / button-set containment).
        See ``VisualStateRegistry.identify`` for the exact branch order.
        """
        if not isinstance(obs, dict):
            return None
        shot = obs.get("screenshot")
        if not shot:
            return None
        names = None
        if elements:
            names = signature_names(elements)  # §1+§7: group-folded identity signature
            if not names:
                names = None
        tmp_path = self._screenshot_to_tmp(shot)
        # [2026-07-07 用户] region-set identity for the router-hop / pre-click "where
        # am I" check: compute THIS frame's region set (geometric, from its grounded
        # els) and hand it to identify() as the SOLE signal — so the router no longer
        # false-confirms a pHash-near sibling (Privacy≈Bluetooth) as the target.
        # Empty (touch/modal/sparse) -> identify falls back to its legacy pHash+veto.
        _rset = self._arrival_region_set(obs, elements) if elements else set()
        try:
            # [2026-07-08 用户 根因C] 传 judge:region_set 判 ambiguous(±1 区块抖动)时,
            # identify 交同一个 VLM judge 仲裁而非直接 None —— back 落到抖了一格的已知页
            # 能认回, 不再误判迷路触发 hard-reset。
            return self.registry.identify(shot, tmp_path, button_names=names,
                                          region_set=_rset,
                                          judge=self._judge_same_page,
                                          page_name=(getattr(
                                              self.perception,
                                              "last_page_name", "") or ""))
        except Exception as e:
            logger.debug("frame identity check failed (%s)", e)
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    @staticmethod
    def _renumber_unique(elements: List[VisualElement]) -> None:
        """Give every element a unique contiguous ``id`` for THIS node, in place.

        Perception numbers each frame 0..N on its own; the scroll-aggregate then
        concatenates the top frame with each re-perceived scrolled frame, so the
        merged set carries DUPLICATE ids (the same 0..N run repeated per frame).
        A node must own a single id space — otherwise an id->element map collides
        and the wrong element is clicked. We assign ids in reading order
        (top→bottom, left→right) so the numbering is stable across re-visits and
        matches the order the ExplorerAgent and SoM image present elements in.
        Each element's name / clickable flag / center are untouched and travel
        with their record, so re-id only fixes the KEY, never the binding."""
        order = sorted(range(len(elements)),
                       key=lambda i: (elements[i].center[1], elements[i].center[0]))
        for new_id, i in enumerate(order):
            elements[i].id = new_id

    def _settle(self, obs: Dict[str, Any]) -> Dict[str, Any]:
        """Poll until two consecutive frames are pHash-stable before we treat
        ``obs`` as canonical. Removes transient keyboard/transition frames so the
        registered node screenshot (and its pHash state-id) is a settled view at
        a uniform resolution — the blurry/mid-animation 'All apps' & 'Search'
        nodes the reviewer flagged. Best-effort: returns the latest obs on any
        error or if it never fully settles within ``SETTLE_MAX_POLLS``."""
        import time as _time
        shot = obs.get("screenshot")
        if not shot:
            return obs
        try:
            prev = self._frame_phash(shot)
        except Exception:
            return obs
        for _ in range(SETTLE_MAX_POLLS):
            _time.sleep(SETTLE_PAUSE)
            try:
                nxt = self.env._get_obs()
            except Exception:
                return obs
            nshot = nxt.get("screenshot")
            if not nshot:
                return obs
            try:
                cur = self._frame_phash(nshot)
            except Exception:
                return nxt
            obs = nxt
            if (cur - prev) <= VIEW_STABLE_DISTANCE:
                return nxt  # two consecutive stable frames -> settled
            prev = cur
        return obs

    def _dismiss_interruptions(self, obs: Dict[str, Any],
                               force_first: bool = False) -> Dict[str, Any]:
        """Close interruption popups overlaying the real page so the node we
        register is the app itself, not the popup (task #42: boot wizard / cookie /
        update / rating / permission / ad). Two-layer (用户): the grounding agent
        flags ``is_interruption``; the InterruptionDismisser agent picks the control
        that closes it (NO hard-coded close-word list — the VLM decides, so
        non-standard keys / multi-step / decline-don't-accept all work). Bounded
        loop dismiss -> re-observe -> re-check so stacked popups clear and a
        mis-judged frame can't loop forever. Flag-guarded; fails safe (returns the
        latest obs on any error) so it never blocks exploration.

        force_first (用户 2026-07-08): at app startup, ASK THE DISMISSER on the very
        first frame even if the grounder did NOT flag is_interruption. Geometry-blind
        welcome/update overlays are exactly the frames the grounder may mis-tag as a
        functional modal; the dismisser's own prompt judges semantically and safely
        returns ``done`` on a genuinely normal page, so an unconditional first look
        can't register a welcome page as the root node. Later rounds still gate on
        the flag (cheap, avoids a VLM call once the app is clean)."""
        if not getattr(self, "_dismiss_enabled", True) or self.interruption is None:
            return obs
        for _round in range(INTERRUPTION_MAX_ROUNDS):
            shot = obs.get("screenshot")
            if not shot:
                return obs
            try:
                els = self.perception.detect_and_name(shot)
            except Exception as e:
                logger.debug("dismiss: perception failed (%s)", e)
                return obs
            flagged = getattr(self.perception, "last_is_interruption", False)
            # first startup frame: consult the dismiser regardless of the grounder
            # flag (it returns done on a normal page); afterwards trust the flag.
            if not flagged and not (force_first and _round == 0):
                return obs  # no (longer an) interruption popup -> settled
            decision = self.interruption.decide(shot, els)
            btn = decision.get("button")
            # [agent transcript] record the关窗工 verdict (what it closes, or why not).
            self.review_debug.record_agent(
                "dismisser", step=self._action_count,
                verdict=(getattr(btn, "name", "") if btn else "no-control"),
                reason=str(decision.get("reason", ""))[:120], round=_round + 1)
            if decision.get("action") != "click" or btn is None:
                if decision.get("action") == "done" and not flagged:
                    logger.info("dismiss: normal frame confirmed; no interruption")
                elif flagged:
                    logger.info("dismiss: interruption flagged but no safe control "
                                "chosen — leaving frame as-is")
                else:
                    logger.info("dismiss: no dismissal requested — leaving frame as-is")
                return obs
            cx, cy = btn.center
            logger.info("dismiss: closing interruption via '%s' (round %d/%d)",
                        btn.name, _round + 1, INTERRUPTION_MAX_ROUNDS)
            try:
                obs = self.env.step(
                    {"action_type": "CLICK",
                     "parameters": {"x": cx, "y": cy, "button": "left"}},
                    pause=DEFAULT_PAUSE)
                if self._settle_enabled:
                    obs = self._settle(obs)
            except Exception as e:
                logger.warning("dismiss: click failed (%s)", e)
                return obs
        logger.info("dismiss: still flagged after %d rounds — giving up",
                    INTERRUPTION_MAX_ROUNDS)
        return obs

    def _record_scroll_evidence(self, **payload: Any) -> None:
        recorder = getattr(getattr(self, "graph", None),
                           "record_scroll_scope", None)
        if recorder is None:
            return
        try:
            recorder(**payload)
        except Exception as exc:
            logger.debug("scroll evidence record failed: %s", exc)

    def _begin_node_local_accumulation(self) -> None:
        self._scroll_node_local_functions: List[Dict[str, Any]] = []
        VisualTraversalEngine._accumulate_node_local_functions(self)

    def _accumulate_node_local_functions(self) -> None:
        """Union non-frontier function records from every grounded viewport."""
        records = getattr(self, "_scroll_node_local_functions", None)
        if records is None:
            records = self._scroll_node_local_functions = []
        for record in list(getattr(
                getattr(self, "perception", None),
                "last_node_local_functions", []) or []):
            if isinstance(record, dict) and record not in records:
                records.append(copy.deepcopy(record))

    def _collected_node_local_functions(
        self, initial: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        records = [copy.deepcopy(item) for item in (initial or [])]
        for record in getattr(self, "_scroll_node_local_functions", []) or []:
            if isinstance(record, dict) and record not in records:
                records.append(copy.deepcopy(record))
        return records

    def _is_short_non_scrollable_overlay(
        self,
        obs: Dict[str, Any],
        elements: List[VisualElement],
    ) -> bool:
        """Whether the current touch surface must not enter page aggregation.

        Android dropdown/overflow menus are transient active surfaces over a
        background list.  Swiping them as if they were the page dismisses or
        shifts the popup, then later clicks use an option label against the now
        active background row.  A structured ``popup_menu`` defaults to static;
        an explicitly scrollable option surface remains eligible.  For legacy
        modal responses without ``surface_kind``, a compact non-scrollable modal
        is also treated as static.
        """
        perception = getattr(self, "perception", None)
        is_modal = bool(getattr(perception, "last_is_modal", False))
        kind = _normalize_surface_kind(
            getattr(perception, "last_surface_kind", ""),
            is_modal=is_modal,
        )
        surface = getattr(perception, "last_window_xywh", None)
        scrollable = getattr(perception, "last_surface_scrollable", None)
        for element in elements or []:
            element_kind = _normalize_surface_kind(
                getattr(element, "surface_kind", ""),
                is_modal=(getattr(element, "surface_kind", "")
                          in ACTIVE_OVERLAY_SURFACE_KINDS),
            )
            if element_kind in ACTIVE_OVERLAY_SURFACE_KINDS:
                kind = element_kind
                is_modal = True
                surface = getattr(element, "surface_bbox_xywh", None) or surface
                if getattr(element, "surface_scrollable", None) is not None:
                    scrollable = element.surface_scrollable
                break
        if not is_modal or kind not in ACTIVE_OVERLAY_SURFACE_KINDS:
            return False
        if scrollable is True:
            return False
        if kind == ACTIVE_SURFACE_POPUP_MENU:
            return True
        # Backward-compatible compact-dialog guard.  Old cached responses know
        # only ``is_modal``; do not send 3-6 page swipes through a small confirm or
        # option popup.  Large functional dialogs can still be audited normally.
        try:
            _sw, sh = self._screen_wh(obs)
            surface_height = float(surface[3])
        except Exception:
            return scrollable is False
        return surface_height <= max(1.0, float(sh) * 0.55)

    def _scroll_aggregate(self, obs: Dict[str, Any],
                          first_elements: List[VisualElement],
                          state_id: str = "") -> List[VisualElement]:
        """Aggregate a scrollable page's clickable elements over the WHOLE page.

        Starting from the top viewport (``first_elements`` already perceived),
        swipe down, re-perceive, and append only genuinely-new clickable elements
        (deduped against everything seen so far by appearance pHash via
        ``ElementMatcher``). Stop when the viewport is unchanged for
        ``SCROLL_PATIENCE`` swipes (true bottom — absorbs single-frame jitter) or
        ``MAX_SCROLL_STEPS`` is hit, then scroll back to the top so the page is
        left in its canonical (top) position. Each appended element records the
        ``scroll_steps`` (downward swipes from top) at which it became visible,
        so the engine can scroll it back into view before clicking.

        No-op (returns ``first_elements``) when the env can't scroll — keeps the
        desktop path and any non-scrollable page unaffected.

        When ``STITCH_NODE_IMAGE`` is on, this also records the ordered scroll
        frames and a per-frame element-anchored content offset (the median vertical
        delta of elements matched across consecutive frames) into
        ``self._last_scroll_frames`` / ``self._last_scroll_offsets`` for the caller
        to stitch — and uses a smaller/slower swipe for generous frame overlap.
        Element identity / dedup / scroll_steps are unchanged.
        """
        # getattr-guarded so a partially-constructed engine (test shim binding this
        # method onto a bare object) and the default-OFF flag both behave as the
        # plain per-viewport path.
        # STITCH is touch-only (its small-swipe overlap capture is Android-tuned).
        # NOTE: desktop never reaches this line — the is_touch check ~10 lines below
        # early-returns into `_desktop_regional_scroll`, which does NOT capture stitch
        # frames. Un-gating here is inert for desktop; desktop perceive-once needs
        # frame capture built INTO the regional path (per-panel), not this gate.
        stitching = getattr(self, "_stitch_node_image", False) and getattr(self, "_is_touch", True)
        VisualTraversalEngine._begin_node_local_accumulation(self)
        # Reset capture buffers before every exit path; otherwise a popup skipped
        # after a stitched page could accidentally reuse that page's frames.
        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        if (getattr(self, "_is_touch", True)
                and self._is_short_non_scrollable_overlay(obs, first_elements)):
            for element in first_elements:
                element.scroll_steps = 0
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page",
                    state_id=state_id,
                    role="active_overlay",
                    classification="static",
                    termination="static",
                    bottom_reached=False,
                    top_restored=True,
                    steps=0,
                    max_steps=0,
                    detail="short active popup/menu; page scroll aggregation skipped",
                )
            logger.info(
                "scroll-aggregate: active popup/menu is a static short surface; "
                "skipping touch swipes")
            return list(first_elements)
        # DESKTOP: panels scroll INDEPENDENTLY (Settings sidebar vs content). The
        # single center-parked wheel loop below only ever scrolled the content pane
        # (missing below-fold sidebar rows) AND sent {"dy":..} which this env's
        # SCROLL rejects -> every desktop swipe silently failed. Route desktop to a
        # dedicated region-aware path; the mobile/touch swipe loop below is untouched.
        # [REGION-SCROLL CHANGE 2a — revert: delete these 2 lines]
        if not getattr(self, "_is_touch", True):
            return self._desktop_regional_scroll(
                obs, first_elements, state_id=state_id)
        matcher = ElementMatcher()
        # seed matcher with the top-viewport elements (step 0)
        shot0 = obs.get("screenshot")
        if not shot0:
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial screenshot missing")
            return first_elements
        for e in first_elements:
            matcher.match_or_add(shot0, e.bbox_xywh)
            e.scroll_steps = 0
            # Crop the element's appearance from the frame it was seen in, for
            # later template-match relocation (fast a11y-free "where is this
            # button now"). Step-0 elements live on the top frame.
            e._template = _reloc.save_template(shot0, e.bbox_xywh)
        aggregated: List[VisualElement] = list(first_elements)

        # Stitch capture: frame 0 is the settled top frame; its element y-positions
        # seed the element-anchored offset chain. (Offsets index 0 = the seed, so
        # there is no offset before it.)
        if stitching:
            self._last_scroll_frames.append(shot0)
            self._last_scroll_offsets.append(None)
            prev_frame_elems = list(first_elements)
            prev_frame_shot = shot0
        # Per-step scroll action. Touch: a down SWIPE (smaller/slower when stitching).
        # Desktop: park the cursor over the scrollable content ONCE (the wheel scrolls
        # whatever is under it), then each step is a vertical wheel scroll DOWN
        # (pyautogui.vscroll: negative = down). The cursor stays parked for the whole
        # loop, so one MOVE_TO suffices. All wrapped so a desktop scroll glitch falls
        # back to the top-viewport set instead of crashing the node.
        if getattr(self, "_is_touch", True):
            scroll_step_action = (_scroll_action("down", frac=STITCH_SCROLL_FRAC, slow=True)
                                  if stitching else _scroll_action("down"))
        else:
            try:
                _sw, _sh = self._screen_wh(obs)
                self.env.step({"action_type": "MOVE_TO",
                               "parameters": {"x": int(_sw // 2), "y": int(_sh * 0.5)}},
                              pause=0.3)
            except Exception as ex:
                logger.debug("desktop scroll: MOVE_TO content failed (%s)", ex)
            scroll_step_action = {"action_type": "SCROLL",
                                  "parameters": {"dy": -DESKTOP_WHEEL_CLICKS}}
        max_steps = STITCH_MAX_SCROLL_STEPS if stitching else MAX_SCROLL_STEPS

        try:
            prev_view = self._frame_phash(shot0)
        except Exception:
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial viewport fingerprint failed")
            return first_elements

        top_view = prev_view  # the registered top frame; restore must return here

        steps = 0
        stale = 0
        hit_cap = False
        moved_any = False
        termination = "unknown"
        while steps < max_steps and stale < SCROLL_PATIENCE:
            try:
                obs = self.env.step(scroll_step_action, pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-aggregate: swipe failed (%s); stopping", ex)
                termination = "error"
                break
            steps += 1
            shot = obs.get("screenshot")
            if not shot:
                termination = "error"
                break
            try:
                view = self._frame_phash(shot)
            except Exception:
                termination = "error"
                break
            if (view - prev_view) <= VIEW_STABLE_DISTANCE:
                # viewport did not move — at the bottom (or non-scrollable). Wait
                # SCROLL_PATIENCE such frames to absorb a single jittery dump.
                stale += 1
                prev_view = view
                continue
            stale = 0
            moved_any = True
            prev_view = view
            # perceive the newly-scrolled viewport and keep only genuinely-new
            # clickable elements (the same button shifted up is deduped out).
            # STITCH MODE: detect boxes WITHOUT VLM naming — the per-viewport naming
            # is exactly the cost we are eliminating; the whole page is named ONCE on
            # the composite afterwards. Unnamed boxes still drive scroll_steps /
            # dedup / the element-anchored offset (all geometry/appearance, no name).
            new_elems = (self._detect_boxes_only(shot) if stitching
                         else self.perception.detect_and_name(shot))
            if not stitching:
                VisualTraversalEngine._accumulate_node_local_functions(self)
            # (root cause #1) BOUNDARY GUARD: a down-swipe past the end of the
            # in-app list over-scrolls onto the Android home/app-suggestion strip,
            # whose launcher icons (Phone/Gmail/Camera/Maps/YouTube...) then get
            # perceived and appended as phantom 'navigation' rows of this in-app
            # node — and clicking them goes off-app -> dead-end. (priority-4) The
            # over-scroll junk only appears once the swipe starts revealing NEW
            # elements past the list's real bottom, so we run the focus guard ONLY
            # on a frame that produced new elements (not on every mid-list swipe —
            # those clearly stayed on-app and the per-swipe on_app call was pure
            # cost). The moment such a frame is judged off-app, STOP and DISCARD
            # its elements entirely.
            if new_elems and self.focus_guard is not None:
                try:
                    if not self.focus_guard.on_app(shot):
                        logger.info("scroll-aggregate: swiped OFF-APP at step %d "
                                    "(over-scrolled past list bottom) — stopping, "
                                    "discarding off-app frame", steps)
                        steps -= 1  # this frame's elements are NOT counted
                        termination = "off_app"
                        break
                except Exception as ex:
                    logger.debug("scroll-aggregate: focus check failed (%s)", ex)
            # Stitch capture: record this settled frame and the element-anchored
            # content offset (how far content moved up since the previous frame),
            # measured from the y-positions of elements common to both frames. This
            # is the ROBUST shift for flat low-texture lists where the stitcher's
            # pixel correlation is weak; the stitcher prefers it only then.
            if stitching:
                off = self._element_anchored_offset(
                    prev_frame_shot, prev_frame_elems, shot, new_elems)
                self._last_scroll_frames.append(shot)
                self._last_scroll_offsets.append(off)
                prev_frame_shot = shot
                prev_frame_elems = list(new_elems)
            added = 0
            for e in new_elems:
                _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                if is_new:
                    e.scroll_steps = steps
                    # below-fold element: crop from THIS scrolled frame (its bbox
                    # is in this frame's coords, not the top frame's).
                    e._template = _reloc.save_template(shot, e.bbox_xywh)
                    aggregated.append(e)
                    added += 1
            if added == 0:
                # viewport moved but revealed nothing new clickable — count toward
                # patience so a footer/empty tail still terminates.
                stale += 1
            if steps >= max_steps and stale < SCROLL_PATIENCE:
                # Rammed into the hard cap WITHOUT the patience/bottom signal
                # firing — suspicious (a real list bottom would have settled). The
                # trailing frames are the most likely to be over-scrolled junk.
                hit_cap = True
        # Restore the canonical TOP position. (root cause #1) The registered
        # screenshot is the top frame and every step-0 element center holds a
        # top-viewport y; if the page is left scrolled-down those centers tap the
        # wrong row. A blind ``steps`` up-swipes is unreliable (down/up swipe
        # distances differ → incomplete restore). Instead swipe up until the live
        # frame pHash-matches the registered top frame, with a bounded budget.
        if getattr(self, "_is_touch", True):
            top_restored = self._scroll_back_to_top(top_view, steps)
        else:
            # desktop: wheel back UP (positive vscroll) to restore the canonical top
            # position so step-0 element centers still tap the right rows.
            top_restored = True
            for _ in range(steps + 1):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"dy": DESKTOP_WHEEL_CLICKS}}, pause=0.2)
                except Exception:
                    top_restored = False
                    break
        if hit_cap:
            termination = "hard_cap"
        elif stale >= SCROLL_PATIENCE:
            termination = "viewport_stable"
        elif termination == "unknown":
            termination = "error"
        if state_id:
            classification = "scrollable" if moved_any else "static"
            self._record_scroll_evidence(
                scope_id=f"state:{state_id}:page", state_id=state_id,
                role="page", classification=classification,
                termination=termination,
                bottom_reached=(termination == "viewport_stable"),
                top_restored=bool(top_restored), steps=steps,
                max_steps=max_steps,
                detail=("hard scroll cap reached" if hit_cap else ""),
            )
        if hit_cap:
            # Non-terminating list: drop the runaway tail so the element set is
            # STABLE across visits (else the same page is captured with a varying
            # count). ``aggregated`` is in scroll order (step-0 rows first, then
            # the below-fold rows as they were revealed), so keep ALL step-0 rows
            # plus only the first MAX_BELOW_FOLD_ON_RUNAWAY below-fold rows — a
            # fixed COUNT, hence reproducible despite non-deterministic fling
            # distance per swipe.
            before = len(aggregated)
            kept: List[VisualElement] = []
            below = 0
            for e in aggregated:
                if getattr(e, "scroll_steps", 0) <= 0:
                    kept.append(e)
                elif below < MAX_BELOW_FOLD_ON_RUNAWAY:
                    kept.append(e)
                    below += 1
            aggregated = kept
            if len(aggregated) < before:
                logger.warning(
                    "scroll-aggregate: hit max scroll steps (%d) without a bottom/"
                    "patience signal — non-terminating list; trimmed %d runaway-tail "
                    "rows (kept top viewport + %d below-fold = %d total) so the "
                    "node's element set is stable across visits",
                    max_steps, before - len(aggregated), below,
                    len(aggregated))
        if steps:
            logger.info("scroll-aggregate: %d clickable over %d down-swipes "
                        "(%d revealed below the fold)",
                        len(aggregated), steps, len(aggregated) - len(first_elements))
        return aggregated

    # [REGION-SCROLL CHANGE 2b — entire method is additive; revert: delete it]
    def _desktop_regional_scroll(self, obs, first_elements,
                                 state_id: str = ""):
        """DESKTOP region-aware scroll-aggregate.

        Desktop panels (Settings sidebar vs content) scroll INDEPENDENTLY, so the
        old single center-parked wheel only covered the content pane. Here we:
          1. cluster the top-viewport elements into candidate panels (left column
             = sidebar, right = content) from their x-centers;
          2. wheel-DIFF each panel (park cursor over it, scroll, diff the crop) to
             learn which actually scrolls — immune to hidden overlay scrollbars;
          3. scroll each scrollable panel to the bottom (cursor parked OVER it),
             re-perceiving and de-duping revealed rows (appearance match), tagging
             each with scroll_steps + a relocation template, then restore to top.
        Returns the unioned element list. Never raises (falls back to the top set).
        """
        import io
        import numpy as np
        from PIL import Image
        try:
            import imagehash
        except Exception:
            imagehash = None

        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        shot0 = obs.get("screenshot")
        if not shot0:
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial screenshot missing")
            return first_elements
        matcher = ElementMatcher()
        for e in first_elements:
            try:
                matcher.match_or_add(shot0, e.bbox_xywh)
                e.scroll_steps = 0
                e._template = _reloc.save_template(shot0, e.bbox_xywh)
            except Exception:
                pass
        aggregated = list(first_elements)
        # [REGION-SCROLL CHANGE 6 dedup] also de-dup by (normalized name, type) so a
        # look-alike row re-perceived at a slightly different scroll offset (appearance
        # match missed it) is not stored twice — fewer duplicate templates to false-
        # match against later. Seeded from the top-viewport set.
        _seen_nt = {(_norm_name(a.name), a.el_type) for a in aggregated
                    if (a.name or "").strip()}

        try:
            sw, sh = self._screen_wh(obs)
        except Exception:
            sw, sh = 1920, 1080
        win = getattr(self.perception, "last_window_xywh", None) or [0, 0, sw, sh]
        wx, wy, ww, wh = win

        def bbox_of(els, fb):
            if not els:
                return fb
            x0 = min(e.bbox_xywh[0] for e in els); y0 = min(e.bbox_xywh[1] for e in els)
            x1 = max(e.bbox_xywh[0] + e.bbox_xywh[2] for e in els)
            y1 = max(e.bbox_xywh[1] + e.bbox_xywh[3] for e in els)
            return [x0, y0, x1, y1]

        split_x = wx + 0.45 * ww
        left = [e for e in first_elements if e.center[0] < split_x]
        right = [e for e in first_elements if e.center[0] >= split_x]
        regions = []
        if len(left) >= 4:  # a tall left column of rows = a nav sidebar
            regions.append(("sidebar", bbox_of(left, [wx, wy, int(wx + 0.3 * ww), wy + wh])))
        regions.append(("content", bbox_of(right, [int(wx + 0.5 * ww), wy, wx + ww, wy + wh])))

        def gray_crop(b, rect):
            a = np.asarray(Image.open(io.BytesIO(b)).convert("L"), dtype=np.int16)
            x0, y0, x1, y1 = rect
            return a[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]

        def region_changed(a_b, b_b, rect):
            try:
                ca = gray_crop(a_b, rect); cb = gray_crop(b_b, rect)
                if ca.size == 0 or ca.shape != cb.shape:
                    return 0.0
                return float((np.abs(ca - cb) > 15).mean())
            except Exception:
                return 0.0

        def crop_ph(b, rect):
            if imagehash is None:
                return None
            try:
                return imagehash.phash(Image.open(io.BytesIO(b)).convert("RGB").crop(tuple(rect)))
            except Exception:
                return None

        def scroll_at(x, y, direction, n=1):
            for _ in range(n):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"x": int(x), "y": int(y),
                                                  "direction": direction,
                                                  "amount": DESKTOP_WHEEL_CLICKS}}, pause=0.3)
                except Exception as ex:
                    logger.debug("regional scroll step failed (%s)", ex)
                    break

        def cur_shot():
            try:
                return self.env._get_obs().get("screenshot")
            except Exception:
                return None

        for label, rect in regions:
            scope_id = f"state:{state_id}:region:{label}" if state_id else ""
            cx = (rect[0] + rect[2]) // 2; cy = (rect[1] + rect[3]) // 2
            a = cur_shot()
            scroll_at(cx, cy, "down", 2)
            b = cur_shot()
            chg = region_changed(a, b, rect) if (a and b) else 0.0
            scroll_at(cx, cy, "up", 2)  # restore before deciding
            restored_probe = cur_shot()
            probe_top_restored = bool(
                a and restored_probe
                and region_changed(a, restored_probe, rect) <= 0.02)
            if chg <= 0.02:
                logger.info("regional scroll: %-7s static (changed=%.3f) — skip", label, chg)
                if scope_id:
                    self._record_scroll_evidence(
                        scope_id=scope_id, state_id=state_id, role=label,
                        classification="static", termination="static",
                        bottom_reached=True,
                        top_restored=probe_top_restored, steps=0,
                        max_steps=DESKTOP_MAX_SCROLL_STEPS)
                continue
            logger.info("regional scroll: %-7s SCROLLABLE (changed=%.3f)", label, chg)
            # [REGION-SCROLL CHANGE 11] cheap movement tracking every step (crop-pHash,
            # no VLM); VLM-ground only when the view changed ~a page since the last
            # grounding, plus once at the true bottom. Stop when the view stopped
            # moving AND nothing new appeared for SCROLL_PATIENCE frames.
            prev = crop_ph(cur_shot(), rect); last_g = prev; steps = 0; stale = 0
            termination = "unknown"
            while steps < DESKTOP_MAX_SCROLL_STEPS and stale < SCROLL_PATIENCE:
                scroll_at(cx, cy, "down", 1)
                steps += 1
                shot = cur_shot()
                if not shot:
                    termination = "error"
                    break
                cph = crop_ph(shot, rect)
                moved = not (prev is not None and cph is not None
                             and (cph - prev) <= VIEW_STABLE_DISTANCE)
                prev = cph
                big = (last_g is None or cph is None or (cph - last_g) >= GROUND_STRIDE_DISTANCE)
                do_ground = big or (not moved and stale == 0)   # per-page + bottom-once
                added = 0
                if do_ground:
                    last_g = cph
                    try:
                        fresh = self.perception.detect_and_name(shot)
                        VisualTraversalEngine._accumulate_node_local_functions(self)
                    except Exception as ex:
                        logger.debug("regional scroll perceive failed (%s)", ex)
                        fresh = []
                    for e in fresh:
                        if not (rect[0] - 10 <= e.center[0] <= rect[2] + 10):
                            continue
                        _nt = (_norm_name(e.name), e.el_type)
                        if _nt[0] and _nt in _seen_nt:
                            continue
                        try:
                            _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                        except Exception:
                            is_new = True
                        if is_new:
                            e.scroll_steps = steps
                            try:
                                e._template = _reloc.save_template(shot, e.bbox_xywh)
                            except Exception:
                                pass
                            aggregated.append(e); added += 1
                            if e.name and e.name.strip():
                                _seen_nt.add((_norm_name(e.name), e.el_type))
                # [2026-07-06] Terminate on CROP MOVEMENT alone, not `added`: VLM
                # grounding is non-deterministic, so a STATIC frame re-detects the
                # same controls (jittered bboxes → matcher counts each as new) →
                # added>0 forever → the old `and added == 0` scrolled a non-scrolling
                # region to max (dialog: 16 steps, 17 controls counted ~6×). Crop
                # unmoved for SCROLL_PATIENCE steps = no new content = stop.
                stale = stale + 1 if not moved else 0
            if stale >= SCROLL_PATIENCE:
                termination = "viewport_stable"
            elif steps >= DESKTOP_MAX_SCROLL_STEPS:
                termination = "hard_cap"
            elif termination == "unknown":
                termination = "error"
            if SCROLL_MAP_ENABLED:
                # [SCROLL-MAP CHANGE 18] absorbing-state restore: wheel up until
                # the panel stops changing — count-based restore under-/overshoots
                # when a step was clamped at the bottom. Parks on the label column
                # (a content-pane CENTER can be a wheel-eating slider).
                # revert: else-branch only.
                self._map_to_top(rect)
            else:
                scroll_at(cx, cy, "up", steps + 1)  # restore panel to canonical top
            restored = cur_shot()
            top_restored = bool(
                a and restored and region_changed(a, restored, rect) <= 0.02)
            if scope_id:
                self._record_scroll_evidence(
                    scope_id=scope_id, state_id=state_id, role=label,
                    classification="scrollable", termination=termination,
                    bottom_reached=(termination == "viewport_stable"),
                    top_restored=top_restored, steps=steps,
                    max_steps=DESKTOP_MAX_SCROLL_STEPS)
        logger.info("desktop regional scroll: %d total (%d revealed below the fold)",
                    len(aggregated), len(aggregated) - len(first_elements))
        return aggregated

    # [REGION-SCROLL CHANGE 8 — additive; used only when region_dedup is ON]
    def _segment_regions(self, shot):
        """VLM modal-aware region segmentation -> [{role, bbox(px), scrollable}]
        (background dropped). [] on any failure (caller falls back)."""
        import io as _io, json as _json
        import numpy as _np
        from PIL import Image as _Image
        try:
            im = _Image.open(_io.BytesIO(shot)).convert("RGB"); W, H = im.size
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "region_segmentation", _REGION_SEG_PROMPT,
                [_np.asarray(im)], getattr(self, "vlm_ledger", None))
        except Exception as e:
            logger.debug("region-seg VLM failed (%s)", e); return []
        t = re.sub(r"^```(?:json)?|```$", "", (resp or "").strip(), flags=re.M).strip()
        m = re.search(r"\{.*\}", t, re.S)
        try:
            d = _json.loads(m.group(0) if m else t)
        except Exception:
            logger.debug("region-seg parse failed"); return []
        out = []
        for r in d.get("regions", []):
            b = r.get("bbox")
            if not (isinstance(b, (list, tuple)) and len(b) == 4):
                continue
            role = str(r.get("role", "other"))
            if role == "background":
                continue
            try:
                x0, y0, x1, y1 = (float(v) / 1000.0 for v in b)
            except (TypeError, ValueError):
                continue
            out.append({"role": role,
                        "bbox": [int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)],
                        "scrollable": bool(r.get("scrollable")),
                        "note": str(r.get("note", "")).strip()})
        return out

    def _segment_regions_cached(self, shot, *, force_refresh: bool = False):
        """[2026-07-07 用户] 同一帧的 VLM 区块只分割一次(按帧 md5 缓存): register 的
        arrival identity 与紧随的滚动聚合复用【同一次】_segment_regions 结果, 不重复调
        VLM。不同帧(如 identify 重访)自然 miss 再算一次。"""
        if not shot:
            return []
        import hashlib
        k = hashlib.md5(shot).hexdigest()
        if not force_refresh and k == getattr(self, "_seg_cache_key", None):
            if getattr(self, "vlm_ledger", None) is not None:
                self.vlm_ledger.cache_hit("region_segmentation")
            return self._seg_cache_val
        cache = getattr(self, "vlm_cache", None)
        if cache is not None and not force_refresh:
            hit, regs = cache.lookup_regions(shot)
            if hit:
                self._seg_cache_key, self._seg_cache_val = k, regs
                return regs
        regs = self._segment_regions(shot)
        if regs:
            self._seg_cache_key, self._seg_cache_val = k, regs
            if cache is not None:
                cache.put_regions(shot, regs)
            return regs
        # Empty segmentation is commonly a transient timeout/parse failure. Do
        # not negative-cache it. A failed forced refresh preserves the previous
        # successful canonical value instead of poisoning later identity checks.
        if force_refresh and cache is not None:
            hit, prior = cache.lookup_regions(shot)
            if hit and prior:
                self._seg_cache_key, self._seg_cache_val = k, prior
                return prior
        return []

    def _stabilize_region_observations(self, regions, elements):
        """Reconcile one noisy modal segmentation with confirmed region structure.

        A raw VLM region is only an observation.  For ``tab_bar`` specifically we
        enforce the structural prior (>=2 horizontally aligned members near the
        top of the modal).  A weak/singleton observation is dropped; if a confirmed
        tab layout already exists and the current grounding still sees at least two
        of its canonical names at that geometry, the cached layout is projected
        back into this frame.  This absorbs both "one tab" and "no tab_bar" jitter
        without carrying a tab strip into a different/non-modal page.
        """
        regions = [dict(r) for r in (regions or [])]
        if not getattr(self.perception, "last_is_modal", False):
            return regions
        container = getattr(self.perception, "last_window_xywh", None)
        if not container or not elements:
            return regions

        cx, cy, cw, ch = container
        accepted = []
        strong_tab = False
        for r in regions:
            if r.get("role") != "tab_bar":
                accepted.append(r)
                continue
            box = r.get("bbox") or []
            if len(box) != 4:
                continue
            x0, y0, x1, y1 = box
            members = [e for e in elements
                       if x0 <= e.center[0] <= x1 and y0 <= e.center[1] <= y1]
            names = norm_names(e.name for e in members)
            ys = [e.center[1] for e in members if (e.name or "").strip()]
            width, height = max(0, x1 - x0), max(1, y1 - y0)
            aligned = not ys or max(ys) - min(ys) <= max(36, int(height * 0.65))
            near_top = (y0 + y1) / 2.0 <= cy + ch * 0.48
            strip_shape = width >= height * 2.0
            if len(names) >= 2 and aligned and near_top and strip_shape:
                accepted.append(r)
                strong_tab = True
            else:
                logger.info("region-stability: reject weak tab_bar names=%s "
                            "aligned=%s near_top=%s strip=%s bbox=%s",
                            sorted(names), aligned, near_top, strip_shape, box)

        if strong_tab:
            return accepted

        # No trustworthy raw tab strip.  Reuse a confirmed prototype only when the
        # current frame independently grounds >=2 canonical tab labels inside it.
        for cached in self.region_registry.confirmed_layouts("tab_bar", container):
            x0, y0, x1, y1 = cached["bbox"]
            visible = norm_names(
                e.name for e in elements
                if x0 <= e.center[0] <= x1 and y0 <= e.center[1] <= y1)
            support = visible & cached["names"]
            if len(support) < 2:
                continue
            accepted.append({k: v for k, v in cached.items()
                             if k in ("role", "bbox", "scrollable", "note")})
            logger.info("region-stability: recovered confirmed tab_bar %s from "
                        "cached geometry; visible support=%s",
                        cached["id"], sorted(support))
            break
        return accepted

    def _retag_healed_regions(self, shot, elements, state_id):
        """Restore region metadata after modal grounding self-heal.

        ``_heal_grounding_via_review`` may replace the original element list with
        a freshly grounded one.  Region assignment happens before that review, so
        the replacement otherwise loses ``region_id``/``region_bbox`` and bypasses
        the shared click ledger.  Reuse the cached segmentation for the same frame;
        this performs no scrolling and no extra VLM call.
        """
        if not shot or not elements or not self.region_registry:
            return elements
        regions = self._segment_regions_cached(shot)
        regions = self._stabilize_region_observations(regions, elements)
        amap = assign_elements_to_regions(elements, regions)
        for i, rpx in enumerate(regions):
            members = amap.get(i, [])
            names = [e.name for e in members if (e.name or "").strip()]
            if not names:
                continue
            rid, _ = self.region_registry.register(
                rpx.get("role", "other"), names,
                bool(rpx.get("scrollable")), node_id=state_id,
                bbox=rpx.get("bbox"),
                container_bbox=getattr(self.perception, "last_window_xywh", None))
            if not rid:
                continue
            for e in members:
                e.region = rpx.get("role", "other")
                e.region_id = rid
                e.region_bbox = list(rpx.get("bbox") or [])
                if e.region == "tab_bar" and getattr(e, "selected", False):
                    e.visited = True
                    self.region_registry.mark_clicked(rid, e.name)
        logger.info("[模态] 自愈后恢复区块标签: elements=%d regions=%d",
                    len(elements), len(regions))
        return elements

    def _regional_scroll_dedup(self, obs, first_elements, state_id):
        """Region-aware aggregation with cross-node dedup. Segment regions, register
        each in self.region_registry: a NEW scrollable region is scrolled to full and
        its rows aggregated; a region already seen on another node (MATCHED) is NOT
        re-scrolled and its elements are marked visited (not re-enqueued) — so shared
        chrome (the sidebar) is explored ONCE across the whole graph. Falls back to
        the plain regional scroll if segmentation yields nothing."""
        VisualTraversalEngine._begin_node_local_accumulation(self)
        import io as _io
        import numpy as _np
        from PIL import Image as _Image
        try:
            import imagehash as _ih
        except Exception:
            _ih = None
        shot0 = obs.get("screenshot")
        if not shot0:
            self._record_scroll_evidence(
                scope_id=f"state:{state_id}:page", state_id=state_id,
                role="page", classification="unknown",
                termination="error", top_restored=False,
                detail="initial screenshot missing")
            return first_elements
        # [2026-07-09 用户] 模态框 = 普通区块容器,不再整体早退。旧版模态帧直接 return,
        # 顺带跳过了"给子区块打 region_id + 登记"两步 → tab(IPv6/Security)拿不到
        # region_id、只能按外观 uid 去重(随高亮漂移)→ 同一 tab 在多个分裂节点上反复点。
        # 现让模态走下面同一条区块路:tab_bar/dialog_titlebar 不可滚(闸门自动跳过,不滚),
        # form_body 高时按可滚聚合 below-fold。原早退三条理由已被化解:(1)"模态单屏"是错的
        # (高模态有 below-fold);(2)"重复检测同控件"由 name-dedup(下方 _seen_names)解决;
        # (3)"拖入变暗背景"由区块内滚 + 感知层 modal-bbox 过滤(visual_perception 705-706)
        # 双重解决。revert: 恢复此处 last_is_modal 早退。
        _is_modal = getattr(self.perception, "last_is_modal", False)
        regions = self._segment_regions_cached(shot0)   # 复用 identity 同帧那次 seg
        regions = self._stabilize_region_observations(regions, first_elements)
        if _is_modal:
            logger.info("region-dedup: modal dialog — 走区块路(打 region_id/登记; "
                        "form_body 可滚则聚合,tab_bar/titlebar 跳过滚动) regions=%d",
                        len(regions))
        if not regions:
            # [2026-07-09 用户] 模态帧若分割不出子区块:无区块可打标,滚也无收益,保留旧行为
            # (原样返回,不做全帧滚动)。非模态页维持原有 _desktop_regional_scroll 兜底。
            if _is_modal:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="not_attempted", top_restored=True,
                    detail="modal region segmentation unavailable")
                return first_elements
            return self._desktop_regional_scroll(
                obs, first_elements, state_id=state_id)

        matcher = ElementMatcher()
        for e in first_elements:
            try:
                matcher.match_or_add(shot0, e.bbox_xywh)
                e.scroll_steps = 0
                e._template = _reloc.save_template(shot0, e.bbox_xywh)
            except Exception:
                pass
        aggregated = list(first_elements)
        amap = assign_elements_to_regions(first_elements, regions)
        # [REGION-SCROLL CHANGE 14] per-node region composites (role -> PNG bytes),
        # saved by _register for downstream capability synth / instruction viewing.
        self._region_composites = {}

        def crop_rgb(b, rect):
            im = _Image.open(_io.BytesIO(b)).convert("RGB").crop(tuple(int(v) for v in rect))
            return _np.asarray(im)

        def crop_ph(b, rect):
            if _ih is None:
                return None
            try:
                return _ih.phash(_Image.open(_io.BytesIO(b)).convert("RGB").crop(tuple(rect)))
            except Exception:
                return None

        def scroll_at(x, y, direction, n=1):
            for _ in range(n):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"x": int(x), "y": int(y),
                                                  "direction": direction,
                                                  "amount": DESKTOP_WHEEL_CLICKS}}, pause=0.3)
                except Exception as ex:
                    logger.debug("region-dedup scroll failed (%s)", ex); break

        def cur():
            try:
                return self.env._get_obs().get("screenshot")
            except Exception:
                return None

        for i, rpx in enumerate(regions):
            rel = amap.get(i, [])
            for e in rel:                       # [CHANGE 14] tag region on elements
                e.region = rpx["role"]
                e.region_bbox = list(rpx["bbox"])   # [2026-07-06 (c)] out-of-region click guard
            names = [e.name for e in rel if (e.name or "").strip()]
            if not names:
                continue
            rid, is_new = self.region_registry.register(
                rpx["role"], names, rpx["scrollable"], node_id=state_id,
                bbox=rpx.get("bbox"),
                container_bbox=getattr(self.perception, "last_window_xywh", None))
            if not rid:
                # A tentative tab observation is diagnostic-only.  It must not
                # acquire a ledger id or drive a click in this frame.
                logger.info("region-stability: no confirmed id for %s names=%s",
                            rpx["role"], sorted(norm_names(names)))
                continue
            # [2026-07-08 用户 三层框架第2层] tag the STABLE region id on every element
            # of this region (top frame here, below-fold at CHANGE 14 tag site) so the
            # click ledger (region_registry.mark_clicked/is_clicked) can dedup a shared
            # sidebar by region — matched back across pages with no seen_on warm-up.
            for e in rel:
                e.region_id = rid
                # The active tab already represents the surface currently being
                # explored.  Persist it in the region ledger as covered so neither
                # the ExplorerAgent nor its first-candidate fallback wastes a click
                # on the highlighted tab (a no-effect self loop observed live on
                # the Settings Identity/IPv4/IPv6/Security modal).
                if rpx["role"] == "tab_bar" and getattr(e, "selected", False):
                    e.visited = True
                    self.region_registry.mark_clicked(rid, e.name)
                    logger.info("[模态] 当前 tab 已在位: '%s' (region=%s) — "
                                "记为已覆盖,不重复点击", e.name, rid)
            # [2026-07-07 用户] piggyback the VLM display name on this seg pass — zero
            # extra call. First-wins (set_name no-ops if already named); cosmetic only.
            self.region_registry.set_name(rid, rpx.get("note", ""))
            _scroll_scope = f"region:{rid}"
            if not is_new:
                # shared region already seen elsewhere -> skip RE-SCROLLING it (the
                # `continue` below does that). Do NOT mark its visible buttons
                # visited: "seen this region" != "clicked every button in it". A new
                # panel's sidebar carries genuinely-unexplored entries (Display/Sound/
                # Power) next to the recurring ones; blanket-visiting them starved BFS
                # to 3 nodes (G2). Let each button flow to the downstream per-button
                # dedup (_actionable_elements: global name-dedup for shared/chrome,
                # per-state for the rest) so explored ones skip by NAME and new ones
                # still enqueue.
                logger.info("region-dedup: %s region %s already known (shared) — "
                            "skip re-scroll (%d visible btns kept for per-button dedup)",
                            rpx["role"], rid, len(names))
                _existing_scroll = getattr(
                    getattr(self, "graph", None), "scroll_ledger", {}
                ).get(_scroll_scope, {})
                if _existing_scroll and _existing_scroll.get("complete") is True:
                    self._record_scroll_evidence(
                        scope_id=_scroll_scope, state_id=state_id,
                        region_id=rid, role=rpx["role"],
                        classification=_existing_scroll.get(
                            "classification", "unknown"),
                        termination=_existing_scroll.get(
                            "termination", "unknown"),
                        bottom_reached=bool(_existing_scroll.get(
                            "bottom_reached")),
                        top_restored=bool(_existing_scroll.get("top_restored")),
                        steps=int(_existing_scroll.get("steps", 0) or 0),
                        max_steps=int(_existing_scroll.get("max_steps", 0) or 0),
                        detail="shared region reuses prior scroll evidence")
                    continue
                logger.info(
                    "region-dedup: %s region %s lacks complete scroll evidence; "
                    "re-auditing instead of reusing it", rpx["role"], rid)
            # [2026-07-09 用户] 内容类区块(content/form_body)默认按可滚尝试,不完全信 VLM
            # 的 scrollable 标志 —— VLM 对高模态易漏报 scrollable → 重现"漏 below-fold 元素"。
            # 代价极小:真不可滚时,滚一下 pHash 不变,stale-patience(SCROLL_PATIENCE=2)即停。
            # 其余 chrome 类(tab_bar/dialog_titlebar/toolbar/statusbar)仍严格按 VLM 标志。
            _content_role = rpx["role"] in ("content", "form_body")
            if not rpx["scrollable"] and not _content_role:
                self._record_scroll_evidence(
                    scope_id=_scroll_scope, state_id=state_id,
                    region_id=rid, role=rpx["role"],
                    classification="static", termination="static",
                    bottom_reached=True, top_restored=True,
                    steps=0, max_steps=DESKTOP_MAX_SCROLL_STEPS,
                    detail="non-scrollable structural region")
                continue
            cy = (rpx["bbox"][1] + rpx["bbox"][3]) // 2
            # [2026-07-09 用户] 滚动锚点避开按钮/输入框:区块正中常压在控件上(form_body
            # 正中=Cloned Address 输入框)→ GNOME 弹 tooltip 气泡 → 遮挡真内容 + 改 pHash
            # 制造假"moved"信号 → 多滚+多 grounding+误收顶部 chrome(幽灵)。改停在区块内
            # 最左元素与左边缘之间的空白栏(padding)——够宽(≥24px)就用,否则退回正中。
            _rleft = rpx["bbox"][0]
            _elem_left = min([e.center[0] for e in rel], default=_rleft) if rel else _rleft
            _gutter = _elem_left - _rleft
            if _gutter >= 24:
                cx = _rleft + _gutter // 2
            else:
                cx = (rpx["bbox"][0] + rpx["bbox"][2]) // 2
            # [REGION-SCROLL CHANGE 11 / 2026-07-09 用户 互相关重叠判据] 每步只做便宜的帧间
            # 对齐(cv2 归一化互相关),VLM grounding 只在「自上次识别以来内容累计上移过半屏
            # (共同区块<50%)」或「真滚动过后到底补一枪」时触发,非每步。取代旧 pHash 判据:
            # pHash 是标量"变没变"、非平移不变,tooltip 局部叠加会骗出假 moved;互相关是"先对齐
            # 再看重叠",平移感知,tooltip 无一致位移→shift≈0/低分→不误判。
            from .visual_stitch import estimate_shift, SHIFT_MATCH_MIN, MIN_SHIFT_PX
            steps = 0; stale = 0; new_names = []; termination = "unknown"
            prev_crop = crop_rgb(shot0, rpx["bbox"])   # 上一帧区块裁剪(RGB),互相关基准
            scrolled_since_ground = 0                  # 自上次 grounding 以来内容累计上移(px)
            region_h = rpx["bbox"][3] - rpx["bbox"][1] # 区块高,用于 50% 重叠阈值
            # ever_moved:整段滚动里是否真产生过位移。不可滚区块 shift 恒<MIN_SHIFT_PX →
            # 全程 False → 不补尾部 grounding → 不重识别顶部固定 chrome(无幽灵)。
            ever_moved = False
            # [2026-07-06 用户: name-dedup, keep the FIRST (top-frame) sighting] A FIXED
            # item (a sidebar row) re-detected on later scroll steps — the appearance
            # matcher counts it new because the VLM bbox jitters — must NOT be re-added
            # as a phantom below-fold duplicate (Color ×3 with fake scroll_steps → the
            # below-fold servo then mis-clicks to the wrong spot). Drop any later
            # same-name detection; keep only the top-frame one (scroll_steps=0, real
            # coords, no servo). Seeded with this region's top-frame names; empty-name
            # icons still fall back to the appearance matcher.
            _seen_names = {n.strip().lower() for n in names if n and n.strip()}
            _crops = [crop_rgb(shot0, rpx["bbox"])]   # [CHANGE 14] cheap region crops for stitch
            # [2026-07-09 用户 已知位移拼图] 与 _crops 严格平行:_crop_shifts[i] = 第 i 帧相对
            # 第 i-1 帧内容上移的像素(互相关判据顺手已算,无需拼接器重推)。[0]=0(种子无前驱)。
            # 喂给 stitch_region_crops 直接用,免得它在稀疏表单上重跑 matchTemplate 分数过低而丢帧
            # → 长图塌成单屏。只有 append 成功的帧才追加对应 shift,保证两列表下标对齐。
            _crop_shifts = [0]
            while steps < DESKTOP_MAX_SCROLL_STEPS and stale < SCROLL_PATIENCE:
                scroll_at(cx, cy, "down", 1); steps += 1
                shot = cur()
                if not shot:
                    termination = "error"
                    break
                _appended = False
                try:
                    _crops.append(crop_rgb(shot, rpx["bbox"]))
                    _appended = True
                except Exception:
                    pass
                # [2026-07-09 用户 互相关重叠判据] 相邻帧对齐:测这一步内容上移了几像素。
                # 只测相邻两帧(重叠大、匹配稳),累加得"自上次 grounding 以来共移多少"——
                # 避开"当前 vs 上次识别帧"重叠过小时 matchTemplate 抓错的坑(见 stitch 注释)。
                cur_crop = _crops[-1] if _appended else crop_rgb(shot, rpx["bbox"])
                try:
                    step_shift, step_score = estimate_shift(prev_crop, cur_crop, 0, 0)
                except Exception:
                    step_shift, step_score = 0, 0.0
                moved = _region_scroll_moved(
                    prev_crop, cur_crop, step_shift, step_score,
                    min_shift=MIN_SHIFT_PX, min_score=SHIFT_MATCH_MIN)
                prev_crop = cur_crop
                # 真移动:位移够大、匹配可信且区域像素确有变化。tooltip/cursor
                # 局部叠加不会跨过像素比例门槛，空白页模板也不能伪造滚动。
                # 记录这帧的已知位移(与 _crops 平行);没动则记 0 → 拼接器视作无新内容不追加。
                if _appended:
                    _crop_shifts.append(int(step_shift) if moved else 0)
                if moved:
                    ever_moved = True
                    scrolled_since_ground += step_shift
                # grounding 触发:(a) 自上次识别以来累计上移 ≥ 半个区块高(共同区块<50%,过半是
                # 新内容,该重识别);或 (b) 真滚动过、这步停下了(到底),补最后一枪抓尾部。
                # 不可滚区块:从没动过→(b)被 ever_moved 挡→整轮 0 次 grounding→无幽灵。
                big = (region_h > 0 and scrolled_since_ground >= 0.5 * region_h)
                do_ground = big or (not moved and stale == 0 and ever_moved)
                added = 0
                if do_ground:
                    scrolled_since_ground = 0
                    try:
                        fresh = self.perception.detect_and_name(shot)
                        VisualTraversalEngine._accumulate_node_local_functions(self)
                    except Exception:
                        fresh = []
                    for e in fresh:
                        # [2026-07-09 用户 补 y 判据] grounding 喂的是整帧,返回整屏元素;归属
                        # 本区块要求中心同时落在区块 x 和 y 内。旧版只筛 x:竖排模态里顶部固定
                        # chrome(标题栏/tab)与 form_body 同宽(共享 x),滚动中重识别整帧时被
                        # 误收进来(cy 在区块上方却漏筛)→ 幽灵。真 below-fold 元素滚进视口后
                        # cy 落在区块 y 范围内,不受影响。x/y 各留 10px 余量吸收 bbox 抖动。
                        if not (rpx["bbox"][0] - 10 <= e.center[0] <= rpx["bbox"][2] + 10):
                            continue
                        if not (rpx["bbox"][1] - 10 <= e.center[1] <= rpx["bbox"][3] + 10):
                            continue
                        try:
                            _u, isn = matcher.match_or_add(shot, e.bbox_xywh)
                        except Exception:
                            isn = True
                        if isn:
                            # [2026-07-06 用户] name-dedup: a later scroll step that
                            # re-detects an ALREADY-SEEN name is a phantom duplicate of
                            # the top-frame item (VLM bbox jitter defeated the appearance
                            # matcher) — drop it. Only genuinely NEW names (real below-
                            # fold rows) pass; empty-name icons keep the matcher result.
                            _nk = (e.name or "").strip().lower()
                            if _nk and _nk in _seen_names:
                                continue
                            if _nk:
                                _seen_names.add(_nk)
                            e.scroll_steps = steps
                            try:
                                e._template = _reloc.save_template(shot, e.bbox_xywh)
                            except Exception:
                                pass
                            e.region = rpx["role"]      # [CHANGE 14] tag below-fold too
                            e.region_id = rid           # [三层框架第2层] stable region id
                            e.region_bbox = list(rpx["bbox"])   # [2026-07-06 (c)] out-of-region click guard
                            aggregated.append(e); new_names.append(e.name); added += 1
                # [2026-07-06] Terminate on CROP MOVEMENT alone, not `added`: VLM
                # grounding is non-deterministic, so a STATIC frame re-detects the
                # same controls (jittered bboxes → matcher counts each as new) →
                # added>0 forever → the old `and added == 0` scrolled a non-scrolling
                # region to max (dialog: 16 steps, 17 controls counted ~6×). Crop
                # unmoved for SCROLL_PATIENCE steps = no new content = stop.
                stale = stale + 1 if not moved else 0
            scroll_at(cx, cy, "up", steps + 1)
            if stale >= SCROLL_PATIENCE:
                termination = "viewport_stable"
            elif steps >= DESKTOP_MAX_SCROLL_STEPS:
                termination = "hard_cap"
            elif termination == "unknown":
                termination = "error"
            _restored_shot = cur()
            _initial_ph = crop_ph(shot0, rpx["bbox"])
            _restored_ph = (crop_ph(_restored_shot, rpx["bbox"])
                            if _restored_shot else None)
            _top_restored = bool(
                _initial_ph is not None and _restored_ph is not None
                and (_initial_ph - _restored_ph) <= VIEW_STABLE_DISTANCE)
            self._record_scroll_evidence(
                scope_id=_scroll_scope, state_id=state_id,
                region_id=rid, role=rpx["role"],
                classification=("scrollable" if ever_moved else "static"),
                termination=termination,
                bottom_reached=(termination == "viewport_stable"),
                top_restored=_top_restored, steps=steps,
                max_steps=DESKTOP_MAX_SCROLL_STEPS)
            # [spec B / Q4] repeated-scroll: hit the cap with 0 new names = the
            # over-scroll pattern (should be stopped by stale-patience). Record-only.
            if self.review_debug.enabled:
                _sw = self._classify_scroll_waste(steps, len(new_names),
                                                  DESKTOP_MAX_SCROLL_STEPS)
                if _sw:
                    self.review_debug.record_event(
                        "repeated_scroll", node=state_id, region=rpx.get("role", ""),
                        steps=steps, n_new=len(new_names), reason=_sw)
            if new_names:
                self.region_registry.extend(rid, new_names)
            # [CHANGE 14] stitch the cheap region crops into one composite + stash it
            # (saved by _register) so downstream sees the full region, not just top.
            try:
                from .visual_stitch import stitch_region_crops
                comp = stitch_region_crops(_crops, shifts=_crop_shifts)
                if comp is not None:
                    import io as _io2
                    from PIL import Image as _Img2
                    _buf = _io2.BytesIO(); _Img2.fromarray(comp).save(_buf, "PNG")
                    self._region_composites[rpx["role"]] = _buf.getvalue()
            except Exception as _ex:
                logger.debug("region composite stitch failed (%s)", _ex)
            logger.info("region-dedup: %s region %s NEW — scrolled %d steps, +%d below-fold, "
                        "互相关实测可滚=%s, composite=%s", rpx["role"], rid, steps,
                        len(new_names), ever_moved,
                        rpx["role"] in self._region_composites)
        return aggregated

    def _build_stitched_node(
        self, top_shot: bytes
    ) -> Optional[Tuple[List[VisualElement], bytes, Any]]:
        """Stitch the captured scroll frames into a full-page composite, perceive
        it (ONE VLM naming call when short; TILED into a few chunk calls when very
        tall — see below), and map every composite element back to its (scroll_step,
        in-viewport y) so it stays scroll-into-view + clickable.

        Returns ``(elements, composite_png, som_image)`` or ``None`` to fall back to
        the per-viewport path (no/too-few frames, decode/stitch/perception failure).
        Identity is NOT touched here — the node was already registered from
        ``top_shot``'s pHash/chrome-band; this only builds the node's IMAGE + element
        set.

        TALL-COMPOSITE TILING (the live-A/B regression fix). A VERY tall composite
        (settings home = 5 frames / ~5077px) gets DOWNSCALED by the VLM when named in
        one pass, dropping the small below-fold rows (~17 named vs the ~25+ real
        rows; composites <= ~3500px have recall EQUAL to per-viewport). So when the
        composite exceeds ``STITCH_VLM_MAX_H`` we TILE it into vertical chunks each
        <= the cap — split on FRAME boundaries so a chunk is a clean set of whole
        viewports, with a small ``STITCH_TILE_OVERLAP_PX`` overlap so a row on a seam
        is whole in at least one chunk — name EACH chunk at full resolution (no
        downscale loss), then MERGE the element sets, deduping the overlap-region
        duplicates by appearance pHash (the same ElementMatcher ``_scroll_aggregate``
        uses). A 5-frame page → ~3 chunk calls (vs 5+ per-viewport), names stay clean,
        and recall matches per-viewport. A composite <= the cap stays a SINGLE call.
        """
        frames = list(self._last_scroll_frames)
        offsets = list(self._last_scroll_offsets)
        # consume the buffer regardless of outcome
        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        if len(frames) < 2:
            return None  # page fit in one viewport — per-viewport path is fine
        try:
            from . import visual_stitch as _vs
            # Android status/gesture bars are fixed platform geometry but their
            # pixels are not fixed (clock, signal, battery, gesture animation).
            # Seed the stitcher's sticky lower bounds from the same conservative
            # bands used by perception; inferred sticky detection may extend them
            # over an adjacent app toolbar, but can never shrink below system UI.
            system_top_h = system_bot_h = 0
            if getattr(self, "_is_touch", True):
                from . import visual_filter as _vf
                if getattr(_vf, "SYSTEM_UI_BAND_ENABLED", True):
                    _w, frame_h = self._screen_wh({"screenshot": frames[0]})
                    system_top_h = int(
                        frame_h * float(_vf.STATUS_BAR_FRAC) + 0.999)
                    system_bot_h = int(
                        frame_h * float(_vf.NAV_BAR_FRAC) + 0.999)
            res = _vs.stitch_frames(
                frames,
                element_offsets=offsets,
                system_top_h=system_top_h,
                system_bot_h=system_bot_h,
            )
            if res is None:
                return None
            composite_png = _vs.encode_png(res.image)
        except Exception as e:
            logger.warning("stitch: composite build failed (%s); per-viewport "
                           "fallback", e)
            return None

        comp_h = res.image.shape[0]
        comp_w = res.image.shape[1]
        cap = int(getattr(self, "STITCH_VLM_MAX_H", STITCH_VLM_MAX_H))
        try:
            if comp_h <= cap:
                # SHORT composite: one naming call, recall already equals per-viewport.
                elements = self.perception.detect_and_name(composite_png)
                elements = [
                    e for e in elements
                    if not self._is_stitched_system_ui_element(res, e)
                ]
                som_image = self.perception.last_som_image
                n_calls = 1
            else:
                # TALL composite: tile into <= cap chunks on frame boundaries, name
                # each, merge+dedup the seam overlap. composite element coords are
                # already in the FULL-PAGE space here (each chunk element is lifted
                # back to composite-y inside _perceive_tiled), so the mapping below
                # is identical to the single-call path.
                elements, som_image, n_calls = self._perceive_tiled(
                    res, composite_png, cap)
        except Exception as e:
            logger.warning("stitch: composite perception failed (%s); per-viewport "
                           "fallback", e)
            return None
        if not elements and comp_h > cap:
            # tiling produced nothing usable — don't register an empty node; let the
            # per-viewport path re-perceive instead.
            logger.warning("stitch: tiled perception yielded 0 elements; "
                           "per-viewport fallback")
            return None

        # Assign visual uids from the COMPOSITE now, while each element's bbox still
        # points at its true appearance on the full page. (Doing it later on the TOP
        # frame would hash the wrong pixels for below-the-fold elements, since their
        # viewport-y on the top frame shows different content.) The appearance-pHash
        # uid is identical whether cropped from the composite or the live viewport —
        # it is the same control's pixels — so it stays comparable to the
        # per-viewport path and stable across visits.
        try:
            assign_element_uids(composite_png, elements)
        except Exception as e:
            logger.debug("stitch: composite uid assignment failed (%s)", e)

        # Map each composite element's center back to a real (scroll_step, viewport
        # center) so the existing scroll_steps click path works unchanged, and crop
        # its relocation template from the frame that actually shows it.
        self._map_composite_elements_back(elements, res, frames, comp_h)
        logger.info("stitch: composite %dx%d from %d frames -> %d named elements "
                    "(%d naming VLM call%s for the whole page)",
                    comp_w, comp_h, len(frames), len(elements), n_calls,
                    "" if n_calls == 1 else "s")
        return elements, composite_png, som_image

    def _map_composite_elements_back(
        self, elements: List[VisualElement], res: Any,
        frames: List[bytes], comp_h: int,
    ) -> None:
        """Map each COMPOSITE-space element back to a real (scroll_step, in-viewport
        center) + viewport bbox + relocation template, in place.

        Shared by the single-call and the tiled paths — both hand elements whose
        ``center``/``bbox_xywh`` live in FULL-PAGE composite coordinates, so the
        y-map round-trip is identical regardless of how many VLM calls produced
        them."""
        for e in elements:
            cy = int(max(0, min(comp_h - 1, e.center[1])))
            frame_idx, in_y = res.composite_y_to_scroll(cy)
            frame_idx = int(max(0, min(len(frames) - 1, frame_idx)))
            # frame_idx is the capture-frame index; capture frame 0 = the settled
            # TOP frame (scroll_steps 0), frame k = after k small swipes. The click
            # path swipes `scroll_steps` times from the top, then re-perceives /
            # template-relocates — so scroll_steps == frame_idx.
            e.scroll_steps = frame_idx
            # x stays as-is (no horizontal scroll); y becomes the in-viewport y so
            # the stored center matches what the live scrolled frame shows.
            e.center = [int(e.center[0]), int(in_y)]
            # crop the template from the frame that shows this element, at its
            # in-viewport bbox (x unchanged, y shifted to the viewport).
            bx, by, bw, bh = e.bbox_xywh
            vp_bbox = [int(bx), int(in_y - bh // 2), int(bw), int(bh)]
            try:
                e._template = _reloc.save_template(frames[frame_idx], vp_bbox)
            except Exception:
                e._template = None
            # keep the composite bbox y in viewport space too, so downstream
            # geometry (uid occurrence ordering) reflects the live frame.
            e.bbox_xywh = vp_bbox

    # ── tall-composite tiling (VLM downscale-recall fix) ─────────────────────
    def _composite_chunk_bounds(
        self, res: Any, comp_h: int, cap: int,
    ) -> List[Tuple[int, int]]:
        """Vertical [y0, y1) chunk spans covering the whole composite, each <= ``cap``
        px, split on FRAME BOUNDARIES (``frame_top_in_composite``) so every chunk is a
        clean set of whole viewports, with a ``STITCH_TILE_OVERLAP_PX`` overlap before
        each non-first chunk so a row on a seam is whole in at least one chunk.

        Greedy: walk the frame-top boundaries and start a new chunk whenever adding
        the next frame would exceed the cap; a single frame taller than the cap (rare)
        becomes its own chunk (clamped). Always covers [0, comp_h)."""
        overlap = int(getattr(self, "STITCH_TILE_OVERLAP_PX", STITCH_TILE_OVERLAP_PX))
        # frame-top composite-y boundaries, plus the composite bottom as the final
        # boundary; de-duplicated + sorted + in-range so a clamped/duplicate frame_top
        # can't make a zero/negative span.
        tops = sorted({int(t) for t in (getattr(res, "frame_top_in_composite", None)
                                        or [0]) if 0 <= int(t) < comp_h})
        if not tops or tops[0] != 0:
            tops = [0] + tops
        boundaries = tops + [comp_h]

        chunks: List[Tuple[int, int]] = []
        seg_start = 0  # composite-y where the current chunk's content begins
        i = 1
        while i < len(boundaries):
            nxt = boundaries[i]
            if nxt - seg_start > cap and boundaries[i - 1] > seg_start:
                # adding this frame overflows the cap — close the chunk at the prior
                # boundary (a whole-viewport split).
                end = boundaries[i - 1]
                y0 = max(0, seg_start - overlap) if chunks else seg_start
                chunks.append((y0, end))
                seg_start = end
                continue  # re-test this same frame against the fresh chunk
            i += 1
        # close the final chunk (covers down to the composite bottom)
        y0 = max(0, seg_start - overlap) if chunks else seg_start
        if comp_h > seg_start:
            chunks.append((y0, comp_h))
        if not chunks:  # degenerate guard — one chunk covering everything
            chunks = [(0, comp_h)]
        return chunks

    @staticmethod
    def _is_stitched_system_ui_element(res: Any, elem: VisualElement) -> bool:
        """Reject an element whose composite row came from a source-frame system
        band.

        Tile-relative top/bottom percentages are insufficient here: an Android
        gesture pill accidentally pasted at an interior seam is neither the first
        tile's top nor the last tile's bottom. ``StitchResult.y_map`` preserves the
        source-frame row for every composite row, so this test remains correct for
        exterior bars, overlapping chunks, and any defensive residual seam copy.
        Only fixed *system* bands are checked; inferred sticky app chrome remains a
        legitimate element surface.
        """
        top_h = max(0, int(getattr(res, "system_top_h", 0) or 0))
        bot_h = max(0, int(getattr(res, "system_bot_h", 0) or 0))
        frame_h = max(0, int(getattr(res, "frame_h", 0) or 0))
        if frame_h <= 0 or (top_h <= 0 and bot_h <= 0):
            return False
        try:
            comp_h = int(res.image.shape[0])
            comp_y = int(max(0, min(comp_h - 1, elem.center[1])))
            _frame_idx, in_y = res.composite_y_to_scroll(comp_y)
            in_y = int(in_y)
        except Exception:
            return False
        return ((top_h > 0 and in_y < top_h)
                or (bot_h > 0 and in_y >= frame_h - bot_h))

    def _perceive_tiled(
        self, res: Any, composite_png: bytes, cap: int,
    ) -> Tuple[List[VisualElement], Any, int]:
        """Name a too-tall composite by TILING it into <= ``cap`` chunks (split on
        frame boundaries, small seam overlap), naming each chunk at full resolution,
        and MERGING the element sets with appearance-pHash dedup of the seam overlap.

        Returns ``(elements_in_composite_coords, som_image, n_naming_calls)``. Every
        returned element's ``center``/``bbox_xywh`` is lifted back into FULL-PAGE
        composite coordinates (chunk-local y + chunk y0), so the caller maps them with
        the SAME y-map round-trip as the single-call path. ``som_image`` is the first
        chunk's SoM image (the node's top, the most useful single annotated view)."""
        from . import visual_stitch as _vs

        comp_img = res.image
        comp_h = comp_img.shape[0]
        bounds = self._composite_chunk_bounds(res, comp_h, cap)

        merged: List[VisualElement] = []
        matcher = ElementMatcher()  # appearance-pHash dedup across the seams
        som_image = None
        n_calls = 0
        for ci, (y0, y1) in enumerate(bounds):
            chunk_arr = comp_img[y0:y1, :, :]
            try:
                chunk_png = _vs.encode_png(chunk_arr)
            except Exception as e:
                logger.debug("stitch tile: chunk %d encode failed (%s); skipping",
                             ci, e)
                continue
            # [SCROLL-MAP CHANGE 18/B1] the status/nav bars exist ONCE in the
            # composite (stitch de-dups sticky bands): only the first chunk's top
            # and the last chunk's bottom are system UI — a middle chunk's top/
            # bottom bands are REAL rows and must not be band-filtered away.
            if len(bounds) == 1:
                _sb = "both"
            elif ci == 0:
                _sb = "top"
            elif ci == len(bounds) - 1:
                _sb = "bottom"
            else:
                _sb = "none"
            try:
                chunk_els = self.perception.detect_and_name(chunk_png, system_band=_sb)
            except Exception as e:
                logger.debug("stitch tile: chunk %d perception failed (%s); skipping",
                             ci, e)
                continue
            n_calls += 1
            if som_image is None:
                som_image = self.perception.last_som_image
            for e in chunk_els:
                # lift chunk-local coords -> full-page composite coords
                e.center = [int(e.center[0]), int(e.center[1] + y0)]
                bx, by, bw, bh = e.bbox_xywh
                e.bbox_xywh = [int(bx), int(by + y0), int(bw), int(bh)]
                # Defense in depth: use source-row provenance rather than tile
                # position. A system bar from any frame is rejected even if it
                # somehow survived at an interior composite seam, where the old
                # middle-tile ``system_band=none`` policy could expose it.
                if self._is_stitched_system_ui_element(res, e):
                    continue
                # dedup the seam: an element in the overlap region appears in BOTH
                # this chunk and the previous one. Match its appearance (cropped from
                # the COMPOSITE — same pixels in both chunks) against everything kept
                # so far; keep only genuinely-new controls.
                try:
                    _uid, is_new = matcher.match_or_add(composite_png, e.bbox_xywh)
                except Exception:
                    is_new = True  # on hash failure, don't drop a real element
                if is_new:
                    merged.append(e)
        logger.info("stitch tile: composite %dpx > cap %dpx -> %d chunk(s) "
                    "%s, %d naming call(s) -> %d merged elements (seam dups deduped)",
                    comp_h, cap, len(bounds), [list(b) for b in bounds],
                    n_calls, len(merged))
        return merged, som_image, n_calls

    def _detect_boxes_only(self, shot: bytes) -> List[VisualElement]:
        """YOLO(+OCR) detection with NO VLM naming — geometry-only VisualElements.

        Used by the stitch-mode scroll capture: per-viewport NAMING is the VLM cost
        the stitcher removes (the page is named once on the composite), but the
        capture loop still needs per-frame boxes to dedup new content, record
        scroll_steps, and measure the element-anchored offset — none of which need a
        name. Returns lightweight elements carrying only ``bbox_xywh`` + ``center``
        (name/category empty); on any failure returns ``[]`` so the loop falls back
        to pHash-settle termination."""
        from .visual_perception import _xyxy_ratio_to_xywh_px, _to_pil
        try:
            image = _to_pil(shot)
            w, h = image.size
            dets = self.perception.detect(image)
        except Exception as e:
            logger.debug("stitch capture: YOLO-only detect failed (%s)", e)
            return []
        out: List[VisualElement] = []
        for i, d in enumerate(dets):
            try:
                xywh, center = _xyxy_ratio_to_xywh_px(d["bbox"], w, h)
            except Exception:
                continue
            out.append(VisualElement(
                id=i, name="", bbox_xywh=xywh, center=center,
                el_type="icon", interactive=True,
                score=round(float(d.get("_score", 0.0)), 4), source="yolo"))
        return out

    @staticmethod
    def _element_anchored_offset(
        prev_shot: bytes, prev_elems: List[VisualElement],
        cur_shot: bytes, cur_elems: List[VisualElement],
    ) -> Optional[float]:
        """Content shift (px the content moved UP) from ``prev`` to ``cur``,
        measured from the y-positions of elements common to both frames.

        For the stitcher's element-anchored fallback (flat low-texture lists where
        pixel correlation is ambiguous): the SAME control appears in both viewports
        at a higher y in ``cur`` (content scrolled up), so ``prev_y - cur_y`` is the
        shift. We match each ``cur`` element to the visually-nearest ``prev``
        element (normalised-appearance pHash, the engine's own ElementMatcher
        distance) and take the MEDIAN delta over confident matches — the median is
        robust to a stray mis-match and to a row that genuinely left/entered the
        viewport. Returns ``None`` when too few elements match to trust a value
        (the stitcher then falls back to its pixel estimate)."""
        if not prev_elems or not cur_elems:
            return None
        try:
            from .visual_state import _normalized_region_phash, ELEMENT_MATCH_DISTANCE
            import imagehash
            from PIL import Image
            import io as _io

            prev_img = Image.open(_io.BytesIO(prev_shot)).convert("RGB")
            cur_img = Image.open(_io.BytesIO(cur_shot)).convert("RGB")
        except Exception:
            return None

        # precompute prev-frame appearance hashes + centers once
        prev_hashes = []
        for e in prev_elems:
            try:
                ph = imagehash.hex_to_hash(_normalized_region_phash(prev_img, e.bbox_xywh))
                prev_hashes.append((ph, float(e.center[1])))
            except Exception:
                continue
        if not prev_hashes:
            return None

        deltas: List[float] = []
        for e in cur_elems:
            try:
                cph = imagehash.hex_to_hash(_normalized_region_phash(cur_img, e.bbox_xywh))
            except Exception:
                continue
            best_d, best_prev_y = 1 << 30, None
            for ph, py in prev_hashes:
                d = cph - ph
                if d < best_d:
                    best_d, best_prev_y = d, py
            if best_prev_y is not None and best_d <= ELEMENT_MATCH_DISTANCE:
                # content moved up => element y decreased => prev_y - cur_y > 0
                deltas.append(best_prev_y - float(e.center[1]))

        # need at least a couple of agreeing anchors to trust the median
        if len(deltas) < 2:
            return None
        deltas.sort()
        mid = len(deltas) // 2
        median = (deltas[mid] if len(deltas) % 2 == 1
                  else 0.5 * (deltas[mid - 1] + deltas[mid]))
        return float(median) if median > 0 else None

    def _scroll_back_to_top(self, top_view, down_steps: int) -> bool:
        """Swipe up until the live frame matches the registered top frame.

        Verifies the restore by pHash-comparing each frame against ``top_view``
        (the frame the node was registered from) instead of trusting a fixed
        up-swipe count — down- and up-swipe travel differently, so a blind
        ``down_steps`` up-swipes routinely leaves the page mid-list, desyncing
        every stored element center from the live page (root cause #1). Budget is
        generous (down_steps + 3) but bounded so a non-scrollable/jittery page
        can't hang. Best-effort: stops on any error."""
        if down_steps <= 0:
            return True
        budget = max(0, down_steps) + 3
        for _ in range(budget):
            try:
                obs = self.env.step(_scroll_action("up"), pause=1.0)
            except Exception:
                return False
            shot = obs.get("screenshot")
            if not shot:
                return False
            try:
                view = self._frame_phash(shot)
            except Exception:
                return False
            if (view - top_view) <= VIEW_STABLE_DISTANCE:
                return True  # back at the registered top view
        logger.debug("scroll-aggregate: could not confirm restore-to-top within "
                     "%d up-swipes; element centers may be slightly off", budget)
        return False

    def _scroll_to_steps(self, target_steps: int) -> Optional[Dict[str, Any]]:
        """Swipe down ``target_steps`` times from the top to bring a below-the-
        fold element back into view before clicking it. Returns the obs after
        scrolling, whose live screenshot the caller re-perceives to get a FRESH
        center for the target element (the stored center was captured at this
        element's original scroll offset, which the live page may not exactly
        reproduce — root cause #1)."""
        obs = None
        for _ in range(max(0, target_steps)):
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-to-steps failed: %s", ex)
                break
        return obs

    # ── [SCROLL-MAP CHANGE 18] map-based desktop goto ─────────────────────────
    # All _map_* methods are desktop-only and dormant unless SCROLL_MAP_ENABLED.
    # Coordinate spaces: rect=[x0,y0,x1,y1] SCREEN px; map/live-crop coords are
    # rect-relative; click points are converted back to screen at the last step.

    def _map_frame(self):
        """Current full frame as (RGB ndarray, png bytes); (None, None) on failure."""
        import io as _io
        import numpy as _np
        from PIL import Image as _Image
        try:
            shot = self.env._get_obs().get("screenshot")
            if not shot:
                return None, None
            return _np.asarray(_Image.open(_io.BytesIO(shot)).convert("RGB")), shot
        except Exception:
            return None, None

    def _map_segments_cached(self, obs, win_key):
        """VLM region segmentation (CHANGE 8, modal-aware) as the map path's
        FIRST geometry source, cached per window geometry so the whole run pays
        ~one call — heuristics (element bbox, 0.30 width) become fallbacks only.
        Empty results are cached too (a failing VLM must not re-bill per goto)."""
        cache = getattr(self, "_map_seg_cache", None)
        if cache is None:
            cache = self._map_seg_cache = {}
        if win_key in cache:
            return cache[win_key]
        segs = []
        try:
            shot = obs.get("screenshot") if isinstance(obs, dict) else None
            if shot:
                # segment the WINDOW CROP, not the full screen: the full-screen
                # input made the VLM emit the Ubuntu DOCK as a nav_sidebar and
                # let it confidently "segment" bare wallpaper after an app crash
                # (no refusal). With the crop, a dead/absent window yields a
                # degenerate crop and NO regions — refusal for free. Boxes are
                # translated back to screen coords.
                import io as _io
                from PIL import Image as _Image
                wx, wy, ww, wh = win_key
                im = _Image.open(_io.BytesIO(shot)).convert("RGB")
                crop = im.crop((wx, wy, min(im.width, wx + ww),
                                min(im.height, wy + wh)))
                if crop.width >= 200 and crop.height >= 150:
                    buf = _io.BytesIO(); crop.save(buf, "PNG")
                    segs = self._segment_regions(buf.getvalue()) or []
                    for r in segs:
                        b = r.get("bbox")
                        if isinstance(b, (list, tuple)) and len(b) == 4:
                            r["bbox"] = [int(b[0]) + wx, int(b[1]) + wy,
                                         int(b[2]) + wx, int(b[3]) + wy]
        except Exception as ex:
            logger.debug("scroll-map: segmentation failed (%s)", ex)
            segs = []
        # keep only usable scroll panels; thin bars (titlebar/statusbar) are not
        # regions a below-fold element can live in
        segs = [r for r in segs
                if (r["bbox"][2] - r["bbox"][0]) >= 80
                and (r["bbox"][3] - r["bbox"][1]) >= 120]
        cache[win_key] = segs
        if segs:
            logger.info("scroll-map: VLM segmentation cached (%d region(s): %s)",
                        len(segs), [r.get("role") for r in segs])
        return segs

    def _map_region_candidates(self, elem, obs, node_elements=None):
        """ORDERED candidate (rect, side, source) list for the panel the element
        lives in: (1) VLM region segmentation (cached, modal-aware), (2) the
        node's element-cluster bbox, (3) width-fraction fallback. The goto tries
        candidates until the target RESOLVES on the built map — segmentation
        output varies run-to-run (one run's bbox built a map the target never
        resolved on), so a bad source must cost ONE retry, not the whole goto.
        The 0.45 split only assigns the SIDE, never the geometry."""
        try:
            sw, sh = self._screen_wh(obs)
        except Exception:
            sw, sh = 1920, 1080
        win = getattr(self.perception, "last_window_xywh", None) or [0, 0, sw, sh]
        wx, wy, ww, wh = [int(v) for v in win]
        split_x = wx + int(0.45 * ww)
        y0, y1 = wy + int(0.08 * wh), wy + wh - 4   # skip the headerbar band
        side = "sidebar" if int(elem.center[0]) < split_x else "content"
        cands = []
        # (1) VLM segmentation FIRST (user architecture: node-region-button,
        # semantics over priors). The seg decides the COLUMNS only — its x0/x1
        # carry the real signal (where panels split); the y-extent comes from
        # the standard window band, because a scroll panel spans the window
        # vertically and trusting the seg's y once clipped the last row (About)
        # in half at the map bottom. Earlier "seg variance" evidence was mostly
        # contaminated by app-crash frames (it was segmenting wallpaper); with
        # the window-crop input (see _map_segments_cached) a dead window yields
        # no regions at all. Sanity: role agrees with the split side; a sidebar
        # is never wider than the split.
        best = None
        for r in self._map_segments_cached(obs, (wx, wy, ww, wh)) or []:
            bx0, by0, bx1, by1 = [int(v) for v in r["bbox"]]
            if bx0 <= int(elem.center[0]) <= bx1 and by0 <= int(elem.center[1]) <= by1:
                area = max(1, (bx1 - bx0) * (by1 - by0))
                if best is None or area < best[0]:
                    best = (area, r)
        if best is not None:
            r = best[1]
            rx0 = max(wx + 2, int(r["bbox"][0]))
            rx1 = min(wx + ww - 4, int(r["bbox"][2]))
            role = str(r.get("role", "") or "").lower()
            seg_side = ("sidebar" if ("side" in role or "nav" in role)
                        else (role or side))
            side_ok = (seg_side == side) or (side == "content")
            width_ok = (side != "sidebar") or (rx1 - rx0 <= int(0.45 * ww))
            if rx1 - rx0 >= 80 and side_ok and width_ok:
                cands.append(([rx0, y0, rx1, y1], seg_side, "vlm-seg"))
        # (2) node element-cluster bbox
        els = [e for e in (node_elements or [])
               if (e.center[0] < split_x) == (side == "sidebar")]
        if len(els) >= 3:
            try:
                x0 = max(wx + 2, min(e.bbox_xywh[0] for e in els) - 8)
                x1 = min(wx + ww - 4,
                         max(e.bbox_xywh[0] + e.bbox_xywh[2] for e in els) + 24)
                if x1 - x0 >= 80:
                    cands.append(([int(x0), y0, int(x1), y1], side, "elements"))
            except Exception:
                pass
        # (3) width-fraction last-resort
        if side == "sidebar":
            cands.append(([wx + 2, y0, wx + int(0.30 * ww), y1], side, "fraction"))
        else:
            cands.append(([wx + int(0.34 * ww), y0, wx + ww - 4, y1], side, "fraction"))
        out, seen = [], set()
        for rc, sc, src in cands:
            k = tuple(rc)
            if k not in seen:
                seen.add(k)
                out.append((rc, sc, src))
        return out

    # [2026-07-07 用户 删除] _map_region_rect / _map_replay_resolver(SCROLL_MAP 死代码,
    # 零调用)已删。

    def _map_park(self, rect):
        """Park the cursor over the LABEL COLUMN of the region — never its center:
        the center of a settings content pane is often a SLIDER, which eats wheel
        events to adjust its value (live demo: the pane simply never scrolled)."""
        x = min(rect[0] + 60, (rect[0] + rect[2]) // 2)
        y = (rect[1] + rect[3]) // 2
        try:
            self.env.step({"action_type": "MOVE_TO",
                           "parameters": {"x": int(x), "y": int(y)}}, pause=0.15)
        except Exception:
            pass
        return int(x), int(y)

    def _map_wheel(self, park_xy, direction, amount):
        try:
            self.env.step({"action_type": "SCROLL",
                           "parameters": {"x": park_xy[0], "y": park_xy[1],
                                          "direction": direction,
                                          "amount": int(amount)}}, pause=0.25)
        except Exception as ex:
            logger.debug("scroll-map wheel failed (%s)", ex)

    def _map_settle_crop(self, rect, timeout=2.5, interval=0.18, outage_grace=12.0):
        """Region crop AFTER motion stops: poll until two consecutive crops are
        pixel-identical (with animations off this converges in 1-2 polls).

        A frame OUTAGE (guest server segfault+restart mid-capture returns no
        screenshot for ~10s) must not burn the settle budget and truncate a map
        build — it is waited out up to ``outage_grace`` and the settle clock is
        restarted on recovery."""
        import numpy as _np
        import time as _time
        last = None
        t0 = _time.time()
        none_t0 = None
        while True:
            fr, _shot = self._map_frame()
            if fr is None:
                none_t0 = none_t0 or _time.time()
                if _time.time() - none_t0 > outage_grace:
                    return last
                _time.sleep(0.8)
                continue
            if none_t0 is not None:
                none_t0 = None
                t0 = _time.time()   # fresh settle budget after the outage
            cur = fr[rect[1]:rect[3], rect[0]:rect[2]]
            if (last is not None and cur.shape == last.shape
                    and _np.array_equal(cur, last)):
                return cur
            last = cur
            if _time.time() - t0 > timeout:
                return cur
            _time.sleep(interval)

    def _map_disable_animations(self):
        """One-shot: GTK smooth-scroll animation is the main displacement-
        nondeterminism source (wheel events coalesce mid-animation; with it off
        the validated probe measured a constant 179px per 3-click step)."""
        if getattr(self, "_map_anims_off", False):
            return
        self._map_anims_off = True
        try:
            self.env.controller.execute_python_command(
                "import subprocess; subprocess.run(['gsettings','set',"
                "'org.gnome.desktop.interface','enable-animations','false'],"
                " check=False)")
            logger.info("scroll-map: gnome animations disabled")
        except Exception as ex:
            logger.debug("scroll-map: animations-off failed (%s)", ex)

    def _map_to_top(self, rect, park_xy=None):
        """Absorbing-state top: wheel up until the region stops changing. No step
        counting — the top is the only offset reproducible by construction."""
        import numpy as _np
        park_xy = park_xy or self._map_park(rect)
        cur = self._map_settle_crop(rect)
        for _ in range(12):
            self._map_wheel(park_xy, "up", DESKTOP_WHEEL_CLICKS)
            nxt = self._map_settle_crop(rect)
            if (cur is not None and nxt is not None and nxt.shape == cur.shape
                    and _np.array_equal(nxt, cur)):
                return nxt
            cur = nxt
        return cur

    def _map_build(self, rect, park_xy=None):
        """Build the region's tall MAP: top -> absorbing bottom in SMALL wheel
        steps (generous overlap), pixel-exact stitch. Leaves the panel at top.
        Returns ndarray or None."""
        import numpy as _np
        from . import visual_stitch as _vs
        self._map_disable_animations()
        park_xy = park_xy or self._map_park(rect)
        top = self._map_to_top(rect, park_xy)
        if top is None:
            return None
        crops = [top]
        for _ in range(SCROLL_MAP_MAX_FRAMES):
            self._map_wheel(park_xy, "down", SCROLL_MAP_WHEEL_STEP)
            nxt = self._map_settle_crop(rect)
            if nxt is None:
                break
            if nxt.shape == crops[-1].shape and _np.array_equal(nxt, crops[-1]):
                break  # absorbing bottom
            crops.append(nxt)
        try:
            comp = _vs.stitch_region_crops(crops)
        except Exception as ex:
            logger.debug("scroll-map stitch failed (%s)", ex)
            comp = None
        self._map_to_top(rect, park_xy)
        if comp is not None:
            logger.info("scroll-map: built map %dx%d from %d frame(s)",
                        comp.shape[1], comp.shape[0], len(crops))
        return comp

    def _map_name_index(self, map_img):
        """OCR the map ONCE -> (merged_rows, word_boxes), each [(x, y, text)].
        Same-row boxes are MERGED (multi-word labels come back split and then
        match nothing), but word boxes are kept too: a single button inside a
        multi-button row must be clicked at the BUTTON's x, not the row mean."""
        try:
            reader = self.perception._get_ocr_reader()
            res = reader.readtext(map_img, text_threshold=0.4)
        except Exception as ex:
            logger.debug("scroll-map OCR failed (%s)", ex)
            return [], []
        words = []
        for box, txt, _c in res:
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            words.append((float(sum(xs)) / 4.0, float(sum(ys)) / 4.0, txt or ""))
        words.sort(key=lambda w: w[1])
        lines: List[List[Any]] = []
        for x, y, txt in words:
            if lines and abs(y - lines[-1][0]) <= 12:
                lines[-1][1].append((x, txt))
                lines[-1][0] = (lines[-1][0] + y) / 2.0
            else:
                lines.append([y, [(x, txt)]])
        merged = []
        for y, parts in lines:
            parts.sort(key=lambda p: p[0])
            merged.append((sum(p[0] for p in parts) / len(parts), y,
                           " ".join(p[1] for p in parts)))
        return merged, words

    def _map_resolve_name(self, index, name):
        """(x, y) of ``name`` on the map. Word-box exact first (button-level x),
        then merged-line exact/containment, then CONSTRAINED fuzzy: same first two
        chars + ratio>=0.8 — easyocr stably misreads t->l ('Nelwork'), while the
        prefix guard keeps 'sound' from ever matching 'background'/'ground'."""
        import difflib as _difflib
        merged, words = index
        tn = _norm_name(name or "")
        if not tn:
            return None
        for x, y, txt in words:
            if _norm_name(txt) == tn:
                return [int(x), int(y)]
        for x, y, txt in merged:
            mn = _norm_name(txt)
            if mn and (mn == tn or (len(tn) >= 4 and tn in mn)):
                return [int(x), int(y)]
        best = None
        for x, y, txt in list(merged) + list(words):
            mn = _norm_name(txt)
            if not mn or len(tn) < 4 or mn[:2] != tn[:2]:
                continue
            r = _difflib.SequenceMatcher(None, tn, mn).ratio()
            if r >= 0.8 and (best is None or r > best[0]):
                best = (r, x, y)
        if best is not None:
            return [int(best[1]), int(best[2])]
        return None

    def _map_localize(self, live_crop, map_img):
        """Viewport offset of ``live_crop`` inside ``map_img`` (strip-median
        matchTemplate), or None. STRICT acceptance: >=SCROLL_MAP_STRIPS_AGREE
        strips scoring >=SCROLL_MAP_STRIP_SCORE and agreeing within ±3px — a 0.6
        threshold once matched bare WALLPAPER after an app crash; a confidence
        collapse must be DETECTED, not turned into a hallucinated offset."""
        import cv2 as _cv2
        if live_crop is None or map_img is None:
            return None
        try:
            gl = _cv2.cvtColor(live_crop, _cv2.COLOR_RGB2GRAY)
            gc = _cv2.cvtColor(map_img, _cv2.COLOR_RGB2GRAY)
        except Exception:
            return None
        if gl.shape[1] != gc.shape[1] or gc.shape[0] < gl.shape[0]:
            return None  # window moved/resized or degenerate map
        H = gl.shape[0]
        offs = []
        for f in (0.08, 0.28, 0.5, 0.72, 0.9):
            y = min(max(0, int(f * H)), max(0, H - 38))
            strip = gl[y:y + 36]
            if strip.shape[0] < 8:
                continue
            try:
                res = _cv2.matchTemplate(gc, strip, _cv2.TM_CCOEFF_NORMED)
            except Exception:
                continue
            _mn, mv, _mnl, mxl = _cv2.minMaxLoc(res)
            if mv >= SCROLL_MAP_STRIP_SCORE:
                offs.append(mxl[1] - y)
        if len(offs) < SCROLL_MAP_STRIPS_AGREE:
            return None
        offs.sort()
        med = offs[len(offs) // 2]
        agree = sum(1 for o in offs if abs(o - med) <= 3)
        return int(med) if agree >= SCROLL_MAP_STRIPS_AGREE else None

    def _map_goto(self, elem, obs, node_elements=None):
        """One goto attempt + ONE app-recovery retry.

        GNOME's About panel sporadically crashes the whole app (observed live,
        repeatedly): wheel events then land on the bare wallpaper, every build
        comes back a single frame tall and nothing resolves. When the first
        attempt fails, ask the focus guard — if it had to RELAUNCH the app, the
        maps/segmentation built during the dead window are garbage: clear them
        and retry once from the fresh app root. If the app was fine all along
        (a genuine resolve failure) no retry is spent."""
        center, down = self._map_goto_once(elem, obs, node_elements)
        if center is not None:
            return center, down
        try:
            cur = self.env._get_obs()
            cur, relaunched, on_app = self._ensure_on_app(cur)
        except Exception as ex:
            logger.debug("scroll-map: app-recovery check failed (%s)", ex)
            return None, down
        if relaunched and on_app:
            logger.info("scroll-map: app was gone — relaunched; retrying the goto "
                        "on fresh maps")
            try:
                self._region_maps.clear()
            except Exception:
                pass
            self._map_seg_cache = {}
            return self._map_goto_once(elem, cur, node_elements)
        return None, down

    def _map_goto_once(self, elem, obs, node_elements=None):
        """Map-based goto for a below-the-fold desktop element. Resolve the target
        BY NAME on the region map (appearance template as fallback), scroll to the
        absorbing top, then measure->step->measure until the target is in view;
        gate the click with row-OCR at the expected spot. Returns
        ``(screen_center | None, down_swipes)`` — None = fail-closed, never a
        stale-center click. A stale/unusable map (page changed, first visit after
        a crash, mis-click landed elsewhere) is REBUILT once and the name
        re-resolved on the fresh map — the auto-rebuild the live demo validated.
        """
        maps = getattr(self, "_region_maps", None)
        if maps is None:
            maps = self._region_maps = {}

        def resolve(cmp_img):
            pt = self._map_resolve_name(self._map_name_index(cmp_img),
                                        getattr(elem, "name", "") or "")
            if pt is None and getattr(elem, "_template", None) is not None:
                import cv2 as _cv2
                try:
                    g = _cv2.cvtColor(cmp_img, _cv2.COLOR_RGB2GRAY)
                    t = elem._template
                    if getattr(t, "ndim", 2) == 3:
                        t = _cv2.cvtColor(t, _cv2.COLOR_RGB2GRAY)
                    r = _cv2.matchTemplate(g, t, _cv2.TM_CCOEFF_NORMED)
                    _a, mv, _b, ml = _cv2.minMaxLoc(r)
                    if mv >= 0.8:
                        pt = [int(ml[0] + t.shape[1] // 2),
                              int(ml[1] + t.shape[0] // 2)]
                except Exception:
                    pt = None
            return pt

        # candidate-chain: try each geometry source until the target RESOLVES
        # on the built map (VLM seg variance / a bad bbox costs one retry only)
        comp = rect = side = target = park_xy = None
        rebuilt = False
        for rect_c, side_c, src in self._map_region_candidates(elem, obs,
                                                               node_elements):
            if rect_c[2] - rect_c[0] < 60 or rect_c[3] - rect_c[1] < 60:
                continue
            park_c = self._map_park(rect_c)
            entry = maps.get(side_c)
            comp_c = (entry.get("comp")
                      if isinstance(entry, dict) and entry.get("rect") == list(rect_c)
                      else None)
            built = False
            if comp_c is None:
                comp_c = self._map_build(rect_c, park_c)
                maps[side_c] = {"rect": list(rect_c), "comp": comp_c}
                built = True
            # degenerate-build guard: a below-fold target needs a map taller than
            # the viewport — a truncated capture (frame outage mid-build) must
            # not silently eat the retry.
            if (comp_c is not None and getattr(elem, "scroll_steps", 0) > 0
                    and comp_c.shape[0] < (rect_c[3] - rect_c[1]) + 40):
                logger.info("scroll-map: %s map looks truncated (%dpx) — rebuilding",
                            side_c, comp_c.shape[0])
                comp_c = self._map_build(rect_c, park_c)
                maps[side_c] = {"rect": list(rect_c), "comp": comp_c}
                built = True
            if comp_c is None:
                continue
            t = resolve(comp_c)
            if t is None and not built:   # cached map may be stale — rebuild once
                comp_c = self._map_build(rect_c, park_c)
                maps[side_c] = {"rect": list(rect_c), "comp": comp_c}
                built = True
                t = None if comp_c is None else resolve(comp_c)
            if t is not None:
                comp, rect, side, target, park_xy = comp_c, rect_c, side_c, t, park_c
                rebuilt = built
                break
            logger.info("scroll-map: '%s' not on the %s map from %s — trying the "
                        "next geometry source", elem.name, side_c, src)
        if target is None:
            logger.warning("scroll-map: '%s' not resolvable on any region map — "
                           "fail-closed", elem.name)
            return None, 0
        xg, yg = target

        self._map_to_top(rect, park_xy)
        H = rect[3] - rect[1]
        M = 28
        prev_yv = None
        down = 0
        for _ in range(SCROLL_MAP_SERVO_BUDGET):
            live = self._map_settle_crop(rect)
            yv = self._map_localize(live, comp)
            if yv is None:
                # one cheap re-settle retry before the expensive rebuild path — a
                # single mid-repaint frame must not burn the rebuild budget
                live = self._map_settle_crop(rect)
                yv = self._map_localize(live, comp)
            if yv is None:
                if not rebuilt:
                    comp = self._map_build(rect, park_xy)   # stale map -> rebuild once
                    maps[side] = {"rect": list(rect), "comp": comp}
                    rebuilt = True
                    target = None if comp is None else resolve(comp)
                    if target is None:
                        return None, down
                    xg, yg = target
                    self._map_to_top(rect, park_xy)
                    prev_yv = None
                    continue
                logger.warning("scroll-map: localize failed on %s — fail-closed", side)
                return None, down
            rel = yg - yv
            stuck = prev_yv is not None and yv == prev_yv
            prev_yv = yv
            lo, hi = (4, H - 6) if stuck else (M, H - M)
            if lo <= rel <= hi:
                # row-OCR gate at the expected spot. Raw pixels are NOT the gate:
                # the selection highlight recolors the whole row between map time
                # and click time; text survives highlight.
                _fr, shot = self._map_frame()
                sx, sy = rect[0] + int(xg), rect[1] + int(rel)
                got = self._ocr_text_at(shot, (sx, sy), (34, 200)) if shot else ""
                if not _name_match(_norm_name(elem.name or ""), got):
                    logger.warning("scroll-map: row-OCR gate failed for '%s' "
                                   "(read '%s') — fail-closed", elem.name, got[:40])
                    return None, down
                return [sx, sy], down
            if stuck:
                logger.warning("scroll-map: '%s' unreachable (pinned yv=%d rel=%d)",
                               elem.name, yv, rel)
                return None, down
            if rel > hi:
                self._map_wheel(park_xy, "down", SCROLL_MAP_WHEEL_STEP)
                down += 1
            else:
                self._map_wheel(park_xy, "up", SCROLL_MAP_WHEEL_STEP)
                down = max(0, down - 1)
        return None, down

    def _scroll_locate(self, elem: VisualElement
                       ) -> Tuple[Optional[Dict[str, Any]], Optional[List[int]], int]:
        """Closed-loop scroll-down to bring a below-the-fold ``elem`` into view,
        stopping the INSTANT its template matches the live frame.

        Replaces the open-loop "swipe a FIXED ``scroll_steps`` times then trust
        the stored center" (root cause #1): a swipe is not a fixed number of rows
        (fling momentum is non-deterministic), so N swipes land at a different
        offset each time and overshoot — scrolling the target past the top of the
        viewport. Here we re-match the element's saved appearance after EVERY
        swipe and stop the moment it appears (earliest = safely inside the
        viewport, never overshot), returning the matched LIVE center so the click
        lands on the element wherever it currently is.

        Returns ``(obs, center, n_swipes)``; ``center`` is None if the template
        never matched within budget (caller falls back to re-perception).
        """
        self._last_live_rebind_observation = None
        tmpl = getattr(elem, "_template", None)
        # generous budget around the recorded depth; +2 absorbs fling variance
        budget = max(1, int(getattr(elem, "scroll_steps", 0))) + 2
        # [REGION-SCROLL CHANGE 6] NAME-VERIFY. The pixel template alone false-
        # matches look-alike list rows (About vs Power in the Settings sidebar
        # share icon+font+background; matchTemplate scores overall pixels and the
        # tiny text region loses). So a shape hit is CONFIRMED by OCR-reading that
        # crop and checking it shows the target label; a look-alike is rejected and
        # we keep scrolling. Icon-only elements (no real text) skip OCR and trust
        # the template score. If nothing is confirmed within budget, fall back to a
        # single VLM re-ground that picks the element literally NAMED the target.
        # revert: restore the simple loop returning on the first _reloc.relocate hit.
        target = _norm_name(getattr(elem, "name", ""))
        want_text = len(target) >= 2
        obs = None
        for i in range(budget):
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-locate swipe failed (%s); stopping", ex)
                break
            shot = obs.get("screenshot") if isinstance(obs, dict) else None
            if tmpl is None or not shot:
                continue
            hit = _reloc.relocate(tmpl, shot)
            if hit is None:
                continue
            if want_text:
                got = self._ocr_text_at(shot, (hit[0], hit[1]), getattr(tmpl, "shape", None))
                if not _name_match(target, got):
                    logger.debug("scroll-locate '%s': shape hit @%s but OCR read "
                                 "'%s' — look-alike row, keep scrolling",
                                 elem.name, (hit[0], hit[1]), got[:40])
                    continue
            logger.info("scroll-locate '%s' confirmed after %d swipe(s) @%s "
                        "(score %.2f)", elem.name, i + 1, (hit[0], hit[1]), hit[2])
            return obs, [int(hit[0]), int(hit[1])], i + 1
        # VLM fallback (last resort, once): ground the current frame and take the
        # element literally named the target — authoritative when shape+OCR failed.
        if want_text and isinstance(obs, dict) and obs.get("screenshot"):
            vc = self._vlm_locate_by_name(
                obs["screenshot"], target, stored=elem)
            if vc is not None:
                logger.info("scroll-locate '%s' recovered via VLM re-ground @%s",
                            elem.name, vc)
                return obs, vc, budget
        return obs, None, budget

    def _ocr_text_at(self, shot_bytes, center, tmpl_shape):
        """OCR a small crop around ``center`` (sized to the template + padding).
        Returns lowercased joined text ('' on any failure). Reuses the perception
        OCR reader (lazy; works even when use_ocr=False)."""
        try:
            import io as _io
            import numpy as _np
            from PIL import Image as _Image
            im = _Image.open(_io.BytesIO(shot_bytes)).convert("RGB")
            W, H = im.size
            th, tw = (int(tmpl_shape[0]), int(tmpl_shape[1])) if tmpl_shape else (32, 200)
            cx, cy = int(center[0]), int(center[1])
            padx, pady = int(tw * 0.6), int(th * 0.8)
            x0 = max(0, cx - tw // 2 - padx); x1 = min(W, cx + tw // 2 + padx)
            y0 = max(0, cy - th // 2 - pady); y1 = min(H, cy + th // 2 + pady)
            crop = _np.asarray(im.crop((x0, y0, x1, y1)))
            reader = self.perception._get_ocr_reader()
            res = reader.readtext(crop, text_threshold=0.4)
            return " ".join((t or "") for _b, t, _c in res).lower()
        except Exception as ex:
            logger.debug("_ocr_text_at failed (%s)", ex)
            return ""

    def _vlm_locate_by_name(self, shot_bytes, target, stored=None):
        """Ground the frame and return the center of the element whose name matches
        ``target`` (normalized). None if not found. VLM fallback for _scroll_locate."""
        try:
            els = self.perception.detect_and_name(shot_bytes)
        except Exception as ex:
            logger.debug("_vlm_locate_by_name ground failed (%s)", ex)
            return None
        named = [
            element for element in els
            if _name_match(target, _norm_name(element.name))
        ]
        if stored is not None:
            best = self._best_live_rebind_match(stored, els, shot_bytes)
            if best is not None and self._is_explicit_noninteractive(best):
                self._last_live_rebind_observation = {
                    "status": "noninteractive",
                    "fresh": best,
                    "method": "scroll_vlm",
                }
                return None
        for e in named:
            if e.interactive is not False:
                return [int(e.center[0]), int(e.center[1])]
        return None

    def _ocr_live_center_by_name(
            self, shot_bytes: bytes, elem: VisualElement) -> Optional[List[int]]:
        """Resolve a textual navigation target inside its own live region.

        Dense sidebars expose a failure mode that a second VLM call cannot fix:
        the label can be semantically correct while its returned bbox belongs to
        the adjacent row.  OCR is used only as a *local coordinate anchor* after
        the VLM has already supplied the target name and region.  This keeps the
        semantic/geometry responsibilities separate and avoids full-screen OCR
        boxes becoming traversal candidates.
        """
        role = (getattr(elem, "region", "") or "").lower()
        if role not in {"nav_sidebar", "tab_bar"}:
            return None
        target = _norm_name(getattr(elem, "name", ""))
        rb = getattr(elem, "region_bbox", None)
        if len(target) < 2 or not rb or len(rb) != 4:
            return None
        try:
            import io as _io
            import numpy as _np
            from PIL import Image as _Image

            image = _Image.open(_io.BytesIO(shot_bytes)).convert("RGB")
            x0 = max(0, min(image.width - 1, int(rb[0])))
            y0 = max(0, min(image.height - 1, int(rb[1])))
            x1 = max(x0 + 1, min(image.width, int(rb[2])))
            y1 = max(y0 + 1, min(image.height, int(rb[3])))
            crop = _np.asarray(image.crop((x0, y0, x1, y1)))
            local = self._map_resolve_name(
                self._map_name_index(crop), getattr(elem, "name", ""))
            if local is None:
                return None
            point = [x0 + int(local[0]), y0 + int(local[1])]
            logger.info("live-center OCR anchor '%s' -> %s in %s",
                        elem.name, point, list(rb))
            return point
        except Exception as ex:
            logger.debug("live-center OCR anchor failed for '%s' (%s)",
                         getattr(elem, "name", ""), ex)
            return None

    @staticmethod
    def _bbox_iou_xywh(left: Any, right: Any) -> float:
        try:
            lx, ly, lw, lh = [float(value) for value in left]
            rx, ry, rw, rh = [float(value) for value in right]
        except (TypeError, ValueError):
            return 0.0
        if min(lw, lh, rw, rh) <= 0:
            return 0.0
        x0, y0 = max(lx, rx), max(ly, ry)
        x1, y1 = min(lx + lw, rx + rw), min(ly + lh, ry + rh)
        intersection = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        union = lw * lh + rw * rh - intersection
        return intersection / union if union > 0 else 0.0

    @staticmethod
    def _bbox_overlap_over_smaller(left: Any, right: Any) -> float:
        """Intersection divided by the smaller box area (xywh coordinates)."""
        try:
            lx, ly, lw, lh = [float(value) for value in left]
            rx, ry, rw, rh = [float(value) for value in right]
        except (TypeError, ValueError):
            return 0.0
        if min(lw, lh, rw, rh) <= 0:
            return 0.0
        x0, y0 = max(lx, rx), max(ly, ry)
        x1, y1 = min(lx + lw, rx + rw), min(ly + lh, ry + rh)
        intersection = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        smaller = min(lw * lh, rw * rh)
        return intersection / smaller if smaller > 0 else 0.0

    @staticmethod
    def _overlay_surface_binding(
        element: VisualElement,
    ) -> Optional[Tuple[str, List[int]]]:
        kind = _normalize_surface_kind(
            getattr(element, "surface_kind", ""),
            is_modal=(str(getattr(element, "surface_kind", "") or "")
                      .strip().casefold() in ACTIVE_OVERLAY_SURFACE_KINDS),
        )
        bbox = getattr(element, "surface_bbox_xywh", None)
        if (kind not in ACTIVE_OVERLAY_SURFACE_KINDS
                or not isinstance(bbox, (list, tuple)) or len(bbox) != 4):
            return None
        try:
            normalized_bbox = [int(value) for value in bbox]
        except (TypeError, ValueError):
            return None
        if normalized_bbox[2] <= 0 or normalized_bbox[3] <= 0:
            return None
        return kind, normalized_bbox

    def _live_overlay_surface_matches(
        self,
        element: VisualElement,
    ) -> bool:
        """Confirm the same active overlay still exists after live grounding."""
        binding = self._overlay_surface_binding(element)
        if binding is None:
            return True
        stored_kind, stored_bbox = binding
        perception = getattr(self, "perception", None)
        if not bool(getattr(perception, "last_is_modal", False)):
            return False
        live_kind = _normalize_surface_kind(
            getattr(perception, "last_surface_kind", ""), is_modal=True)
        live_bbox = getattr(perception, "last_window_xywh", None)
        if live_kind != stored_kind:
            return False
        if not isinstance(live_bbox, (list, tuple)) or len(live_bbox) != 4:
            return False
        return self._bbox_overlap_over_smaller(stored_bbox, live_bbox) >= 0.60

    @staticmethod
    def _bbox_area_xywh(bbox: Any) -> float:
        try:
            width, height = float(bbox[2]), float(bbox[3])
        except (TypeError, ValueError, IndexError):
            return float("inf")
        return max(0.0, width) * max(0.0, height)

    @classmethod
    def _topup_match_score(
        cls,
        stored: VisualElement,
        fresh: VisualElement,
    ) -> Optional[Tuple[Any, ...]]:
        """Score two revisit observations only when they denote one control.

        Appearance UIDs are useful but not globally unique: repeated list rows
        often share the same icon crop.  A UID therefore needs physical overlap
        (or very small center drift).  A structured ``state_key`` is stronger and
        deliberately merges a coarse whole-row switch alias with the compact
        switch widget discovered on a later pass.
        """
        stored_key = " ".join(
            str(getattr(stored, "state_key", "") or "").casefold().split())
        fresh_key = " ".join(
            str(getattr(fresh, "state_key", "") or "").casefold().split())
        iou = cls._bbox_iou_xywh(
            getattr(stored, "bbox_xywh", []),
            getattr(fresh, "bbox_xywh", []),
        )
        try:
            distance = (
                (float(stored.center[0]) - float(fresh.center[0])) ** 2
                + (float(stored.center[1]) - float(fresh.center[1])) ** 2
            ) ** 0.5
        except Exception:
            distance = float("inf")
        stored_uid = str(getattr(stored, "uid", "") or "")
        fresh_uid = str(getattr(fresh, "uid", "") or "")
        uid_match = bool(stored_uid and stored_uid == fresh_uid)
        name_match = bool(
            _norm_name(getattr(stored, "name", ""))
            and _norm_name(getattr(stored, "name", ""))
            == _norm_name(getattr(fresh, "name", "")))

        if stored_key and stored_key == fresh_key:
            return (4, iou, uid_match, name_match, -distance)
        if uid_match and (iou >= 0.25 or distance <= 24.0):
            return (3, iou, name_match, -distance)

        stored_semantic = (
            _norm_name(getattr(stored, "name", "")),
            str(getattr(stored, "group", "") or ""),
            str(getattr(stored, "state_value", "") or ""),
            str(getattr(stored, "region", "") or ""),
        )
        fresh_semantic = (
            _norm_name(getattr(fresh, "name", "")),
            str(getattr(fresh, "group", "") or ""),
            str(getattr(fresh, "state_value", "") or ""),
            str(getattr(fresh, "region", "") or ""),
        )
        if (stored_semantic[0] and stored_semantic == fresh_semantic
                and (iou >= 0.20 or distance <= 24.0)):
            return (2, iou, -distance)
        if name_match and iou >= 0.65:
            return (1, iou, -distance)
        return None

    @classmethod
    def _merge_topup_observation(
        cls,
        stored: VisualElement,
        fresh: VisualElement,
    ) -> bool:
        """Merge a fresh physical observation without erasing audit history.

        Returns ``True`` only when the fresh frame explicitly downgrades a stale
        interactive candidate to display/noninteractive.  IDs, stable UIDs,
        visited state and terminal outcomes remain attached to the original
        ledger entry; live geometry and more precise stateful-widget semantics
        may be refreshed.
        """
        was_noninteractive = cls._is_explicit_noninteractive(stored)
        fresh_noninteractive = cls._is_explicit_noninteractive(fresh)
        visited = bool(getattr(stored, "visited", False))
        abnormal_reason = str(getattr(stored, "abnormal_reason", "") or "")
        abnormal_detail = str(getattr(stored, "abnormal_detail", "") or "")

        state_key_match = bool(
            str(getattr(stored, "state_key", "") or "").strip()
            and " ".join(
                str(getattr(stored, "state_key", "") or "")
                .casefold().split())
            == " ".join(
                str(getattr(fresh, "state_key", "") or "")
                .casefold().split())
        )
        widget_types = {
            "switch", "toggle", "checkbox", "radio", "radio button",
        }
        stored_type = " ".join(
            str(getattr(stored, "el_type", "") or "").casefold().split())
        fresh_type = " ".join(
            str(getattr(fresh, "el_type", "") or "").casefold().split())
        prefer_fresh_geometry = not state_key_match or (
            (fresh_type in widget_types and stored_type not in widget_types)
            or (
                fresh_type in widget_types
                and stored_type in widget_types
                and cls._bbox_area_xywh(fresh.bbox_xywh)
                < cls._bbox_area_xywh(stored.bbox_xywh)
            )
        )
        if prefer_fresh_geometry:
            stored.bbox_xywh = list(fresh.bbox_xywh)
            stored.center = [int(fresh.center[0]), int(fresh.center[1])]
            stored.scroll_steps = int(getattr(fresh, "scroll_steps", 0) or 0)
            template = getattr(fresh, "_template", None)
            if template is not None:
                stored._template = template

        if (not getattr(stored, "name", "")
                or VisualTraversalEngine._is_generic_name(stored.name)):
            stored.name = fresh.name or stored.name
        stored.el_type = fresh.el_type or stored.el_type
        stored.score = max(float(getattr(stored, "score", 0.0) or 0.0),
                           float(getattr(fresh, "score", 0.0) or 0.0))
        stored.source = fresh.source or stored.source
        stored.enabled = fresh.enabled
        stored.requires_permission = bool(fresh.requires_permission)
        stored.blocked_reason = fresh.blocked_reason or ""
        stored.back = bool(fresh.back)
        stored.selected = bool(fresh.selected)
        stored.group = fresh.group or stored.group
        stored.region = fresh.region or stored.region
        stored.region_id = fresh.region_id or stored.region_id
        if getattr(fresh, "surface_kind", ""):
            stored.surface_kind = fresh.surface_kind
        if getattr(fresh, "surface_bbox_xywh", None):
            stored.surface_bbox_xywh = list(fresh.surface_bbox_xywh)
        if getattr(fresh, "surface_scrollable", None) is not None:
            stored.surface_scrollable = fresh.surface_scrollable

        if fresh_noninteractive:
            stored.interactive = False
            stored.category = "display"
            stored.stateful = False
            stored.state_key = ""
            stored.state_value = ""
            stored.effect_scope = ""
            stored.reversible = None
            stored.risk = ""
        elif not was_noninteractive:
            stored.interactive = fresh.interactive
            stored.category = fresh.category or stored.category
            stored.stateful = bool(fresh.stateful)
            stored.state_key = fresh.state_key or stored.state_key
            stored.state_value = fresh.state_value or stored.state_value
            stored.effect_scope = fresh.effect_scope or stored.effect_scope
            stored.reversible = fresh.reversible
            stored.risk = fresh.risk or stored.risk

        # Scheduling/audit evidence belongs to the persisted entry, not to a
        # newly perceived duplicate.
        stored.visited = visited or fresh_noninteractive
        stored.abnormal_reason = abnormal_reason
        stored.abnormal_detail = abnormal_detail
        return fresh_noninteractive and not was_noninteractive

    @staticmethod
    def _is_explicit_noninteractive(element: VisualElement) -> bool:
        return (
            getattr(element, "interactive", None) is False
            and " ".join(
                (getattr(element, "category", "") or "")
                .casefold().split()) == "display"
        )

    def _best_live_rebind_match(
        self,
        stored: VisualElement,
        live: List[VisualElement],
        shot: bytes,
    ) -> Optional[VisualElement]:
        """Find the strongest current-frame counterpart without guessing a click."""
        try:
            assign_element_uids(shot, live)
        except Exception:
            pass
        wanted_name = _norm_name(getattr(stored, "name", ""))
        wanted_uid = str(getattr(stored, "uid", "") or "")
        wanted_state_key = " ".join(
            str(getattr(stored, "state_key", "") or "")
            .casefold().split())
        scored = []
        for fresh in live:
            fresh_state_key = " ".join(
                str(getattr(fresh, "state_key", "") or "")
                .casefold().split())
            if bool(getattr(stored, "stateful", False)):
                if (not bool(getattr(fresh, "stateful", False))
                        or not wanted_state_key
                        or fresh_state_key != wanted_state_key):
                    continue
            fresh_uid = str(getattr(fresh, "uid", "") or "")
            uid_match = bool(wanted_uid and fresh_uid == wanted_uid)
            name_match = bool(
                wanted_name
                and _name_match(wanted_name, _norm_name(fresh.name)))
            iou = self._bbox_iou_xywh(
                getattr(stored, "bbox_xywh", []),
                getattr(fresh, "bbox_xywh", []),
            )
            if (not wanted_state_key
                    and not uid_match and not name_match and iou < 0.45):
                continue
            try:
                distance = (
                    (float(fresh.center[0]) - float(stored.center[0])) ** 2
                    + (float(fresh.center[1]) - float(stored.center[1])) ** 2
                )
            except Exception:
                distance = float("inf")
            element_type = " ".join(
                str(getattr(fresh, "el_type", "") or "")
                .casefold().split())
            try:
                area = max(1, int(fresh.bbox_xywh[2])) * max(
                    1, int(fresh.bbox_xywh[3]))
            except Exception:
                area = 1 << 60
            stateful_widget = element_type in {
                "switch", "toggle", "checkbox", "radio", "radio button",
            }
            rank = (
                stateful_widget if wanted_state_key else False,
                -area if wanted_state_key else 0,
                uid_match,
                name_match,
                iou,
                -distance,
            )
            scored.append((rank, fresh))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[0][1]

    def _live_center_for(self, elem: VisualElement,
                         obs: Optional[Dict[str, Any]]) -> Optional[List[int]]:
        """Return the live center of ``elem`` on the CURRENT frame, or None.

        Text navigation first uses region-local OCR; other elements use saved
        appearance or a fresh perception pass.  Used for visible and scrolled
        elements alike.  On failure the caller rejects the click rather than
        falling back to a stale center."""
        self._last_live_rebind_observation = None
        overlay_binding = self._overlay_surface_binding(elem)
        # The observation held by the run loop may predate a slow Explorer/VLM
        # decision.  Transient menus can disappear during that delay, so an
        # overlay check must start from a newly captured frame, not merely
        # re-process the node's stored screenshot.  Offline method shims without
        # an env may use their supplied frame; a production env capture failure
        # is fail-closed.
        if overlay_binding is not None:
            env = getattr(self, "env", None)
            getter = getattr(env, "_get_obs", None) if env is not None else None
            if env is not None and not callable(getter):
                self._last_live_rebind_observation = {
                    "status": "surface_capture_failed",
                    "surface_kind": overlay_binding[0],
                }
                return None
            if callable(getter):
                try:
                    live_obs = getter()
                except Exception as exc:
                    logger.warning(
                        "live overlay capture failed for '%s': %s",
                        elem.name, exc)
                    self._last_live_rebind_observation = {
                        "status": "surface_capture_failed",
                        "surface_kind": overlay_binding[0],
                        "detail": str(exc),
                    }
                    return None
                if not isinstance(live_obs, dict) or not live_obs.get("screenshot"):
                    self._last_live_rebind_observation = {
                        "status": "surface_capture_failed",
                        "surface_kind": overlay_binding[0],
                        "detail": "fresh observation has no screenshot",
                    }
                    return None
                if isinstance(obs, dict):
                    obs.update(live_obs)
        shot = obs.get("screenshot") if isinstance(obs, dict) else None
        if not shot:
            return None
        # For textual sidebar/tab navigation, the target name comes from VLM but
        # the click coordinate comes from exact text geometry inside that region.
        # This runs before template/VLM bbox matching because both can bind a
        # semantically-correct label to the adjacent dense-list row.
        # Overlay-bound controls deliberately skip OCR/template shortcuts.  Those
        # shortcuts can find the same label on the background page after a popup
        # auto-dismisses; a fresh perception pass is required to prove the active
        # overlay still exists before returning any click coordinate.
        if overlay_binding is None:
            ocr_center = self._ocr_live_center_by_name(shot, elem)
            if ocr_center is not None:
                return ocr_center
        # fast template-match path
        tmpl = getattr(elem, "_template", None)
        if tmpl is not None and overlay_binding is None:
            hit = _reloc.relocate(tmpl, shot)
            if hit is not None:
                # [2026-07-06] NAME-VERIFY (align with _scroll_locate): a bare template
                # match false-positives on look-alike rows — Color's sidebar-row crop
                # (light bg + dark text) matched the "Network" TITLE and this fallback
                # returned it UNVERIFIED → click flew to [1123,48]. OCR-read the SMALL
                # crop at the hit and require the target label. NB: this is SMALL-CROP
                # OCR at a KNOWN spot (reliable) — NOT the full-frame detection OCR we
                # retired (that one made garbage boxes). A look-alike falls through to
                # re-perception; icon-only (no real text) trusts the template score.
                _t = _norm_name(getattr(elem, "name", ""))
                if len(_t) < 2:
                    return [int(hit[0]), int(hit[1])]
                _got = self._ocr_text_at(shot, (hit[0], hit[1]), getattr(tmpl, "shape", None))
                if _name_match(_t, _got):
                    return [int(hit[0]), int(hit[1])]
                logger.debug("live-center '%s': template hit @%s but OCR read '%s' — "
                             "look-alike, re-perceiving instead", elem.name,
                             (hit[0], hit[1]), _got[:40])
        # slow re-perception fallback
        try:
            live = self.perception.detect_and_name(shot)
        except Exception as ex:
            logger.debug("live re-perception failed (%s); using stored center", ex)
            return None
        if not live:
            return None
        if overlay_binding is not None:
            if not self._live_overlay_surface_matches(elem):
                self._last_live_rebind_observation = {
                    "status": "surface_missing",
                    "surface_kind": overlay_binding[0],
                    "stored_surface_bbox": list(overlay_binding[1]),
                    "live_surface_kind": getattr(
                        self.perception, "last_surface_kind", ACTIVE_SURFACE_PAGE),
                    "live_surface_bbox": getattr(
                        self.perception, "last_window_xywh", None),
                    "method": "live_perception",
                }
                logger.warning(
                    "live rebind refused '%s': bound %s overlay is no longer "
                    "the active surface",
                    elem.name, overlay_binding[0])
                return None
            live_surface = getattr(self.perception, "last_window_xywh", None)
            live = [candidate for candidate in live
                    if _bbox_sufficiently_inside_surface(
                        candidate.bbox_xywh, live_surface)]
            if not live:
                return None
            elem.surface_kind = _normalize_surface_kind(
                getattr(self.perception, "last_surface_kind", ""),
                is_modal=True)
            elem.surface_bbox_xywh = list(live_surface)
            elem.surface_scrollable = getattr(
                self.perception, "last_surface_scrollable", None)
        best_live = self._best_live_rebind_match(elem, live, shot)
        if (best_live is not None
                and self._is_explicit_noninteractive(best_live)):
            self._last_live_rebind_observation = {
                "status": "noninteractive",
                "fresh": best_live,
                "method": "live_perception",
            }
            logger.info(
                "live rebind reclassified '%s' as noninteractive display",
                elem.name)
            return None
        if (best_live is not None
                and bool(getattr(elem, "stateful", False))
                and bool(getattr(best_live, "stateful", False))
                and best_live.interactive is not False):
            elem.bbox_xywh = list(best_live.bbox_xywh)
            elem.center = [
                int(best_live.center[0]), int(best_live.center[1])]
            elem.el_type = best_live.el_type or elem.el_type
            elem.state_value = best_live.state_value or elem.state_value
            logger.info(
                "stateful live rebind '%s' -> compact %s @%s",
                elem.state_key, elem.el_type, elem.center)
            return list(elem.center)
        # Prefer semantic rebinding by the current-frame name.  This is the
        # critical visible-sidebar path: a stored y can drift by one row after a
        # maximize/layout change even when scroll_steps==0.  Exact normalized
        # names are more reliable than appearance for homogeneous sidebar rows.
        wanted = _norm_name(getattr(elem, "name", ""))
        named = [le for le in live
                 if le.interactive is not False
                 and wanted and _name_match(wanted, _norm_name(le.name))]
        rb = getattr(elem, "region_bbox", None)
        if rb:
            in_region = [le for le in named
                         if rb[0] <= le.center[0] <= rb[2]
                         and rb[1] <= le.center[1] <= rb[3]]
            if in_region:
                named = in_region
        if named:
            # Duplicate labels such as '+' are resolved to the occurrence nearest
            # the stored position; global layout drift is small relative to the
            # spacing between distinct controls.
            best_named = min(
                named,
                key=lambda le: ((le.center[0] - elem.center[0]) ** 2
                                + (le.center[1] - elem.center[1]) ** 2))
            return [int(best_named.center[0]), int(best_named.center[1])]
        matcher = ElementMatcher()
        target_uid, _ = matcher.match_or_add(shot, elem.bbox_xywh)
        # feed live elements through the same matcher; the one whose appearance
        # matches the target (is_new==False against the seeded target) is it.
        best = None
        for le in live:
            if le.interactive is False:
                continue
            _uid, is_new = matcher.match_or_add(shot, le.bbox_xywh)
            if not is_new:
                best = le
                break
        if best is None:
            return None
        return [int(best.center[0]), int(best.center[1])]

    def _retire_live_noninteractive_reclassification(
        self,
        state_id: str,
        elem: VisualElement,
    ) -> bool:
        observation = getattr(self, "_last_live_rebind_observation", None)
        if not isinstance(observation, dict) \
                or observation.get("status") != "noninteractive":
            return False
        fresh = observation.get("fresh")
        if not isinstance(fresh, VisualElement) \
                or not self._is_explicit_noninteractive(fresh):
            return False

        def _same(candidate: VisualElement) -> bool:
            if candidate is elem:
                return True
            left_uid = str(getattr(candidate, "uid", "") or "")
            right_uid = str(getattr(elem, "uid", "") or "")
            if left_uid and right_uid:
                return left_uid == right_uid
            return (
                str(getattr(candidate, "id", "")) == str(getattr(elem, "id", ""))
                and _norm_name(candidate.name) == _norm_name(elem.name)
            )

        for candidate in (
                self._state_data.get(state_id, {}).get("elements", []) or []):
            if not _same(candidate):
                continue
            candidate.interactive = False
            candidate.category = "display"
            candidate.el_type = fresh.el_type or candidate.el_type
            candidate.enabled = fresh.enabled
            candidate.requires_permission = fresh.requires_permission
            candidate.blocked_reason = fresh.blocked_reason
            candidate.stateful = False
            candidate.visited = True
            candidate.abnormal_reason = ""
            candidate.abnormal_detail = ""
        elem.interactive = False
        elem.category = "display"
        elem.visited = True
        self._click_failures.pop((state_id, elem.uid or elem.name), None)

        graph_reclassify = getattr(
            getattr(self, "graph", None),
            "reclassify_element_noninteractive",
            None,
        )
        if callable(graph_reclassify):
            graph_reclassify(
                state_id,
                element_id=str(elem.id),
                element_uid=str(elem.uid or ""),
                element_label=str(elem.name or ""),
            )
            try:
                node = self.graph.graph.nodes[state_id]
                data = self._state_data.get(state_id) or {}
                data["visible_capabilities"] = list(
                    node.get("visible_capabilities") or [])
            except Exception:
                pass

        data = self._state_data.get(state_id) or {}
        writer = getattr(self, "writer", None)
        if writer is not None and hasattr(writer, "update_node_observation"):
            try:
                node = self.graph.graph.nodes[state_id]
                writer.update_node_observation(
                    state_id,
                    elements=[candidate.to_dict() for candidate in (
                        data.get("elements") or [])],
                    page_name=str(data.get("page_name") or ""),
                    page_id=str(data.get("page_id") or ""),
                    variant_id=str(data.get("variant_id") or state_id),
                    variant_signature=node.get("variant_signature"),
                    observed_facts=dict(data.get("observed_facts") or {}),
                    visible_capabilities=list(
                        data.get("visible_capabilities") or []),
                )
                self._persist_online_capabilities(state_id)
            except Exception as exc:
                logger.warning(
                    "noninteractive reclassification sidecar update failed: %s",
                    exc)
        self.review_debug.record_event(
            "live_rebind_noninteractive",
            node=state_id,
            elem=elem.name,
            method=str(observation.get("method") or "live_perception"),
            fresh_name=fresh.name,
            fresh_type=fresh.el_type,
            step=int(getattr(self, "_action_count", 0)),
        )
        self._last_live_rebind_observation = None
        logger.info(
            "retired stale candidate '%s' after current-frame display/noninteractive "
            "reclassification (no click attempted)", elem.name)
        return True

    @staticmethod
    def _is_data_control(elem: VisualElement) -> bool:
        """Controls whose value changes data but does not open a new surface.

        They remain in node artifacts/capability inventory, but exploring every
        checkbox, radio, input, or switch creates a state-product explosion (the
        old Settings graph spent six nodes on a three-tab Search Locations dialog).
        Tabs/buttons/links/menus are deliberately not covered by this gate.
        """
        if elem.is_safe_stateful_surface():
            return False
        typ = " ".join((getattr(elem, "el_type", "") or "").lower().split())
        return typ in {
            "input", "textbox", "text field", "text_field", "checkbox",
            "radio", "radio button", "switch", "toggle", "slider",
            "combobox", "combo box", "select", "dropdown",
        }

    @staticmethod
    def _is_strong_frontier_candidate(elem: VisualElement) -> bool:
        """Whether Explorer ``done`` may not retire this candidate as inventory.

        The rule is schema-based, never label-based: structured safe state axes,
        navigation-category entries, and concrete button/link/menu/tab rows still
        require an execution outcome.  Weak icon/text observations that the VLM
        itself judges non-functional can remain discovered inventory only.
        """
        if elem.is_safe_stateful_surface():
            return True
        category = " ".join(
            (getattr(elem, "category", "") or "").casefold().split())
        element_type = " ".join(
            (getattr(elem, "el_type", "") or "").casefold().split())
        if category in {"navigation", "nav"}:
            return True
        return element_type in {
            "button", "push button", "push-button", "link", "tab",
            "menu", "menu item", "menuitem", "list item", "row",
        }

    @staticmethod
    def _stateful_target_value(elem: VisualElement) -> str:
        return {"off": "on", "on": "off"}.get(
            (getattr(elem, "state_value", "") or "").strip().lower(),
            "unknown",
        )

    @staticmethod
    def _verified_state_value_changed(before: str, after: str) -> bool:
        """True only when both structured values prove a real mutation.

        A different registered page or an effect-verifier guess is not enough:
        mis-grounded toggles can navigate to an adjacent Settings row while the
        controlled value remains unchanged/unknown.  Treating that as an open
        mutation strands the whole traversal in restore mode.
        """
        known = {"off", "on"}
        before = str(before or "").strip().lower()
        after = str(after or "").strip().lower()
        return before in known and after in known and before != after

    @classmethod
    def _stateful_edge_label(cls, elem: VisualElement) -> str:
        key = (getattr(elem, "state_key", "") or getattr(elem, "name", "")
               or "state").strip().replace("_", " ")
        target = cls._stateful_target_value(elem)
        return f"Set {key} {target}" if target != "unknown" else f"Toggle {key}"

    def _state_value_on_state(self, state_id: str, state_key: str) -> str:
        wanted = (state_key or "").strip().lower()
        for candidate in (self._state_data.get(state_id, {}).get("elements", []) or []):
            if ((getattr(candidate, "state_key", "") or "").strip().lower()
                    == wanted):
                return (getattr(candidate, "state_value", "") or "unknown").strip().lower()
        return "unknown"

    @staticmethod
    def _normal_state_facts(value: Any) -> Dict[str, str]:
        if not isinstance(value, dict):
            return {}
        return {
            " ".join(str(key or "").replace("_", " ").casefold().split()):
            " ".join(str(item or "").casefold().split())
            for key, item in value.items()
            if str(key or "").strip()
        }

    def _stateful_landing_equivalent(
        self,
        source_state: str,
        target_state: str,
        *,
        state_key: str,
        before_value: str,
        after_value: str,
    ) -> bool:
        """Prove that a newly registered stateful landing is source-equivalent.

        Equal toggle values alone are insufficient: a stale click can navigate to
        a sibling Settings page while leaving the global value unchanged.  We also
        require the same semantic page, identical structured state facts, and the
        same selected mode set.  Missing evidence fails closed.
        """
        source_state = str(source_state or "")
        target_state = str(target_state or "")
        known = {"off", "on"}
        before = str(before_value or "").strip().casefold()
        after = str(after_value or "").strip().casefold()
        if not source_state or not target_state \
                or before not in known or after not in known or before != after:
            return False
        if source_state == target_state:
            return True

        def _data(state_id: str) -> Dict[str, Any]:
            data = dict(self._state_data.get(state_id) or {})
            topology = getattr(getattr(self, "graph", None), "graph", None)
            try:
                if topology is not None and state_id in topology:
                    data.update(dict(topology.nodes[state_id]))
            except Exception:
                pass
            return data

        source = _data(source_state)
        target = _data(target_state)
        source_page = str(source.get("page_id") or "")
        target_page = str(target.get("page_id") or "")
        if not source_page or source_page != target_page:
            return False
        source_facts = source.get("observed_facts") or {}
        target_facts = target.get("observed_facts") or {}
        source_states = self._normal_state_facts(
            source_facts.get("states") if isinstance(source_facts, dict) else {})
        target_states = self._normal_state_facts(
            target_facts.get("states") if isinstance(target_facts, dict) else {})
        if not source_states or source_states != target_states:
            return False
        wanted = " ".join(
            str(state_key or "").replace("_", " ").casefold().split())
        if not wanted or source_states.get(wanted) != before:
            return False

        def _selected(facts: Any) -> set[str]:
            if not isinstance(facts, dict):
                return set()
            values = facts.get("selected") or facts.get("selected_modes") or []
            return {
                " ".join(str(value or "").casefold().split())
                for value in values if str(value or "").strip()
            }

        source_selected = _selected(source_facts)
        target_selected = _selected(target_facts)
        return bool(source_selected) and source_selected == target_selected

    def _discard_uncommitted_equivalent_state(
        self,
        provisional_state: str,
        canonical_state: str,
        *,
        reason: str,
    ) -> bool:
        """Atomically retire a proven-equivalent, never-committed execution node."""
        provisional_state = str(provisional_state or "")
        canonical_state = str(canonical_state or "")
        graph_remove = getattr(
            getattr(self, "graph", None), "remove_uncommitted_state", None)
        registry_remove = getattr(
            getattr(self, "registry", None), "unregister_state", None)
        if (not provisional_state or provisional_state == canonical_state
                or not callable(graph_remove) or not callable(registry_remove)):
            return False
        if not graph_remove(provisional_state, alias_to=canonical_state):
            return False

        try:
            registry_remove(provisional_state)
        except Exception:
            logger.exception(
                "graph removed provisional state %s but registry cleanup failed",
                provisional_state)
        region_remove = getattr(
            getattr(self, "region_registry", None), "unregister_state", None)
        if callable(region_remove):
            region_remove(provisional_state)
        index_remove = getattr(
            getattr(self, "writer", None), "discard_node_index", None)
        if callable(index_remove):
            index_remove(provisional_state)
        self._state_data.pop(provisional_state, None)
        self._bfs_queue = deque(
            state_id for state_id in self._bfs_queue
            if str(state_id) != provisional_state)
        self._click_failures = {
            key: count for key, count in self._click_failures.items()
            if str(key[0]) != provisional_state
        }
        self._quarantined_edges = {
            edge for edge in self._quarantined_edges
            if provisional_state not in edge
        }
        if hasattr(self, "_edge_dsts"):
            self._edge_dsts = {
                key: value for key, value in self._edge_dsts.items()
                if str(value) != provisional_state
            }
        try:
            self._last_node_count = self.graph.graph.number_of_nodes()
        except Exception:
            pass
        self.review_debug.record_event(
            "discard_equivalent_provisional_state",
            provisional=provisional_state,
            canonical=canonical_state,
            reason=str(reason or "structured equivalence"),
            step=self._action_count,
        )
        logger.info(
            "discarded uncommitted equivalent state %s -> %s (%s)",
            provisional_state, canonical_state, reason)
        return True

    def _stateful_scope_candidates(
        self, state_id: str, candidates: List[VisualElement]
    ) -> List[VisualElement]:
        """Bound one reversible function-set axis and reserve its inverse action."""
        active = getattr(self, "_active_state_mutation", None)
        action_count = int(getattr(self, "_action_count", 0) or 0)
        max_actions = int(getattr(self, "max_actions", 200) or 200)

        if active:
            key = str(active.get("state_key") or "").strip().lower()
            inverse: List[VisualElement] = []
            local: List[VisualElement] = []
            for candidate in candidates:
                if candidate.is_safe_stateful_surface():
                    if ((candidate.state_key or "").strip().lower() == key):
                        inverse.append(candidate)
                    # No independent state axis while another one is active.
                    continue
                if (getattr(candidate, "region", "") or "") in {
                        "nav_sidebar", "tab_bar"}:
                    # Do not leave the mutation branch through shared chrome.
                    continue
                local.append(candidate)

            # The last budgeted GUI action is reserved for restoration.  Routing
            # back to the mutated state uses graph replay but not exploration
            # action budget, so returning [] on a child lets the frontier do that.
            reserve_restore = max_actions > 0 and action_count >= max_actions - 1
            if local and not reserve_restore:
                return sorted(local, key=lambda e: getattr(e, "priority", 1))
            if inverse:
                for candidate in inverse:
                    candidate.priority = -2
                return inverse
            return []

        safe = [candidate for candidate in candidates
                if candidate.is_safe_stateful_surface()]
        if not safe:
            return candidates

        remaining = max_actions - action_count
        per_node = sum(1 for source, _key, _value in
                       getattr(self, "_stateful_probe_sources", set())
                       if source == state_id)
        can_probe = (
            (int(getattr(self, "_stateful_probe_limit", 0)) <= 0
             or int(getattr(self, "_stateful_probe_count", 0))
             < int(getattr(self, "_stateful_probe_limit", 0)))
            and (int(getattr(self, "_stateful_per_node_limit", 0)) <= 0
                 or per_node
                 < int(getattr(self, "_stateful_per_node_limit", 0)))
            and remaining >= 2
        )
        if not can_probe:
            self._stateful_budget_blocked = True
            return [candidate for candidate in candidates
                    if not candidate.is_safe_stateful_surface()]

        # Function-set gates outrank leaving the page: expose the gated functions,
        # explore them, restore, then continue ordinary navigation.
        safe.sort(key=lambda e: (getattr(e, "priority", -1), e.state_key, e.name))
        return safe[:1]

    def _commit_explored(self, state_id: str, elem: VisualElement,
                         is_seed: bool) -> None:
        """Commit coverage only after a click is located, executed and verified."""
        elem.visited = True
        if elem.is_safe_stateful_surface():
            # Coverage is node-state-local.  OFF and ON often share the same crop
            # UID, region, and label; global/share ledgers would erase the inverse.
            self._click_failures.pop((state_id, elem.uid or elem.name), None)
            return
        self._visited_uids.add(elem.uid)
        rid = getattr(elem, "region_id", "") or ""
        if rid and self.region_registry and not is_seed:
            self.region_registry.mark_clicked(rid, elem.name)
        group = (getattr(elem, "group", "") or "").strip()
        if group:
            self._explored_groups.add((state_id, group))
        if not is_seed:
            self.mem.mark_explored(
                state_id, elem.name,
                global_scope=(self._is_chrome_name(elem.name)
                              or self._is_shared_button(elem.name)))
        self._click_failures.pop((state_id, elem.uid or elem.name), None)

    def _record_click_failure(self, state_id: str, elem: VisualElement,
                              reason: str) -> int:
        """Retry once, then persist a terminal local outcome.

        ``visited`` is only a scheduling bit.  A twice-rejected control needs a
        durable abnormal outcome so frontier exhaustion cannot masquerade as
        verified coverage.
        """
        key = (state_id, elem.uid or elem.name)
        count = self._click_failures.get(key, 0) + 1
        self._click_failures[key] = count
        self.review_debug.record_event(
            "click_rejected", node=state_id, elem=elem.name,
            reason=reason, attempt=count)
        if count >= 2:
            if reason in {
                    "below_fold_target_not_confirmed",
                    "visible_target_not_confirmed"}:
                terminal_reason = "target_rebind_failed"
            elif reason == "env_step_failed":
                terminal_reason = "action_execution_failed"
            elif elem.is_safe_stateful_surface():
                terminal_reason = (
                    "stateful_no_effect" if reason == "no_effect"
                    else "stateful_verification_failed"
                )
            else:
                terminal_reason = (
                    reason if reason in {
                        "no_effect", "transitioned_inconsistent", "uncertain"
                    } else "action_verification_failed"
                )
            self._record_abnormal_button(
                state_id,
                elem,
                terminal_reason,
                (f"two attempts were rejected ({reason}); the control is "
                 "retired locally without claiming shared coverage"),
            )
            logger.error("click target '%s' rejected twice (%s) — retiring on "
                         "node %s without shared-ledger coverage",
                         elem.name, reason, state_id[:8])
        else:
            logger.warning("click target '%s' rejected (%s) — will retry once",
                           elem.name, reason)
        return count

    @staticmethod
    def _abnormal_button_key(state_id: str, elem: VisualElement):
        return resume_abnormal_button_key(
            state_id,
            getattr(elem, "name", "") or "",
            getattr(elem, "uid", "") or "",
            getattr(elem, "region_id", "") or "",
            _norm_name,
        )

    def _is_abnormal_button(self, state_id: str, elem: VisualElement) -> bool:
        return self._abnormal_button_key(state_id, elem) in getattr(
            self, "_abnormal_buttons", set())

    @staticmethod
    def _terminal_off_app_outcome(kind: str) -> Optional[str]:
        """Map focus-guard outcomes that permanently retire one candidate.

        A verified external-app launch is a real terminal result of the click,
        just not a successful target-app transition.  Retiring it once prevents
        relaunch/click loops while keeping it out of the target application's
        semantic edges and successful coverage ledgers.
        """
        if kind in {"target_missing", "crash_dialog"}:
            return "app_crash"
        if kind == "external_app":
            return "external_app"
        return None

    def _record_abnormal_button(
        self,
        state_id: str,
        elem: VisualElement,
        reason: str,
        detail: str,
        action: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Retire and persist a terminal button without claiming coverage/edge."""
        reason = str(reason or "unknown")
        detail = str(detail or "")[:240]
        elem.visited = True
        elem.abnormal_reason = reason
        elem.abnormal_detail = detail
        key = self._abnormal_button_key(state_id, elem)
        if not hasattr(self, "_abnormal_buttons"):
            self._abnormal_buttons = set()
        self._abnormal_buttons.add(key)
        graph = getattr(self, "graph", None)
        if graph is not None and hasattr(graph, "record_abnormal_button"):
            graph.record_abnormal_button(
                state_id=state_id,
                element_id=str(getattr(elem, "id", "")),
                element_uid=str(getattr(elem, "uid", "") or ""),
                element_name=str(getattr(elem, "name", "") or ""),
                region=str(getattr(elem, "region", "") or ""),
                region_id=str(getattr(elem, "region_id", "") or ""),
                reason=reason,
                detail=detail,
                action=action,
            )
        logger.error(
            "TERMINAL BUTTON '%s': reason=%s state=%s region_id=%s detail=%s "
            "— skipping this button and continuing",
            elem.name, reason, state_id[:8],
            getattr(elem, "region_id", "") or "(node-local)", detail)
        self.review_debug.record_event(
            "abnormal_button", node=state_id, elem=elem.name,
            reason=reason, detail=detail,
            region_id=getattr(elem, "region_id", "") or "")

    # ── bottom-tab x-targeting ─────────────────────────────────────────────
    # A bottom tab-bar (clock: Alarm/Clock/Timer/Stopwatch; dialer/contacts/
    # messaging: Recents/Contacts/...) is a row of >=2 elements in the bottom
    # band, roughly evenly spaced. YOLO/OCR box centers drift horizontally so a
    # raw-center tap lands on the wrong tab (reviewer #5: clock's Alarm tab
    # missed). We re-derive the tap x from the bar's evenly-divided SEGMENT
    # centers, which are far more stable than per-icon box centers.
    def _run_discovery_seed_setup(
        self,
        *,
        seed_node_id: str,
        seed_observation: Dict[str, Any],
        seed_path: List[Dict[str, Any]],
        seed_hints: List[Any],
        seed_element: VisualElement,
        decision_reason: str,
    ) -> Dict[str, Any]:
        """Resolve one Explorer seed and retain every grounded GUI action."""

        resolver = getattr(self, "discovery_precondition_resolver", None)
        base = {
            "state_id": seed_node_id,
            "observation": seed_observation,
            "path": list(seed_path),
            "hints": list(seed_hints),
            "attempted": False,
            "satisfied": False,
            "halt": False,
        }
        if resolver is None:
            return base

        normalized = _norm_name(getattr(seed_element, "name", "") or "seed")
        slot = re.sub(r"[^0-9a-z_]+", "_", normalized).strip("_")
        requirement = {
            "kind": "resource",
            "fact": f"discovery_resource_exists:{normalized or 'seed'}",
            "description": decision_reason or (
                f"Create the minimum disposable resource needed after "
                f"{seed_element.name}"),
            "resource_slot": f"{slot or 'discovery_resource'}_ref",
        }
        ref = {
            "app_id": self.app_name,
            "capability_id": f"discovery_seed:{seed_node_id}:{normalized}",
            "name": str(seed_element.name or "discovery seed"),
            "node_id": seed_node_id,
            "page_name": str(
                (self._state_data.get(seed_node_id) or {}).get("page_name", "")
                or ""),
        }
        context = {
            "current_app_id": self.app_name,
            "current_node_id": seed_node_id,
            "current_observation": seed_observation,
            "graph": self.graph,
        }
        try:
            if callable(resolver):
                raw = resolver(requirement, ref, context)
            elif callable(getattr(resolver, "resolve", None)):
                raw = resolver.resolve(requirement, ref=ref, context=context)
            else:
                raise TypeError("discovery prerequisite resolver is not callable")
            if not isinstance(raw, dict) and callable(getattr(raw, "to_dict", None)):
                raw = raw.to_dict()
            if not isinstance(raw, dict):
                raise TypeError("discovery prerequisite resolver returned no mapping")
        except Exception as exc:
            logger.error("discovery seed prerequisite failed closed: %s", exc)
            self.review_debug.record_event(
                "discovery_seed_failed", node=seed_node_id,
                elem=seed_element.name, reason=str(exc))
            base.update(attempted=True, error=str(exc))
            return base

        self._discovery_setup_reports.append({
            key: value for key, value in raw.items()
            if key not in {"action_events", "owned_resources"}
        })
        self.graph.graph.graph["discovery_setup_reports"] = list(
            self._discovery_setup_reports)
        events = raw.get("action_events") or []
        if not isinstance(events, list):
            events = []
        action_sequence: List[Dict[str, Any]] = []
        event_indices: List[int] = []
        total_steps = 0
        last_observation = None
        for event in events:
            if not isinstance(event, dict):
                continue
            try:
                steps = max(0, int(event.get(
                    "action_steps", event.get("gui_action_count", 0)) or 0))
            except (TypeError, ValueError):
                steps = 0
            action_spec = event.get("action_spec")
            if not isinstance(action_spec, dict):
                action_spec = {
                    "action": str(action_spec or event.get("action_id") or "")}
            if steps:
                total_steps += steps
                self._action_count += steps
                action_sequence.append(dict(action_spec))
                if hasattr(self.graph, "record_action_event"):
                    event_indices.append(self.graph.record_action_event(
                        source=seed_node_id,
                        action=dict(action_spec),
                        element_label=str(
                            event.get("action_name") or event.get("action_id")
                            or seed_element.name),
                        semantic_description=str(
                            event.get("action_name") or decision_reason
                            or "discovery prerequisite setup"),
                        outcome="prerequisite_setup_step",
                        detail=str(event.get("detail") or ""),
                        committed=False,
                        evidence={
                            "prerequisite_id": str(
                                event.get("prerequisite_id") or ""),
                            "phase": str(event.get("phase") or "setup"),
                            "action_steps": steps,
                            "resolver_outcome": str(event.get("outcome") or ""),
                        },
                    ))
            candidate_obs = event.get("observation_after")
            if isinstance(candidate_obs, dict) and candidate_obs.get("screenshot"):
                last_observation = candidate_obs

        satisfied = raw.get("satisfied") is True or raw.get("ready") is True
        needs_user = raw.get("needs_user") is True \
            or str(raw.get("status") or "").lower() == "needs_user"
        base.update(
            attempted=True,
            satisfied=satisfied,
            halt=needs_user,
            report=self._discovery_setup_reports[-1],
        )
        if needs_user:
            self.graph.stop_reason = "needs_user"
            logger.warning(
                "discovery seed requires user input/login; stopping safely at %s",
                seed_node_id)
        if not satisfied:
            self.review_debug.record_event(
                "discovery_seed_unsatisfied", node=seed_node_id,
                elem=seed_element.name,
                reason=str(raw.get("reason") or raw.get("status") or ""),
                action_steps=total_steps)
            return base

        if last_observation is None:
            try:
                last_observation = self.env._get_obs()
            except Exception as exc:
                logger.error("discovery seed final capture failed: %s", exc)
                return base
        if not isinstance(last_observation, dict) \
                or not last_observation.get("screenshot"):
            logger.error("discovery seed has no trustworthy final screenshot")
            return base

        final_path = list(seed_path) + list(action_sequence)
        final_hints = list(seed_hints) + [None] * len(action_sequence)
        try:
            final_id, _ = self._register(
                last_observation, final_path, final_hints)
        except PerceptionUnavailable as exc:
            logger.error("discovery seed landing perception unavailable: %s", exc)
            return base

        if action_sequence and event_indices:
            sequence_action = {
                "action_type": "SEQUENCE",
                "parameters": {"actions": list(action_sequence)},
            }
            target_page = str((self._state_data.get(final_id) or {}).get(
                "page_name", "") or "")
            self.graph.add_transition(
                src=seed_node_id,
                dst=final_id,
                action=sequence_action,
                element_label=f"prerequisite for {seed_element.name}",
                semantic_description=(
                    decision_reason or "create disposable discovery resource"),
                effect_verdict="prerequisite_setup",
                landing_verified=True,
                target_page_name=target_page,
                event_index=event_indices[-1],
                event_indices=event_indices,
                action_steps=total_steps,
                action_sequence=action_sequence,
                transition_kind="prerequisite_setup",
            )
        base.update(
            state_id=final_id,
            observation=last_observation,
            path=final_path,
            hints=final_hints,
        )
        self.review_debug.record_event(
            "discovery_seed_satisfied", node=seed_node_id,
            dst=final_id, elem=seed_element.name, action_steps=total_steps)
        return base

    def _cleanup_owned_discovery_resources(self, current_id: str) -> None:
        resolver = getattr(self, "discovery_precondition_resolver", None)
        cleanup = getattr(resolver, "cleanup", None)
        if not getattr(self, "_cleanup_discovery_resources_enabled", True) \
                or not callable(cleanup):
            return
        before = list(getattr(resolver, "action_events", ()) or ())
        try:
            raw = cleanup()
            report = raw.to_dict() if callable(getattr(raw, "to_dict", None)) else raw
            if not isinstance(report, dict):
                report = {"status": "failed", "error": "unstructured cleanup result"}
        except Exception as exc:
            report = {"status": "failed", "error": str(exc), "gui_action_count": 0}
        after = list(getattr(resolver, "action_events", ()) or ())
        for event in after[len(before):]:
            if not isinstance(event, dict):
                continue
            action = event.get("action_spec")
            if not isinstance(action, dict):
                action = {"action": str(action or event.get("action_id") or "")}
            self.graph.record_action_event(
                source=current_id,
                action=action,
                element_label=str(
                    event.get("action_name") or event.get("action_id") or "cleanup"),
                semantic_description="cleanup run-owned discovery resource",
                outcome="prerequisite_cleanup",
                detail=str(event.get("detail") or ""),
                committed=False,
                evidence={
                    "phase": "cleanup",
                    "prerequisite_id": str(event.get("prerequisite_id") or ""),
                },
            )
        try:
            self._discovery_cleanup_action_count += max(
                0, int(report.get("gui_action_count", 0) or 0))
        except (TypeError, ValueError):
            pass
        self.graph.graph.graph["discovery_cleanup"] = {
            "status": str(report.get("status") or "unknown"),
            "gui_action_count": self._discovery_cleanup_action_count,
            "error": str(report.get("error") or ""),
        }
        if str(report.get("status") or "").lower() not in {
                "complete", "completed", "already_clean"}:
            logger.error("discovery resource cleanup incomplete: %s", report)

    TABBAR_BAND_FRAC = 0.86      # elements below this y-fraction are tab-bar candidates
    TABBAR_ROW_TOL_FRAC = 0.06   # candidates within this y-spread are one row

    def _tabbar_center(self, elem: "VisualElement", state_id: str,
                       screen_wh: Tuple[int, int]) -> Optional[List[int]]:
        """If ``elem`` sits in a bottom tab-bar row, return the segment-center
        tap point [cx, cy] for its column; else None (caller keeps the raw
        center). General: works for any app whose bottom bar is a horizontal row
        of >=2 evenly-spread items — derives nothing app-specific.

        Region semantics are authoritative here: only an element explicitly
        assigned to ``tab_bar`` may be snapped, and the derived point must remain
        inside that exact tab-bar region.  A merely bottom-aligned sidebar row is
        not a tab and must keep its live-grounded center.
        """
        if (getattr(elem, "region", "") or "") != "tab_bar":
            return None
        rb = getattr(elem, "region_bbox", None)
        if not (isinstance(rb, (list, tuple)) and len(rb) == 4):
            return None
        try:
            rx0, ry0, rx1, ry1 = (float(v) for v in rb)
        except (TypeError, ValueError):
            return None
        if rx1 <= rx0 or ry1 <= ry0:
            return None
        data = self._state_data.get(state_id)
        if not data:
            return None
        w, h = screen_wh
        band_y = self.TABBAR_BAND_FRAC * h
        row_tol = self.TABBAR_ROW_TOL_FRAC * h
        ey = elem.center[1]
        if ey < band_y:
            return None
        elem_rid = (getattr(elem, "region_id", "") or "").strip()

        def _same_tab_surface(other: "VisualElement") -> bool:
            if (getattr(other, "region", "") or "") != "tab_bar":
                return False
            other_rb = getattr(other, "region_bbox", None)
            if not (isinstance(other_rb, (list, tuple))
                    and len(other_rb) == 4):
                return False
            other_rid = (getattr(other, "region_id", "") or "").strip()
            if elem_rid:
                return other_rid == elem_rid
            # When no stable region id exists, the shared segmentation box is
            # the only safe evidence that both controls belong to this bar.
            try:
                return all(abs(float(a) - float(b)) <= 1.0
                           for a, b in zip(other_rb, rb))
            except (TypeError, ValueError):
                return False

        # Collect only peers from the same explicit tab-bar surface.  Do not let
        # nav_sidebar/content controls alter the rank or segment count.
        row = [e for e in data["elements"]
               if _same_tab_surface(e)
               and e.center[1] >= band_y
               and abs(e.center[1] - ey) <= row_tol]
        # need a genuine multi-tab bar; dedup near-identical x to avoid double-boxes
        xs = sorted({round(e.center[0]) for e in row})
        if len(xs) < 2:
            return None
        # Evenly divide this tab-bar region (not the whole screen) into segments;
        # snap elem to the segment matching its left-to-right rank.
        n = len(xs)
        seg_centers = [int(round(rx0 + (rx1 - rx0) * (i + 0.5) / n))
                       for i in range(n)]
        rank = xs.index(round(elem.center[0]))
        cx = seg_centers[rank]
        cy = int(sum(e.center[1] for e in row) / len(row))  # row's mean y, steadier
        if abs(cx - elem.center[0]) > w * 0.18:
            # snap moved the tap too far — distrust the row hypothesis, keep raw.
            return None
        if not (rx0 <= cx <= rx1 and ry0 <= cy <= ry1):
            return None
        return [cx, cy]

    # Max consecutive relaunches before we give up guarding (avoid an infinite
    # relaunch loop if the app simply won't stay up).
    MAX_RELAUNCH_ATTEMPTS = 3

    def _router_identify(self, obs):
        """[M1] router primitive: G1 registry identity of the current frame.

        Grounds the frame FIRST so identity uses the button/text SIGNATURE, not
        bare pHash. The router verifies every hop's landing through here; the
        names-less identify path returns None on pHash sibling ties (settings'
        sparse panels all hash close), so the router could never confirm an
        arrival → replan loop → give up (the unreachable spam). Detect is cheap on
        a pHash-matchable frame (perception's reuse hook returns cached elements).
        """
        try:
            els = None
            shot = obs.get("screenshot") if isinstance(obs, dict) else None
            if shot:
                try:
                    els = self.perception.detect_and_name(shot)
                except Exception:
                    els = None
            return self._frame_state_id(obs, els)
        except Exception:
            return None

    @staticmethod
    def _is_close_control(el) -> bool:
        """A dialog CLOSE control: name is × / Close / 关闭 / Dismiss / Cancel / Done,
        or the element type is a window/close control. Used by the BACK hop to
        dismiss dialogs that ignore Esc."""
        name = (getattr(el, "name", "") or "").strip().lower()
        et = (getattr(el, "el_type", "") or "").strip().lower()
        if et in ("close",):
            return True
        return any(w in name for w in (
            "close", "×", "✕", "关闭", "dismiss", "cancel", "取消", "done", "完成"))

    def _router_back(self, obs):
        """[M1] router primitive: __BACK__ hop — dismiss the current dialog/overlay.
        PREFER clicking the dialog's CLOSE control (× / Close / 关闭 / Cancel / Done),
        which reliably dismisses GNOME dialogs that ignore Esc (e.g. the Backups
        app-notification dialog). With modal-focus on, grounding sees only the
        dialog's own elements, so the close control is right there. Falls back to
        the Esc/BACK key when no close control is found."""
        shot = obs.get("screenshot") if obs else None
        if shot:
            try:
                els = self.perception.detect_and_name(shot)
                # [2026-07-07 用户] PREFER the grounder-flagged back control (top-left
                # ‹/Back/返回, or a dialog's OWN close) — a VLM semantic label, not a
                # position/name guess; it excludes the window-close × that quits the
                # app (that is category=dangerous, back=false). Fall back to the old
                # close-control heuristic, then Esc.
                close = next((e for e in els if getattr(e, "back", False)), None) \
                    or next((e for e in els if self._is_close_control(e)), None)
                if close is not None:
                    cx, cy = close.center
                    obs2 = self.env.step(
                        {"action_type": "CLICK",
                         "parameters": {"x": cx, "y": cy, "button": "left"}},
                        pause=DEFAULT_PAUSE)
                    if self._settle_enabled:
                        obs2 = self._settle(obs2)
                    obs2, _r, _on = self._ensure_on_app(obs2)
                    return obs2
            except Exception:
                pass
        key = "back" if getattr(self, "_is_touch", True) else "esc"
        try:
            obs2 = self.env.step(
                {"action_type": "PRESS", "parameters": {"key": key}},
                pause=DEFAULT_PAUSE)
            obs2, _r, _on = self._ensure_on_app(obs2)
            return obs2
        except Exception:
            return obs

    def _router_hard_reset_root(self):
        """[M1] router primitive (last resort): relaunch to app root, register it,
        return (root_id, obs). root_id None on unrecoverable off-app."""
        try:
            obs = self.relaunch_fn() if self.relaunch_fn else None
            if obs is None:
                return None, None
            obs, _r, on_app = self._ensure_on_app(obs)
            if not on_app:
                return None, obs
            root_id, _ = self._register(obs, [])
            return root_id, obs
        except Exception as e:
            logger.warning("[M1] router hard-reset-root failed: %s", e)
            return None, None

    def _router_click_button(self, name, region, obs):
        """[M1] router primitive: resolve a button by NAME on the current page and
        click it (region-scoped hop, §11 Q6). Perceives the live frame, matches the
        element by normalized name, clicks its center. Returns post-click obs
        (on-app) or None if the button isn't on this page / the click left the app."""
        from .visual_router import _norm as _rnorm
        shot = obs.get("screenshot") if obs else None
        if not shot:
            return None
        try:
            els = self.perception.detect_and_name(shot)
        except Exception:
            return None
        want = _rnorm(name)
        target = next((e for e in els
                       if _rnorm(getattr(e, "name", "")) == want), None)
        if target is None:
            return None
        cx, cy = target.center
        try:
            obs2 = self.env.step(
                {"action_type": "CLICK",
                 "parameters": {"x": cx, "y": cy, "button": "left"}},
                pause=DEFAULT_PAUSE)
            if self._settle_enabled:
                obs2 = self._settle(obs2)
            obs2, _r, on_app = self._ensure_on_app(obs2)
            return obs2 if on_app else None
        except Exception:
            return None

    def _refresh_window_crop(self) -> None:
        """[A: real-window crop] Desktop: point perception's grounding-crop at the
        REAL app window (wmctrl rect) so the GNOME Dock (left) + top bar (time /
        Activities) are dropped instead of clicked — clicking them opens other apps
        and leaves the target, the dominant off-app/relaunch source (28 resets in a
        run, 2026-07-03). No-op on mobile (touch): keep the VLM window bbox."""
        if getattr(self, "_is_touch", True):
            return
        try:
            bbox = _get_app_window_bbox(self.env, self.app_name)
            # A click can tile/resize the window to a half-screen (w~1032 vs the
            # ~1850 full work-area) — then Dock/wallpaper re-enter the frame and
            # app-focus/grounding degrade. If it shrank, re-maximize (a11y-free
            # surface) and re-read the rect (2026-07-03: 4 half-screen frames).
            if bbox and bbox[2] < 1400:
                logger.info("[A] window shrank to w=%d — re-maximizing", bbox[2])
                _surface_app_window(self.env, self.app_name)
                bbox = _get_app_window_bbox(self.env, self.app_name) or bbox
            self.perception.window_px_override = bbox
        except Exception as exc:
            logger.debug("window-crop refresh failed: %s", exc)

    def _ensure_on_app(
        self, obs: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool, bool]:
        """Guarantee ``obs`` is a screen INSIDE the target app.

        If the focus guard reports we left the app (launcher/home, recents,
        power menu, crash dialog, a different app), relaunch the target app and
        re-observe — up to ``MAX_RELAUNCH_ATTEMPTS`` times — so off-app screens
        are never handed to ``_register`` (and thus never become nodes).

        Returns ``(obs, relaunched, on_app)``:
          * ``relaunched`` — True iff at least one relaunch happened, in which
            case the obs is the app ROOT (callers should treat its path as
            empty, not the click that led off-app).
          * ``on_app`` — True iff the FINAL obs is judged inside the target app.
            This is the critical signal: when relaunch cannot recover (app
            crashed for good, app not installed, unrecoverable off-app state)
            we exhaust attempts and return ``on_app=False`` so callers can
            REFUSE to register the off-app screen (fail-CLOSED, no junk node)
            and abort the run instead of looping forever.

        On guard-disabled / no relaunch_fn the obs is returned unchanged with
        ``on_app=True`` (we can't tell / can't recover, so don't block).
        """
        self._last_off_app_kind = ""
        self._last_off_app_reason = ""
        if self.focus_guard is None or self.relaunch_fn is None:
            return obs, False, True
        shot = obs.get("screenshot")
        if not shot:
            # No screenshot to judge — treat as off-app so we don't register a
            # blank/garbage node, but we have nothing to relaunch from here.
            self._last_off_app_kind = "target_missing"
            self._last_off_app_reason = "observation has no screenshot"
            return obs, False, False
        on_app = self.focus_guard.on_app(shot)
        if not on_app:
            self._last_off_app_kind = getattr(
                self.focus_guard, "last_kind", "unknown") or "unknown"
            self._last_off_app_reason = getattr(
                self.focus_guard, "last_reason", "") or ""
        # [agent transcript] record the看家工 verdict (in/out of app) per check.
        self.review_debug.record_agent(
            "app_focus", step=self._action_count,
            verdict=("on_app" if on_app else "off_app"),
            reason=getattr(self.focus_guard, "last_reason", ""))
        # [transient-frame grace] A single off-app verdict right after a click is
        # often a page-transition / load frame (the window is momentarily repainting
        # so the shot is a bare desktop) — NOT a real leave. Settle one more frame
        # and re-judge before anything drastic; only a persistent off-app proceeds
        # to dismiss/relaunch. Kills the "clicked Sound -> desktop frame -> relaunch,
        # losing the page" flake (2026-07-03, settings).
        if not on_app:
            try:
                settled = self._settle(obs) if self._settle_enabled else obs
                s2 = settled.get("screenshot") if settled else None
                if s2:
                    settled_on_app = self.focus_guard.on_app(s2)
                    if settled_on_app:
                        on_app = True
                        obs = settled
                        shot = s2
                    else:
                        self._last_off_app_kind = getattr(
                            self.focus_guard, "last_kind", "unknown") or "unknown"
                        self._last_off_app_reason = getattr(
                            self.focus_guard, "last_reason", "") or ""
            except Exception:
                pass
        # Cheap dismiss first: an OS permission dialog or a GMS/Google sign-in
        # overlay popped ON TOP of the target app is usually closed by a single
        # BACK, leaving us right where we were — far cheaper than a kill+relaunch
        # that throws away our position. Try BACK once and re-judge; only fall
        # back to relaunch if that didn't return us on-app. (reviewer #3)
        if not on_app:
            try:
                # 'back' is Android-only; desktop has no 'back' key (pyautogui raises)
                # — use Escape there to dismiss the topmost overlay/dialog.
                _dismiss_key = "back" if getattr(self, "_is_touch", True) else "esc"
                obs = self.env.step(
                    {"action_type": "PRESS", "parameters": {"key": _dismiss_key}},
                    pause=DEFAULT_PAUSE)
                shot = obs.get("screenshot")
                if shot and self.focus_guard.on_app(shot):
                    logger.info("focus guard: BACK dismissed an off-app overlay "
                                "(OS/GMS dialog) — stayed in '%s'", self.app_name)
                    on_app = True
                elif shot:
                    self._last_off_app_kind = getattr(
                        self.focus_guard, "last_kind", "unknown") or "unknown"
                    self._last_off_app_reason = getattr(
                        self.focus_guard, "last_reason", "") or ""
            except Exception as e:
                logger.debug("focus guard: BACK-dismiss failed (%s)", e)
        attempts = 0
        relaunched = False
        while attempts < self.MAX_RELAUNCH_ATTEMPTS and not on_app:
            attempts += 1
            self._relaunch_attempts += 1
            logger.warning("focus guard: off-app detected, relaunching '%s' "
                           "(attempt %d)", self.app_name, attempts)
            try:
                obs = self.relaunch_fn()
            except Exception as e:
                logger.warning("focus guard: relaunch failed: %s", e)
                return obs, relaunched, False
            relaunched = True
            shot = obs.get("screenshot")
            if not shot:
                return obs, relaunched, False
            on_app = self.focus_guard.on_app(shot)
        if not on_app:
            logger.warning("focus guard: still OFF-APP after %d relaunch attempts "
                           "for '%s' — refusing to register off-app screen",
                           attempts, self.app_name)
        return obs, relaunched, on_app

    # chrome / status-bar names that carry no page-specific function (so they are
    # left OUT of a node's function descriptor — every page has them).
    _DESCRIPTOR_CHROME = ("back", "返回", "close", "关闭", "more options", "cancel",
                          "dismiss", "navigate up", "go back", "上一步")

    def _node_descriptor(self, state_id: str) -> Optional[Dict[str, Any]]:
        """Title + page-specific function names for an already-registered node,
        used as TEXT context for the identity judge so it weighs FUNCTION over
        pixel appearance. None when the node has no stored elements (e.g. a
        relaunch-reconnect root) -> the judge falls back to image-only."""
        data = self._state_data.get(state_id)
        if not data:
            return None
        seen: set = set()
        funcs: List[str] = []
        title_cands: List[Tuple[int, str]] = []
        for e in (data.get("elements") or []):
            nm = " ".join(str(getattr(e, "name", "") or "").split())
            low = nm.lower()
            if low.endswith(" icon"):
                nm, low = nm[:-5].strip(), low[:-5].strip()
            if not low or low in self._DESCRIPTOR_CHROME:
                continue
            # drop status-bar clock/battery noise (e.g. '2:13', '100%', '4.15')
            if low.replace(":", "").replace(".", "").replace("%", "").isdigit():
                continue
            if low not in seen:
                seen.add(low)
                funcs.append(nm)
            c = getattr(e, "center", None) or [0, 0]
            cy = c[1] if len(c) > 1 else 0
            if 80 < cy < 480:
                title_cands.append((cy, nm))
        if not funcs:
            return None
        title = min(title_cands)[1] if title_cands else funcs[0]
        return {"title": title, "functions": funcs[:24]}

    def _arrival_region_set(self, obs, elements, *,
                            force_region_refresh: bool = False):
        """[2026-07-07 用户] 页面的【区块集合身份】{"role:rid"} —— 用 VLM 区块分割
        (_segment_regions,同帧缓存复用、不额外调 VLM) 把元素按【真实 bbox】归到各区块,
        每个区块用其按钮名集合登记到 RegionRegistry 拿稳定 rid。**取代此前的几何 x-split
        (0.45 一刀切)**:几何切假设“侧栏永远在左 45%”,宽窗口/无侧栏/其他布局全错、还把
        content 框进空白+边界元素随坐标横跳,是同页分裂的根因。改用 VLM 真实边界后, 归属
        稳定。touch/无元素/seg 失败 -> 空集(register 回退 legacy pHash)。revert: `return set()`."""
        self._last_regions_desc = []
        try:
            # 身份看【全量元素】(含 display 标题等非交互项,最稳定);过滤后的候选只用于探索。
            _perc = getattr(self, "perception", None)
            all_els = (getattr(_perc, "last_all_elements", None) if _perc else None) or elements
            if getattr(self, "_is_touch", True) or not all_els:
                return set()
            shot = obs.get("screenshot") if obs else None
            if not shot:
                regions_px = []
            elif force_region_refresh:
                regions_px = self._segment_regions_cached(
                    shot, force_refresh=True)
            else:
                # Preserve compatibility with small test doubles/overrides that
                # still expose the historical one-argument method.
                regions_px = self._segment_regions_cached(shot)
            regions_px = self._stabilize_region_observations(regions_px, all_els)
            if not regions_px:
                return set()                     # 无 VLM 区块 -> 回退 legacy
            amap = assign_elements_to_regions(all_els, regions_px)   # {region_idx: [els]}
            rset = set()
            dbg = {}                             # role -> (name, count, first3)
            desc = []                            # [2026-07-08 用户] 供合并质检看的区块描述
            for i, rpx in enumerate(regions_px):
                role = rpx.get("role", "other")
                names = [(e.name or "").strip() for e in amap.get(i, []) if (e.name or "").strip()]
                # 质检要看到【所有】非 chrome 区块(含被 <2 门槛丢弃的稀疏 content)——
                # 恰恰是稀疏 content 被丢导致的分裂,要让质检员有机会指出。
                if role not in _IDENTITY_CHROME_ROLES:
                    desc.append({"role": role, "note": rpx.get("note", ""), "names": names})
                if role in _IDENTITY_CHROME_ROLES:
                    continue                     # window chrome: 每页都一样, 不进身份(防抖动分裂)
                if len(names) < 2:               # RegionRegistry min_names gate
                    continue
                rid, _ = self.region_registry.register(
                    role, names, bbox=rpx.get("bbox"),
                    container_bbox=getattr(self.perception, "last_window_xywh", None))
                if not rid:
                    continue
                rset.add(f"{role}:{rid}")
                # Any selected NAVIGATION member changes the available functional
                # surface, even when it lives inside a content list rather than a
                # formal tab bar (Applications: Accerciser vs Calendar).  Data
                # selections such as wallpaper thumbnails are not navigation and
                # therefore remain node-local values.
                for e in amap.get(i, []):
                    if (getattr(e, "selected", False)
                            and (getattr(e, "category", "") or "").lower()
                            == "navigation"):
                        selected_name = _norm_name(e.name)
                        if selected_name:
                            rset.add(f"selected:{role}:{selected_name}")
                # Structurally-similar sibling tabs (notably IPv4 vs IPv6) can
                # share the exact same region ids and form controls.  The active
                # tab is therefore part of page identity.  Missing selection is a
                # one-token ambiguity; switching selection replaces one token
                # (symmetric diff=2) and is a definite distinct state.
                if role == "tab_bar":
                    for e in amap.get(i, []):
                        if getattr(e, "selected", False):
                            selected_name = _norm_name(e.name)
                            if selected_name:
                                rset.add(f"tab_selected:{selected_name}")
                self.region_registry.set_name(rid, rpx.get("note", ""))
                dbg[role] = (self.region_registry.name_of(rid), len(names), names[:3])
            self._last_regions_desc = desc       # 合并质检用(review_with_regions)
            # 监视窗口 [所在]: 显示 nav_sidebar / content 的名字 + 成员(前3+总数)
            _nn, _ncnt, _nf = dbg.get("nav_sidebar", ("", 0, []))
            _cn, _ccnt, _cf = dbg.get("content", ("", 0, []))
            # [2026-07-08 用户] 监视窗口 [所在] 改显【整页概括名】(grounder 的 last_page_name,
            # 简洁如「打印机」),而非 segVLM 的区块描述句;区块分解降级为括号内极简计数
            # (侧栏N项/内容M项),仍保留可观测性但不再刷屏。模态无区块时也能显示页面名。
            _pg = (getattr(self.perception, "last_page_name", "") or "").strip()
            logger.info("[region-id] arrival page=「%s」 rset=%s | 侧栏[%s](%d)=%s | 内容[%s](%d)=%s (segVLM)",
                        _pg, sorted(rset), _nn, _ncnt, _nf, _cn, _ccnt, _cf)
            return rset
        except Exception as e:
            logger.warning("[region-id] arrival region-set FAILED (%s) -> legacy pHash "
                           "identity (this can cause a pHash false-match)", e)
            return set()

    @staticmethod
    def _review_subject_signature(elements, som=None) -> Tuple[Any, ...]:
        """Immutable identity of the exact annotation batch a review judged."""
        import hashlib
        try:
            som_digest = (hashlib.md5(som.tobytes()).hexdigest()
                          if som is not None else "")
        except Exception:
            som_digest = ""
        element_sig = tuple(
            (int(getattr(e, "id", -1)), str(getattr(e, "name", "") or ""),
             tuple(int(v) for v in (getattr(e, "bbox_xywh", None) or [])))
            for e in (elements or []))
        return som_digest, element_sig

    def _perception_meta_snapshot(self) -> Dict[str, Any]:
        """Capture mutable perception metadata paired with one grounding."""
        fields = (
            "last_window_xywh", "last_is_modal", "last_is_system_dialog",
            "last_surface_kind", "last_surface_scrollable",
            "last_is_interruption", "last_page_name", "last_all_elements",
            "last_node_local_functions", "last_som_image",
            "last_grounding_response",
        )
        return {
            name: copy.deepcopy(getattr(self.perception, name, None))
            for name in fields
        }

    def _restore_perception_meta(self, snapshot: Dict[str, Any]) -> None:
        for name, value in (snapshot or {}).items():
            setattr(self.perception, name, copy.deepcopy(value))

    def _heal_grounding_via_review(self, shot, elements, som,
                                   initial_review=None):
        """[2026-07-07 用户A] Active SELF-HEAL using the AnnotationReviewer (was
        log-only). If the reviewer flags WRONG boxes — Qwen occasionally mislocates
        controls, esp. on MODAL dialogs (observed fc13: IPv4/IPv6/Security tabs boxed
        in empty space right of the tabs -> clicks miss -> dead clicks) — RE-GROUND the
        frame and keep whichever grounding the reviewer likes better (fewer wrong).
        Gated to MODAL frames: a scrolled multi-frame aggregate cannot be re-derived by
        one re-ground without losing below-fold rows (that heal is a follow-up).
        Bounded (<=2 re-grounds), best-effort, never raises. revert: `return elements, som`."""
        original_meta = self._perception_meta_snapshot()
        try:
            if not getattr(self.perception, "last_is_modal", False):
                return elements, som, initial_review
            best_el, best_som = elements, som
            best_meta = self._perception_meta_snapshot()
            first_review = (initial_review if isinstance(initial_review, dict)
                            else self.reviewer.review(best_som, best_el))
            if isinstance(initial_review, dict):
                logger.info("review self-heal: reused merged-QA verdict for the "
                            "same annotation batch")
            best_n = len(first_review.get("wrong") or [])
            best_review = first_review
            prev_n, attempts = best_n, 0
            while best_n > 0 and attempts < 2:
                attempts += 1
                try:
                    re_el = self.perception.detect_and_name(
                        shot, force_refresh=True)
                except TypeError:
                    # Backward-compatible fake perceptions in offline tests.
                    re_el = self.perception.detect_and_name(shot)
                re_som = self.perception.last_som_image
                re_meta = self._perception_meta_snapshot()
                re_review = self.reviewer.review(re_som, re_el)
                re_n = len(re_review.get("wrong") or [])
                if re_el and re_n < best_n:
                    best_el, best_som, best_n = re_el, re_som, re_n
                    best_meta = re_meta
                    best_review = re_review
            if best_n < prev_n:
                logger.info("review self-heal (modal): wrong boxes %d -> %d via "
                            "re-ground (%d attempt(s))", prev_n, best_n, attempts)
            # Keep the metadata and elements from the SAME winning grounding.
            # Previously a rejected final re-ground leaked its page/window/modal
            # metadata into the node even when an earlier element set won.
            self._restore_perception_meta(best_meta)
            self.perception.last_som_image = best_som
            # Forced candidates are tentative until review chooses a winner.
            # Promote only the winning raw response to the exact-frame cache;
            # otherwise a rejected final attempt would poison later revisits.
            _winning_response = best_meta.get("last_grounding_response")
            _cache = getattr(self.perception, "cache", None)
            if _winning_response and _cache is not None:
                _cache.put_grounding(shot, _winning_response)
            return best_el, best_som, best_review
        except Exception as e:
            logger.debug("review self-heal failed (%s); keeping original grounding", e)
            self._restore_perception_meta(original_meta)
            return elements, som, initial_review

    def _judge_same_page(self, cand_sid: str, cand_path: str, cur_bytes: bytes) -> bool:
        """[2026-07-08 用户 根因C] 页身份 VLM judge, register 与 identify 共用。
        判断当前帧 cur_bytes 与候选节点 cand_sid(存图 cand_path)是否【同一功能页】,
        尽管数据/滚动位置有差异。把候选节点的功能描述(标题+功能集)作为 TEXT 上下文,
        让 judge 以【功能】而非像素定夺 —— 修 look-alike 兄弟(像素近/功能远, 别误合)
        与滚动/数据分裂(功能近/像素远, 该合)。cand_path 读不到 -> False(不冒险合并)。"""
        try:
            with open(cand_path, "rb") as f:
                cand_bytes = f.read()
        except OSError:
            return False
        _same = self.page_judge.same_page(
            cand_bytes, cur_bytes, cand_meta=self._node_descriptor(cand_sid))
        # [agent transcript] 记录 judge 的判定+理由(为何把本帧并入 cand_sid 或判不同),
        # 便于事后看 tab 切换是否被错误合并 / 正确保留。
        self.review_debug.record_agent(
            "page_identity", node=str(cand_sid), step=self._action_count,
            verdict=("same" if _same else "different"),
            reason=getattr(self.page_judge, "last_reason", ""))
        return _same

    def _register(self, obs: Dict[str, Any], path: List[Dict[str, Any]],
                  replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
                  ) -> Tuple[str, bool]:
        """Register the current screenshot as a state; persist artifacts if new.

        ``replay_hints`` (priority-3) is a list parallel to ``path``: for each
        CLICK action a ``{"template", "post_shot", "scroll_steps"}`` dict (None
        for SCROLL/PRESS) so a later closed-loop hard-reset replay can relocate
        each step and same-page-gate it. Stored alongside the path.
        """
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        shot = obs["screenshot"]
        # Use a throwaway temp file for the SSIM comparison so we don't litter
        # the screenshots dir before the stable state_id is known.
        tmp_path = self._screenshot_to_tmp(shot)

        # [2026-07-08 用户 根因C] 页身份 VLM judge 提成方法 _judge_same_page,register 与
        # identify(back 落点核对)复用同一个 —— identify 从前不带 judge, ±1 区块抖动直接
        # None -> 误判迷路 hard-reset。现在两边对称。
        _judge = self._judge_same_page

        # Ground the arrival frame for BUTTON-SET identity: a mid-scroll revisit
        # hashes differently from the registered top frame, but its buttons are a
        # subset of the page's full set, so register() can re-identify it (no new
        # node). Cheap on a pHash-matchable frame (perception reuse-hook returns
        # cached elements for free); only a genuinely-unseen frame pays a VLM call.
        arrival_els = None
        arrival_names = None
        if getattr(self.perception, "use_vlm_grounding", False):
            try:
                arrival_els = self.perception.detect_and_name(shot)
                arrival_names = signature_names(arrival_els)  # §1+§7 group-folded
            except Exception as e:
                logger.debug("arrival grounding for button-id failed (%s)", e)
        if not arrival_els:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            self.review_debug.record_event(
                "perception_unavailable", step=self._action_count,
                path_length=len(path), screenshot_bytes=len(shot or b""))
            raise PerceptionUnavailable(
                "live frame produced no trustworthy visual elements")
        # [2026-07-07 用户] REGION-SET IDENTITY: compute the arrival frame's region
        # structure (geometric, no VLM) and hand it to register() as the SOLE merge
        # discriminator — pHash no longer merges pHash-near/content-different siblings
        # (Privacy vs Bluetooth). Empty (touch/modal/sparse) -> legacy pHash path.
        _arrival_rset = self._arrival_region_set(obs, arrival_els)
        # [2026-07-08 用户] 合并质检 —— 区块检测 + 按钮检测【一次调用】,跑在区块分割后、
        # register(命名/身份 mint)之前。目的:让质检员在身份定死前指出"右侧 content 面板
        # 明明有却没被切出来"(稀疏面板被 <2 门槛丢 / segVLM 抖动漏切)——这是同页分裂→
        # hard-reset 的根因 B。区块有漏 -> 重分割一次、重算 rset(用修好的集定身份);框问题
        # 记入 transcript(取代命名后那次 log-only reviewer.review)。默认开, 置 GUIWALK_MERGED_QA=0
        # 回退旧行为。revert: 删本 if 块 + 恢复命名后的 reviewer.review。
        _merged_rev = None
        _merged_subject = None
        if (os.environ.get("GUIWALK_MERGED_QA", "1") != "0"
                and arrival_els
                and getattr(self.perception, "last_som_image", None) is not None):
            try:
                _merged_rev = self.reviewer.review_with_regions(
                    self.perception.last_som_image, arrival_els,
                    getattr(self, "_last_regions_desc", []))
                _merged_subject = self._review_subject_signature(
                    arrival_els, self.perception.last_som_image)
                _rmiss = _merged_rev.get("region_missing") or []
                if _rmiss:
                    # 漏了区块(多为 content)-> 强制重分割一次(清同帧缓存), 重算 rset。
                    logger.info("[merged-qa] 漏区块 %s -> 重分割重算 rset",
                                [m.get("role") for m in _rmiss])
                    self._seg_cache_key = None
                    _rset2 = self._arrival_region_set(
                        obs, arrival_els, force_region_refresh=True)
                    if _rset2 != _arrival_rset:
                        logger.info("[merged-qa] rset 修复: %s -> %s",
                                    sorted(_arrival_rset), sorted(_rset2))
                        _arrival_rset = _rset2
            except Exception as _qe:
                logger.debug("merged QA failed (%s); 跳过", _qe)
        # [2026-07-07 用户 问题1] remember THIS frame's true region-set so the main
        # loop's on-page self-check (_reconcile_position) can compare it against
        # current_id's stored identity for FREE — no extra grounding.
        self._last_arrival_rset = _arrival_rset
        self._last_arrival_names = list(arrival_names or [])
        self._last_arrival_page_name = (
            getattr(self.perception, "last_page_name", "") or "").strip()
        try:
            state_id, is_new = self.registry.register(
                shot, tmp_path, judge=_judge, button_names=arrival_names,
                region_set=_arrival_rset,
                page_name=self._last_arrival_page_name)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        # [2026-07-07 用户 取证] on a MERGE (identity matched an EXISTING node), save the
        # EXACT frame register grounded + log its rset — so a false-match (a clean
        # Privacy frame identified as a main page) is caught RED-HANDED with the image.
        if not is_new:
            try:
                _md = os.path.join(os.path.dirname(self.graph_save_path), "_merge_shots")
                os.makedirs(_md, exist_ok=True)
                self._merge_seq = getattr(self, "_merge_seq", 0) + 1
                _mfn = os.path.join(_md, f"merge{self._merge_seq:03d}_{state_id[:8]}.png")
                with open(_mfn, "wb") as _mf:
                    _mf.write(shot)
                logger.info("[merge-shot] %s matched=%s rset=%s",
                            os.path.basename(_mfn), state_id[:8], sorted(_arrival_rset))
            except Exception as _me:
                logger.debug("merge-shot save failed: %s", _me)
        real_path = self.writer.save_screenshot(state_id, shot)
        # Re-point the registry at the stable on-disk path for future SSIM checks.
        self.registry._states[state_id] = (
            self.registry._states[state_id][0], real_path
        )

        fingerprint = StateGraph.compute_visual_fingerprint(shot)
        # Per-registration accumulator. Scroll helpers refill it from every
        # grounded viewport; resetting here prevents a non-scrollable next node
        # from inheriting the previous node's local-only functions.
        self._scroll_node_local_functions = []
        if is_new:
            # node_image: bytes saved as the node's canonical screenshot (top frame
            # by default; the full-page COMPOSITE when stitching succeeds).
            node_image = shot
            stitched = None
            if self._stitch_node_image and self._scroll_aggregate_enabled:
                # STITCH PATH. Capture the scroll frames WITHOUT per-viewport naming
                # (seed the aggregate with YOLO-only top boxes — the page is named
                # once on the composite), then build the full-page node from them.
                seed = self._detect_boxes_only(shot)
                self._scroll_aggregate(
                    obs, seed, state_id=state_id)  # fills frame/offset buffers
                stitched = self._build_stitched_node(shot)
            if stitched is not None:
                elements, node_image, som_for_writer = stitched
                node_local = list(self.perception.last_node_local_functions)
            else:
                # PER-VIEWPORT PATH (flag off, or stitch fell back). Identical to the
                # prior behaviour: name the top viewport, then scroll-aggregate the
                # below-the-fold rows with per-viewport naming. Reuse the arrival
                # grounding (already computed for button-id) to avoid a 2nd call.
                elements = (arrival_els if arrival_els is not None
                            else self.perception.detect_and_name(shot))
                node_local = list(self.perception.last_node_local_functions)
                # In-node scroll-aggregate: reveal below-the-fold clickable rows so
                # long-list pages (settings/clock/contacts) are explored in full,
                # not just their top viewport. Off for desktop / non-scrollable pages.
                if self._region_dedup and not getattr(self, "_is_touch", True):
                    # [REGION-SCROLL CHANGE 8] region-aware: segment regions, register
                    # each in the shared RegionRegistry, scroll only NEW scrollable
                    # regions, and mark shared (already-seen) regions' elements
                    # visited so they are not re-explored. revert: delete this branch.
                    elements = self._regional_scroll_dedup(obs, elements, state_id)
                    # [REGION-SCROLL CHANGE 14] persist each scrollable region's
                    # stitched composite as a node artifact (full region, not just top
                    # viewport) for downstream capability synth / instruction viewing.
                    for _role, _png in getattr(self, "_region_composites", {}).items():
                        try:
                            self.writer.save_region_composite(state_id, _role, _png)
                        except Exception as _e:
                            logger.debug("save_region_composite(%s) failed: %s", _role, _e)
                elif self._scroll_aggregate_enabled:
                    elements = self._scroll_aggregate(
                        obs, elements, state_id=state_id)
                som_for_writer = self.perception.last_som_image
            # [2026-07-07 用户A] reviewer SELF-HEAL before committing: re-ground modal
            # frames whose boxes the reviewer flags wrong (Qwen mislocation) so bad
            # coords never reach set_buttons / graph / the click path. revert: delete.
            _pre_heal_elements = elements
            _initial_review = (
                _merged_rev
                if (_merged_rev is not None
                    and _merged_subject == self._review_subject_signature(
                        elements, som_for_writer))
                else None)
            elements, som_for_writer, _heal_review = self._heal_grounding_via_review(
                shot, elements, som_for_writer,
                initial_review=_initial_review)
            if self._region_dedup and elements is not _pre_heal_elements:
                elements = self._retag_healed_regions(shot, elements, state_id)
            # Re-number so every element in THIS node carries a unique, contiguous
            # id. detect_and_name numbers each frame 0..N independently, so the
            # scroll-aggregate above CONCATENATES several 0..N runs -> duplicate
            # ids within one node (contacts home had ids 2/5/11 twice). Those
            # collisions corrupt any id->element map (the ExplorerAgent's, the
            # graph edge's element_id) and were the source of the mis-clicks. One
            # node, one id space — assigned once the full element set is known.
            self._renumber_unique(elements)
            # Record this node's full button universe — doubles as the coverage
            # ledger (every meaningful button to be clicked) AND the button-set
            # identity index (so a future mid-scroll viewport re-identifies here).
            self.registry.set_buttons(state_id, elements)
            # Assign visual uids from the TOP frame for the PER-VIEWPORT path (the
            # registered, identity frame). The STITCH path already assigned uids from
            # the composite (where each element's true appearance lives) inside
            # _build_stitched_node — re-hashing here on the top frame would corrupt
            # below-the-fold uids (their viewport-y shows different content on the
            # top frame), so it is skipped there.
            if stitched is None:
                assign_element_uids(shot, elements)
            # Ensure every element carries a relocation template (the non-scroll /
            # desktop path skips _scroll_aggregate, and a few crops may have been
            # rejected as unreliable -> leave None -> VLM fallback). In the stitch
            # path the template was already cropped from the right scroll frame.
            for e in elements:
                if getattr(e, "_template", None) is None:
                    e._template = _reloc.save_template(shot, e.bbox_xywh)
            node_local = self._collected_node_local_functions(node_local)
            _page_name = (getattr(self.perception, "last_page_name", "") or "").strip()
            page_id, variant_id = self.registry.record_page_variant(
                state_id,
                _page_name,
                elements=elements,
                namespace=self.app_name,
            )
            observed_facts = self.registry.variant_facts_of(state_id)
            variant_sig = compute_variant_signature(observed_facts)
            capability_candidates = discover_capabilities(
                page_id=page_id,
                variant_id=variant_id,
                state_id=state_id,
                elements=elements,
                extra_functions=node_local,
            )
            visible_capability_ids = [
                item["capability_id"] for item in capability_candidates
                if item.get("capability_id")
            ]
            self._state_data[state_id] = {
                "elements": elements, "path": list(path),
                "replay_hints": list(replay_hints) if replay_hints else [],
                "page_name": _page_name,
                "page_id": page_id,
                "variant_id": variant_id,
                "observed_facts": observed_facts,
                "visible_capabilities": visible_capability_ids,
                "is_system_dialog": bool(getattr(self.perception,
                                                 "last_is_system_dialog", False))}
            elem_dicts = [e.to_dict() for e in elements]
            # When stitching produced a full-page composite, make IT the node's
            # canonical image for the GRAPH + node artifact. CRITICAL for identity:
            # the registry's SSIM path (``screenshots/<id>.png`` == ``real_path``)
            # stays the TOP frame — a re-visit registers from its top frame, so SSIM
            # must compare against a top frame, NOT the tall composite (which would
            # SSIM-mismatch and re-introduce scroll-splits). So we write the
            # composite to a SEPARATE file and only point the graph/node artifact at
            # it; the registry tuple is left untouched (top-frame pHash + top-frame
            # path). Identity therefore remains the tolerant element-set/chrome-band
            # path, never the composite pixels.
            graph_shot_path = real_path
            if node_image is not shot:
                graph_shot_path = self.writer.save_fullpage(state_id, node_image)
            self.graph.add_state(
                state_id=state_id, elements=elem_dicts, screenshot_path=graph_shot_path,
                app_name=self.app_name, action_path_from_root=list(path),
                state_type="visual", visual_fingerprint=fingerprint,
                page_name=_page_name,
                page_id=page_id,
                variant_id=variant_id,
                page_identity_version="semantic_page_variant_v1",
                variant_signature=variant_sig,
                observed_facts=observed_facts,
                visible_capabilities=visible_capability_ids,
            )
            visible_capability_ids = self.graph.register_capability_candidates(
                state_id, capability_candidates)
            self._state_data[state_id]["visible_capabilities"] = list(
                visible_capability_ids)
            self.writer.save_node(
                state_id=state_id, screenshot_bytes=node_image, elements=elem_dicts,
                visual_fingerprint=fingerprint, som_image=som_for_writer,
                action_path_from_root=list(path), node_local_functions=node_local,
                page_name=_page_name,
                app_id=self.app_name,
                page_id=page_id,
                variant_id=variant_id,
                page_identity_version="semantic_page_variant_v1",
                variant_signature=variant_sig,
                observed_facts=observed_facts,
                visible_capabilities=visible_capability_ids,
                capability_records=capability_candidates,
            )
            self._bfs_queue.append(state_id)
            _pg = _page_name   # [用户] 整页 VLM 名
            logger.info("registered NEW visual state %s 页面「%s」(%d clickable, %d node-local)",
                        state_id, _pg or "?", len(elements), len(node_local))
            # [2026-07-07 用户 删除] region-identity OBSERVER(log-only)已删——region-set
            # 身份早已是 register/identify 的主判据(不再是观察阶段),观察器冗余。
            # [2026-07-08 用户] Annotation QA:合并质检已在 register 前跑过一次(区块+框),
            # 这里【复用】那次结果记档,不再二次调 VLM(保持每节点调用次数不变)。若合并质检
            # 未跑(flag 关 / 无 som / 无 arrival_els),回退到命名后单跑一次(旧行为)。
            # revert: 无条件 `_rev = self.reviewer.review(som_for_writer, elements)`。
            try:
                _rev = _heal_review or _merged_rev
                if _rev is None:
                    _rev = self.reviewer.review(som_for_writer, elements)
                if not _rev.get("ok", True):
                    logger.info("review[%s]: wrong=%s missing=%s duplicate=%s "
                                "region_missing=%s",
                                state_id[:8], _rev.get("wrong"),
                                [m.get("name") for m in _rev.get("missing", [])][:6],
                                _rev.get("duplicate"),
                                [m.get("role") for m in _rev.get("region_missing", [])])
                # DEBUG-agent: persist the full verdict + this node's elements
                # (unicode-safe, structured) for post-run inspection.
                self.review_debug.record_node(state_id, elements, _rev)
            except Exception as _re:
                logger.debug("annotation review failed: %s", _re)
        else:
            # [REGION-SCROLL CHANGE 3b] TOP-UP on revisit: a merge used to touch
            # nothing, so any row seen only on a later visit was lost. set_buttons
            # now UNIONs, so folding this arrival's buttons in only GROWS the ledger
            # (coverage frontier) — never shrinks it. revert: delete these 3 lines.
            node_local = list(self.perception.last_node_local_functions)
            live_data = self._state_data.setdefault(
                state_id,
                {"elements": [], "path": list(path), "replay_hints": []},
            )
            # A revisit repairs an interrupted scroll audit.  Certified shared
            # desktop regions are reused by ``_regional_scroll_dedup``; a mobile
            # page is re-scrolled only while its page scope is incomplete.
            if arrival_els:
                if self._region_dedup and not getattr(self, "_is_touch", True):
                    arrival_els = self._regional_scroll_dedup(
                        obs, arrival_els, state_id)
                elif self._scroll_aggregate_enabled:
                    _scope = getattr(
                        getattr(self, "graph", None), "scroll_ledger", {}
                    ).get(f"state:{state_id}:page", {})
                    if not _scope or _scope.get("complete") is not True:
                        arrival_els = self._scroll_aggregate(
                            obs, arrival_els, state_id=state_id)
                assign_element_uids(shot, arrival_els)
                existing = live_data.setdefault("elements", [])
                next_id = max(
                    (int(getattr(element, "id", -1)) for element in existing),
                    default=-1,
                ) + 1
                noninteractive_corrections = []
                for element in arrival_els:
                    matches = []
                    for prior in existing:
                        score = self._topup_match_score(prior, element)
                        if score is not None:
                            matches.append((score, prior))
                    if matches:
                        matches.sort(key=lambda item: item[0], reverse=True)
                        prior = matches[0][1]
                        prior_uid = str(getattr(prior, "uid", "") or "")
                        prior_label = str(getattr(prior, "name", "") or "")
                        if self._merge_topup_observation(prior, element):
                            noninteractive_corrections.append((
                                str(getattr(prior, "id", "")),
                                prior_uid,
                                prior_label,
                            ))
                        continue
                    element.id = next_id
                    next_id += 1
                    if getattr(element, "_template", None) is None:
                        element._template = _reloc.save_template(
                            shot, element.bbox_xywh)
                    existing.append(element)
                # Identity/coverage is derived from the merged physical ledger,
                # never from raw revisit aliases.  Apply explicit static-display
                # corrections before re-mining capabilities so an old candidate
                # cannot be reintroduced by the same top-up transaction.
                self.registry.set_buttons(state_id, existing)
                for element_id, element_uid, element_label in (
                        noninteractive_corrections):
                    self.graph.reclassify_element_noninteractive(
                        state_id,
                        element_id=element_id,
                        element_uid=element_uid,
                        element_label=element_label,
                    )
            node_local = self._collected_node_local_functions(node_local)
            _page_name = str(
                live_data.get("page_name")
                or getattr(self.perception, "last_page_name", "")
                or ""
            ).strip()
            page_id, variant_id = self.registry.record_page_variant(
                state_id,
                _page_name,
                elements=live_data.get("elements") or arrival_els or [],
                namespace=self.app_name,
            )
            observed_facts = self.registry.variant_facts_of(state_id)
            variant_sig = compute_variant_signature(observed_facts)
            capability_candidates = discover_capabilities(
                page_id=page_id,
                variant_id=variant_id,
                state_id=state_id,
                elements=live_data.get("elements") or arrival_els or [],
                extra_functions=node_local,
            )
            newly_visible_capability_ids = [
                item["capability_id"] for item in capability_candidates
                if item.get("capability_id")
            ]
            visible_capability_ids = list(
                live_data.get("visible_capabilities") or [])
            for capability_id in newly_visible_capability_ids:
                if capability_id not in visible_capability_ids:
                    visible_capability_ids.append(capability_id)
            live_data.update({
                "page_name": _page_name,
                "page_id": page_id,
                "variant_id": variant_id,
                "observed_facts": observed_facts,
                "visible_capabilities": visible_capability_ids,
            })
            self.graph.add_state(
                state_id=state_id, elements=[], screenshot_path=real_path,
                app_name=self.app_name, state_type="visual", visual_fingerprint=fingerprint,
                page_name=_page_name,
                page_id=page_id,
                variant_id=variant_id,
                variant_signature=variant_sig,
                observed_facts=observed_facts,
                visible_capabilities=visible_capability_ids,
            )
            visible_capability_ids = self.graph.register_capability_candidates(
                state_id, capability_candidates)
            live_data["visible_capabilities"] = list(visible_capability_ids)
            self.writer.update_node_observation(
                state_id,
                elements=[
                    element.to_dict()
                    for element in (live_data.get("elements") or [])],
                page_name=_page_name,
                page_id=page_id,
                variant_id=variant_id,
                variant_signature=variant_sig,
                observed_facts=observed_facts,
                visible_capabilities=visible_capability_ids,
                node_local_functions=node_local,
            )
            self._persist_online_capabilities(state_id)
        return state_id, is_new

    def _register_landed(
        self, obs: Dict[str, Any], parent_id: Optional[str] = None,
        parent_action: Optional[Dict[str, Any]] = None,
        parent_label: str = "",
    ) -> Tuple[
        str,
        List[Dict[str, Any]],
        List[Optional[Dict[str, Any]]],
        bool,
    ]:
        """Register the screen we LANDED ON after a relaunch, preserving graph
        connectivity (priority-5).

        The old code registered the re-landed page with an EMPTY path and dropped
        the edge, so the Settings graph fragmented into 4 indegree-0 roots —
        whole functional subtrees (System, Network&internet/Hotspot/VPN/SIMs,
        ...) with no incoming edge, unusable for the capability-graph goal.

        Instead:
          * if the re-landed frame re-registers to an EXISTING state_id, adopt
            that state's STORED ``action_path_from_root`` (its true path) instead
            of ``[]`` — so descendant edges built from here are not orphaned; and
          * if a ``parent_id``/``parent_action`` was the in-flight click that
            triggered the relaunch, record that parent→landed edge so the
            transition that DID happen is preserved.

        Returns ``(state_id, path, replay_hints, is_new)`` to resume from.  The
        registration bit lets a caller roll back only a genuinely provisional
        recovery frame after stronger semantic/structured evidence proves it is
        equivalent to the pre-crash source.
        """
        landed_id, is_new = self._register(obs, [])
        # adopt the stored path of an existing node (don't clobber to empty)
        data = self._state_data.get(landed_id, {})
        path = list(data.get("path", []))
        hints = list(data.get("replay_hints", []))
        if is_new and not path:
            # genuinely new root-after-relaunch: stored path is [] (correct).
            pass
        # reconnect the in-flight edge that actually occurred, if any, so we never
        # silently drop a real parent→child transition.
        if (parent_id is not None and parent_action is not None
                and parent_id in self.graph.graph and landed_id in self.graph.graph
                and not self.graph.graph.has_edge(parent_id, landed_id)):
            self.graph.add_transition(
                src=parent_id, dst=landed_id, action=parent_action,
                element_id="", element_label=parent_label,
                semantic_description=parent_label or "(relaunch-reconnect)",
            )
            logger.info("relaunch: reconnected edge %s -> %s (preserved in-flight "
                        "transition)", parent_id, landed_id)
        return landed_id, path, hints, is_new

    def _reconcile_position(self, current_id, current_obs, current_path, current_hints):
        """[2026-07-07 用户 问题1] 原地串页自检 + 自纠(完整性优先).

        主循环取候选前调用。比 "当前帧真实区块集" (self._last_arrival_rset — register
        的免费副产品, 无额外 grounding) 与 current_id 的存储身份 rset:
          - 自洽 / 无法判定 / 无身份 -> 原样返回(放行, 不误伤)
          - different(串页) -> 用真实区块集反查真实节点(sid_for_region_set, 绕过可能
            出错的 replay/identify 落点), 重定位 current_id。**候选留在原页账本(不删、
            不标死页)** — 完整性由 BFS + 按页账本保证, 原页候选以后经可信路径再点。
          - 同一串页边反复 >= RECONCILE_THRASH_LIMIT -> 隔离这条边(是边不是页),
            router 规划时绕开。
        返回更新后的 (current_id, current_path, current_hints)。异常绝不影响主循环。
        """
        try:
            cur = getattr(self, "_last_arrival_rset", set())
            believed = self.registry.region_set_of(current_id)
            real_id = self.registry.sid_for_region_set(
                cur,
                button_names=getattr(self, "_last_arrival_names", None),
                page_name=getattr(self, "_last_arrival_page_name", ""),
            ) if cur else None
            edge = (current_id, real_id) if real_id else None
            cnt = self._reconcile_counts.get(edge, 0) if edge else 0
            verdict = reconcile_verdict(cur, believed, self._region_set_verdict,
                                        cnt, self.RECONCILE_THRASH_LIMIT)
            if verdict == "ok" or not real_id or real_id == current_id:
                return current_id, current_path, current_hints
            # 串页确认 -> 计数 + (超阈值)隔离边
            self._reconcile_counts[edge] = cnt + 1
            if verdict == "quarantine":
                self._quarantined_edges.add(edge)
                logger.warning("[reconcile] QUARANTINE 串页边 %s->%s (反复 %d 次) — "
                               "router 规划将绕开", current_id[:8], real_id[:8], cnt + 1)
            rd = self._state_data.get(real_id) or {}
            logger.info("[reconcile] 串页自纠: 以为在 %s 实际在 %s -> 重定位(候选留原页账本)",
                        current_id[:8], real_id[:8])
            self.review_debug.record_event(
                "reconcile_resync", believed=current_id, actual=real_id,
                verdict=verdict, count=cnt + 1, cur_rset=sorted(cur),
                believed_rset=sorted(believed))
            return (real_id, list(rd.get("path", []) or []),
                    list(rd.get("replay_hints", []) or []))
        except Exception as e:
            logger.debug("[reconcile] self-check skipped (%s)", e)
            return current_id, current_path, current_hints

    def _log_progress(self) -> None:
        """[2026-07-07 用户; 2026-07-08 改口径] 探索进度快照 -> 日志([进度])。只统计
        【navigation 入口】(跳转新页的按钮),按名字全局去重(共享侧栏算一批)。已探判定
        走【全局账本】(点击即刻入账 _visited_uids / region.clicked / mem,零时差)——与
        _unvisited_candidates、落盘 _sync_live_to_graph 同一真相源,消除旧'读节点级
        visited'的滞后突跳。display/shallow/chrome 非 navigation 天然不计。异常静默跳过。"""
        try:
            reg = getattr(self, "region_registry", None)
            mem = getattr(self, "mem", None)
            vus = getattr(self, "_visited_uids", set()) or set()

            def _explored(e, sid) -> bool:
                # 与 _unvisited_candidates 的 nav 丢弃判据一致(全局账本为准),
                # 而非节点级 e.visited(那份没融账本、会滞后 -> 计数突跳)。
                if getattr(e, "visited", False) or getattr(e, "uid", "") in vus:
                    return True
                _rid = getattr(e, "region_id", "") or ""
                if _rid and reg and reg.is_clicked(_rid, getattr(e, "name", "")):
                    return True
                nm = getattr(e, "name", "")
                return bool(mem and (mem.is_explored(nm)
                                     or mem.is_explored_in_state(sid, nm)))

            uniq: dict = {}                    # norm_name -> explored(跨节点取 OR)
            pend_nodes = 0
            for _sid, d in self._state_data.items():
                npend = 0
                for e in (d.get("elements") or []):
                    if (getattr(e, "category", "") or "") != "navigation":
                        continue
                    key = " ".join((getattr(e, "name", "") or "").lower().split())
                    if not key:
                        continue
                    done_e = _explored(e, _sid)
                    uniq[key] = uniq.get(key, False) or done_e
                    if not done_e:
                        npend += 1
                if npend:
                    pend_nodes += 1
            tot = len(uniq)
            done = sum(1 for v in uniq.values() if v)
            nb = self.graph.graph.number_of_nodes()
            nr = len(getattr(self.region_registry, "_regions", {}))
            pct = int(100 * done / tot) if tot else 0
            logger.info("[进度] 节点 %d(%d待探) · 区块 %d · 导航按钮 %d/%d已探(%d%%)",
                        nb, pend_nodes, nr, done, tot, pct)
        except Exception as e:
            logger.debug("progress log failed: %s", e)

    def _unvisited_candidates(self, state_id: str) -> List[VisualElement]:
        """All still-explorable elements on a state (unvisited, non-dangerous) —
        the pool the ExplorerAgent picks from. Also drops elements whose function
        the cross-page memory already explored.

        VLM-first clickability (standing directive): a genuinely-DETECTED box is
        NOT pruned here just because its ``interactive`` flag is False. That flag
        is set from a shaky OCR/VLM guess that drifts on dense screens, and it was
        wrongly Falsing real bottom-nav tab-bar items (contacts: 'Fix & manage',
        'Phone contacts' got interactive=False → never enqueued → the deep
        Settings page behind 'Fix & manage' was never reached, coverage 15→4). We
        let the ExplorerAgent — which looks at the screenshot — decide what is
        worth clicking, rather than trusting that flag. Noise is still filtered by
        the generic/blank-name and dangerous checks below; this only stops the
        OCR flag alone from amputating a detected, named control."""
        data = self._state_data.get(state_id)
        if not data:
            return []
        if data.get("is_system_dialog"):
            logger.info("skip candidates: %s is a system dialog (VLM is_system_dialog "
                        "label; not an app function)", state_id[:8])
            return []
        out: List[VisualElement] = []
        # [spec A / Q3] DEBUG-agent in-place instrumentation: collect (name, reason)
        # for every element dropped from the explorable pool — the SAME reason the
        # engine actually uses (single source of truth, no drift). Only when the
        # debug sink is on; zero overhead otherwise. Emitted via
        # record_candidate_breakdown before each return so an early-stop is legible
        # ("root: 22 dropped by shared_global_explored").
        _dbg = self.review_debug.enabled
        _dropped: List[tuple] = []

        def _drop(el, reason):
            if _dbg:
                _dropped.append(((el.name or ""), reason))
        # Dynamically-detected SHARED buttons: a sidebar / tab bar that recurs
        # across many nodes (desktop Settings' Network/Bluetooth/Sound on EVERY
        # panel). Treated like chrome below — explored once globally, matched by
        # NAME (stable) rather than the appearance hash (which drifts with the
        # selected/highlighted state and would re-explore the sidebar per panel).
        # [2026-07-07 用户 三层框架] SHARED = 区块法(seen_on>1, 无门槛), 取代旧按钮频率法
        # (common_buttons 要 4 节点才生效 → 前几页侧栏被重复点)。区块重叠≥0.6 认定共享,
        # 第 2 个页面就把侧栏识别为一个共享区块 → 其按钮全局只探一次。
        shared = (self.region_registry.shared_button_names()
                  if hasattr(self, "region_registry") and self.region_registry else frozenset())
        from .visual_filter import candidate_access_outcome
        for e in data["elements"]:
            _safe_stateful = e.is_safe_stateful_surface()
            # An appearance UID is not a coverage identity.  The same overflow
            # icon/switch crop legitimately recurs on different Page@Variants;
            # global UID retirement produced ``visited`` navigation controls
            # with no attempt or certifiable alias.  Node-local ``visited``,
            # state-scoped semantic memory, homogeneous groups, and stable shared
            # regions below are the only scheduling ledgers allowed to prune.
            if e.visited:
                _drop(e, "visited")
                continue
            if self._is_abnormal_button(state_id, e):
                # A verifier-confirmed target-app crash is terminal coverage of a
                # failure, not successful functional coverage.  Shared regions
                # skip the same crashing button everywhere; node-local pages skip
                # only the exact persisted element.
                e.visited = True
                e.abnormal_reason = e.abnormal_reason or "app_crash_shared"
                _drop(e, "abnormal_button")
                continue
            # A current-frame perception may explicitly correct an earlier
            # optimistic candidate to display/noninteractive.  Such an object is
            # page identity evidence, not a control and needs no fabricated click
            # outcome.
            if getattr(e, "interactive", None) is False:
                e.visited = True
                _drop(e, "noninteractive")
                continue
            # Availability is a structured VLM verdict, separate from the noisy
            # legacy ``interactive`` flag.  Explicitly disabled controls and any
            # permission/login gate are terminal audit outcomes, not ordinary
            # click candidates.  ``candidate_access_outcome`` contains the one
            # strict system-Settings unlock exception and never reads the label.
            _access_outcome = candidate_access_outcome(
                enabled=getattr(e, "enabled", None),
                requires_permission=bool(getattr(e, "requires_permission", False)),
                blocked_reason=getattr(e, "blocked_reason", "") or "",
                category=getattr(e, "category", "") or "",
                el_type=getattr(e, "el_type", "") or "",
            )
            if _access_outcome:
                detail = (getattr(e, "blocked_reason", "") or
                          ("visibly disabled" if _access_outcome == "disabled"
                           else "permission or login required"))
                self._record_abnormal_button(
                    state_id, e, _access_outcome, detail, action=None)
                _drop(e, _access_outcome)
                continue
            # A stateful widget that fails the reversible/function-set/no-risk
            # contract is not an ordinary data field.  Completion deliberately
            # requires execution or a durable terminal outcome for every
            # stateful control, so silently setting ``visited`` here would leave
            # Airplane mode/Wi-Fi-style risk controls permanently unresolved.
            # Persist the generic safety-policy decision without clicking it.
            if bool(getattr(e, "stateful", False)) and not _safe_stateful:
                contract = {
                    "effect_scope": str(getattr(e, "effect_scope", "") or "unknown"),
                    "reversible": getattr(e, "reversible", None),
                    "risk": str(getattr(e, "risk", "") or "unknown"),
                    "state_value": str(getattr(e, "state_value", "") or "unknown"),
                }
                self._record_abnormal_button(
                    state_id,
                    e,
                    "stateful_risk_blocked",
                    "stateful control fails the safe reversible probe contract: "
                    f"{contract}",
                    action=None,
                )
                _drop(e, "stateful_risk_blocked")
                continue
            # Data/value widgets are capabilities of the current surface, not
            # links to additional surfaces.  Clicking them multiplies states by
            # every toggle/radio value and starves real navigation coverage.
            if self._is_data_control(e):
                e.visited = True
                _drop(e, "node_local_data_control")
                continue
            # Recovery controls are consumed only by VisualRouter._router_back.
            # Keeping them in the normal function pool lets the explorer fallback
            # click Cancel/Close first and dismiss a modal before its tabs/body have
            # been explored.  ``back`` is a semantic VLM field, not a name heuristic.
            if getattr(e, "back", False):
                e.visited = True
                _drop(e, "recovery_only")
                continue
            # A selected/current tab or navigation item is already the visible
            # state.  Do not rely solely on the Explorer prompt to notice its visual
            # highlight: on parse/timeout failure the fallback picks candidate[0].
            if getattr(e, "selected", False) and not _safe_stateful:
                e.visited = True
                _rid = getattr(e, "region_id", "") or ""
                if _rid and self.region_registry:
                    self.region_registry.mark_clicked(_rid, e.name)
                _drop(e, "selected_current")
                continue
            # [2026-07-08 用户 三层框架第2层] REGION-KEYED coverage ledger — the
            # authoritative shared-region dedup. A button clicked in region r3 on
            # page A is recorded against r3 (region id is stable from first
            # registration, matched back on page B by name-set overlap), so it is
            # dropped here on B with NO seen_on>1 warm-up — closing the timing hole
            # where the name-based global dedup re-clicked the sidebar on the 2nd
            # page (the click was recorded per-state before the region became
            # shared). No-op when region_id is empty (mobile / desktop no-dedup).
            _rid = getattr(e, "region_id", "") or ""
            if not _safe_stateful and _rid and self.region_registry \
                    and self.region_registry.is_clicked(_rid, e.name):
                e.visited = True
                _drop(e, "region_clicked")
                continue
            # Cross-frame homogeneous-group dedup: a group whose representative was
            # already explored on THIS state drops the rest AND survives re-detection
            # (stale uid/name that live-dedup misses — the backups/files app-list
            # spin). This is what makes the per-frame "one representative" persist.
            _g = (getattr(e, "group", "") or "").strip()
            if _g and (state_id, _g) in self._explored_groups:
                _drop(e, "group_explored")
                continue
            if e.is_dangerous():
                self._record_abnormal_button(
                    state_id,
                    e,
                    "blocked",
                    "safety policy forbids executing an irreversible or "
                    "session-destructive control during exploration",
                    action=None,
                )
                _drop(e, "dangerous")
                continue
            # (root cause #3) The cross-page name-dedup must NOT collapse whole
            # pages: Settings emits many generic/duplicate names ('Settings',
            # 'Back', '', 'icon', '1') and a single global hit would prune every
            # same-named row on every other page. So:
            #   * generic/blank names never carry a function -> drop from the pool
            #     entirely (also keeps them out of the global set when clicked);
            #   * the GLOBAL is_explored check applies only to genuine chrome
            #     controls (Back/Home/Close) — for those, exploring once anywhere
            #     legitimately covers all pages;
            #   * ordinary list rows use PER-(state,name) dedup, so a row explored
            #     on page A never amputates the same-named row on page B.
            if self._is_generic_name(e.name):
                e.visited = True
                _drop(e, "generic_name")
                continue
            if not _safe_stateful:
                if self._is_chrome_name(e.name) or \
                        " ".join((e.name or "").lower().split()) in shared:
                    # chrome (Back/Home/Close) OR a shared sidebar/tab entry:
                    # exploring it once ANYWHERE covers all pages -> global dedup.
                    if self.mem.is_explored(e.name):
                        e.visited = True
                        _drop(e, "shared_global_explored")
                        continue
                elif self.mem.is_explored_in_state(state_id, e.name):
                    e.visited = True
                    _drop(e, "state_explored")
                    continue
            out.append(e)
        out = self._stateful_scope_candidates(state_id, out)
        # Homogeneous-list collapse: items the VLM tagged with the SAME ``group``
        # (multiple alarms / contacts / songs — same kind, only the data differs)
        # are explored through ONE representative; the rest are marked visited so a
        # long list does not burn one click per row (they lead to the same kind of
        # detail page, which the state-identity judge merges anyway). The full set
        # still lives in the node's elements (capability inventory knows the list
        # exists); we just don't enqueue every row.
        if any((e.group or "").strip() for e in out):
            seen_groups: set[str] = set()
            collapsed: List[VisualElement] = []
            for e in out:
                g = (getattr(e, "group", "") or "").strip()
                if g and g in seen_groups:
                    e.visited = True
                    _drop(e, "group_collapsed")
                    continue
                if g:
                    seen_groups.add(g)
                collapsed.append(e)
            if _dbg:
                self.review_debug.record_candidate_breakdown(
                    state_id, kept=[x.name for x in collapsed], dropped=_dropped)
            return collapsed
        if _dbg:
            self.review_debug.record_candidate_breakdown(
                state_id, kept=[x.name for x in out], dropped=_dropped)
        return out

    def _is_shared_button(self, name: str) -> bool:
        """A name in a SHARED region — a region (sidebar / tab bar) that recurs
        across >1 node (RegionRegistry seen_on>1, overlap≥0.6, NO node-count
        threshold). Explored once globally; matched by NAME (stable across the
        selected/highlighted state, unlike the appearance hash). [2026-07-07 用户
        三层框架] region-based, replaces the old common_buttons frequency method."""
        n = " ".join((name or "").lower().split())
        return bool(n) and hasattr(self, "region_registry") \
            and bool(self.region_registry) \
            and n in self.region_registry.shared_button_names()

    @staticmethod
    def _is_generic_name(name: str) -> bool:
        return (name or "").strip().lower() in _GENERIC_NAMES

    @staticmethod
    def _is_chrome_name(name: str) -> bool:
        low = (name or "").strip().lower()
        return bool(low) and any(c in low for c in _CHROME_NAMES)

    def _next_unvisited(self, state_id: str) -> Optional[VisualElement]:
        cands = self._unvisited_candidates(state_id)
        return cands[0] if cands else None

    @staticmethod
    def _edge_label(elem: VisualElement, reason: str) -> str:
        """The label to record on the edge for ``elem`` (root cause #2).

        Perception names drift on dense screenshots, so a generic/blank name is
        untrustworthy — prefer the ExplorerAgent's chosen-row description (the
        ``reason`` from the VLM that looked at the real screenshot) in that case.
        When the perception name is a concrete, non-generic label we keep it (it
        is the most specific) but append the explorer's description when they
        disagree, so the edge always carries the real target. General: keys only
        off name genericness, nothing app-specific."""
        name = (elem.name or "").strip()
        reason = (reason or "").strip()
        if not name or name.lower() in _GENERIC_NAMES:
            return reason or name or "(unnamed)"
        return name

    @staticmethod
    def _portable_graph_action(
        action: Dict[str, Any], elem: VisualElement
    ) -> Dict[str, Any]:
        """Attach live-groundable semantics without changing the env action."""
        result = copy.deepcopy(action or {})
        selector = dict(result.get("selector") or {})
        for key, value in (
            ("element_label", getattr(elem, "name", "")),
            ("element_type", getattr(elem, "el_type", "")),
            ("region", getattr(elem, "region", "")),
            ("group", getattr(elem, "group", "")),
            ("category", getattr(elem, "category", "")),
        ):
            if value:
                selector.setdefault(key, str(value))
        if selector:
            result["selector"] = selector
        return result

    @staticmethod
    def _element_from_dict(ed: Dict[str, Any]) -> "VisualElement":
        """Compatibility wrapper for persisted-element reconstruction."""
        return resume_element_from_dict(ed, VisualElement)

    def resume_from_graph(self, graph: "Any") -> bool:
        """[2026-07-08 用户 断点续跑] Rebuild ALL in-memory ledgers from a loaded
        StateGraph so traversal CONTINUES on an existing graph instead of re-
        exploring it. Everything needed is already persisted in the graph nodes
        (elements carry name/uid/visited/group/region/region_id; nodes carry
        action_path_from_root + visual_fingerprint pHash + screenshot_path), so
        no sidecar file is needed — we reconstruct: _state_data, VisualStateRegistry
        (_states/_buttons/_coverage/_clicked/_region_sets), RegionRegistry
        (names/seen_on/clicked), _visited_uids, _explored_groups, mem, _bfs_queue.

        Atomic/fail-closed: on ANY rebuild error we log and return False without
        publishing a half-built runtime.  Explicit-resume callers must abort rather
        than start fresh in the existing output directory. Returns True on success.
        """
        try:
            self._rebuild_from_graph(graph)
            return True
        except Exception:
            logger.exception(
                "resume_from_graph failed — runtime unchanged; caller must abort "
                "explicit resume")
            return False

    def _rebuild_from_graph(self, graph: "Any") -> None:
        """Build a complete resume snapshot, then publish it atomically.

        All parsing and ledger reconstruction happens on fresh temporary objects
        in ``visual_resume``.  Until ``build`` returns, neither this engine nor the
        loaded graph is mutated; a malformed graph therefore leaves the existing
        runtime usable as a fresh run.
        """
        rebuilt = self._resume_rebuilder.build(graph)

        # These are plain reference assignments and cannot invoke model/runtime
        # work.  Rebind every collaborating object before exposing the save hook.
        self.graph = rebuilt.graph
        self.registry = rebuilt.registry
        self.region_registry = rebuilt.region_registry
        self.mem = rebuilt.memory
        self._state_data = rebuilt.state_data
        self._visited_uids = rebuilt.visited_uids
        self._explored_groups = rebuilt.explored_groups
        self._abnormal_buttons = rebuilt.abnormal_buttons
        self._bfs_queue = rebuilt.frontier
        self._action_count = rebuilt.action_count
        open_mutations: Dict[str, Dict[str, Any]] = {}
        probe_sources: set[tuple[str, str, str]] = set()
        for event in list(getattr(graph, "transition_events", []) or []):
            evidence = event.get("evidence") or {}
            if not event.get("committed") or not evidence.get("stateful"):
                continue
            mutation_id = str(evidence.get("mutation_id") or "")
            if not mutation_id:
                continue
            purpose = str(evidence.get("purpose") or "").strip().lower()
            if purpose == "probe":
                source = str(event.get("source") or "")
                state_key = str(evidence.get("state_key") or "")
                before_value = str(evidence.get("before_value") or "unknown")
                probe_sources.add((source, state_key, before_value))
                open_mutations[mutation_id] = {
                    "mutation_id": mutation_id,
                    "source_state": source,
                    "mutated_state": str(event.get("target") or ""),
                    "state_key": state_key,
                    "before_value": before_value,
                    "after_value": str(evidence.get("after_value") or "unknown"),
                }
            elif purpose == "restore":
                open_mutations.pop(mutation_id, None)
        self._stateful_probe_sources = probe_sources
        self._stateful_probe_count = len(probe_sources)
        self._active_state_mutation = (
            list(open_mutations.values())[-1] if open_mutations else None)
        self._stateful_inflight = None

        self.router.graph = self.graph
        self.router.regions = self.region_registry
        self.router.state_data = self._state_data
        self.explorer.memory = self.mem
        self.graph._live_sync = self._sync_live_to_graph

        logger.info("resumed from graph: %d nodes, %d regions, %d visited-uids, "
                    "%d abnormal-buttons, action_count=%d, open-state-mutation=%s",
                    self.graph.graph.number_of_nodes(),
                    len(self.region_registry._regions), len(self._visited_uids),
                    len(self._abnormal_buttons), self._action_count,
                    bool(self._active_state_mutation))

    @staticmethod
    def _region_set_from_elements(els) -> set:
        """Compatibility wrapper for persisted region-set reconstruction."""
        return resume_region_set_from_elements(
            els, _IDENTITY_CHROME_ROLES, _norm_name
        )

    def _sync_live_to_graph(self, graph) -> None:
        """Compatibility callback used by ``StateGraph.save`` before JSON output."""
        resume_sync_live_to_graph(
            graph,
            self._state_data,
            getattr(self, "_visited_uids", set()) or set(),
        )

    def _maybe_save(self) -> None:
        if self._action_count % GRAPH_SAVE_INTERVAL == 0:
            self.graph.save(self.graph_save_path)
            try:
                self.vlm_ledger.save()
            except Exception as exc:
                logger.debug("vlm ledger save failed (%s)", exc)

    def _persist_online_capabilities(self, state_id: str) -> None:
        """Refresh one variant's portable capability sidecar from graph truth."""
        data = self._state_data.get(state_id) or {}
        capability_ids = list(data.get("visible_capabilities") or [])
        records = [
            copy.deepcopy(self.graph.capabilities[capability_id])
            for capability_id in capability_ids
            if capability_id in getattr(self.graph, "capabilities", {})
        ]
        try:
            self.writer.save_capabilities(
                state_id,
                app_id=self.app_name,
                page_name=str(data.get("page_name") or ""),
                page_id=str(data.get("page_id") or ""),
                variant_id=str(data.get("variant_id") or state_id),
                capabilities=records,
            )
        except Exception as exc:
            logger.warning("online capability sidecar update failed for %s: %s",
                           state_id, exc)

    # ── main loop ────────────────────────────────────────────────────────
    # If we land off-app this many times in a row (relaunch never recovers),
    # the target app is unlaunchable here (crashed for good / not installed) —
    # abort instead of looping forever registering / refusing junk screens.
    MAX_CONSECUTIVE_OFF_APP = 3

    # Stop the whole run after this many TOTAL failed backtracks. Each failure
    # already evicts its node, so the BFS does advance, but a device whose app
    # won't relaunch produces an unbounded run of slow failures (contacts: 56
    # fails / ~60min, no graph written). Past this many we conclude the frontier
    # is unreachable here and end cleanly with whatever was collected.
    MAX_BACKTRACK_FAILS = 12

    def run(self, initial_obs: Dict[str, Any]) -> "Any":
        # A few focused offline harnesses construct the engine with ``__new__``
        # and inject only the legacy runtime fields.  Keep that supported while
        # the normal constructor remains the single production initialization.
        if not hasattr(self, "_active_state_mutation"):
            self._active_state_mutation = None
        if not hasattr(self, "_stateful_inflight"):
            self._stateful_inflight = None
        if not hasattr(self, "_stateful_probe_count"):
            self._stateful_probe_count = 0
        if not hasattr(self, "_stateful_probe_sources"):
            self._stateful_probe_sources = set()
        if not hasattr(self, "_stateful_probe_limit"):
            self._stateful_probe_limit = 0
        if not hasattr(self, "_stateful_per_node_limit"):
            self._stateful_per_node_limit = 0
        if not hasattr(self, "_stateful_budget_blocked"):
            self._stateful_budget_blocked = False
        path: List[Dict[str, Any]] = []
        initial_obs, _, on_app = self._ensure_on_app(initial_obs)
        if not on_app:
            logger.error(
                "could not reach target app '%s' on startup (off-app after "
                "relaunch attempts) — aborting before registering any junk node",
                self.app_name)
            self.graph.save(self.graph_save_path)
            try:
                self.vlm_ledger.save()
            except Exception:
                pass
            return self.graph
        if self._settle_enabled:
            initial_obs = self._settle(initial_obs)
        self._refresh_window_crop()   # [A] crop grounding to the real app window
        # Cold launches clean boot/first-run popups before seeding the root.  A
        # live-attach run can instead declare the current surface authoritative:
        # this is required when the requested root is itself a functional modal.
        if self._preserve_initial_surface:
            logger.info("startup: preserving caller-selected initial surface; "
                        "interruption dismissal skipped")
            self.review_debug.record_agent(
                "startup_policy", step=self._action_count,
                verdict="preserve_initial_surface",
                reason="caller selected the current live surface as traversal root")
        else:
            initial_obs = self._dismiss_interruptions(initial_obs, force_first=True)
        try:
            current_id, _ = self._register(initial_obs, path)
        except PerceptionUnavailable as exc:
            logger.error("root perception unavailable; preserving empty graph: %s", exc)
            self.graph.stop_reason = "perception_unavailable"
            self.graph.save(self.graph_save_path)
            try:
                self.vlm_ledger.save()
            except Exception:
                pass
            self.review_debug.close()
            return self.graph
        current_path = list(self._state_data[current_id]["path"])
        current_hints: List[Optional[Dict[str, Any]]] = list(
            self._state_data[current_id].get("replay_hints", []))
        current_obs = initial_obs
        off_app_streak = 0

        while self._action_count < self.max_actions:
            self._refresh_window_crop()   # [A] keep grounding cropped to app window
            if off_app_streak >= self.MAX_CONSECUTIVE_OFF_APP:
                logger.error(
                    "off-app %d times in a row for '%s' — app appears "
                    "unlaunchable here; stopping traversal",
                    off_app_streak, self.app_name)
                self.graph.stop_reason = "off_app"  # app unlaunchable / kept leaving
                break
            if (not self._active_state_mutation
                    and self.graph.graph.number_of_nodes() >= self.max_states
                    and not self._next_unvisited(current_id)):
                logger.info("reached max_states with current state exhausted; stopping")
                self.graph.stop_reason = "max_states"  # hit node budget
                break

            # Thrash guard: reset the no-progress counter whenever the graph grew.
            ncount = self.graph.graph.number_of_nodes()
            if ncount > self._last_node_count:
                self._last_node_count = ncount
                self._moves_without_new = 0

            # [2026-07-07 用户 问题1] 取候选前先核对"以为在哪" vs "真实在哪"——串页则
            # 重定位 current_id, 使 candidates 与真实所在页一致(explorer 不再错页选候选;
            # 原页未点候选原封留在原页账本, 经可信路径再点)。
            current_id, current_path, current_hints = self._reconcile_position(
                current_id, current_obs, current_path, current_hints)
            self._log_progress()          # [用户] 探索进度 -> 监视窗口 [进度]
            candidates = self._unvisited_candidates(current_id)
            if not candidates:
                # Current state exhausted -> select the nearest state with work.
                # [M1/B] router-driven: pick the graph-NEAREST node with work
                # (shortest path) instead of the FIFO/LIFO queue; router then
                # navigates the shortest hops there (0 hops for a shared sidebar
                # item still on this page). The router is the sole active path.
                nxt = self._nearest_unexplored_node(current_id)
                if nxt is None:
                    if self._active_state_mutation:
                        logger.error(
                            "stateful mutation %s cannot be restored: inverse "
                            "control is not reachable",
                            self._active_state_mutation.get("mutation_id", "?"))
                        self.graph.stop_reason = "state_restore_failed"
                        break
                    if self._stateful_budget_blocked:
                        logger.error(
                            "safe stateful frontier remains but its explicit "
                            "probe/action budget is exhausted")
                        self.graph.stop_reason = "stateful_probe_budget"
                        break
                    logger.info("BFS frontier empty; traversal complete")
                    self.graph.stop_reason = "frontier_empty"  # clean, fully explored
                    self.review_debug.record_event(
                        "frontier_empty",
                        n_nodes=self.graph.graph.number_of_nodes(),
                        n_actions=self._action_count)
                    break
                # Each dequeue+backtrack is one frontier MOVE. If the graph hasn't
                # grown for too many consecutive moves, the frontier is spinning on
                # already-known pages (slow relaunches, no new coverage) — stop
                # before it burns the wall clock (the 1546-hard-reset thrash).
                self._moves_without_new += 1
                if self._moves_without_new > self.MAX_MOVES_WITHOUT_NEW:
                    logger.error(
                        "no new node in %d consecutive frontier moves for '%s' — "
                        "frontier unproductive (thrash guard); ending cleanly with "
                        "%d states collected",
                        self._moves_without_new, self.app_name,
                        self.graph.graph.number_of_nodes())
                    self.graph.stop_reason = "thrash_guard"  # frontier unproductive
                    self.graph.save(self.graph_save_path)
                    break
                # [2026-07-07 用户] 明确"下一步意图"到日志(监视窗口 [目标]):去哪个
                # 节点、点它账本里的哪个候选、还剩几个。random plan 路径日志在 router 里。
                try:
                    _tc = self._unvisited_candidates(nxt)
                    logger.info("[目标] 下一步: 前往 %s 点「%s」(账本还剩 %d 个候选)",
                                nxt[:8], _tc[0].name if _tc else "?", len(_tc))
                except Exception:
                    pass
                target_path = self._state_data[nxt]["path"]
                target_hints = self._state_data[nxt].get("replay_hints") or None
                # Pass the engine's LIVE observation so every planned hop is
                # executed and identified from where the app actually is.
                # [M1 §11 Q6] Router shortest-path nav over region-inherited edges
                # (sidebar edges inherited by every page). route_to self-handles the
                # no-path case: it hard-resets to root and re-routes from there, so a
                # target with no graph edge yet is still reached (or cleanly marked
                # unreachable) — no blind BACK/replay storm.
                ok, obs = self.router.route_to(current_obs, current_id, nxt)
                if not ok or obs is None:
                    self._backtrack_fail_count += 1
                    logger.warning("backtrack to %s failed (%d/%d); marking "
                                   "unreachable", nxt, self._backtrack_fail_count,
                                   self.MAX_BACKTRACK_FAILS)
                    self.graph.mark_unreachable(nxt)
                    if (self._active_state_mutation
                            and nxt == self._active_state_mutation.get("mutated_state")):
                        logger.error("cannot route back to stateful mutation node %s; "
                                     "stopping before collecting polluted state",
                                     str(nxt)[:8])
                        self.graph.stop_reason = "state_restore_failed"
                        self.graph.save(self.graph_save_path)
                        break
                    # Evict the failed node from the frontier. Otherwise
                    # _dequeue_with_work() (which only PEEKS the tail) keeps
                    # re-returning the same unreachable node forever, burning the
                    # whole budget on one node and never advancing.
                    if self._bfs_queue and self._bfs_queue[-1] == nxt:
                        self._bfs_queue.pop()
                    else:
                        try:
                            self._bfs_queue.remove(nxt)
                        except ValueError:
                            pass
                    # Flush the graph so a stuck device still produces partial
                    # results (the contacts run wrote nothing because save only
                    # fires on action increments / clean end, and a backtrack loop
                    # increments neither).
                    self.graph.save(self.graph_save_path)
                    if self._backtrack_fail_count >= self.MAX_BACKTRACK_FAILS:
                        logger.error("%d total backtrack failures for '%s' — "
                                     "frontier unreachable here; ending cleanly "
                                     "with %d states collected",
                                     self._backtrack_fail_count, self.app_name,
                                     self.graph.graph.number_of_nodes())
                        self.graph.stop_reason = "backtrack_unreachable"
                        break
                    continue
                obs, relaunched, on_app = self._ensure_on_app(obs)
                if not on_app:
                    # backtrack landed off-app and relaunch could not recover —
                    # do NOT register the off-app screen (fail-closed).
                    off_app_streak += 1
                    current_obs = obs
                    continue
                off_app_streak = 0
                if relaunched:
                    # backtrack landed off-app and we relaunched to root; the
                    # intended node wasn't reached, so don't claim it. Preserve
                    # graph connectivity (priority-5): adopt the landed node's
                    # stored path instead of dropping it to [].
                    try:
                        current_id, current_path, current_hints, _ = \
                            self._register_landed(obs)
                    except PerceptionUnavailable as exc:
                        logger.error("relaunch landing perception unavailable: %s", exc)
                        self.graph.stop_reason = "perception_unavailable"
                        break
                    current_obs = obs
                    continue
                try:
                    landed_id, _ = self._register(obs, target_path, target_hints)
                except PerceptionUnavailable as exc:
                    logger.error("frontier landing perception unavailable: %s", exc)
                    self.graph.stop_reason = "perception_unavailable"
                    break
                # ARRIVAL VERIFICATION (frontier-thrash guard): even after the
                # router reports success, if the frame we actually landed on
                # re-registers to a DIFFERENT existing state than the node we
                # dequeued, the arrival was a false positive (a sibling page that
                # the lenient same-page judge mistook for the target). If we just
                # adopted ``nxt`` here, its candidates would never be consumed and
                # the next loop would re-dequeue the SAME ``nxt`` forever — exactly
                # the spin that thrash-guarded android_contacts out at 7 nodes,
                # dropping every child subtree (Fix&manage→Settings/Import/Blocked).
                # Treat a mismatch as a backtrack failure: mark ``nxt`` unreachable
                # and EVICT it from the frontier so the BFS advances to other work
                # instead of looping. Per-hop router identity prevents most false
                # arrivals; this is the engine-side registration backstop.
                if landed_id != nxt:
                    self._backtrack_fail_count += 1
                    self.review_debug.record_event(
                        "backtrack_false_arrival", target=nxt, landed=landed_id,
                        fail_count=self._backtrack_fail_count)
                    logger.warning(
                        "backtrack to %s reported success but landed on %s "
                        "(false arrival on a sibling page) — marking %s unreachable "
                        "and evicting from frontier (%d/%d)",
                        nxt, landed_id, nxt, self._backtrack_fail_count,
                        self.MAX_BACKTRACK_FAILS)
                    self.graph.mark_unreachable(nxt)
                    if self._bfs_queue and self._bfs_queue[-1] == nxt:
                        self._bfs_queue.pop()
                    else:
                        try:
                            self._bfs_queue.remove(nxt)
                        except ValueError:
                            pass
                    # resync to where we ACTUALLY are so subsequent work is coherent.
                    landed = self._state_data.get(landed_id)
                    current_id = landed_id
                    current_path = list(landed.get("path", [])) if landed else []
                    current_hints = list(landed.get("replay_hints", []) or []) if landed else []
                    current_obs = obs
                    self.graph.save(self.graph_save_path)
                    if self._backtrack_fail_count >= self.MAX_BACKTRACK_FAILS:
                        logger.error("%d total backtrack failures for '%s' — "
                                     "frontier unreachable here; ending cleanly "
                                     "with %d states collected",
                                     self._backtrack_fail_count, self.app_name,
                                     self.graph.graph.number_of_nodes())
                        self.graph.stop_reason = "backtrack_unreachable"
                        break
                    continue
                current_id = landed_id
                current_path = list(target_path)
                current_hints = list(target_hints or [])
                current_obs = obs
                continue

            # ── ExplorerAgent orders the deterministic coverage frontier. ──
            decision = self.explorer.decide(current_obs["screenshot"], candidates)
            if decision["action"] == "done":
                # Capability discovery remains coverage-ledger driven, but the
                # ledger distinguishes controls from weak visual inventory.  A
                # model ``done`` may not prune a named candidate that it still
                # lists as unexplored, nor a schema-strong navigation/stateful/
                # concrete control.  It may retire only the remaining weak
                # icon/text observations as inventory: clicking every spinner,
                # info glyph, and system affordance fabricates target-rebind
                # failures and prevents a truthful completion certificate.
                unexplored = decision.get("unexplored") or []
                self.review_debug.record_agent(
                    "explorer", node=current_id, step=self._action_count + 1,
                    verdict="done", reason=str(decision.get("reason", ""))[:100],
                    n_ledger=len(candidates), n_named_unexplored=len(unexplored))
                strong = [candidate for candidate in candidates
                          if self._is_strong_frontier_candidate(candidate)]
                if unexplored:
                    elem = unexplored[0]
                    override_reason = "explorer-named unexplored candidate"
                elif strong:
                    elem = strong[0]
                    override_reason = "coverage-ledger strong candidate"
                else:
                    for candidate in candidates:
                        candidate.visited = True
                    self.review_debug.record_event(
                        "inventory_only_done",
                        node=current_id,
                        step=self._action_count,
                        count=len(candidates),
                        elements=[candidate.name for candidate in candidates],
                        reason=str(decision.get("reason", ""))[:160],
                    )
                    logger.info(
                        "explorer finished node %s; retired %d weak visual "
                        "candidate(s) as capability inventory without a click",
                        current_id[:8], len(candidates))
                    # ``StateGraph.save`` synchronises these scheduling bits into
                    # persisted node inventories.  No attempt, edge, shared
                    # coverage, or abnormal outcome is invented here; the
                    # completion evaluator independently requires an inventory
                    # capability for any weak item it still regards as a control.
                    self._maybe_save()
                    continue
                logger.info(
                    "explorer said done but ledger still requires '%s' (%s; "
                    "%d total candidate(s), %d strong)",
                    elem.name, override_reason, len(candidates), len(strong))
                decision = {"action": "click", "button": elem, "seed": None,
                            "reason": override_reason,
                            "unexplored": unexplored}
            decision_reason = str(decision.get("reason", "")).strip()
            elem = decision.get("button")
            if elem is None:
                continue
            # Domain-specific prerequisite branches are not part of traversal.
            # Create/Add is an ordinary click whose intermediate screens are
            # registered one by one; M13 may compose prerequisites later.
            is_seed = False
            _is_stateful_action = elem.is_safe_stateful_surface()
            _active_mutation = getattr(self, "_active_state_mutation", None)
            _is_state_restore = bool(
                _is_stateful_action and _active_mutation
                and (elem.state_key or "").strip().lower()
                == str(_active_mutation.get("state_key") or "").strip().lower())
            _mutation_id = ""
            _stateful_evidence: Dict[str, Any] = {}
            if _is_stateful_action:
                _mutation_id = (
                    str(_active_mutation.get("mutation_id") or "")
                    if _is_state_restore else
                    f"{self.app_name}:{self._action_count + 1}:"
                    f"{elem.state_key}:{elem.state_value}"
                )
                _stateful_evidence = {
                    "mutation_id": _mutation_id,
                    "purpose": "restore" if _is_state_restore else "probe",
                    "stateful": True,
                    "state_key": elem.state_key,
                    "before_value": elem.state_value,
                    "expected_after_value": self._stateful_target_value(elem),
                    "effect_scope": elem.effect_scope,
                    "reversible": elem.reversible,
                    "risk": elem.risk,
                }
            if _is_stateful_action and not _is_state_restore:
                guard = getattr(self, "stateful_risk_guard", None)
                guard_result = (
                    guard.assess(current_obs.get("screenshot"), elem)
                    if guard is not None else
                    {"allow": False, "risk": "unknown",
                     "reason": "stateful risk guard unavailable"}
                )
                self.review_debug.record_agent(
                    "stateful_risk_guard", node=current_id,
                    step=self._action_count + 1,
                    verdict=("allow" if guard_result.get("allow") else "deny"),
                    reason=str(guard_result.get("reason") or "")[:160],
                    risk=str(guard_result.get("risk") or "unknown"),
                    state_key=elem.state_key, state_value=elem.state_value)
                if not guard_result.get("allow"):
                    self._record_abnormal_button(
                        current_id, elem, "stateful_risk_blocked",
                        (f"risk={guard_result.get('risk', 'unknown')}: "
                         f"{guard_result.get('reason', 'risk not cleared')}"),
                        action=None)
                    continue
            # [agent transcript] record WHAT the explorer chose + WHY (its
            # anticipation), keyed by node + step, so the analyzer can line it up
            # against the click's actual outcome (click_effect) and judge accuracy.
            self.review_debug.record_agent(
                "explorer", node=current_id, step=self._action_count + 1,
                verdict=(getattr(elem, "name", "") or ""),
                reason=decision_reason, action=decision.get("action", ""))

            # EDGE-SOURCE VERIFICATION (transition-attribution fix): record the
            # identity of the frame we are ABOUT to click on. The click's edge is
            # only trustworthy if this pre-click frame really is ``current_id`` —
            # i.e. the click was executed on the verified current state. A prior
            # backtrack-to-parent can land us on a visually-similar SIBLING page
            # while still believing we are on ``current_id`` (historically, an
            # SSIM-only arrival check scored ~0.90 across a Clock app's
            # Alarm/Timer/Stopwatch tabs and accepted the wrong tab). If we click from that
            # stranded page, the marker is a ``current_id`` element but the result
            # is the stranded page's consequence — a physically-impossible
            # "in-page control -> different tab" edge. We detect the desync with
            # the region-set registry identity (which does NOT confuse those tabs)
            # and QUARANTINE the resulting edge below. None = not confidently any
            # known state (e.g. mid-transition); we don't penalise that case.
            # Pass THIS frame's candidates as the content signature so identity is
            # decided by region set + buttons/text, not pixels — stops the
            # Search-page frame
            # from pHash-matching the Screen page and recording a corrupt edge dst.
            pre_click_id = self._frame_state_id(current_obs, candidates)

            # Coverage is deliberately NOT committed yet.  A stale coordinate or
            # semantically-wrong landing must leave this source candidate available
            # for a corrected retry; committing before execution caused the old
            # graph to mark Displays covered after physically clicking Power.
            # If the element was revealed below the fold by the in-node scroll
            # aggregate, bring it back into view first; record those swipes in the
            # path so hard-reset replay can reach it again. After scrolling, the
            # live page may not exactly reproduce the offset at which the element
            # was first detected, so re-perceive the CURRENT frame and use the
            # freshly-found box center instead of the stored one (root cause #1):
            # a stale center taps whatever row now sits at that y.
            pre_actions: List[Dict[str, Any]] = []
            live_center: Optional[List[int]] = None
            if getattr(elem, "scroll_steps", 0) > 0:
                # [REGION-SCROLL CHANGE 4] DESKTOP: park the cursor over THIS
                # element's column first, so the wheel scrolls the panel the element
                # lives in (sidebar vs content) — not screen-center. The scroll
                # actions below carry no x,y, so they scroll wherever the cursor is.
                # revert: delete this if-block.
                if not getattr(self, "_is_touch", True):
                    try:
                        _sw, _sh = self._screen_wh(current_obs)
                        self.env.step({"action_type": "MOVE_TO",
                                       "parameters": {"x": int(elem.center[0]),
                                                      "y": int(_sh * 0.5)}}, pause=0.2)
                    except Exception:
                        pass
                if SCROLL_MAP_ENABLED and not getattr(self, "_is_touch", True):
                    # [SCROLL-MAP CHANGE 18] desktop map-based goto: resolve the
                    # element BY NAME on the region map and servo by MEASURING the
                    # live offset — replaces the count/template re-scroll whose
                    # displacement is not reproducible. Fail-closed on any doubt
                    # (the CHANGE 16/17 shell below handles live_center=None).
                    # revert: delete this branch (falls back to _scroll_locate).
                    live_center, _map_down = self._map_goto(
                        elem, current_obs,
                        self._state_data.get(current_id, {}).get("elements"))
                    for _ in range(max(0, _map_down)):
                        pre_actions.append(_scroll_action("down"))
                elif getattr(elem, "_template", None) is not None:
                    # closed-loop: swipe down until the template matches, stop the
                    # instant it appears (no fixed-count overshoot, root cause #1).
                    scrolled_obs, live_center, n_swipes = self._scroll_locate(elem)
                    if scrolled_obs is not None:
                        current_obs = scrolled_obs
                    for _ in range(n_swipes):
                        pre_actions.append(_scroll_action("down"))
                    if live_center is None:  # never matched -> slow fallback
                        live_center = self._live_center_for(elem, scrolled_obs)
                else:
                    for _ in range(elem.scroll_steps):
                        pre_actions.append(_scroll_action("down"))
                    scrolled_obs = self._scroll_to_steps(elem.scroll_steps)
                    if scrolled_obs is not None:
                        current_obs = scrolled_obs
                    live_center = self._live_center_for(elem, scrolled_obs)
                # [REGION-SCROLL CHANGE 17] FAIL-CLOSED click: if the element could
                # not be confirmed anywhere on the live frame, do NOT fall through
                # to the stored center — scroll offset is not reproducible, so the
                # stale center taps whatever row drifted under it, navigating
                # somewhere wrong AND recording an edge labeled with THIS element's
                # name (graph corruption, worse than skipping one element). Seen
                # live: About's stale center opened Removable Media (§6 2026-07-02).
                # revert: replace this if-block with the old unconditional
                # "if live_center is not None and != stored: retarget" two-liner.
                # [2026-07-06 (c) 用户: 出区块就 fail] see _region_guard_reject —
                # drop a live_center that landed outside the element's region
                # → fail-closed below (no fly-click, no corrupt edge).
                if _region_guard_reject(elem, live_center):
                    logger.warning("retarget '%s' -> %s is OUTSIDE its region %s — "
                                   "mis-locate, fail-closed", elem.name, live_center,
                                   getattr(elem, "region_bbox", None))
                    self.review_debug.record_event(
                        "retarget_rejected", node=current_id, elem=elem.name,
                        frm=list(elem.center), to=list(live_center),
                        region=list(getattr(elem, "region_bbox", []) or []),
                        scroll_steps=getattr(elem, "scroll_steps", 0))
                    live_center = None
                if live_center is None:
                    if self._retire_live_noninteractive_reclassification(
                            current_id, elem):
                        self._maybe_save()
                        continue
                    logger.warning("below-fold '%s': not confirmed on live frame; "
                                   "skipping click (no blind stale-center tap)",
                                   elem.name)
                    self._record_click_failure(
                        current_id, elem, "below_fold_target_not_confirmed")
                    continue
                if live_center != list(elem.center):
                    logger.info("below-fold live retarget '%s' %s -> %s",
                                elem.name, elem.center, live_center)
                    elem.center = live_center
            else:
                # Visible elements used to bypass closed-loop relocation entirely.
                # Rebind EVERY click to the current frame by semantic name/template;
                # this closes the one-row sidebar drift seen in the Settings graph.
                live_center = self._live_center_for(elem, current_obs)
                if _region_guard_reject(elem, live_center):
                    logger.warning("visible retarget '%s' -> %s is OUTSIDE region %s — "
                                   "fail-closed", elem.name, live_center,
                                   getattr(elem, "region_bbox", None))
                    live_center = None
                if live_center is None:
                    if self._retire_live_noninteractive_reclassification(
                            current_id, elem):
                        self._maybe_save()
                        continue
                    self._record_click_failure(
                        current_id, elem, "visible_target_not_confirmed")
                    continue
                if live_center != list(elem.center):
                    logger.info("visible live retarget '%s' %s -> %s",
                                elem.name, elem.center, live_center)
                    elem.center = live_center
            # Bottom-tab x-targeting: if this element is one of a row of bottom
            # tabs, tap its evenly-divided segment center instead of the jittery
            # YOLO/OCR box center (reviewer #5). General no-op for non-tab clicks.
            action = _click_action(elem)
            tab_xy = self._tabbar_center(elem, current_id, self._screen_wh(current_obs))
            if tab_xy is not None:
                if [tab_xy[0], tab_xy[1]] != list(elem.center):
                    logger.info("tab-bar retarget '%s' %s -> %s",
                                elem.name, elem.center, tab_xy)
                action = {"action_type": "CLICK",
                          "parameters": {"x": tab_xy[0], "y": tab_xy[1], "button": "left"}}
            # Capture the PRE-click frame (post-scroll, the frame the click
            # actually lands on) for the production navigation-effect gate and
            # optional review transcript.
            # Capability verification applies to every executed frontier action,
            # not only controls the first grounding happened to classify as
            # navigation.  Misclassified low-priority rows can still be real
            # function entries; an uncertain verifier result must remain an
            # attempt and never enter the reusable route graph.
            _verify_effect = bool(self._verify_navigation_effect)
            _before_shot = ((current_obs or {}).get("screenshot")
                            if (_verify_effect or self.review_debug.enabled)
                            else None)
            _attempt_label = (self._stateful_edge_label(elem)
                              if _is_stateful_action
                              else self._edge_label(elem, decision_reason))
            _ledger_action = self._portable_graph_action(action, elem)
            if _is_stateful_action:
                self._stateful_inflight = dict(_stateful_evidence)

            # Persist the attempt before handing control to the environment.  A
            # backend exception can happen after the click was delivered, so an
            # after-return-only ledger silently loses an uncertain real action.
            self._action_count += 1
            _event_index = None
            if hasattr(self.graph, "record_action_event"):
                _event_index = self.graph.record_action_event(
                    source=current_id,
                    action=_ledger_action,
                    element_id=str(elem.id),
                    element_label=str(elem.name or _attempt_label),
                    semantic_description=_attempt_label,
                    region=getattr(elem, "region", "") or "",
                    outcome="attempted",
                    committed=False,
                    evidence=_stateful_evidence,
                )

            def _update_event(**changes):
                if _event_index is not None \
                        and hasattr(self.graph, "update_action_event"):
                    self.graph.update_action_event(_event_index, **changes)

            try:
                obs = self.env.step(action, pause=DEFAULT_PAUSE)
            except Exception as e:
                if _is_stateful_action:
                    self._stateful_inflight = None
                logger.warning("click failed on '%s': %s", elem.name, e)
                _update_event(
                    outcome="execution_error",
                    detail=str(e)[:240],
                    landing_verified=False,
                )
                self._record_click_failure(current_id, elem, "env_step_failed")
                self._maybe_save()
                continue
            _update_event(outcome="executed")
            if self._settle_enabled:
                obs = self._settle(obs)

            # Focus guard: if this click kicked us out of the target app
            # (launcher/home, crash dialog, a different app, power menu),
            # relaunch so the off-app screen never becomes a node. After a
            # relaunch we are back at the app ROOT, so the click's path no
            # longer leads there — register at root and skip the misleading edge.
            obs, relaunched, on_app = self._ensure_on_app(obs)
            current_obs = obs
            if not on_app:
                # click kicked us off-app and relaunch could not recover — do
                # NOT register the off-app screen (fail-closed, no junk node).
                _off_kind = self._last_off_app_kind or "unknown"
                _off_reason = self._last_off_app_reason or "target app unavailable"
                _terminal_outcome = self._terminal_off_app_outcome(_off_kind)
                if _terminal_outcome:
                    self._record_abnormal_button(
                        current_id, elem, _terminal_outcome, _off_reason, action)
                _update_event(
                    outcome=(_terminal_outcome or _off_kind),
                    detail=_off_reason,
                    evidence={"focus_kind": _off_kind, "recovered": False},
                )
                self.review_debug.record_event(
                    "off_app_click", node=current_id, elem=elem.name,
                    recovered=bool(relaunched), kind=_off_kind,
                    reason=_off_reason)
                off_app_streak += 1
                # Abnormal evidence must survive an immediate process/VM exit.
                self.graph.save(self.graph_save_path)
                if _is_stateful_action:
                    self.graph.stop_reason = "state_restore_failed"
                    logger.error("stateful click left the target app; mutation "
                                 "outcome is unknown, stopping fail-closed")
                    break
                continue
            off_app_streak = 0
            if relaunched:
                # The click kicked us off-app and we relaunched to the app ROOT —
                # the click's destination was NOT reached, so we do NOT reconnect
                # the click edge (it really did go off-app). But we DO adopt the
                # landed root's stored path so descendants from here stay
                # connected instead of dangling under an empty path (priority-5).
                _off_kind = self._last_off_app_kind or "unknown"
                _off_reason = self._last_off_app_reason or "left target app"
                _terminal_outcome = self._terminal_off_app_outcome(_off_kind)
                if _terminal_outcome:
                    self._record_abnormal_button(
                        current_id, elem, _terminal_outcome, _off_reason, action)
                _relaunch_source_id = current_id
                try:
                    current_id, current_path, current_hints, _landed_is_new = \
                        self._register_landed(obs)
                except PerceptionUnavailable as exc:
                    logger.error("post-click relaunch perception unavailable: %s", exc)
                    self.graph.stop_reason = "perception_unavailable"
                    _update_event(
                        outcome="perception_failed",
                        detail=str(exc),
                        evidence={"focus_kind": _off_kind, "recovered": True},
                    )
                    break
                _relaunch_landed_id = current_id
                _relaunch_evidence = {
                    **_stateful_evidence,
                    "focus_kind": _off_kind,
                    "recovered": True,
                }
                _stateful_relaunch_status = "not_stateful"
                if _is_stateful_action:
                    _before_value = str(
                        elem.state_value or "unknown").strip().lower()
                    _after_value = str(self._state_value_on_state(
                        current_id, elem.state_key) or "unknown").strip().lower()
                    _known_values = {"off", "on"}
                    if (_before_value in _known_values
                            and _after_value in _known_values):
                        _stateful_relaunch_status = (
                            "unchanged" if _before_value == _after_value
                            else "changed")
                    else:
                        _stateful_relaunch_status = "unknown"
                    _relaunch_evidence.update({
                        "after_value": _after_value,
                        "registered_target": current_id,
                        "mutation_status": _stateful_relaunch_status,
                    })
                    if (_stateful_relaunch_status == "unchanged"
                            and _landed_is_new
                            and self._stateful_landing_equivalent(
                                _relaunch_source_id,
                                _relaunch_landed_id,
                                state_key=elem.state_key,
                                before_value=_before_value,
                                after_value=_after_value,
                            )
                            and self._discard_uncommitted_equivalent_state(
                                _relaunch_landed_id,
                                _relaunch_source_id,
                                reason="stateful relaunch preserved page and facts",
                            )):
                        current_id = _relaunch_source_id
                        source_data = self._state_data.get(current_id) or {}
                        current_path = list(source_data.get("path") or [])
                        current_hints = list(
                            source_data.get("replay_hints") or [])
                        _relaunch_evidence.update({
                            "registered_target": current_id,
                            "equivalent_provisional_state_discarded": True,
                        })
                _update_event(
                    target=current_id,
                    outcome=(_terminal_outcome or _off_kind),
                    detail=_off_reason,
                    evidence=_relaunch_evidence,
                )
                # Persist both the abnormal record and the landed root now; this
                # path is rare and durability matters more than save cadence.
                self.graph.save(self.graph_save_path)
                if _is_stateful_action:
                    self._stateful_inflight = None
                    if _stateful_relaunch_status == "unchanged":
                        logger.warning(
                            "stateful click crashed/relaunched the app but the "
                            "structured value remained %s; retiring the control "
                            "as %s without opening a mutation",
                            _relaunch_evidence.get("after_value"),
                            _terminal_outcome or _off_kind)
                        continue
                    self._active_state_mutation = {
                        "mutation_id": _mutation_id,
                        "source_state": _relaunch_source_id,
                        "mutated_state": current_id,
                        "state_key": elem.state_key,
                        "before_value": elem.state_value,
                        "after_value": _relaunch_evidence.get(
                            "after_value", "unknown"),
                    }
                    self.graph.stop_reason = "state_restore_failed"
                    logger.error(
                        "stateful click required app relaunch and the structured "
                        "mutation status is %s; stopping fail-closed",
                        _stateful_relaunch_status)
                    break
                continue

            # Build this CLICK's closed-loop replay hint (priority-3): the
            # element's saved appearance template + the post-click settled
            # screenshot (the per-step same-page tripwire target). Pre-action
            # scroll swipes get None hints (re-derived live during replay).
            click_hint = {
                "template": getattr(elem, "_template", None),
                "post_shot": obs.get("screenshot"),
                "scroll_steps": int(getattr(elem, "scroll_steps", 0)),
                # [SCROLL-MAP CHANGE 18] the replay map-resolver needs the NAME
                "name": (getattr(elem, "name", "") or ""),
            }
            new_path = current_path + pre_actions + [action]
            new_hints = (list(current_hints)
                         + [None] * len(pre_actions) + [click_hint])
            try:
                new_id, is_new = self._register(obs, new_path, new_hints)
            except PerceptionUnavailable as exc:
                logger.error(
                    "post-click perception unavailable for '%s'; preserving "
                    "last good graph and leaving candidate pending: %s",
                    elem.name, exc)
                self.review_debug.record_event(
                    "post_click_perception_unavailable",
                    node=current_id, elem=elem.name, step=self._action_count)
                _update_event(
                    outcome="perception_failed",
                    detail=str(exc),
                )
                self.graph.stop_reason = "perception_unavailable"
                break
            _stateful_after_value = ""
            if _is_stateful_action:
                _stateful_after_value = self._state_value_on_state(
                    new_id, elem.state_key)
                _stateful_evidence = {
                    **_stateful_evidence,
                    "after_value": _stateful_after_value,
                    "registered_target": new_id,
                }
                _update_event(evidence=_stateful_evidence)
            # (root cause #2) The perception VLM's SoM-id->name table DRIFTS on
            # dense (50+ box) screenshots, so elem.name is often an unrelated row
            # (a launcher app name bound to a Settings row). The ExplorerAgent,
            # however, looks at the REAL screenshot and reasons about the row it is
            # actually opening, so its description is the reliable target label.
            # Use it for the edge so graph edges (and the human-readable graph)
            # name what was really clicked, not the hallucinated perception name.
            edge_label = _attempt_label
            # QUARANTINE a mis-attributed transition: only record the edge when
            # the click was executed on the VERIFIED current state. If the
            # pre-click frame confidently identifies as a DIFFERENT known state
            # than ``current_id`` (we were stranded on a sibling tab after a loose
            # backtrack arrival), the source — and therefore the whole edge — is
            # wrong, so we drop it rather than poison the graph with an impossible
            # transition. The node ``new_id`` is still registered above (graph
            # coverage preserved); we just don't emit the spurious edge, and we
            # resync ``current_id`` to where we actually are so subsequent edges
            # are attributed correctly. pre_click_id is None when the frame was
            # not a confident match to any state (mid-transition) — that is the
            # normal case and is NOT treated as a desync.
            if pre_click_id is not None and pre_click_id != current_id:
                _update_event(
                    target=new_id,
                    outcome="quarantined_source_mismatch",
                    detail=(f"believed source {current_id}; actual pre-click "
                            f"state {pre_click_id}"),
                    evidence={"actual_pre_click": pre_click_id},
                )
                self.review_debug.record_event(
                    "quarantine_edge", elem=edge_label, believed=current_id,
                    actual_pre_click=pre_click_id, dst=new_id)
                logger.warning(
                    "QUARANTINE edge '%s': pre-click frame was state %s, not the "
                    "believed current %s (stranded after a loose backtrack "
                    "arrival) — dropping mis-attributed %s->%s transition; "
                    "resyncing to actual state",
                    edge_label, pre_click_id, current_id, current_id, new_id)
                if (_is_stateful_action
                        and self._verified_state_value_changed(
                            elem.state_value, _stateful_after_value)):
                    self._active_state_mutation = {
                        "mutation_id": _mutation_id,
                        "source_state": current_id,
                        "mutated_state": new_id,
                        "state_key": elem.state_key,
                        "before_value": elem.state_value,
                        "after_value": _stateful_after_value or "unknown",
                    }
                    self._stateful_inflight = None
                    self.graph.stop_reason = "state_restore_failed"
                    logger.error("stateful click source was mismatched; physical "
                                 "state may be mutated, stopping fail-closed")
                    break
                if _is_stateful_action:
                    self._stateful_inflight = None
                    self._record_abnormal_button(
                        current_id, elem, "stateful_source_mismatch",
                        "pre-click source identity mismatched and no structured "
                        "state-value change was observed",
                        action=action)
                # Resync to the real position so we keep exploring coherently. The
                # post-click frame (new_id) is the live screen now; adopt its
                # stored path/hints when known so descendant edges stay connected.
                landed = self._state_data.get(new_id)
                if landed is not None:
                    current_id = new_id
                    current_path = list(landed.get("path", new_path))
                    current_hints = list(landed.get("replay_hints", []) or new_hints)
                else:
                    current_id, current_path, current_hints = new_id, new_path, new_hints
                self._maybe_save()
                continue
            # Semantic landing verification is now a production gate for
            # navigation clicks, not merely a debug transcript.  It catches the
            # geometric blind spot where a point remains inside the sidebar but
            # lands on the adjacent row (Displays -> Power in the old graph).
            _after_shot = obs.get("screenshot")
            _ce = None
            if (_verify_effect or self.review_debug.enabled) \
                    and _before_shot and _after_shot:
                _ce = self.click_verifier.verify(
                    _before_shot, edge_label, _after_shot)
                _ce["same_node"] = bool(new_id == current_id)
                _shots = None
                if _ce["verdict"] in (
                        "no_effect", "blocked", "transitioned_inconsistent"):
                    self._click_shot_seq = getattr(self, "_click_shot_seq", 0) + 1
                    _shots = self.review_debug.save_click_shots(
                        f"{str(current_id)[:8]}_{edge_label}_{self._click_shot_seq}",
                        _before_shot, _after_shot)
                self.review_debug.record_event(
                    "click_effect", node=current_id, elem=edge_label,
                    dst=new_id, verdict=_ce["verdict"], note=_ce.get("note", ""),
                    step=self._action_count, shots=_shots)

            _equivalent_stateful_no_effect = False
            if (_is_stateful_action
                    and (_ce or {}).get("verdict") != "blocked"):
                _before_value = (elem.state_value or "unknown").strip().lower()
                _after_value = (_stateful_after_value or "unknown").strip().lower()
                _known_values = {"off", "on"}
                if _before_value in _known_values and _after_value in _known_values:
                    if _before_value == _after_value:
                        _equivalent_stateful_no_effect = \
                            self._stateful_landing_equivalent(
                                current_id,
                                new_id,
                                state_key=elem.state_key,
                                before_value=_before_value,
                                after_value=_after_value,
                            )
                        if _equivalent_stateful_no_effect:
                            _ce = {
                                "verdict": "no_effect",
                                "note": (
                                    "structured state and semantic page facts "
                                    "did not change"),
                            }
                        else:
                            _ce = {
                                "verdict": "transitioned_inconsistent",
                                "note": (
                                    "state value did not change but landing page "
                                    "or structured facts differ"),
                            }
                    else:
                        _ce = {
                            "verdict": "transitioned_consistent",
                            "note": (f"structured state changed {_before_value}"
                                     f"->{_after_value}"),
                        }
                if _is_state_restore:
                    _expected_restore = str(
                        (_active_mutation or {}).get("before_value") or "unknown"
                    ).strip().lower()
                    if (_expected_restore in _known_values
                            and _after_value in _known_values
                            and _after_value != _expected_restore):
                        _ce = {
                            "verdict": "transitioned_inconsistent",
                            "note": (f"restore expected {_expected_restore}, "
                                     f"landed {_after_value}"),
                        }

            if _verify_effect and (
                    _ce is None
                    or _ce.get("verdict") in (
                        "no_effect", "blocked",
                        "transitioned_inconsistent", "uncertain")
                ):
                verdict = (_ce or {}).get("verdict", "uncertain")
                if verdict == "blocked":
                    source_page = str(
                        (self._state_data.get(current_id) or {}).get(
                            "page_id") or "")
                    target_page = str(
                        (self._state_data.get(new_id) or {}).get(
                            "page_id") or "")
                    if _is_state_restore or not source_page \
                            or source_page != target_page:
                        verdict = "transitioned_inconsistent"
                        _ce = {
                            "verdict": verdict,
                            "note": (
                                "blocked verdict rejected because the landing "
                                "was a restore or not the same semantic page"),
                        }
                    else:
                        terminal_evidence = dict(
                            _stateful_evidence if _is_stateful_action else {})
                        terminal_evidence.update({
                            "terminal_landing": True,
                            "terminal_reason": "blocked",
                            "mutation_observed": False,
                        })
                        _update_event(
                            target=new_id,
                            outcome="blocked",
                            detail=(_ce or {}).get(
                                "note", "explicit environment block"),
                            landing_verified=True,
                            evidence=terminal_evidence,
                        )
                        self._record_abnormal_button(
                            current_id,
                            elem,
                            "blocked",
                            (_ce or {}).get(
                                "note", "explicit environment block"),
                            action=_ledger_action,
                        )
                        if _is_stateful_action:
                            self._stateful_inflight = None
                        if new_id != current_id:
                            landed = self._state_data.get(new_id)
                            current_id = new_id
                            current_path = list(
                                (landed or {}).get("path", new_path))
                            current_hints = list((landed or {}).get(
                                "replay_hints", new_hints) or new_hints)
                            current_obs = obs
                        self._maybe_save()
                        continue
                if (verdict == "no_effect"
                        and _equivalent_stateful_no_effect
                        and is_new
                        and new_id != current_id
                        and self._discard_uncommitted_equivalent_state(
                            new_id,
                            current_id,
                            reason="stateful no-effect preserved page and facts",
                        )):
                    new_id = current_id
                    is_new = False
                    _stateful_evidence.update({
                        "registered_target": current_id,
                        "equivalent_provisional_state_discarded": True,
                    })
                _update_event(
                    target=new_id,
                    outcome=verdict,
                    detail=(_ce or {}).get("note", "verification unavailable"),
                    landing_verified=False,
                    evidence=(_stateful_evidence
                              if _is_stateful_action else {}),
                )
                logger.error("QUARANTINE navigation click '%s': %s (%s)",
                             edge_label, verdict, (_ce or {}).get("note", ""))
                self._record_click_failure(current_id, elem, verdict)
                if verdict == "transitioned_inconsistent":
                    self._quarantined_edges.add((current_id, new_id))
                if _is_stateful_action:
                    # The active mutation (for a restore retry) remains intact;
                    # this particular click attempt is no longer in flight.
                    self._stateful_inflight = None
                    if (not _is_state_restore
                            and self._verified_state_value_changed(
                                elem.state_value, _stateful_after_value)):
                        self._active_state_mutation = {
                            "mutation_id": _mutation_id,
                            "source_state": current_id,
                            "mutated_state": new_id,
                            "state_key": elem.state_key,
                            "before_value": elem.state_value,
                            "after_value": _stateful_after_value or "unknown",
                        }
                # Do not commit coverage and do not write the intended semantic
                # edge.  Adopt the physical landing so routing can return to the
                # source and retry the still-uncovered candidate.
                if new_id != current_id:
                    landed = self._state_data.get(new_id)
                    current_id = new_id
                    current_path = list((landed or {}).get("path", new_path))
                    current_hints = list((landed or {}).get(
                        "replay_hints", new_hints) or new_hints)
                    current_obs = obs
                self._maybe_save()
                continue

            # Coverage becomes authoritative only after live rebinding, execution,
            # source verification, and semantic landing acceptance.
            self._commit_explored(current_id, elem, is_seed)
            _effect_verdict = (_ce or {}).get("verdict", "")
            # Reaching this point means the action passed the production effect
            # gate.  New schema route consumers require this explicit positive
            # bit; ``None`` is evidence uncertainty, never verified success.
            _landing_verified = bool(
                _verify_effect
                and _effect_verdict == "transitioned_consistent"
            )
            _target_page = str((self._state_data.get(new_id) or {}).get(
                "page_name", "") or "")
            self.graph.add_transition(
                src=current_id, dst=new_id, action=_ledger_action,
                element_id=str(elem.id),
                element_label=str(elem.name or edge_label),
                semantic_description=edge_label,
                region=getattr(elem, "region", "") or "",
                effect_verdict=_effect_verdict,
                effect_note=(_ce or {}).get("note", ""),
                landing_verified=_landing_verified,
                target_page_name=_target_page,
                event_index=_event_index,
                transition_kind=("stateful_surface"
                                 if _is_stateful_action else ""),
            )
            self._persist_online_capabilities(current_id)
            if _is_stateful_action:
                self._stateful_inflight = None
                if _is_state_restore:
                    logger.info("stateful mutation %s restored: %s=%s",
                                _mutation_id, elem.state_key,
                                _stateful_after_value or "unknown")
                    self._active_state_mutation = None
                else:
                    self._stateful_probe_count += 1
                    self._stateful_probe_sources.add(
                        (current_id, elem.state_key, elem.state_value))
                    self._active_state_mutation = {
                        "mutation_id": _mutation_id,
                        "source_state": current_id,
                        "mutated_state": new_id,
                        "state_key": elem.state_key,
                        "before_value": elem.state_value,
                        "after_value": _stateful_after_value or "unknown",
                    }
                    logger.info("stateful mutation %s active: %s %s->%s; "
                                "explore gated local functions before restore",
                                _mutation_id, elem.state_key, elem.state_value,
                                _stateful_after_value or "unknown")
            # [spec B / Q4] non-deterministic edge: same (src, button) reaching a
            # DIFFERENT dst than a prior click = mis-click / flaky page. Record-only.
            if self.review_debug.enabled:
                _prev = self._classify_edge_consistency(
                    self._edge_dsts, current_id, edge_label, new_id)
                if _prev is not None:
                    self.review_debug.record_event(
                        "nondeterministic_edge", node=current_id, elem=edge_label,
                        prior_dst=_prev, now_dst=new_id)
            # ── [IN-PLACE / DFS descent, 2026-07-03] node-region-edge insight:
            #    the edge we just built (2->3, "click Sound") belongs to the SHARED
            #    nav-sidebar region. Because the parent (1) also contains that region,
            #    graph routing's "a node's out-edges = union of its regions' button
            #    edges" (grilling Q2) makes 1 INHERIT the same 1->3 edge — so clicking
            #    IN PLACE from the child loses NO graph info (2->3 built directly, 1->3
            #    inherited via the region) while AVOIDING the old "return to parent"
            #    backtrack, which was the run's most frequent + most expensive step and
            #    kept mis-identifying sibling settings pages (pHash ~22) → hard reset
            #    (12 sibling-rejects in a 12-node run). So after recording the edge we
            #    just DESCEND into the child and keep exploring in place — the next
            #    unexplored sidebar item is right there on this page, one click away.
            #    Depth-first budget exhaustion (reviewer #1) is held off by: explorer
            #    NAV priority (sidebar priority=0 → the whole sidebar layer is opened
            #    first, shallow) + global per-button dedup (each sidebar item explored
            #    once) + homogeneous-list collapse. Only when the child's candidates
            #    are TRULY exhausted does the loop-top empty-candidates branch fall to
            #    the frontier dequeue — a cross-subtree backtrack that now fires far
            #    less often than the old per-click return-to-parent.
            if new_id == current_id:
                logger.debug("self-loop (no-op) on '%s'", elem.name)
            else:
                current_id, current_path, current_hints = new_id, new_path, new_hints
                current_obs = obs
            self._maybe_save()

        # Loop fell through the `while self._action_count < self.max_actions`
        # guard without an explicit break -> action budget exhausted. Only stamp it
        # if no more specific reason (frontier_empty / thrash / max_states / off_app)
        # was already set by a break above.
        if getattr(self.graph, "stop_reason", "incomplete") == "incomplete":
            self.graph.stop_reason = "max_actions"
        if self._active_state_mutation or self._stateful_inflight:
            logger.error("traversal ended with an un-restored stateful mutation: %s",
                         (self._active_state_mutation
                          or self._stateful_inflight or {}).get("mutation_id", "?"))
            self.graph.stop_reason = "state_restore_failed"
        self.graph.save(self.graph_save_path)
        try:
            self.vlm_ledger.save()
            _vlm = self.vlm_ledger.snapshot()
            logger.info(
                "VLM ledger: %d logical calls, %d transport attempts, "
                "%d cache hits, %.1fs model latency -> %s",
                _vlm["logical_calls"], _vlm["transport_attempts"],
                _vlm["cache_hits"], _vlm["latency_seconds"],
                self.vlm_ledger.output_path)
        except Exception as exc:
            logger.warning("vlm ledger final save failed (%s)", exc)
        logger.info("visual traversal done: %d states, %d actions (stop=%s)",
                    self.graph.graph.number_of_nodes(), self._action_count,
                    self.graph.stop_reason)
        self.review_debug.close()
        return self.graph

    def _nearest_unexplored_node(self, current_id: str) -> Optional[str]:
        """[M1/B §11 Q1] The graph-NEAREST node (fewest router hops from current)
        that still has unexplored candidates. Replaces the FIFO/LIFO frontier queue
        when the router is on: after the current page is exhausted we route the
        SHORTEST path to the next work — a shared sidebar item is 0-1 hops away, a
        deep page a few, with no blind BACK/replay sibling confusion. None => no
        reachable node has work left (traversal complete)."""
        if self.router is None:
            return None
        best, best_hops = None, None
        any_work = None
        for nid in list(self.graph.graph.nodes()):
            if nid == current_id:
                continue
            # Skip nodes a failed route already proved unreachable — else we re-pick
            # the same dead target forever, burning backtrack budget on hard resets
            # until MAX_BACKTRACK_FAILS ends the run early (verify15: router looped
            # a066→'File History Trash' 8× → 18 resets → 12 fails → stopped at 16/40
            # with ~15 sidebar pages never explored). _dequeue_with_work already
            # skips unreachable; the router frontier was missing the same guard.
            if nid in self.graph.graph and self.graph.graph.nodes[nid].get("unreachable"):
                continue
            if not self._unvisited_candidates(nid):
                continue
            any_work = any_work or nid
            route = self.router.plan_route(current_id, nid)
            if route is None:
                continue
            hops = len(route)
            if best_hops is None or hops < best_hops:
                best, best_hops = nid, hops
        # Graph-shortest wins when a path exists; otherwise fall back to ANY node
        # with work (early graph is incomplete; route_to's BACK/reset recovery may
        # still reach it). NEVER return None just because the graph has no path yet —
        # that mis-signals "frontier empty" and terminates the traversal early.
        return best or any_work

    def _dequeue_with_work(self) -> Optional[str]:
        # DEPTH-FIRST frontier: take the MOST-recently-discovered node with work
        # (the tail). After a state is exhausted the next target is the branch
        # point we JUST passed — reachable by a few BACK presses (cheap Tier-0)
        # instead of a far cross-branch jump that forces an expensive pm-clear
        # hard-reset every time.
        #
        # Pure BREADTH-FIRST (shallowest) was tried and THRASHED on deep apps:
        # settings did 1546 hard-resets / 7 nodes / ~7h, because every dequeue
        # jumped to a far shallow node that needed a relaunch, and a pm-clear
        # relaunch EMPTIES the back-stack so the next BACK exits the app -> yet
        # another relaunch, ad infinitum. DFS keeps each move local and cheap.
        # (Root-breadth coverage is to be recovered by making backtrack itself
        # cheaper — BACK-to-ancestor + forward replay instead of pm-clear — NOT by
        # reordering the frontier into a relaunch thrash.)
        while self._bfs_queue:
            sid = self._bfs_queue[-1]
            # Skip nodes already proven unreachable by a failed backtrack — they
            # would otherwise be re-peeked forever (their candidates never get
            # consumed because we can never land on them).
            if sid in self.graph.graph and self.graph.graph.nodes[sid].get("unreachable"):
                self._bfs_queue.pop()
                continue
            if self._next_unvisited(sid) is not None:
                return sid
            self._bfs_queue.pop()
        return None


def run(env, agent, perception, app_name, output_root, initial_obs,
        max_states=50, max_actions=200, relaunch_fn=None,
        focus_guard_enabled=True, scroll_aggregate=True, settle=True,
        stitch_node_image=False, region_dedup=False, resume_path=None,
        preserve_initial_surface=False, verify_navigation_effect=True,
        discovery_precondition_factory=None):
    """Convenience entry: build the engine and run it.

    ``resume_path`` (optional): a prior graph.json to CONTINUE. When given and it
    loads+rebuilds, the engine picks up on that graph (dedup/identity ledgers
    rehydrated).  Explicit resume is fail-closed: a damaged or incompatible graph
    raises before traversal, so its directory cannot be overwritten by a fresh run.
    """
    engine = VisualTraversalEngine(
        env=env, agent=agent, perception=perception, app_name=app_name,
        output_root=output_root, max_states=max_states, max_actions=max_actions,
        relaunch_fn=relaunch_fn, focus_guard_enabled=focus_guard_enabled,
        scroll_aggregate=scroll_aggregate, settle=settle,
        stitch_node_image=stitch_node_image, region_dedup=region_dedup,
        preserve_initial_surface=preserve_initial_surface,
        verify_navigation_effect=verify_navigation_effect,
    )
    if discovery_precondition_factory is not None:
        engine.discovery_precondition_resolver = discovery_precondition_factory(
            engine)
    if resume_path:
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        loaded = StateGraph.load(resume_path)
        if not engine.resume_from_graph(loaded):
            raise RuntimeError(
                f"resume graph could not be rebuilt safely: {resume_path}")
        logger.info("resume: continuing from %s", resume_path)
    return engine.run(initial_obs)
