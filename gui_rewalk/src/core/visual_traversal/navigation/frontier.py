"""Executable frontier policy with explicit engine-owned dependencies."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, MutableSet, Protocol, Sequence, Tuple

from ..visual_filter import candidate_access_outcome
from .router import is_peer_navigation_role

logger = logging.getLogger(__name__)


class RegionCoverageLedger(Protocol):
    def shared_button_names(self): ...
    def mark_clicked(self, region_id: str, name: str) -> None: ...
    def is_clicked(self, region_id: str, name: str) -> bool: ...


class ExplorationLedger(Protocol):
    def is_explored(self, name: str) -> bool: ...
    def is_explored_in_state(self, state_id: str, name: str) -> bool: ...


class FrontierDebugSink(Protocol):
    enabled: bool

    def record_candidate_breakdown(
        self, state_id: str, *, kept: Sequence[str], dropped: Sequence[Tuple[str, str]]
    ) -> None: ...


@dataclass(frozen=True)
class FrontierContext:
    state_data: Mapping[str, Mapping[str, Any]]
    region_registry: RegionCoverageLedger | None
    memory: ExplorationLedger
    explored_groups: MutableSet[Tuple[str, str]]
    debug_sink: FrontierDebugSink
    stateful_discover_only: bool
    record_abnormal_button: Callable[..., Any]
    is_abnormal_button: Callable[[str, Any], bool]
    stateful_scope_candidates: Callable[[str, List[Any]], List[Any]]
    is_generic_name: Callable[[str], bool]
    is_chrome_name: Callable[[str], bool]
    has_direct_edge: Callable[[str, str, str], bool] = (
        lambda _state_id, _name, _region_id: False)


def is_data_control(elem: Any) -> bool:
    """Return whether a non-navigation widget changes data without opening a surface."""
    category = " ".join((getattr(elem, "category", "") or "").casefold().split())
    if category in {"navigation", "nav"}:
        return False
    if elem.is_safe_stateful_surface():
        return False
    typ = " ".join((getattr(elem, "el_type", "") or "").lower().split())
    return typ in {
        "input", "textbox", "text field", "text_field", "checkbox",
        "radio", "radio button", "switch", "toggle", "slider",
        "combobox", "combo box", "select", "dropdown",
    }


def is_navigation_frontier_candidate(elem: Any) -> bool:
    """Return whether semantic category admits an element to executable work."""
    category = " ".join((getattr(elem, "category", "") or "").casefold().split())
    return category in {"navigation", "nav"}

def unvisited_candidates(state_id: str, context: FrontierContext) -> List[Any]:
    """All still-explorable elements on a state (unvisited, non-dangerous) —
    the pool the frontier scheduler picks from. Also drops elements whose function
    the cross-page memory already explored.

    VLM-first clickability (standing directive): a genuinely-DETECTED box is
    NOT pruned here just because its ``interactive`` flag is False. That flag
    is set from a shaky OCR/VLM guess that drifts on dense screens, and it was
    wrongly Falsing real bottom-nav tab-bar items (contacts: 'Fix & manage',
    'Phone contacts' got interactive=False → never enqueued → the deep
    Settings page behind 'Fix & manage' was never reached, coverage 15→4). We
    let the frontier scheduler decide what is worth clicking instead of
    trusting that flag. Noise is still filtered by
    the generic/blank-name and dangerous checks below; this only stops the
    OCR flag alone from amputating a detected, named control."""
    data = context.state_data.get(state_id)
    if not data:
        return []
    if data.get("is_system_dialog"):
        logger.info("skip candidates: %s is a system dialog (VLM is_system_dialog "
                    "label; not an app function)", state_id[:8])
        return []
    out: List[Any] = []
    # [spec A / Q3] DEBUG-agent in-place instrumentation: collect (name, reason)
    # for every element dropped from the explorable pool — the SAME reason the
    # engine actually uses (single source of truth, no drift). Only when the
    # debug sink is on; zero overhead otherwise. Emitted via
    # record_candidate_breakdown before each return so an early-stop is legible
    # ("root: 22 dropped by shared_global_explored").
    _dbg = context.debug_sink.enabled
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
    shared = (context.region_registry.shared_button_names()
              if context.region_registry else frozenset())
    for e in data["elements"]:
        _safe_stateful = e.is_safe_stateful_surface()
        # Emergency rollback only.  The default is to let safe function-set
        # toggles continue through state-axis budgeting and the independent
        # full-screen risk guard; explicitly enabling discover-only records
        # the capability as a terminal control without clicking it.
        if _safe_stateful and context.stateful_discover_only and not e.visited:
            context.record_abnormal_button(
                state_id,
                e,
                "stateful_risk_blocked",
                "exploration policy: safe reversible on/off toggles are "
                "discover-only on desktop (actuating them crashes the "
                "target window); the capability is recorded without a click",
                action=None,
            )
            _drop(e, "stateful_discover_only")
            continue
        # An appearance UID is not a coverage identity.  The same overflow
        # icon/switch crop legitimately recurs on different Page@Variants;
        # global UID retirement produced ``visited`` navigation controls
        # with no attempt or certifiable alias.  Node-local ``visited``,
        # state-scoped semantic memory, homogeneous groups, and stable shared
        # regions below are the only scheduling ledgers allowed to prune.
        if e.visited:
            _drop(e, "visited")
            continue
        if context.is_abnormal_button(state_id, e):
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
            context.record_abnormal_button(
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
            context.record_abnormal_button(
                state_id,
                e,
                "stateful_risk_blocked",
                "stateful control fails the safe reversible probe contract: "
                f"{contract}",
                action=None,
            )
            _drop(e, "stateful_risk_blocked")
            continue
        # Category is the sole semantic frontier gate. Toolkit types and
        # stateful fields cannot upgrade a shallow/display/unknown element.
        # This keeps form values such as weekday buttons in inventory while
        # preserving Create/Add and safe function-set navigation entries.
        if not is_navigation_frontier_candidate(e):
            e.visited = True
            _drop(e, "non_navigation_inventory")
            continue
        # Data/value widgets are capabilities of the current surface, not
        # links to additional surfaces.  Clicking them multiplies states by
        # every toggle/radio value and starves real navigation coverage.
        if is_data_control(e):
            e.visited = True
            _drop(e, "node_local_data_control")
            continue
        # Recovery controls are consumed only by VisualRouter._router_back.
            # Keeping them in the normal function pool lets the frontier scheduler
        # click Cancel/Close first and dismiss a modal before its tabs/body have
        # been explored.  ``back`` is a semantic VLM field, not a name heuristic.
        if getattr(e, "back", False):
            e.visited = True
            _drop(e, "recovery_only")
            continue
        # A selected/current tab or navigation item is already the visible
        # state.  Do not rely solely on the scheduler prompt to notice its visual
        # highlight: on parse/timeout failure the fallback picks candidate[0].
        if getattr(e, "selected", False) and not _safe_stateful:
            e.visited = True
            # Selection is target evidence ("Bedtime" identifies this page),
            # not evidence that this control was clicked from every shared host.
            # Marking it region-clicked here amputated Alarm -> Bedtime.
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
        # Region identity and functional coverage are separate ledgers.  A shared
        # block may reuse its visual/function definition globally, but an action
        # occurrence is covered only after THIS source state owns a verified edge.
        # This is essential for host-relative controls such as More/Close/Back.
        _source_needs_direct_edge = not context.has_direct_edge(
            state_id, e.name, _rid)
        if not _safe_stateful and _rid and context.region_registry \
                and context.region_registry.is_clicked(_rid, e.name) \
                and not _source_needs_direct_edge:
            e.visited = True
            _drop(e, "region_clicked")
            continue
        # Cross-frame homogeneous-group dedup: a group whose representative was
        # already explored on THIS state drops the rest AND survives re-detection
        # (stale uid/name that live-dedup misses — the backups/files app-list
        # spin). This is what makes the per-frame "one representative" persist.
        # ``group`` collapses parameterized content rows (alarms, songs, apps),
        # never sibling navigation destinations.  A VLM may legitimately tag
        # every bottom-nav tab as ``group=bottom_nav``; treating that as a
        # homogeneous list makes one verified tab silently retire Bedtime, etc.
        _g = (getattr(e, "group", "") or "").strip()
        if is_peer_navigation_role(getattr(e, "region", "") or ""):
            _g = ""
        if _g and (state_id, _g) in context.explored_groups:
            _drop(e, "group_explored")
            continue
        if e.is_dangerous():
            context.record_abnormal_button(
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
        if context.is_generic_name(e.name):
            e.visited = True
            _drop(e, "generic_name")
            continue
        if not _safe_stateful:
            if context.is_chrome_name(e.name) or \
                    " ".join((e.name or "").lower().split()) in shared:
                # Shared definition reuse is global, but source action coverage is
                # not.  A prior global hit can retire this occurrence only after
                # its own source has a verified direct edge.
                if context.memory.is_explored(e.name) \
                        and not _source_needs_direct_edge:
                    e.visited = True
                    _drop(e, "shared_global_explored")
                    continue
            elif context.memory.is_explored_in_state(state_id, e.name):
                e.visited = True
                _drop(e, "state_explored")
                continue
        out.append(e)
    out = context.stateful_scope_candidates(state_id, out)
    # Homogeneous-list collapse: items the VLM tagged with the SAME ``group``
    # (multiple alarms / contacts / songs — same kind, only the data differs)
    # are explored through ONE representative; the rest are marked visited so a
    # long list does not burn one click per row (they lead to the same kind of
    # detail page, which the state-identity judge merges anyway). The full set
    # still lives in the node's elements (capability inventory knows the list
    # exists); we just don't enqueue every row.
    if any((e.group or "").strip() for e in out):
        seen_groups: set[str] = set()
        collapsed: List[Any] = []
        for e in out:
            g = (getattr(e, "group", "") or "").strip()
            if is_peer_navigation_role(getattr(e, "region", "") or ""):
                g = ""
            if g and g in seen_groups:
                e.visited = True
                _drop(e, "group_collapsed")
                continue
            if g:
                seen_groups.add(g)
            collapsed.append(e)
        if _dbg:
            context.debug_sink.record_candidate_breakdown(
                state_id, kept=[x.name for x in collapsed], dropped=_dropped)
        return collapsed
    if _dbg:
        context.debug_sink.record_candidate_breakdown(
            state_id, kept=[x.name for x in out], dropped=_dropped)
    return out
