"""Thin orchestration loop for the modular exploration kernel."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
import time

from .actions import action_dict, is_android, to_primitive, validate_for_platform
from .agent import (
    CodexExplorerAgent,
    OpenAIAPIExplorerAgent,
    QwenExplorerAgent,
)
from .api_config import ExploreAPIConfig
from .anchors import (
    STRONG_VISIBLE_CHANGE_RATIO,
    capture_click_anchor,
    compare_action_effects,
    relocate_click_anchor,
    visible_change_ratio,
)
from .artifacts import ArtifactStore
from .bundle import compile_modular_bundle
from .contracts import (
    ActionRequest,
    AgentTurn,
    PageReport,
    PreviousActionReport,
)
from .inventory import apply_page_report
from .ledger import ExplorationLedger
from .location import bind_screen
from .models import (
    ActionAttempt,
    CanonicalOperation,
    Element,
    OPEN_OPERATION_STATES,
    OPEN_TASK_STATES,
    Operation,
    Task,
    Transition,
)
from .regions import (
    is_generic_operation_target,
    merge_operation_identity,
    merge_region_identity,
    region_card_similarity,
    shortlist_region_candidate_occurrences,
)
from .resume import apply_resume_location, locate_resume_position
from .scope import ScopeGuard
from .settlement import (
    SettlementContractError,
    resolve_action_operation,
    settle_completed_actions,
)
from .status import (
    current_operation_binding,
    current_page_record,
    known_graph,
    operation_identity_ref,
    pending_action_record,
    recent_actions,
    render_status_bar,
    semantic_exploration_focus,
)
from .tasks import (
    TaskScheduler,
    logical_task_count,
    task_source_states,
)
from .region_routes import (
    plan_region_route,
    refresh_transition_region_effects,
)


MAX_OPERATION_ATTEMPTS = 12
MAX_SURVEY_ATTEMPTS = 12
MAX_CONSECUTIVE_ACTION_REJECTIONS = 4
MAX_EXTERNAL_RECOVERY_ATTEMPTS = 3
MAX_NO_EFFECT_RECOVERY_ATTEMPTS = 2
MAX_NO_EFFECT_OPERATION_ATTEMPTS = 2
MAX_PAGE_RELATION_CONFLICTS = 4
MAX_PENDING_REPORT_CORRECTIONS = 2
UNCHANGED_CLICK_RATIO = 0.0001
DETOUR_POINT_REPEAT_RADIUS_1000 = 25.0
MATERIAL_REGION_MATCH_THRESHOLD = 0.72


@dataclass(frozen=True)
class ExplorationResult:
    status: str
    stop_reason: str
    actions_used: int
    model_turns: int
    output_root: str
    gaps: Sequence[str]


class ExplorationRuntime:
    """Own only episode boundaries; semantics stay in Agent reports."""

    def __init__(
        self,
        *,
        env: Any,
        app_name: str,
        platform: str,
        output_root: str,
        agent: QwenExplorerAgent,
        max_actions: int,
        desktop_window_owner: Any = None,
        relaunch_fn: Any = None,
        run_checkpoint: Any = None,
        package_versions: Optional[Mapping[str, str]] = None,
        seed_plan_digest: str = "",
        save_environment: Any = None,
        delete_environment: Any = None,
    ) -> None:
        self.env = env
        self.app_name = app_name
        self.platform = platform
        self.output_root = output_root
        self.agent = agent
        self.max_actions = int(max_actions)
        self.max_turns = max(12, self.max_actions * 4)
        self.ledger = ExplorationLedger()
        self.scheduler = TaskScheduler()
        self.run_checkpoint = run_checkpoint
        self.package_versions = dict(package_versions or {})
        self.seed_plan_digest = str(seed_plan_digest or "")
        self.save_environment = save_environment
        self.delete_environment = delete_environment
        self.artifacts = ArtifactStore(
            output_root,
            checkpoint_callback=(
                self._checkpoint_run_environment
                if run_checkpoint is not None else None),
        )
        self.scope = ScopeGuard(
            env=env,
            app_name=app_name,
            platform=platform,
            desktop_window_owner=desktop_window_owner,
            relaunch_fn=relaunch_fn,
        )
        self.pending_attempt_id = ""
        self.pending_before = b""
        self.pending_action_error = ""
        self.correction = ""
        self.actions_used = 0
        self.model_turns = 0
        self.rejection_task_id = ""
        self.rejection_issue = ""
        self.rejection_streak = 0
        self.last_context_task_id: Optional[str] = None
        self.confirmed_state_id = ""
        self.confirmed_screenshot = b""
        self.external_recovery_attempts = 0
        self.model_scope_conflicts = 0
        self.restart_recovery_task_id = ""
        self.restarted_recovery_task_ids: set[str] = set()
        self.resume_error = ""
        self.state_identity_rechecks: set[tuple[str, str]] = set()
        self.page_relation_conflict_counts: Dict[str, int] = {}
        self.pending_report_rejection_counts: Dict[str, int] = {}
        self.pending_report_correction: Dict[str, Any] = {}

    def _checkpoint_run_environment(self, ledger: ExplorationLedger) -> None:
        """Persist only a settled ledger beside its exact run-owned AVD state."""
        if (
            self.run_checkpoint is None
            or self.save_environment is None
            or self.delete_environment is None
        ):
            return
        self.run_checkpoint.save(
            ledger.snapshot(),
            app_id=self.app_name,
            package_versions=self.package_versions,
            seed_plan_digest=self.seed_plan_digest,
            save_environment=self.save_environment,
            delete_environment=self.delete_environment,
        )

    def restore(self, ledger_path: str, live_screenshot: bytes) -> bool:
        """Load a modular checkpoint and bind it to the current live frame."""
        self.resume_error = ""
        path = Path(ledger_path).resolve()
        expected = (self.artifacts.root / "exploration_ledger.json").resolve()
        if path != expected:
            self.resume_error = "resume ledger must be in the active output root"
            return False
        try:
            candidate = ExplorationLedger.load(path)
        except (OSError, TypeError, ValueError) as exc:
            self.resume_error = f"resume ledger unavailable: {type(exc).__name__}"
            return False
        located = locate_resume_position(
            ledger=candidate,
            artifacts=self.artifacts,
            live_screenshot=live_screenshot,
            agent=self.agent,
        )
        if not located.ok:
            self.resume_error = located.reason or "resume location unresolved"
            return False
        apply_resume_location(
            candidate, page_id=located.page_id, state_id=located.state_id,
            new_page=located.new_page)
        candidate.event(
            "resume_started",
            ledger_path=str(path),
            page_id=located.page_id,
            state_id=located.state_id,
            new_page=located.new_page,
            reason=located.reason,
        )
        self.ledger = candidate
        self.actions_used = len(candidate.attempts)
        self.pending_attempt_id = ""
        self.pending_before = b""
        self.confirmed_state_id = "" if located.new_page else located.state_id
        self.confirmed_screenshot = (
            b"" if located.new_page else bytes(live_screenshot))
        self.artifacts.archive_completion()
        self.artifacts.checkpoint(self.ledger)
        return True

    def _task_view(self, task: Optional[Task]) -> Dict[str, Any]:
        if task is None:
            if not self.ledger.current_state_id:
                return {
                    "kind": "survey_page",
                    "instruction": "首次识别当前 Page/State，并提交完整 page_report",
                }
            return {
                "kind": "completion_check",
                "instruction": (
                    "任务队列为空只表示已登记账本闭合。结束前再看最新截图："
                    "若仍有未登记的前景区块或操作，补交当前 State 的完整 "
                    "page_report；只有当前可见结构已经完整登记时才 finish=true。"
                ),
            }
        result: Dict[str, Any] = {
            "task_ref": task.task_id,
            "kind": task.kind,
            "source_state_ref": task.state_id,
            "current_page_ref": self.ledger.current_page_id,
            "current_state_ref": self.ledger.current_state_id,
            "attempt_count": task.attempt_count,
        }
        source_state = self.ledger.states.get(task.state_id)
        source_page = (
            self.ledger.pages.get(source_state.page_id)
            if source_state is not None else None
        )
        if source_page is not None:
            result["source_page_ref"] = source_page.page_id
            result["source_page_name"] = source_page.name
        if (task.kind == "survey_page"
                and self.ledger.current_state_id != task.state_id):
            result["instruction"] = (
                "当前已经离开本调查任务的来源状态。不要重复提交当前位置的 "
                "page_report；先令 page_report=null，但 screen 仍须按最新截图报告"
                "当前位置的 known Page/State。根据截图和已知页面图用 purpose=route "
                "返回 source_state_ref，operation_ref 留空；真实到达后再完成清点。"
            )
        elif task.kind == "survey_page":
            result["instruction"] = (
                "清点最新截图中的前景目标应用区块、ElementOperation 和 "
                "RegionOperation，不执行功能。首帧登记全部可见结构；滚动后只"
                "补报新发现或变化内容，已登记但离屏的内容无需复制。"
                "普通纵向 Region scroll 用 handling=record 登记能力，"
                "handling=survey 不是合法值；调查动作"
                "本身用 purpose=survey、空 operation_ref，不能留下重复 Operation 任务。"
                "只有最新截图有内容截断、滚动条、连续内容延伸或部分相邻内容"
                "时才执行 survey scroll；完整静态视图直接 survey_complete=true，"
                "不能用动作试探隐藏交互。"
                "survey_complete=true 时 action 必须为 null；若仍为 false，"
                "只能同时执行有截图证据的 survey/recover。"
                "若这是动作后出现的菜单、弹层、面板、展开区或选择模式，"
                "它是当前待清点结构；先完整登记，不能沿用旧 State 或先关闭。"
                "survey/recover 动作的 operation_ref 留空。"
            )
        if task.kind == "explore_operation":
            source_operation = self.ledger.operations.get(task.operation_id)
            source_states = sorted(task_source_states(self.ledger, task))
            current_binding = current_operation_binding(
                self.ledger, task.operation_id)
            operation = current_binding or source_operation
            region = self.ledger.regions.get(
                source_operation.region_id) if source_operation else None
            element = (
                self.ledger.elements.get(operation.element_id)
                if operation else None
            )
            result.update({
                "operation_ref": operation_identity_ref(
                    self.ledger, task.operation_id),
                "region_ref": (
                    source_operation.region_id if source_operation else ""),
                "element_ref": (
                    operation.element_id
                    if operation is not None
                    and (current_binding is not None
                         or self.ledger.current_state_id in source_states)
                    else ""),
                "region": region.name if region else "",
                "scope": operation.scope if operation else "",
                "element": element.name if element else "",
                "action": operation.action if operation else "",
                "direction": operation.direction if operation else "",
                "target": operation.target if operation else "",
                "known_reason": operation.reason if operation else "",
                "parameter_status": (
                    operation.parameter_status if operation else ""),
                "parameter_summary": (
                    operation.parameter_summary if operation else ""),
                "parameter_confirmation_required": bool(
                    operation is not None
                    and operation.parameter_status == "unknown"),
            })
            result["source_state_refs"] = source_states
            result["required_region_ref"] = (
                source_operation.region_id if source_operation else "")
            region_route = plan_region_route(
                self.ledger,
                current_state_id=self.ledger.current_state_id,
                target_region_id=(
                    source_operation.region_id if source_operation else ""),
                target_operation_id=(
                    source_operation.operation_id if source_operation else ""),
            )
            region_route["steps"] = [self._agent_region_route_step(
                step) for step in region_route.get("steps", [])]
            result["region_route"] = region_route
            binding_instruction = ""
            if current_binding is not None:
                owner_ref = (
                    current_binding.element_id
                    if current_binding.scope == "element"
                    else current_binding.region_id
                )
                binding_instruction = (
                    f"目标操作归属于 Region {current_binding.region_id}；"
                    f"当前 State 已有同一稳定 Operation 的可执行 owner_ref="
                    f"{owner_ref}。只使用这个当前绑定和最新截图定位；"
                    "Page/State 只提供可见上下文，不创建新的操作身份。"
                )
            if (current_binding is None
                    and self.ledger.current_state_id not in source_states):
                result["required_source_state_ref"] = (
                    task.state_id if task.state_id in source_states
                    else source_states[0] if source_states else task.state_id)
                region_route = result["region_route"]
                if (region_route.get("status") == "ready"
                        and region_route.get("steps")):
                    first = region_route["steps"][0]
                    result["instruction"] = (
                        "当前目标 Region binding 不在前景；Region 路线第一跳是 "
                        f"{first['source_region_ref']} 中的稳定 Operation "
                        f"{first['operation_ref']}（{first['target']}），当前可执行 "
                        f"owner_ref={first['owner_ref']}。"
                        "只在最新截图确认该 owner 可交互时执行；动作后必须"
                        "验证 expected_revealed_region_refs，再重新规划，不能"
                        "沿用旧坐标或用同 Region 的其他上下文按钮替代。"
                    )
                    return result
                if region_route.get("status") == "ambiguous":
                    result["instruction"] = (
                        "当前 Region 的同一命令在不同 Variant 有冲突效果，"
                        "不能猜测路线。请先依据最新截图清点或导航到有直接"
                        "Transition 证据的 Variant。"
                    )
                    return result
                result["instruction"] = (
                    "当前 State 不能完成这个操作任务；先根据截图和已知页面图"
                    "导航到准确的来源 State，确认该任务的本地 owner 可见后再执行。"
                    "同一 Region 在其他 State 中已经结束或已经选中的按钮，不能"
                    "替代当前任务。"
                )
            elif operation is not None and operation.status == "deferred":
                result["instruction"] = (
                    binding_instruction +
                    "其他可用任务已完成，现在重新检查这个曾被推后的操作。"
                    "若已可执行就直接执行；若仍缺前置，可先用 purpose=route "
                    "完成必要的局部准备，再执行原操作。若复查后确认没有可行"
                    "路线或前置，使用 current_task_result=failed 记录原因并释放"
                    "任务，不能再次 deferred。"
                )
            elif (operation is not None
                    and operation.parameter_status == "unknown"):
                result["instruction"] = (
                    binding_instruction +
                    "当前 Operation 的参数形式或代表值尚未确认。本轮只执行这一个已登记"
                    " owner 来打开选择器或参数表面；下一轮根据 before/after 在 "
                    "previous_action.parameter_info 填 none 或 observed 及简短自然语言"
                    "说明。普通同质参数只记录值域和一个代表，不逐项执行。"
                )
            else:
                result["instruction"] = (
                    binding_instruction +
                    "该操作已经由框架派发，本轮就是页面清单后的执行轮，"
                    "不要再等待下一轮派发。先在最新截图中确认精确目标可见且能直接"
                    "接收交互。若打开的菜单或模态弹层仍在前景，不执行其后的背景控件，"
                    "即使控件未被几何遮挡；先用 route/recover 关闭临时层。否则满足时"
                    "用 purpose=execute，不可见时先准备，不能沿用旧 State 的坐标。"
                )
        return result

    def _agent_region_route_step(
        self,
        step: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Hide local binding identity from the Region-led Agent view."""
        projected = dict(step)
        projected["operation_ref"] = str(
            projected.pop("canonical_operation_ref", "")
            or projected.get("operation_ref") or "")
        projected.pop("source_variant_ref", None)
        return projected

    def _context(self, task: Optional[Task], system_scope: str) -> Dict[str, Any]:
        graph = known_graph(self.ledger)
        task_id = task.task_id if task is not None else ""
        last_task_id = getattr(self, "last_context_task_id", None)
        if last_task_id not in {None, ""} and task_id != last_task_id:
            self.correction = ""
            self._clear_action_rejections()
        self.last_context_task_id = task_id
        correction = self.correction
        recheck_state_id = next((
            state_id
            for attempt_id, state_id in getattr(
                self, "state_identity_rechecks", set())
            if attempt_id == self.pending_attempt_id
        ), "")
        needs_route = bool(
            task is not None
            and not (task.kind == "explore_operation"
                     and current_operation_binding(
                         self.ledger, task.operation_id) is not None)
            and self.ledger.current_state_id not in task_source_states(
                self.ledger, task)
        )
        if not needs_route:
            graph["connections"] = []
        status_bar = render_status_bar(
            self.ledger,
            task,
            system_scope=system_scope,
            pending_attempt_id=self.pending_attempt_id,
            correction=correction,
            rejection_count=(
                self.rejection_streak
                if task is not None
                and task.task_id == self.rejection_task_id else 0
            ),
            rejection_limit=MAX_CONSECUTIVE_ACTION_REJECTIONS,
        )
        if self.pending_attempt_id:
            status_bar += (
                "\n- 页面清点证据：page_report 只根据图2；图1只用于"
                "结算，动作前页面的详细控件清单已省略。"
            )
        context = {
            "图片": (
                ["图1：待结算动作前完整截图", "图2：当前最新完整截图"]
                if self.pending_attempt_id else ["图1：当前最新完整截图"]
            ),
            "目标应用": self.app_name,
            "平台": self.platform,
            "状态栏": status_bar,
            "探索焦点": semantic_exploration_focus(self.ledger, task),
            "当前任务精确卡": self._task_view(task),
            "当前页面已登记内容": (
                {} if self.pending_attempt_id else current_page_record(
                    self.ledger)),
            "已知页面图": graph,
            "当前焦点动作回执": recent_actions(
                self.ledger, task_id=task.task_id if task else ""),
        }
        correction_card = dict(
            getattr(self, "pending_report_correction", {}) or {})
        if (correction_card
                and correction_card.get("pending_attempt_ref")
                == self.pending_attempt_id):
            context["合同纠正卡"] = correction_card
        if self.pending_attempt_id:
            context["待结算动作详情"] = pending_action_record(
                self.ledger, self.pending_attempt_id)
        if recheck_state_id:
            context["候选旧 State 已登记内容"] = current_page_record(
                self.ledger, state_id=recheck_state_id)
        return context

    @staticmethod
    def _report_error_fields(error: Exception) -> Dict[str, str]:
        if isinstance(error, SettlementContractError):
            return {
                "error_code": error.code,
                "field_path": error.field_path,
                "expected": error.expected,
                "received": error.received,
            }
        return {
            "error_code": "UNMAPPED_REPORT_CONTRACT_ERROR",
            "field_path": "previous_action",
            "expected": "owner-bound report accepted by settlement",
            "received": str(error)[:300],
        }

    def _force_release_pending_report(
        self,
        *,
        task: Optional[Task],
        screenshot: bytes,
        frame_ref: str,
        card: Dict[str, Any],
    ) -> None:
        attempt_id = self.pending_attempt_id
        attempt = self.ledger.attempts[attempt_id]
        actual_operation_ref = str(
            attempt.action.get("operation_ref") or "")
        reason = (
            f"同一 pending 报告连续 {card['correction_count']} 次未通过"
            f"合同（{card['error_code']} / {card['field_path']}）；"
            "框架丢弃无法绑定的声明，保留 before/action/after 并停止重复动作。"
        )
        safe_report = PreviousActionReport(
            attempt_ref=attempt_id,
            reason=reason,
        )
        safe_turn = AgentTurn(
            app_scope="target_app",
            strategy="合同纠正达到上限，保守释放 pending。",
            screen=None,
            previous_action=safe_report,
            page_report=None,
            action=None,
            current_task_result="",
            finish=False,
            reason=reason,
        )
        self._settle_pending(
            safe_turn,
            screenshot=screenshot,
            frame_ref=frame_ref,
        )
        operation = self.ledger.operations.get(actual_operation_ref)
        operation_task = (
            self.ledger.operation_task(actual_operation_ref)
            if operation is not None else None
        )
        if operation_task is not None and operation_task.status in {
                "pending", "active", "deferred"}:
            self.scheduler.settle(
                self.ledger, operation_task,
                result="failed", reason=reason)
        elif operation is not None and operation.status in {
                "pending", "active", "deferred"}:
            operation.status = "failed"
            operation.reason = reason
            operation.result = reason
        elif (operation is None
              and task is not None
              and task.status in {"pending", "active", "deferred"}):
            self.scheduler.settle(
                self.ledger, task, result="failed", reason=reason)
        self.ledger.event(
            "pending_report_correction_budget_exhausted",
            attempt_id=attempt_id,
            actual_operation_ref=actual_operation_ref,
            error_code=card["error_code"],
            field_path=card["field_path"],
            correction_count=card["correction_count"],
            reason=reason,
        )
        self.correction = (
            "上一 pending 报告纠正达到上限，框架已保守保存证据并释放；"
            "不得重复该 GUI 动作。请根据 fresh screenshot 继续其他任务。"
        )

    def _handle_pending_report_rejection(
        self,
        *,
        turn: AgentTurn,
        task: Optional[Task],
        error: Exception,
        screenshot: bytes,
        frame_ref: str,
    ) -> bool:
        attempt_id = self.pending_attempt_id
        counts = getattr(
            self, "pending_report_rejection_counts", {})
        count = counts.get(attempt_id, 0) + 1
        counts[attempt_id] = count
        self.pending_report_rejection_counts = counts
        fields = self._report_error_fields(error)
        card: Dict[str, Any] = {
            "pending_attempt_ref": attempt_id,
            **fields,
            "accepted_facts": [
                f"attempt_ref={attempt_id}",
                "GUI action already executed",
                "before/after screenshots are fixed",
            ],
            "required_change": (
                f"只修正 {fields['field_path']} 后重新提交 previous_action"),
            "forbidden": [
                "action must be null",
                "page_report must be null",
                "do not repeat the GUI action",
            ],
            "correction_count": count,
            "correction_limit": MAX_PENDING_REPORT_CORRECTIONS,
        }
        self.pending_report_correction = card
        self.ledger.event(
            "completed_action_report_rejected",
            attempt_id=attempt_id,
            error_code=fields["error_code"],
            field_path=fields["field_path"],
            expected=fields["expected"],
            received=fields["received"],
            correction_count=count,
            correction_limit=MAX_PENDING_REPORT_CORRECTIONS,
            reason=str(error)[:500],
        )
        if count < MAX_PENDING_REPORT_CORRECTIONS:
            self.correction = (
                f"待结算报告字段 {fields['field_path']} 未通过："
                f"期望 {fields['expected']}，收到 {fields['received']}。"
                "只修正 previous_action；action/page_report 必须为 null。"
            )
            return False
        self._force_release_pending_report(
            task=task,
            screenshot=screenshot,
            frame_ref=frame_ref,
            card=card,
        )
        return True

    def _handle_agent_decide_failure(
        self,
        *,
        task: Optional[Task],
        error: Exception,
        screenshot: bytes,
        frame_ref: str,
    ) -> bool:
        if not self.pending_attempt_id:
            return False
        counts = getattr(
            self, "pending_report_rejection_counts", {})
        counts[self.pending_attempt_id] = max(
            counts.get(self.pending_attempt_id, 0),
            MAX_PENDING_REPORT_CORRECTIONS - 1,
        )
        self.pending_report_rejection_counts = counts
        failed_turn = AgentTurn(
            app_scope="target_app",
            strategy="模型回复两次未通过 schema。",
            screen=None,
            previous_action=None,
            page_report=None,
            action=None,
            current_task_result="",
            finish=False,
            reason=str(error)[:500],
        )
        self._handle_pending_report_rejection(
            turn=failed_turn,
            task=task,
            error=error,
            screenshot=screenshot,
            frame_ref=frame_ref,
        )
        return True

    @staticmethod
    def _operation_match_key(value: Any) -> str:
        return " ".join(str(value or "").casefold().split())

    def _opportunistic_operation_candidates(self) -> List[Dict[str, str]]:
        attempt = self.ledger.attempts.get(self.pending_attempt_id)
        if attempt is None:
            return []
        action = str(attempt.action.get("kind") or "")
        target = str(attempt.action.get("target") or "")
        action_key = self._operation_match_key(action)
        target_key = self._operation_match_key(target)
        if not action_key or not target_key:
            return []
        primary_task = self.ledger.tasks.get(attempt.task_id)
        primary_operation = self.ledger.operations.get(
            primary_task.operation_id if primary_task else "")
        primary_canonical = (
            primary_operation.canonical_operation_id
            if primary_operation else "")
        candidates: List[Dict[str, str]] = []
        for identity in self.ledger.canonical_operations.values():
            if (identity.canonical_operation_id == primary_canonical
                    or self._operation_match_key(identity.action) != action_key
                    or self._operation_match_key(identity.target) != target_key):
                continue
            operation_ids = set(identity.operation_ids)
            tasks = [
                task for task in self.ledger.tasks.values()
                if task.kind == "explore_operation"
                and task.operation_id in operation_ids
                and task.status in {"pending", "active", "deferred", "failed"}
            ]
            if not tasks or any(
                    self.ledger.operations[operation_id].status == "verified"
                    for operation_id in operation_ids
                    if operation_id in self.ledger.operations):
                continue
            candidates.append({
                "canonical_operation_ref": identity.canonical_operation_id,
                "action": identity.action,
                "target": identity.target,
            })
            if len(candidates) == 3:
                break
        return candidates

    def _validate_opportunistic_satisfaction(
        self,
        report: Optional[Any],
    ) -> str:
        refs = tuple(
            report.satisfied_operation_refs if report is not None else ())
        if not refs:
            return ""
        if report.outcome != "success":
            return "顺路完成任务只接受 outcome=success 的真实动作证据。"
        if report.corrected_target:
            return "本轮更正了实际 target，不能再用旧 target 顺路完成其他任务。"
        offered = {
            item["canonical_operation_ref"]
            for item in self._opportunistic_operation_candidates()
        }
        unknown = [item for item in refs if item not in offered]
        if unknown:
            return (
                "satisfied_operation_refs 只能引用本轮提供的顺路候选；"
                "候选外编号：" + "、".join(unknown)
            )
        return ""

    def _settle_opportunistic_operations(
        self,
        report: Any,
        *,
        attempt: ActionAttempt,
    ) -> None:
        for canonical_ref in report.satisfied_operation_refs:
            identity = self.ledger.canonical_operations.get(canonical_ref)
            if identity is None:
                continue
            operation_ids = set(identity.operation_ids)
            satisfied_tasks = [
                task for task in self.ledger.tasks.values()
                if task.kind == "explore_operation"
                and task.operation_id in operation_ids
                and task.task_id != attempt.task_id
                and task.status in {"pending", "active", "deferred", "failed"}
            ]
            if not satisfied_tasks:
                continue
            reason = (
                f"真实动作 {attempt.attempt_id} 在其他任务途中顺路满足同一 "
                "CanonicalOperation；保留各 Stage 本地证据但不重复执行。"
            )
            for task in satisfied_tasks:
                task.status = "done"
                task.reason = reason
                operation = self.ledger.operations.get(task.operation_id)
                if (operation is not None
                        and operation.status in {
                            "pending", "active", "deferred"
                        }):
                    operation.status = "recorded"
            self.ledger.event(
                "canonical_operation_task_satisfied",
                canonical_operation_ref=canonical_ref,
                attempt_ref=attempt.attempt_id,
                primary_task_ref=attempt.task_id,
                task_refs=[task.task_id for task in satisfied_tasks],
                operation_refs=[task.operation_id for task in satisfied_tasks],
                reason=report.reason,
            )
        self._settle_same_page_exact_element_operations(
            report,
            attempt=attempt,
        )

    def _settle_same_page_exact_element_operations(
        self,
        report: Any,
        *,
        attempt: ActionAttempt,
    ) -> None:
        primary_ref = str(attempt.action.get("operation_ref") or "")
        primary = self.ledger.operations.get(primary_ref)
        primary_element = self.ledger.elements.get(
            primary.element_id if primary is not None else "")
        if (report.outcome != "success"
                or attempt.purpose != "execute"
                or primary is None
                or primary.status != "verified"
                or primary.scope != "element"
                or primary_element is None
                or primary.parameter_status == "unknown"
                or is_generic_operation_target(primary.target)):
            return

        def page_ids(operation: Operation) -> set[str]:
            result = set()
            for occurrence_id in operation.source_occurrence_ids:
                occurrence = self.ledger.occurrences.get(occurrence_id)
                state = self.ledger.states.get(
                    occurrence.state_id if occurrence is not None else "")
                if state is not None:
                    result.add(state.page_id)
            return result

        primary_pages = page_ids(primary)
        primary_signature = tuple(self._operation_match_key(value) for value in (
            primary.action,
            primary.scope,
            primary.direction,
            primary.target,
            primary_element.name,
        ))
        if not primary_pages:
            return
        satisfied_tasks = []
        for task in self.ledger.tasks.values():
            if (task.kind != "explore_operation"
                    or task.operation_id == primary.operation_id
                    or task.status not in {"pending", "active", "deferred"}):
                continue
            operation = self.ledger.operations.get(task.operation_id)
            element = self.ledger.elements.get(
                operation.element_id if operation is not None else "")
            if (operation is None
                    or operation.operation_id == primary.operation_id
                    or operation.status not in {"pending", "active", "deferred"}
                    or operation.scope != "element"
                    or element is None
                    or operation.parameter_status != primary.parameter_status
                    or not (page_ids(operation) & primary_pages)):
                continue
            signature = tuple(self._operation_match_key(value) for value in (
                operation.action,
                operation.scope,
                operation.direction,
                operation.target,
                element.name,
            ))
            if signature != primary_signature:
                continue
            operation.status = "recorded"
            operation.reason = (
                "同一 Page 的同名 Element 已有完全相同 Operation 的真实完成证据。")
            task.status = "done"
            task.reason = operation.reason
            if self.ledger.current_task_id == task.task_id:
                self.ledger.current_task_id = ""
            satisfied_tasks.append(task)
        if not satisfied_tasks:
            return
        self.ledger.event(
            "same_page_exact_element_operation_satisfied",
            attempt_ref=attempt.attempt_id,
            verified_operation_ref=primary.operation_id,
            task_refs=[task.task_id for task in satisfied_tasks],
            operation_refs=[task.operation_id for task in satisfied_tasks],
            reason=report.reason,
        )

    def _settle_pending(
        self,
        turn: AgentTurn,
        *,
        screenshot: bytes,
        frame_ref: str,
    ) -> None:
        if not self.pending_attempt_id or turn.previous_action is None:
            return
        attempt = self.ledger.attempts[self.pending_attempt_id]
        report = turn.previous_action
        unbound_action = not str(
            attempt.action.get("operation_ref") or "")
        ignored_unbound_completed_owners = False
        unbound_explicitly_incomplete = bool(
            unbound_action
            and any(
                not item.completed
                for item in (
                    tuple(report.element_actions)
                    + tuple(report.region_actions)
                )))
        if (unbound_action
                and any(
                    item.completed
                    for item in (
                        tuple(report.element_actions)
                        + tuple(report.region_actions)
                    ))):
            ignored_unbound_completed_owners = True
            report = replace(
                report,
                element_actions=(),
                region_actions=(),
                parameter_info=None,
            )
            self.ledger.event(
                "unbound_action_completed_owners_ignored",
                attempt_id=attempt.attempt_id,
                purpose=attempt.purpose,
                reason=(
                    "该动作没有绑定 Operation；误填的 completed owner 不参与"
                    "操作结算，保留前后截图判断动作是否产生可见变化。"),
            )
        if (not report.outcome
                and report.parameter_info is not None
                and not any(
                    item.completed
                    for item in (
                        tuple(report.element_actions)
                        + tuple(report.region_actions)
                    ))):
            report = replace(report, parameter_info=None)
            self.ledger.event(
                "parameter_info_ignored_without_completed_owner",
                attempt_id=attempt.attempt_id,
                reason=(
                    "没有 completed owner；参数信息不能绑定到 Operation，"
                    "本次先按可见结果结算。"
                ),
            )
        attempt.after_ref = self.artifacts.save_attempt_after(
            attempt.attempt_id, screenshot)
        settled_operation_refs: Sequence[str] = ()
        framework_settled = not report.outcome
        change_ratio = visible_change_ratio(self.pending_before, screenshot)
        delivery_error = str(
            getattr(self, "pending_action_error", "") or "")
        zero_movement_scroll = bool(
            str(attempt.action.get("kind") or "") == "scroll"
            and change_ratio is not None
            and change_ratio < 0.002
        )
        unchanged_click = bool(
            str(attempt.action.get("kind") or "") == "click"
            and change_ratio is not None
            and change_ratio <= UNCHANGED_CLICK_RATIO
        )
        if delivery_error:
            report = replace(
                report,
                element_actions=(),
                region_actions=(),
                parameter_info=None,
                outcome="no_effect",
                task_result="retry",
                visible_result=delivery_error,
            )
            self.ledger.event(
                "action_delivery_error_overrode_completion",
                attempt_id=attempt.attempt_id,
                action_kind=str(attempt.action.get("kind") or ""),
                error=delivery_error,
            )
        elif zero_movement_scroll or unchanged_click:
            report = replace(
                report,
                element_actions=(),
                region_actions=(),
                parameter_info=None,
                outcome="no_effect",
                task_result="retry",
                visible_result=report.reason,
            )
            self.ledger.event(
                ("scroll_no_movement_overrode_completion"
                 if zero_movement_scroll else
                 "click_no_movement_overrode_completion"),
                attempt_id=attempt.attempt_id,
                changed_pixel_ratio=round(change_ratio, 7),
            )
        elif framework_settled:
            settlement = settle_completed_actions(self.ledger, attempt, report)
            settled_operation_refs = settlement.operation_refs
            primary_operation_ref = str(
                attempt.action.get("operation_ref") or "")
            primary_completed = bool(
                primary_operation_ref
                and primary_operation_ref in settled_operation_refs)
            unbound_visible_effect = bool(
                unbound_action
                and (self.ledger.current_state_id != attempt.source_state_id
                     or ((ignored_unbound_completed_owners
                          or not unbound_explicitly_incomplete)
                         and change_ratio is not None
                         and change_ratio >= 0.002)))
            report = replace(
                report,
                outcome=(
                    "success" if (
                        settled_operation_refs or unbound_visible_effect) else
                    "no_effect" if change_ratio is not None
                    and change_ratio < 0.002 else "uncertain"
                ),
                task_result="completed" if primary_completed else "retry",
                visible_result=report.reason,
            )
        attempt.outcome = report.outcome
        attempt.visible_result = report.visible_result
        attempt.target_state_id = self.ledger.current_state_id
        task = self.ledger.tasks.get(attempt.task_id)
        transition_action = dict(attempt.action)
        if (report.corrected_target
                and report.outcome == "success"
                and attempt.purpose == "execute"
                and task is not None
                and task.kind == "explore_operation"):
            operation = self.ledger.operations.get(task.operation_id)
            if operation is not None and report.corrected_target != operation.target:
                old_target = operation.target
                for occurrence_id in operation.source_occurrence_ids:
                    self.ledger.ensure_occurrence_variant(occurrence_id)
                identity = self.ledger.ensure_operation_identity(
                    operation.operation_id)
                source_occurrences = [
                    oid for oid in operation.source_occurrence_ids
                    if self.ledger.occurrences[oid].state_id
                    == attempt.source_state_id
                ]
                other_occurrences = [
                    oid for oid in operation.source_occurrence_ids
                    if oid not in source_occurrences
                ]
                if source_occurrences and other_occurrences:
                    split_id = self.ledger.mint("operation")
                    split_operation = Operation(
                        operation_id=split_id,
                        region_id=operation.region_id,
                        action=operation.action,
                        target=old_target,
                        status="pending",
                        reason=operation.reason,
                        source_occurrence_ids=other_occurrences,
                        variant_id=self.ledger.occurrences[
                            other_occurrences[0]].variant_id,
                        canonical_operation_id=(
                            identity.canonical_operation_id),
                        scope=operation.scope,
                        element_id=operation.element_id,
                        direction=operation.direction,
                    )
                    self.ledger.operations[split_id] = split_operation
                    self.ledger.regions[operation.region_id].operation_ids.append(
                        split_id)
                    identity.operation_ids.append(split_id)
                    split_variant = self.ledger.region_variants.get(
                        split_operation.variant_id)
                    if (split_variant is not None
                            and split_id not in split_variant.operation_ids):
                        split_variant.operation_ids.append(split_id)
                    source_element = self.ledger.elements.get(
                        split_operation.element_id)
                    if source_element is not None:
                        if source_element.variant_id != split_operation.variant_id:
                            split_element_id = self.ledger.mint("element")
                            split_element = Element(
                                element_id=split_element_id,
                                region_id=source_element.region_id,
                                variant_id=split_operation.variant_id,
                                name=source_element.name,
                                source_occurrence_ids=list(other_occurrences),
                            )
                            self.ledger.elements[split_element_id] = split_element
                            self.ledger.regions[
                                split_element.region_id].element_ids.append(
                                    split_element_id)
                            if split_variant is not None:
                                split_variant.element_ids.append(split_element_id)
                            split_operation.element_id = split_element_id
                            source_element = split_element
                        source_element.operation_ids.append(split_id)
                    split_task_id = self.ledger.mint("task")
                    self.ledger.tasks[split_task_id] = Task(
                        task_id=split_task_id,
                        kind="explore_operation",
                        status="pending",
                        state_id=self.ledger.occurrences[
                            other_occurrences[0]].state_id,
                        operation_id=split_id,
                        reason=operation.reason,
                        created_seq=len(self.ledger.tasks) + 1,
                    )
                    operation.source_occurrence_ids = source_occurrences
                    operation.variant_id = self.ledger.occurrences[
                        source_occurrences[0]].variant_id
                if any(
                        item != operation.operation_id
                        for item in identity.operation_ids):
                    identity.operation_ids = [
                        item for item in identity.operation_ids
                        if item != operation.operation_id
                    ]
                    canonical_operation_id = self.ledger.mint(
                        "canonical_operation")
                    identity = CanonicalOperation(
                        canonical_operation_id=canonical_operation_id,
                        region_id=operation.region_id,
                        action=operation.action,
                        target=report.corrected_target,
                        operation_ids=[operation.operation_id],
                        scope=operation.scope,
                        direction=operation.direction,
                    )
                    self.ledger.canonical_operations[
                        canonical_operation_id] = identity
                    self.ledger.regions[
                        operation.region_id].canonical_operation_ids.append(
                            canonical_operation_id)
                    operation.canonical_operation_id = canonical_operation_id
                else:
                    identity.target = report.corrected_target
                operation.target = report.corrected_target
                transition_action["target"] = report.corrected_target
                self.ledger.event(
                    "operation_target_corrected",
                    operation_ref=operation.operation_id,
                    attempt_id=attempt.attempt_id,
                    old_target=old_target,
                    corrected_target=report.corrected_target,
                    reason=report.reason,
                )
        if (report.outcome == "success"
                and attempt.source_state_id
                and attempt.target_state_id
                and attempt.source_state_id != attempt.target_state_id
                and attempt.purpose in {
                    "execute", "route", "survey", "recover"
                }):
            transition_id = self.ledger.mint("transition")
            transition = Transition(
                transition_id=transition_id,
                source_state_id=attempt.source_state_id,
                target_state_id=attempt.target_state_id,
                attempt_id=attempt.attempt_id,
                action=transition_action,
                visible_result=report.visible_result,
            )
            self.ledger.transitions.append(transition)
            refresh_transition_region_effects(self.ledger, transition)
        if (task is not None
                and not framework_settled
                and attempt.purpose == "execute"
                and attempt.action.get("operation_ref") == task.operation_id):
            self.scheduler.settle(
                self.ledger,
                task,
                result=report.task_result,
                reason=report.reason,
            )
            self._reconcile_verified_operation_reuse(task.operation_id)
        for operation_ref in settled_operation_refs:
            if task is None or operation_ref != task.operation_id:
                self._reconcile_verified_operation_reuse(operation_ref)
        self._settle_opportunistic_operations(report, attempt=attempt)
        self.ledger.add_history(
            task_id=attempt.task_id,
            purpose=attempt.purpose,
            action=str(attempt.action.get("kind") or ""),
            target=str(transition_action.get("target") or ""),
            parameters=transition_action,
            result=report.visible_result + "；" + report.reason,
            source_state_id=attempt.source_state_id,
            target_state_id=attempt.target_state_id,
        )
        self.ledger.event(
            "action_settled",
            attempt_id=attempt.attempt_id,
            outcome=report.outcome,
            task_result=report.task_result,
            target_state_id=attempt.target_state_id,
            after_ref=frame_ref,
        )
        self._fail_repeated_no_effect_recovery(task)
        self._fail_repeated_no_effect_operation(task)
        self._fail_exhausted_task(task)
        self.state_identity_rechecks = {
            item for item in self.state_identity_rechecks
            if item[0] != attempt.attempt_id
        }
        getattr(self, "page_relation_conflict_counts", {}).pop(
            attempt.attempt_id, None)
        getattr(self, "pending_report_rejection_counts", {}).pop(
            attempt.attempt_id, None)
        if (getattr(self, "pending_report_correction", {}).get(
                "pending_attempt_ref") == attempt.attempt_id):
            self.pending_report_correction = {}
        self.pending_attempt_id = ""
        self.pending_before = b""
        self.pending_action_error = ""

    def _settle_page_relation_false_arrival(
        self,
        turn: AgentTurn,
        *,
        screenshot: bytes,
        frame_ref: str,
        issue: str,
    ) -> None:
        """Release a pending action after repeated Page proposal conflicts."""
        attempt_id = self.pending_attempt_id
        report = turn.previous_action
        if not attempt_id or report is None:
            return
        safe_report = replace(
            report,
            element_actions=(),
            region_actions=(),
            function_info=(),
            outcome="",
            task_result="",
            visible_result="",
            corrected_target="",
            satisfied_operation_refs=(),
            reason=(
                "连续 Page 关系冲突，框架按 false arrival 保留来源位置；"
                "不接受本轮 completed owner。"
            ),
        )
        self._settle_pending(
            replace(
                turn,
                previous_action=safe_report,
                page_report=None,
                action=None,
                current_task_result="",
                finish=False,
            ),
            screenshot=screenshot,
            frame_ref=frame_ref,
        )
        self.confirmed_state_id = ""
        self.confirmed_screenshot = b""
        self.ledger.event(
            "page_relation_conflict_budget_exhausted",
            attempt_id=attempt_id,
            conflict_count=MAX_PAGE_RELATION_CONFLICTS,
            outcome=self.ledger.attempts[attempt_id].outcome,
            reason=issue[:500],
        )

    def _fail_repeated_no_effect_recovery(
        self,
        task: Optional[Task],
    ) -> bool:
        if task is None or task.status != "active":
            return False
        count = 0
        for attempt in reversed(list(self.ledger.attempts.values())):
            if attempt.task_id != task.task_id:
                break
            if attempt.purpose != "recover" or attempt.outcome != "no_effect":
                break
            count += 1
        if count < MAX_NO_EFFECT_RECOVERY_ATTEMPTS:
            return False
        restarted = getattr(self, "restarted_recovery_task_ids", set())
        if (is_android(getattr(self, "platform", "desktop"))
                and task.task_id not in restarted):
            self.restart_recovery_task_id = task.task_id
            self.ledger.event(
                "recovery_process_restart_requested",
                task_id=task.task_id,
                operation_id=task.operation_id,
                attempt_count=count,
                reason=(
                    "连续 recover 无可见效果；下一步执行不清数据的 "
                    "force-stop + relaunch。"
                ),
            )
            return False
        reason = (
            f"当前任务连续 {count} 次真实 recover 均无可见效果；"
            "且不清数据的进程重启后仍未恢复；保留 failed gap 并继续其他任务。"
        )
        self.scheduler.settle(
            self.ledger, task, result="failed", reason=reason)
        self.ledger.event(
            "recovery_no_effect_budget_exhausted",
            task_id=task.task_id,
            operation_id=task.operation_id,
            attempt_count=count,
            reason=reason,
        )
        return True

    def _perform_requested_restart(self) -> Dict[str, Any]:
        task_id = str(getattr(self, "restart_recovery_task_id", "") or "")
        if not task_id:
            return {}
        self.restart_recovery_task_id = ""
        self.restarted_recovery_task_ids.add(task_id)
        observation = self.scope.restart_preserving_data()
        self.confirmed_state_id = ""
        self.confirmed_screenshot = b""
        self.correction = (
            "连续恢复动作无效，框架已关闭目标应用进程并在保留数据的情况下"
            "重新打开；请只根据这张 fresh screenshot 重新识别当前位置。"
        )
        self.ledger.event(
            "recovery_process_restarted",
            task_id=task_id,
            reason="force-stop + relaunch without pm clear",
        )
        return dict(observation or {})

    def _fail_repeated_no_effect_operation(
        self,
        task: Optional[Task],
    ) -> bool:
        if (task is None or task.status != "active"
                or task.kind != "explore_operation" or not task.operation_id):
            return False
        focus_operation = self.ledger.operations.get(task.operation_id)
        focus_canonical = (
            focus_operation.canonical_operation_id
            if focus_operation is not None else "")
        latest = next((
            attempt for attempt in reversed(list(self.ledger.attempts.values()))
            if attempt.task_id == task.task_id
            and attempt.purpose == "execute"
        ), None)
        if latest is None or latest.outcome != "no_effect":
            return False
        actual_operation_id = str(
            latest.action.get("operation_ref") or "")
        actual_operation = self.ledger.operations.get(actual_operation_id)

        def same_focus_operation(operation_id: str) -> bool:
            if operation_id == task.operation_id:
                return True
            operation = self.ledger.operations.get(operation_id)
            return bool(
                focus_canonical
                and operation is not None
                and operation.canonical_operation_id == focus_canonical
            )

        if not same_focus_operation(actual_operation_id):
            return False
        source_state_id = latest.source_state_id
        count = 0
        for attempt in reversed(list(self.ledger.attempts.values())):
            if (attempt.task_id == task.task_id
                    and attempt.purpose == "execute"
                    and attempt.source_state_id == source_state_id
                    and same_focus_operation(str(
                        attempt.action.get("operation_ref") or ""))
                    and attempt.outcome == "no_effect"):
                count += 1
        if count < MAX_NO_EFFECT_OPERATION_ATTEMPTS:
            return False
        canonical_operation_id = (
            actual_operation.canonical_operation_id
            if actual_operation is not None else focus_canonical)
        reason = (
            f"同一规范 Operation 已在 State {source_state_id} 的 fresh-frame "
            f"grounding 后执行 {count} 次，"
            "仍无可见直接效果；记录为 grounding 或应用校验 gap，"
            "不再把无效点击标记为成功。"
        )
        self.scheduler.settle(
            self.ledger, task, result="failed", reason=reason)
        self.ledger.event(
            "operation_no_effect_retry_exhausted",
            task_id=task.task_id,
            operation_id=task.operation_id,
            actual_operation_id=actual_operation_id,
            canonical_operation_id=canonical_operation_id,
            source_state_id=source_state_id,
            attempt_count=count,
            reason=reason,
        )
        return True

    def _fail_exhausted_task(self, task: Optional[Task]) -> bool:
        if task is None or task.status != "active":
            return False
        if task.kind == "explore_operation":
            limit = MAX_OPERATION_ATTEMPTS
            event_kind = "operation_attempt_budget_exhausted"
            subject = "当前操作"
        elif task.kind == "survey_page":
            limit = MAX_SURVEY_ATTEMPTS
            event_kind = "survey_attempt_budget_exhausted"
            subject = "当前页面调查"
        else:
            return False
        if task.attempt_count < limit:
            return False
        reason = (
            f"{subject}已执行 {task.attempt_count} 次真实动作仍未完成；"
            "为避免单个任务耗尽全局动作预算，记录为 failed 并继续其他任务。"
        )
        self.scheduler.settle(
            self.ledger, task, result="failed", reason=reason)
        self.ledger.event(
            event_kind,
            task_id=task.task_id,
            attempt_count=task.attempt_count,
            reason=reason,
            **({"operation_id": task.operation_id}
               if task.operation_id else {}),
        )
        return True

    def _clear_action_rejections(self) -> None:
        self.rejection_task_id = ""
        self.rejection_issue = ""
        self.rejection_streak = 0

    def _record_action_rejection(
        self,
        task: Optional[Task],
        issue: str,
    ) -> bool:
        task_id = task.task_id if task is not None else ""
        count = 0
        if task is not None and task.kind == "explore_operation":
            if self.rejection_task_id == task_id:
                self.rejection_streak += 1
            else:
                self.rejection_task_id = task_id
                self.rejection_streak = 1
            self.rejection_issue = issue
            count = self.rejection_streak
        else:
            self._clear_action_rejections()
        self.correction = issue
        self.ledger.event(
            "action_rejected",
            task_id=task_id,
            reason=issue,
            consecutive_count=count,
        )
        if (task is None
                or task.kind != "explore_operation"
                or count < MAX_CONSECUTIVE_ACTION_REJECTIONS):
            return False
        reason = (
            f"当前操作连续 {count} 次收到框架动作纠正仍无真实进展；"
            "为避免拒绝循环，记录为 failed 并继续其他任务。"
        )
        self.scheduler.settle(
            self.ledger, task, result="failed", reason=reason)
        self.ledger.event(
            "operation_rejection_budget_exhausted",
            task_id=task.task_id,
            operation_id=task.operation_id,
            consecutive_count=count,
            reason=reason,
        )
        self._clear_action_rejections()
        self.correction = ""
        return True

    def _region_identity_payload(
        self,
        *,
        state_id: str,
        current_region_ids: Sequence[str],
        current_screenshot: bytes,
    ) -> tuple[Dict[str, Any], List[bytes], set[str]]:
        payload: Dict[str, Any] = {
            "current_regions": [],
            "known_region_candidates": [],
            "source_transition": None,
        }
        for occurrence in self.ledger.state_occurrences(state_id):
            if occurrence.region_id not in current_region_ids:
                continue
            region = self.ledger.regions[occurrence.region_id]
            payload["current_regions"].append({
                "current_region_ref": region.region_id,
                "current_variant_ref": occurrence.variant_id,
                "name": occurrence.name,
                "summary": occurrence.summary,
                "operations": [{
                    "operation_ref": item.operation_id,
                    "canonical_operation_ref": (
                        item.canonical_operation_id),
                    "action": item.action,
                    "target": item.target,
                    "scope": item.scope,
                    "element": (
                        self.ledger.elements[item.element_id].name
                        if item.element_id in self.ledger.elements else ""),
                    "direction": item.direction,
                    "parameter_status": item.parameter_status,
                    "parameter_summary": item.parameter_summary,
                    "verified_result": self._verified_operation_result(
                        operation_id=item.operation_id,
                        state_id=state_id,
                    ),
                }
                    for item in self.ledger.occurrence_operations(
                        occurrence.occurrence_id)],
            })
        screenshots = [current_screenshot]
        state_image_number: Dict[str, int] = {}
        allowed: set[str] = set()
        shortlisted = shortlist_region_candidate_occurrences(
            self.ledger,
            state_id=state_id,
            current_region_ids=current_region_ids,
        )
        source_candidate: Optional[tuple[str, str]] = None
        for transition in reversed(self.ledger.transitions):
            if transition.target_state_id != state_id:
                continue
            attempt = self.ledger.attempts.get(transition.attempt_id)
            if attempt is None:
                continue
            operation_ref = str(attempt.action.get("operation_ref") or "")
            operation = self.ledger.operations.get(operation_ref)
            if operation is None:
                continue
            source_occurrence = next((
                self.ledger.occurrences[occurrence_id]
                for occurrence_id in operation.source_occurrence_ids
                if (occurrence_id in self.ledger.occurrences
                    and self.ledger.occurrences[occurrence_id].state_id
                    == attempt.source_state_id)
            ), None)
            if source_occurrence is None:
                continue
            source_candidate = (
                operation.region_id, source_occurrence.occurrence_id)
            payload["source_transition"] = {
                "attempt_ref": attempt.attempt_id,
                "source_state_ref": attempt.source_state_id,
                "target_state_ref": state_id,
                "source_region_ref": operation.region_id,
                "operation_ref": operation.operation_id,
                "action": operation.action,
                "target": operation.target,
                "visible_result": (
                    attempt.visible_result or transition.visible_result),
            }
            break
        if source_candidate is not None:
            shortlisted = [source_candidate] + [
                item for item in shortlisted if item[0] != source_candidate[0]
            ]
        for region_id, occurrence_id in shortlisted:
            region = self.ledger.regions[region_id]
            occurrence = self.ledger.occurrences[occurrence_id]
            candidate_state = self.ledger.states[occurrence.state_id]
            if candidate_state.state_id not in state_image_number:
                try:
                    candidate_image = self.artifacts.read(
                        candidate_state.screenshot_ref)
                except OSError:
                    continue
                screenshots.append(candidate_image)
                state_image_number[candidate_state.state_id] = len(screenshots)
            candidate_page = self.ledger.pages[candidate_state.page_id]
            visible_operations = self.ledger.occurrence_operations(
                occurrence.occurrence_id)
            visible_operation_ids = {
                item.operation_id for item in visible_operations}
            catalog_operations: List[Operation] = []
            seen_canonical_refs: set[str] = set()
            for item in (
                    visible_operations + self.ledger.region_operations(region_id)):
                canonical_ref = (
                    item.canonical_operation_id or item.operation_id)
                if canonical_ref in seen_canonical_refs:
                    continue
                seen_canonical_refs.add(canonical_ref)
                catalog_operations.append(item)
            payload["known_region_candidates"].append({
                "known_region_ref": region.region_id,
                "known_variant_ref": occurrence.variant_id,
                "image": f"图{state_image_number[candidate_state.state_id]}",
                "page": candidate_page.name,
                "state": candidate_state.name,
                "name": region.name,
                "summary": region.summary,
                "operations": [{
                    "operation_ref": item.operation_id,
                    "canonical_operation_ref": (
                        item.canonical_operation_id),
                    "action": item.action,
                    "target": item.target,
                    "scope": item.scope,
                    "element": (
                        self.ledger.elements[item.element_id].name
                        if item.element_id in self.ledger.elements else ""),
                    "direction": item.direction,
                    "parameter_status": item.parameter_status,
                    "parameter_summary": item.parameter_summary,
                    "verified_result": (
                        self._verified_operation_result(
                            operation_id=item.operation_id,
                            state_id=candidate_state.state_id)
                        if item.operation_id in visible_operation_ids else ""),
                    "visible_in_candidate_state": (
                        item.operation_id in visible_operation_ids),
                }
                    for item in catalog_operations],
            })
            allowed.add(region.region_id)
        self.ledger.event(
            "region_identity_candidates_shortlisted",
            state_id=state_id,
            current_region_count=len(current_region_ids),
            candidate_region_count=len(payload["known_region_candidates"]),
            candidate_state_count=len(state_image_number),
            candidate_state_limit=2,
            source_candidate_included=source_candidate is not None,
        )
        return payload, screenshots, allowed

    def _page_card(self, page_id: str, *, tier: str) -> Dict[str, Any]:
        page = self.ledger.pages[page_id]
        region_ids: List[str] = []
        state_rows = []
        for state in self.ledger.page_states(page_id):
            state_rows.append({
                "state_ref": state.state_id,
                "name": state.name,
                "summary": state.summary,
            })
            for occurrence in self.ledger.state_occurrences(state.state_id):
                if occurrence.region_id not in region_ids:
                    region_ids.append(occurrence.region_id)
        regions = []
        for region_id in region_ids:
            region = self.ledger.regions[region_id]
            operations = []
            seen = set()
            for operation in self.ledger.region_canonical_operations(region_id):
                signature = (
                    operation.action, operation.target,
                    operation.scope, operation.direction)
                if signature in seen:
                    continue
                seen.add(signature)
                operations.append({
                    "action": operation.action,
                    "target": operation.target,
                    "scope": operation.scope,
                    "direction": operation.direction,
                })
            regions.append({
                "name": region.name,
                "summary": region.summary,
                "operations": operations,
            })
        return {
            "page_ref": page.page_id,
            "name": page.name,
            "summary": page.summary,
            "tier": tier,
            "states": state_rows,
            "regions": regions,
        }

    def _page_relation_payload(self, turn: AgentTurn) -> tuple[Dict[str, Any], set[str]]:
        attempt = self.ledger.attempts[self.pending_attempt_id]
        source_state = self.ledger.states[attempt.source_state_id]
        source_page_id = source_state.page_id
        neighbor_page_ids: List[str] = []
        for transition in self.ledger.transitions:
            if transition.source_state_id == source_state.state_id:
                target = self.ledger.states.get(transition.target_state_id)
            elif transition.target_state_id == source_state.state_id:
                target = self.ledger.states.get(transition.source_state_id)
            else:
                continue
            if (target is not None and target.page_id != source_page_id
                    and target.page_id not in neighbor_page_ids):
                neighbor_page_ids.append(target.page_id)
        ordered_page_ids = [source_page_id]
        ordered_page_ids.extend(neighbor_page_ids)
        ordered_page_ids.extend(
            page_id for page_id in self.ledger.pages
            if page_id not in ordered_page_ids)
        candidates = [
            self._page_card(
                page_id,
                tier=("source" if page_id == source_page_id
                      else "neighbor" if page_id in neighbor_page_ids
                      else "global"),
            )
            for page_id in ordered_page_ids
        ]
        report_regions = []
        for region in (turn.page_report.regions if turn.page_report else []):
            report_regions.append({
                "name": region.name,
                "summary": region.summary,
                "operations": self._reported_region_operations(region),
            })
        previous = turn.previous_action
        payload = {
            "source": {
                "page_ref": source_page_id,
                "page_name": self.ledger.pages[source_page_id].name,
                "state_ref": source_state.state_id,
                "state_name": source_state.name,
            },
            "opening_action": {
                "target": attempt.action.get("target", ""),
                "purpose": attempt.purpose,
                "visible_result": (
                    previous.visible_result if previous is not None else ""),
            },
            "current_proposal": {
                "identity": turn.screen.identity,
                "page_ref": turn.screen.page_ref,
                "page_name": turn.screen.page_name,
                "page_summary": turn.screen.page_summary,
                "state_name": turn.screen.state_name,
                "state_summary": turn.screen.state_summary,
                "regions": report_regions,
            },
            "candidate_pages": candidates,
        }
        return payload, set(ordered_page_ids)

    def _page_relation_issue(self, turn: AgentTurn) -> str:
        payload, allowed = self._page_relation_payload(turn)
        try:
            result = self.agent.resolve_page(payload=payload)
        except (OSError, TypeError, ValueError) as exc:
            self.ledger.event(
                "page_relation_unresolved",
                attempt_id=self.pending_attempt_id,
                reason=str(exc)[:500],
            )
            return (
                "Page 文字关系判断暂时不可用；待结算动作保持不变。请根据"
                "当前主要功能目的、顶层导航选择和已知 Page 图重新判断，"
                "不要仅凭共享应用外壳选择 Page。"
            )
        relation = str(result.get("relation") or "").strip()
        matched = str(result.get("matched_page_ref") or "").strip()
        proposed_name = str(result.get("proposed_page_name") or "").strip()
        reason = str(result.get("reason") or "").strip()
        if relation not in {"same_page", "different_page", "uncertain"}:
            raise ValueError("page relation is invalid")
        if matched and matched not in allowed:
            raise ValueError("page relation references an unknown Page")
        if not reason:
            raise ValueError("page relation reason is required")
        source_page_ref = str(payload["source"]["page_ref"] or "")
        if relation == "different_page" and matched == source_page_ref:
            self.ledger.event(
                "page_relation_source_ref_cleared",
                attempt_id=self.pending_attempt_id,
                source_page_ref=source_page_ref,
                proposed_page_name=proposed_name,
                reason=(
                    "different_page 不能同时匹配来源 Page；保留不同页面结论，"
                    "清空自相矛盾的来源引用。"),
            )
            matched = ""
        self.ledger.event(
            "page_relation_reviewed",
            attempt_id=self.pending_attempt_id,
            relation=relation,
            matched_page_ref=matched,
            proposed_page_name=proposed_name,
            reason=reason,
        )
        if relation == "uncertain":
            return (
                "当前主要 Page 仍不确定，待结算动作保持不变。请根据顶层"
                f"导航、主要内容功能和以下判断重新报告：{reason}"
            )
        if relation == "same_page":
            if not matched:
                raise ValueError("same_page requires matched_page_ref")
            if turn.screen.identity == "new_page" or turn.screen.page_ref != matched:
                page = self.ledger.pages[matched]
                return (
                    f"文字 Page 关系确认当前仍属于 {matched}（{page.name}），"
                    "不能登记为另一个 Page。请在该 Page 下根据当前结构改报 "
                    "identity=known 或 new_state，并使用正确 page_ref。"
                )
            return ""
        if matched:
            if (turn.screen.identity in {"known", "new_state"}
                    and turn.screen.page_ref == matched):
                return ""
            page = self.ledger.pages[matched]
            return (
                f"文字 Page 关系确认当前主要目的属于另一个已知 Page "
                f"{matched}（{page.name}），不是 {turn.screen.page_ref or 'NEW'}。"
                "请用该 page_ref 重新判断 known/new_state；待结算动作保持不变。"
            )
        if turn.screen.identity == "new_page":
            return ""
        name = proposed_name or turn.screen.state_name or "新的主要功能页面"
        return (
            f"文字 Page 关系确认当前主要功能目的与候选 Page 均不同，不能"
            f"作为 {turn.screen.page_ref} 的新 State。请改报 identity=new_page、"
            f"page_ref=''、state_ref=''，建议页面名“{name}”；待结算动作保持不变。"
        )

    @staticmethod
    def _reported_region_operations(region: Any) -> List[Dict[str, str]]:
        operations = [{
            "action": operation.action,
            "target": operation.target,
            "scope": "element",
            "direction": operation.direction,
        }
            for element in region.elements
            for operation in element.operations
        ]
        operations.extend({
            "action": operation.action,
            "target": operation.target,
            "scope": "region",
            "direction": operation.direction,
        } for operation in region.region_operations)
        return operations

    @staticmethod
    def _page_report_adds_known_binding(
        ledger: ExplorationLedger,
        *,
        state_id: str,
        report: PageReport,
    ) -> bool:
        occurrences = {
            item.region_id: item
            for item in ledger.state_occurrences(state_id)
        }
        for region in report.regions:
            occurrence = occurrences.get(region.region_ref)
            if occurrence is None:
                continue
            for element in region.elements:
                reported_refs = {
                    item.operation_ref for item in element.operations
                    if item.operation_ref
                }
                if not reported_refs:
                    continue
                known_element = ledger.elements.get(element.element_ref)
                if known_element is None:
                    return True
                known_refs = {
                    operation_identity_ref(ledger, item.operation_id)
                    for item in ledger.element_operations(
                        known_element.element_id)
                }
                if not reported_refs.issubset(known_refs):
                    return True
            reported_region_refs = {
                item.operation_ref for item in region.region_operations
                if item.operation_ref
            }
            known_region_refs = {
                operation_identity_ref(ledger, item.operation_id)
                for item in ledger.occurrence_operations(
                    occurrence.occurrence_id)
                if item.scope == "region"
            }
            if not reported_region_refs.issubset(known_region_refs):
                return True
        return False

    @classmethod
    def _page_report_materially_differs(
        cls,
        ledger: ExplorationLedger,
        *,
        state_id: str,
        report: PageReport,
    ) -> bool:
        existing = ledger.state_occurrences(state_id)
        if not existing:
            return bool(report.regions)
        for proposed in report.regions:
            exact_occurrence = next((
                occurrence for occurrence in existing
                if occurrence.region_id == proposed.region_ref
            ), None) if proposed.region_ref else None
            if exact_occurrence is not None:
                for element in proposed.elements:
                    known_element = ledger.elements.get(element.element_ref)
                    if (known_element is None
                            or known_element.variant_id
                            != exact_occurrence.variant_id):
                        return True
                    known_actions = {
                        (item.action, item.direction)
                        for item in ledger.element_operations(
                            known_element.element_id)
                    }
                    if any(
                            (item.action, item.direction) not in known_actions
                            for item in element.operations):
                        return True
                known_region_actions = {
                    (item.action, item.direction)
                    for item in ledger.occurrence_operations(
                        exact_occurrence.occurrence_id)
                    if item.scope == "region"
                }
                if any(
                        (item.action, item.direction)
                        not in known_region_actions
                        for item in proposed.region_operations):
                    return True
            proposed_operations = cls._reported_region_operations(proposed)
            best = max((
                region_card_similarity(
                    left_name=proposed.name,
                    left_summary=proposed.summary,
                    left_operations=proposed_operations,
                    right_name=occurrence.name,
                    right_summary=occurrence.summary,
                    right_operations=ledger.occurrence_operations(
                        occurrence.occurrence_id),
                )
                for occurrence in existing
            ), default=0.0)
            if best < MATERIAL_REGION_MATCH_THRESHOLD:
                return True
        return False

    def _verified_operation_result(
        self,
        *,
        operation_id: str,
        state_id: str,
    ) -> str:
        for attempt in reversed(list(self.ledger.attempts.values())):
            if (attempt.source_state_id == state_id
                    and attempt.purpose == "execute"
                    and attempt.outcome == "success"
                    and attempt.action.get("operation_ref") == operation_id
                    and attempt.visible_result):
                return attempt.visible_result
        return ""

    def _verified_operation_attempt(
        self,
        operation_id: str,
    ) -> Optional[ActionAttempt]:
        for attempt in reversed(list(self.ledger.attempts.values())):
            if (attempt.purpose == "execute"
                    and attempt.outcome == "success"
                    and attempt.action.get("operation_ref") == operation_id
                    and attempt.visible_result
                    and attempt.after_ref):
                return attempt
        return None

    def _reconcile_verified_operation_reuse(
        self,
        operation_id: str,
    ) -> None:
        current = self.ledger.operations.get(operation_id)
        if (current is None
                or current.status != "verified"
                or not current.reuse_candidate_operation_id):
            return
        known_id = current.reuse_candidate_operation_id
        known = self.ledger.operations.get(known_id)
        current_attempt = self._verified_operation_attempt(operation_id)
        known_attempt = self._verified_operation_attempt(known_id)
        if (known is None
                or known.status != "verified"
                or current_attempt is None
                or known_attempt is None):
            return
        try:
            effect = compare_action_effects(
                self.artifacts.read(known_attempt.before_ref),
                self.artifacts.read(known_attempt.after_ref),
                self.artifacts.read(current_attempt.before_ref),
                self.artifacts.read(current_attempt.after_ref),
            )
        except OSError:
            return
        if not effect.accepted:
            current.reuse_candidate_operation_id = ""
            self.ledger.event(
                "operation_reuse_visual_effect_unresolved",
                current_operation_id=operation_id,
                known_operation_id=known_id,
                score=round(effect.score, 4),
                edge_score=round(effect.edge_score, 4),
                area_ratio=round(effect.area_ratio, 4),
                reason="两次真实点击的主要可见变化不能程序性确认相同",
            )
            return
        self.ledger = merge_operation_identity(
            self.ledger,
            current_operation_id=operation_id,
            known_operation_id=known_id,
            reason=(
                "区块复核已提出候选配对，且两边真实点击的主要可见变化"
                f"一致（gray={effect.score:.3f}, edge={effect.edge_score:.3f}）"
            ),
        )

    def _replayable_route_transition(
        self,
        *,
        task: Task,
    ) -> Optional[Transition]:
        current = self.ledger.current_state_id
        targets = task_source_states(self.ledger, task)
        if not current or current in targets or not targets:
            return None
        adjacency: Dict[str, List[Transition]] = {}
        for transition in self.ledger.transitions:
            attempt = self.ledger.attempts.get(transition.attempt_id)
            if (attempt is None
                    or attempt.outcome != "success"
                    or not attempt.anchor_ref
                    or len(attempt.anchor_offset_px) != 2
                    or transition.action.get("kind") != "click"):
                continue
            adjacency.setdefault(transition.source_state_id, []).append(
                transition)
        queue = deque([current])
        first_hop: Dict[str, Transition] = {}
        seen = {current}
        while queue:
            source = queue.popleft()
            for transition in adjacency.get(source, []):
                target = transition.target_state_id
                if target in seen:
                    continue
                seen.add(target)
                first_hop[target] = (
                    transition if source == current else first_hop[source])
                if target in targets:
                    return first_hop[target]
                queue.append(target)
        return None

    def _visual_anchor_route_action(
        self,
        *,
        task: Task,
        screenshot: bytes,
    ) -> Optional[ActionRequest]:
        if (self.confirmed_state_id != self.ledger.current_state_id
                or not self.confirmed_screenshot
                or screenshot != self.confirmed_screenshot):
            return None
        transition = self._replayable_route_transition(task=task)
        if transition is None:
            return None
        attempt = self.ledger.attempts[transition.attempt_id]
        try:
            anchor = self.artifacts.read(attempt.anchor_ref)
        except OSError:
            return None
        match = relocate_click_anchor(
            anchor,
            attempt.anchor_offset_px,
            screenshot,
        )
        if match is None:
            return None
        action = ActionRequest(
            kind="click",
            purpose="route",
            target=str(transition.action.get("target") or "已验证路线入口"),
            point_1000=match.point_1000,
            text="",
            direction="",
            amount=650,
            operation_ref="",
        )
        if self._validate_action(task, action):
            return None
        self.ledger.event(
            "visual_anchor_route_replayed",
            task_id=task.task_id,
            source_state_id=transition.source_state_id,
            expected_target_state_id=transition.target_state_id,
            original_attempt_id=attempt.attempt_id,
            point_1000=list(match.point_1000),
            score=round(match.score, 4),
            margin=round(match.margin, 4),
            edge_score=round(match.edge_score, 4),
            edge_margin=round(match.edge_margin, 4),
        )
        return action

    def _normalize_page_report_refs_for_state(
        self,
        *,
        report: PageReport,
        state_id: str,
        screen_identity: str,
    ) -> PageReport:
        if screen_identity not in {"new_page", "new_state"}:
            return report
        visible_region_ids = {
            item.region_id for item in self.ledger.state_occurrences(state_id)}
        regions = []
        for region in report.regions:
            if region.region_ref in visible_region_ids:
                regions.append(region)
                continue
            if region.region_ref and region.region_ref not in self.ledger.regions:
                regions.append(region)
                continue
            elements = tuple(replace(
                element,
                element_ref="",
                operations=tuple(
                    replace(operation, operation_ref="")
                    for operation in element.operations),
            ) for element in region.elements)
            if region.region_ref or any(
                    element.element_ref for element in region.elements):
                self.ledger.event(
                    "new_state_inventory_refs_deferred",
                    state_id=state_id,
                    suggested_region_ref=region.region_ref,
                    suggested_element_refs=[
                        element.element_ref for element in region.elements
                        if element.element_ref],
                )
            regions.append(replace(
                region,
                region_ref="",
                elements=elements,
                region_operations=tuple(
                    replace(operation, operation_ref="")
                    for operation in region.region_operations),
            ))
        return replace(report, regions=tuple(regions))

    def _review_page_report_element_candidates(
        self,
        *,
        report: PageReport,
        state_id: str,
        screenshot: bytes,
    ) -> PageReport:
        reviewer = getattr(self.agent, "review_element_identities", None)
        if not callable(reviewer):
            return report
        state = self.ledger.states.get(state_id)
        if state is None:
            return report
        page = self.ledger.pages.get(state.page_id)
        candidates = []
        positions: Dict[int, tuple[int, int, str]] = {}
        variant_contexts: Dict[str, Dict[str, Any]] = {}
        for region_index, region_report in enumerate(report.regions):
            if not region_report.region_ref:
                continue
            occurrence = next((
                item for item in self.ledger.state_occurrences(state_id)
                if item.region_id == region_report.region_ref
            ), None)
            if occurrence is None:
                continue
            variant = self.ledger.ensure_occurrence_variant(
                occurrence.occurrence_id)
            variant_contexts.setdefault(variant.variant_id, {
                "region_ref": occurrence.region_id,
                "variant_ref": variant.variant_id,
                "known_elements": [{
                    "element_ref": element.element_id,
                    "name": element.name,
                    "operations": [{
                        "action": operation.action,
                        "target": operation.target,
                        "direction": operation.direction,
                    } for operation in self.ledger.element_operations(
                        element.element_id)],
                } for element in self.ledger.variant_elements(
                    variant.variant_id)],
            })
            for element_index, element in enumerate(region_report.elements):
                if element.element_ref:
                    continue
                candidate_index = len(candidates)
                positions[candidate_index] = (
                    region_index, element_index, variant.variant_id)
                candidates.append({
                    "candidate_index": candidate_index,
                    "region_ref": occurrence.region_id,
                    "variant_ref": variant.variant_id,
                    "name_hint": element.name,
                    "operation_hints": [asdict(item)
                                        for item in element.operations],
                })
        if not candidates:
            return report
        reviewed = reviewer(
            payload={
                "current_page": page.name if page is not None else "",
                "current_state": state.name,
                "variant_contexts": list(variant_contexts.values()),
                "candidate_elements": candidates,
            },
            screenshots=[screenshot],
        )
        decisions = reviewed.get("decisions")
        if not isinstance(decisions, list):
            raise ValueError("Element identity decisions must be an array")
        expected = set(positions)
        seen = set()
        replacements: Dict[int, str] = {}
        for item in decisions:
            if not isinstance(item, Mapping):
                raise ValueError("each Element identity decision must be an object")
            candidate_index = item.get("candidate_index")
            if candidate_index not in expected or candidate_index in seen:
                raise ValueError(
                    "Element identity decision has an unknown or duplicate candidate")
            seen.add(candidate_index)
            decision = str(item.get("decision") or "").strip()
            known_ref = str(item.get("known_element_ref") or "").strip()
            variant_id = positions[candidate_index][2]
            if decision == "reuse":
                element = self.ledger.elements.get(known_ref)
                if element is None or element.variant_id != variant_id:
                    raise ValueError(
                        "Element reuse references a ref outside the current Variant")
                replacements[candidate_index] = known_ref
            elif decision == "new":
                if known_ref:
                    raise ValueError("new Element must not reference a known Element")
                replacements[candidate_index] = ""
            elif decision == "uncertain":
                raise ValueError("Element candidate remains uncertain")
            else:
                raise ValueError("invalid Element identity decision")
        if seen != expected:
            raise ValueError("Element identity response omitted candidate elements")
        regions = list(report.regions)
        for candidate_index, element_ref in replacements.items():
            region_index, element_index, _variant_id = positions[candidate_index]
            elements = list(regions[region_index].elements)
            elements[element_index] = replace(
                elements[element_index], element_ref=element_ref)
            regions[region_index] = replace(
                regions[region_index], elements=tuple(elements))
        self.ledger.event(
            "element_identity_batch_reviewed",
            candidate_count=len(candidates),
            reused_count=sum(bool(item) for item in replacements.values()),
            new_count=sum(not item for item in replacements.values()),
        )
        return replace(report, regions=tuple(regions))

    def _review_operation_identity_candidates(
        self,
        *,
        result: Mapping[str, Any],
        payload: Mapping[str, Any],
        screenshots: Sequence[bytes],
        state_id: str,
    ) -> Optional[Dict[tuple[str, str], str]]:
        reviewer = getattr(self.agent, "review_operation_identities", None)
        if not callable(reviewer):
            return None
        current = {
            str(operation.get("operation_ref") or ""): operation
            for region in payload.get("current_regions") or []
            for operation in region.get("operations") or []
        }
        known = {
            str(operation.get("operation_ref") or ""): (region, operation)
            for region in payload.get("known_region_candidates") or []
            for operation in region.get("operations") or []
        }
        state = self.ledger.states.get(state_id)
        page = self.ledger.pages.get(state.page_id if state else "")
        candidates: Dict[tuple[str, str], Dict[str, Any]] = {}
        for decision in result.get("decisions") or []:
            if (not isinstance(decision, Mapping)
                    or str(decision.get("decision") or "") != "reuse"):
                continue
            for pair in decision.get("shared_operations") or []:
                if not isinstance(pair, Mapping):
                    continue
                key = (
                    str(pair.get("current_operation_ref") or "").strip(),
                    str(pair.get("known_operation_ref") or "").strip(),
                )
                current_operation = current.get(key[0])
                known_record = known.get(key[1])
                if current_operation is None or known_record is None:
                    continue
                known_region, known_operation = known_record
                proposed = str(pair.get("reuse_level") or "").strip()
                if (key in candidates
                        and candidates[key]["proposed_reuse_level"] == "result"):
                    proposed = "result"
                candidates[key] = {
                    "current_region_ref": str(
                        decision.get("current_region_ref") or ""),
                    "known_region_ref": str(
                        decision.get("known_region_ref") or ""),
                    "current_page": page.name if page is not None else "",
                    "current_state": state.name if state is not None else "",
                    "known_page": str(known_region.get("page") or ""),
                    "known_state": str(known_region.get("state") or ""),
                    "known_image": str(known_region.get("image") or ""),
                    "current_operation_ref": key[0],
                    "known_operation_ref": key[1],
                    "action": str(current_operation.get("action") or ""),
                    "scope": str(current_operation.get("scope") or ""),
                    "direction": str(current_operation.get("direction") or ""),
                    "current_element_hint": str(
                        current_operation.get("element") or ""),
                    "current_target_hint": str(
                        current_operation.get("target") or ""),
                    "known_element_hint": str(
                        known_operation.get("element") or ""),
                    "known_target_hint": str(
                        known_operation.get("target") or ""),
                    "current_parameter_status": str(
                        current_operation.get("parameter_status") or ""),
                    "current_parameter_summary": str(
                        current_operation.get("parameter_summary") or ""),
                    "known_parameter_status": str(
                        known_operation.get("parameter_status") or ""),
                    "known_parameter_summary": str(
                        known_operation.get("parameter_summary") or ""),
                    "known_visible_in_candidate_state": bool(
                        known_operation.get("visible_in_candidate_state", True)),
                    "known_verified_result_hint": str(
                        known_operation.get("verified_result") or ""),
                    "proposed_reuse_level": proposed,
                }
        if not candidates:
            return {}
        try:
            reviewed = reviewer(
                payload={"candidate_pairs": list(candidates.values())},
                screenshots=screenshots,
            )
            decisions = reviewed.get("decisions")
            if not isinstance(decisions, list):
                raise ValueError("Operation decisions must be an array")
            expected = set(candidates)
            seen: set[tuple[str, str]] = set()
            approved: Dict[tuple[str, str], str] = {}
            for item in decisions:
                if not isinstance(item, Mapping):
                    raise ValueError(
                        "each Operation identity decision must be an object")
                key = (
                    str(item.get("current_operation_ref") or "").strip(),
                    str(item.get("known_operation_ref") or "").strip(),
                )
                if key not in expected or key in seen:
                    raise ValueError(
                        "Operation identity decision has an unknown or duplicate pair")
                seen.add(key)
                decision = str(item.get("decision") or "").strip()
                reuse_level = str(item.get("reuse_level") or "").strip()
                if decision == "same":
                    if reuse_level not in {"identity", "result"}:
                        raise ValueError(
                            "same Operation requires identity or result reuse_level")
                    approved[key] = (
                        "result"
                        if reuse_level == "result"
                        and candidates[key]["proposed_reuse_level"] == "result"
                        else "identity")
                elif decision in {"different", "uncertain"}:
                    if reuse_level != "none":
                        raise ValueError(
                            "different or uncertain Operation requires reuse_level=none")
                else:
                    raise ValueError("invalid Operation identity decision")
            if seen != expected:
                raise ValueError("Operation identity response omitted candidate pairs")
            self.ledger.event(
                "operation_identity_batch_reviewed",
                candidate_count=len(expected),
                approved_count=len(approved),
            )
            return approved
        except (OSError, TypeError, ValueError) as exc:
            self.ledger.event(
                "operation_identity_batch_unresolved",
                candidate_count=len(candidates),
                reason=str(exc)[:500],
            )
            return {}

    def _review_region_identity(
        self,
        *,
        state_id: str,
        current_region_ids: Sequence[str],
        screenshot: bytes,
    ) -> None:
        if not current_region_ids:
            return
        payload, screenshots, allowed_known = self._region_identity_payload(
            state_id=state_id,
            current_region_ids=current_region_ids,
            current_screenshot=screenshot,
        )
        if not allowed_known:
            return
        baseline = self.ledger
        correction = ""
        for review_attempt in range(2):
            self.ledger = baseline.clone()
            try:
                result = self.agent.correspond_regions(
                    payload=payload,
                    screenshots=screenshots,
                    correction=correction,
                )
                reviewed_operation_levels = (
                    self._review_operation_identity_candidates(
                        result=result,
                        payload=payload,
                        screenshots=screenshots,
                        state_id=state_id,
                    )
                )
                self._apply_region_identity_result(
                    result=result,
                    payload=payload,
                    allowed_known=allowed_known,
                    current_region_ids=current_region_ids,
                    reviewed_operation_levels=reviewed_operation_levels,
                )
                return
            except (OSError, TypeError, ValueError) as exc:
                self.ledger = baseline
                issue = str(exc)[:500]
                if review_attempt == 0:
                    baseline.event(
                        "region_identity_response_rejected",
                        state_id=state_id,
                        region_ids=list(current_region_ids),
                        reason=issue,
                    )
                    correction = issue
                    continue
                baseline.event(
                    "region_identity_unresolved",
                    state_id=state_id,
                    region_ids=list(current_region_ids),
                    reason=issue,
                )
                return

    def _apply_region_identity_result(
        self,
        *,
        result: Dict[str, Any],
        payload: Dict[str, Any],
        allowed_known: set[str],
        current_region_ids: Sequence[str],
        reviewed_operation_levels: Optional[
            Mapping[tuple[str, str], str]] = None,
    ) -> None:
        decisions = result.get("decisions")
        if not isinstance(decisions, list):
            raise ValueError("decisions must be an array")
        expected = set(current_region_ids)
        seen: set[str] = set()
        reuse: Dict[str, List[str]] = {}
        reasons: Dict[str, List[str]] = {}
        operation_reuse: Dict[str, Dict[str, str]] = {}
        operation_levels: Dict[str, Dict[str, str]] = {}
        operation_result_texts: Dict[str, Dict[str, str]] = {}
        component_relations: Dict[str, str] = {}
        revealed_region_ids: List[str] = []
        incoming_attempt_ref = ""
        current_operation_owner = {
            operation["operation_ref"]: region["current_region_ref"]
            for region in payload["current_regions"]
            for operation in region["operations"]
        }
        known_operation_owner = {
            operation["operation_ref"]: region["known_region_ref"]
            for region in payload["known_region_candidates"]
            for operation in region["operations"]
        }
        known_operation_results = {
            operation["operation_ref"]: str(
                operation.get("verified_result") or "").strip()
            for region in payload["known_region_candidates"]
            for operation in region["operations"]
        }
        for item in decisions:
            if not isinstance(item, dict):
                raise ValueError("each Region decision must be an object")
            current = str(item.get("current_region_ref") or "").strip()
            decision = str(item.get("decision") or "").strip()
            component_relation = str(
                item.get("component_relation") or "").strip()
            causal_relation = str(
                item.get("causal_relation") or "").strip()
            known = str(item.get("known_region_ref") or "").strip()
            reason = str(item.get("reason") or "").strip()
            shared = item.get("shared_operations")
            if not isinstance(shared, list):
                raise ValueError("shared_operations must be an array")
            if current not in expected or current in seen:
                raise ValueError(
                    "Region decision has missing, duplicate, or unknown current ref")
            seen.add(current)
            component_relations[current] = component_relation
            if decision == "reuse":
                if component_relation not in {
                        "same_complete_component",
                        "reconstructing_fragment"}:
                    raise ValueError(
                        "reuse requires component_relation="
                        "same_complete_component or reconstructing_fragment")
                if causal_relation != "none":
                    raise ValueError(
                        "reuse requires causal_relation=none; a Region that "
                        "reveals or is revealed by another surface is separate")
                if known not in allowed_known:
                    raise ValueError("reuse references an unknown candidate Region")
                reuse.setdefault(known, []).append(current)
                reasons.setdefault(known, []).append(reason)
                mapped = operation_reuse.setdefault(known, {})
                for pair in shared:
                    if not isinstance(pair, dict):
                        raise ValueError(
                            "each shared operation must be an object")
                    current_operation = str(
                        pair.get("current_operation_ref") or "").strip()
                    known_operation = str(
                        pair.get("known_operation_ref") or "").strip()
                    reuse_level = str(
                        pair.get("reuse_level") or "").strip()
                    if current_operation_owner.get(current_operation) != current:
                        raise ValueError(
                            "shared operation references an unknown current Operation")
                    if known_operation_owner.get(known_operation) != known:
                        raise ValueError(
                            "shared operation references an unknown known Operation")
                    current_record = self.ledger.operations[current_operation]
                    known_record = self.ledger.operations[known_operation]
                    if current_record.action != known_record.action:
                        self.ledger.event(
                            "shared_operation_pair_ignored",
                            current_region_ref=current,
                            known_region_ref=known,
                            current_operation_ref=current_operation,
                            known_operation_ref=known_operation,
                            reason="动作类型不一致",
                        )
                        continue
                    if reviewed_operation_levels is not None:
                        reviewed_level = reviewed_operation_levels.get(
                            (current_operation, known_operation))
                        if reviewed_level is None:
                            self.ledger.event(
                                "operation_identity_pair_not_approved",
                                current_region_ref=current,
                                known_region_ref=known,
                                current_operation_ref=current_operation,
                                known_operation_ref=known_operation,
                            )
                            continue
                        reuse_level = reviewed_level
                    if reuse_level not in {"identity", "result"}:
                        raise ValueError(
                            "shared operation reuse_level must be identity or result")
                    if reuse_level == "result" and not (
                            known_operation_results.get(known_operation)
                            and known_record.status == "verified"):
                        reuse_level = "identity"
                        self.ledger.event(
                            "shared_operation_result_downgraded",
                            current_region_ref=current,
                            known_region_ref=known,
                            current_operation_ref=current_operation,
                            known_operation_ref=known_operation,
                            reason=(
                                "候选 Variant 没有已验证的真实结果；"
                                "只共享 canonical Operation 身份"),
                        )
                    if current_operation in mapped:
                        previous_known = mapped[current_operation]
                        if previous_known != known_operation:
                            raise ValueError(
                                f"current Operation {current_operation} maps "
                                "to multiple known Operations: "
                                f"{previous_known}, {known_operation}")
                        levels = operation_levels.setdefault(known, {})
                        kept_level = (
                            "result"
                            if "result" in {
                                levels[current_operation], reuse_level}
                            else "identity"
                        )
                        levels[current_operation] = kept_level
                        if kept_level == "result":
                            operation_result_texts.setdefault(
                                known, {})[current_operation] = (
                                    known_operation_results[known_operation])
                        self.ledger.event(
                            "duplicate_shared_operation_pair_collapsed",
                            current_region_ref=current,
                            known_region_ref=known,
                            current_operation_ref=current_operation,
                            known_operation_ref=known_operation,
                            kept_reuse_level=kept_level,
                        )
                        continue
                    mapped[current_operation] = known_operation
                    operation_levels.setdefault(
                        known, {})[current_operation] = reuse_level
                    if reuse_level == "result":
                        operation_result_texts.setdefault(
                            known, {})[current_operation] = (
                                known_operation_results[known_operation])
            elif decision not in {"separate", "uncertain"}:
                raise ValueError("invalid Region identity decision")
            elif decision == "separate" and component_relation not in {
                    "member_or_subregion", "trigger_or_result",
                    "different_component"}:
                raise ValueError(
                    "separate requires a part, trigger/result, or different "
                    "component_relation")
            elif (decision == "separate"
                  and component_relation == "trigger_or_result"
                  and causal_relation not in {
                      "known_operation_reveals_current",
                      "current_operation_reveals_known",
                  }):
                raise ValueError(
                    "trigger_or_result requires an explicit causal direction")
            elif (decision == "separate"
                  and component_relation != "trigger_or_result"
                  and causal_relation != "none"):
                raise ValueError(
                    "non-causal separate Regions require causal_relation=none")
            elif (decision == "uncertain"
                  and (component_relation != "uncertain"
                       or causal_relation != "uncertain")):
                raise ValueError(
                    "uncertain decision requires both relation fields=uncertain")
            elif shared:
                raise ValueError(
                    "separate or uncertain Region cannot share Operations")
            elif known:
                self.ledger.event(
                    "region_identity_comparison_ref_ignored",
                    current_region_ref=current,
                    decision=decision,
                    known_region_ref=known,
                    reason=(
                        "分开或不确定结论不使用候选区块编号；"
                        "保留结论并忽略该比较引用。"
                    ),
                )
            if causal_relation == "known_operation_reveals_current":
                source_transition = payload.get("source_transition")
                if not isinstance(source_transition, dict):
                    raise ValueError(
                        "revealed Region requires an exact incoming Transition")
                attempt_ref = str(
                    source_transition.get("attempt_ref") or "").strip()
                transition = next((
                    candidate for candidate in self.ledger.transitions
                    if candidate.attempt_id == attempt_ref
                    and candidate.source_state_id == str(
                        source_transition.get("source_state_ref") or "")
                    and candidate.target_state_id == str(
                        source_transition.get("target_state_ref") or "")
                    and str(candidate.action.get("operation_ref") or "")
                    == str(source_transition.get("operation_ref") or "")
                ), None)
                operation = self.ledger.operations.get(str(
                    source_transition.get("operation_ref") or ""))
                if (transition is None or operation is None
                        or operation.region_id != str(
                            source_transition.get("source_region_ref") or "")):
                    raise ValueError(
                        "revealed Region requires an exact incoming Transition")
                target_region_ids = {
                    occurrence.region_id
                    for occurrence in self.ledger.state_occurrences(
                        transition.target_state_id)
                }
                if current not in target_region_ids:
                    raise ValueError(
                        "revealed Region is not in the incoming target State")
                if incoming_attempt_ref and incoming_attempt_ref != attempt_ref:
                    raise ValueError(
                        "one Region review cannot settle multiple incoming Transitions")
                incoming_attempt_ref = attempt_ref
                if current not in revealed_region_ids:
                    revealed_region_ids.append(current)
        if seen != expected:
            raise ValueError("Region identity response omitted current Regions")
        for known, current_ids in reuse.items():
            relations = [component_relations[item] for item in current_ids]
            if relations == ["same_complete_component"]:
                continue
            if (len(relations) < 2
                    or any(item != "reconstructing_fragment"
                           for item in relations)):
                raise ValueError(
                    "同一候选 Region 的 reuse 必须是一个完整当前组件，或由至少"
                    "两个全部标为 reconstructing_fragment 的当前片段共同重构"
                    f"（候选 Region {known}）")
        for known, current_ids in reuse.items():
            self.ledger = merge_region_identity(
                self.ledger,
                current_region_ids=current_ids,
                known_region_id=known,
                shared_operations=operation_reuse.get(known, {}),
                shared_operation_levels=operation_levels.get(known, {}),
                shared_result_texts=operation_result_texts.get(known, {}),
                reason="；".join(reasons[known]),
            )
        if incoming_attempt_ref:
            incoming_transition = next(
                item for item in self.ledger.transitions
                if item.attempt_id == incoming_attempt_ref)
            for region_id in revealed_region_ids:
                if region_id not in incoming_transition.revealed_region_ids:
                    incoming_transition.revealed_region_ids.append(region_id)
        source_transition = payload.get("source_transition")
        if isinstance(source_transition, dict):
            attempt_ref = str(
                source_transition.get("attempt_ref") or "").strip()
            transition = next((
                item for item in self.ledger.transitions
                if item.attempt_id == attempt_ref
            ), None)
            if transition is not None:
                refresh_transition_region_effects(self.ledger, transition)

    def _bind_action(
        self,
        task: Optional[Task],
        action: ActionRequest,
    ) -> ActionRequest:
        """Turn the model's owner action into framework-internal routing data."""
        if action.purpose:
            return action
        if action.owner_ref:
            operation_ref = resolve_action_operation(
                self.ledger,
                state_id=self.ledger.current_state_id,
                owner_ref=action.owner_ref,
                action=action.kind,
                direction=action.direction,
            )
            return replace(
                action, purpose="execute", operation_ref=operation_ref)
        if task is not None and task.kind == "survey_page":
            purpose = (
                "survey" if self.ledger.current_state_id == task.state_id
                else "route"
            )
        elif (task is not None
                and self.ledger.current_state_id not in task_source_states(
                    self.ledger, task)):
            purpose = "route"
        else:
            purpose = "recover"
        return replace(action, purpose=purpose, operation_ref="")

    @staticmethod
    def _near_repeated_detour(
        previous: ActionAttempt,
        action: ActionRequest,
    ) -> bool:
        requested = action_dict(action)
        if any(
            previous.action.get(key) != requested.get(key)
            for key in ("kind", "operation_ref", "direction", "text")
        ):
            return False
        old_point = previous.action.get("point_1000")
        new_point = requested.get("point_1000")
        if (not isinstance(old_point, list) or len(old_point) != 2
                or not isinstance(new_point, list) or len(new_point) != 2):
            return previous.action == requested
        distance_squared = sum(
            (float(old) - float(new)) ** 2
            for old, new in zip(old_point, new_point)
        )
        return distance_squared <= DETOUR_POINT_REPEAT_RADIUS_1000 ** 2

    def _validate_action(self, task: Optional[Task], action: ActionRequest) -> str:
        issue = validate_for_platform(action, platform=self.platform)
        if issue:
            return issue
        if is_android(self.platform) and action.kind == "scroll":
            keyboard_check = getattr(
                self.env, "is_soft_keyboard_visible", None)
            if callable(keyboard_check):
                try:
                    keyboard_visible = keyboard_check()
                except Exception:
                    keyboard_visible = None
                if keyboard_visible is True:
                    return (
                        "Android 软键盘仍可见，不能执行 scroll；请先用 back "
                        "隐藏键盘，取得 fresh screenshot 后再从目标应用内容区域"
                        "选择滚动点。"
                    )
        if task is None:
            return "当前没有可运行任务，不能执行新动作"
        if task.kind == "explore_operation":
            requested = action_dict(action)
            repeated = 0
            for attempt in reversed(list(self.ledger.attempts.values())):
                if attempt.task_id != task.task_id:
                    continue
                if (attempt.outcome != "no_effect"
                        or attempt.action != requested):
                    break
                repeated += 1
            if repeated >= 3:
                return (
                    f"同一任务已连续 {repeated} 次以完全相同参数执行且均无可见"
                    "效果，不能再次原样投递。请改变点位、方向或幅度等可验证"
                    "参数；达到确定性尝试上限后，框架会自动保留 failed gap。"
                )
        if task.kind == "survey_page":
            if action.kind == "scroll":
                repeated_direction = 0
                for attempt in reversed(list(self.ledger.attempts.values())):
                    if attempt.task_id != task.task_id:
                        continue
                    if (attempt.outcome != "no_effect"
                            or attempt.action.get("kind") != "scroll"
                            or attempt.action.get("direction")
                            != action.direction):
                        break
                    repeated_direction += 1
                if repeated_direction >= 3:
                    opposite = (
                        "down" if action.direction == "up" else "up"
                        if action.direction == "down" else "另一方向"
                    )
                    return (
                        f"页面调查已连续 {repeated_direction} 次向 "
                        f"{action.direction} 滚动且都无可见效果，不能继续只改"
                        "点位重复同一方向。direction 表示要查看的内容方向："
                        "查看视口下方用 down，查看上方用 up。请改用 "
                        f"direction={opposite}、改变调查区域，或在现有证据"
                        "足够时提交 survey_complete=true。"
                    )
            away_from_source = self.ledger.current_state_id != task.state_id
            if (away_from_source
                    and action.owner_ref
                    and action.operation_ref):
                return ""
            allowed = {"route", "recover"} if away_from_source else {
                "survey", "recover"}
            if action.purpose not in allowed:
                if away_from_source:
                    return (
                        f"当前调查任务属于 {task.state_id}，当前位置是 "
                        f"{self.ledger.current_state_id}；请用当前可见且已登记的 "
                        "owner 逐步返回来源状态，再提交完整 page_report。"
                    )
                return (
                    "页面清点任务不能执行功能或导航操作。若当前页面已经清点完整，"
                    "请提交 page_report.survey_complete=true 且 action=null；框架保存"
                    "清单后会在下一轮派发已登记操作。若仍未完整，只能执行 "
                    "owner_ref 为空的调查或恢复动作。"
                )
            if action.operation_ref:
                return (
                    f"页面清点任务 {task.task_id} 不绑定 Operation；"
                    f"purpose={action.purpose} 的 operation_ref 必须留空，"
                    f"不能使用 {action.operation_ref}。"
                )
        if task.kind == "explore_operation":
            if action.owner_ref and action.purpose == "execute":
                operation = self.ledger.operations.get(action.operation_ref)
                if operation is None:
                    return "owner_ref 没有映射到当前 Variant 的 Operation"
                if operation.action != action.kind:
                    return "owner_ref 映射的 Operation 与动作类型不一致"
                if (operation.scope == "region"
                        and operation.direction != action.direction):
                    return "owner_ref 映射的 RegionOperation 方向不一致"
                if action.operation_ref != task.operation_id:
                    focus_operation = self.ledger.operations.get(
                        task.operation_id)
                    same_canonical = bool(
                        focus_operation is not None
                        and focus_operation.canonical_operation_id
                        and operation.canonical_operation_id
                        == focus_operation.canonical_operation_id)
                    if (same_canonical
                            and self.ledger.current_state_id
                            not in task_source_states(self.ledger, task)
                            and operation.status not in OPEN_OPERATION_STATES):
                        return (
                            f"当前 State 中的同类 Operation "
                            f"{action.operation_ref} 已经结束，不能完成当前焦点 "
                            f"{task.operation_id}。请先导航到该焦点的来源 State。"
                        )
                    successful = next((
                        attempt
                        for attempt in reversed(list(
                            self.ledger.attempts.values()))
                        if attempt.task_id == task.task_id
                        and attempt.outcome == "success"
                        and str(attempt.action.get("operation_ref") or "")
                        == action.operation_ref
                    ), None)
                    if successful is not None:
                        source_states = sorted(task_source_states(
                            self.ledger, task))
                        required_source = (
                            task.state_id if task.state_id in source_states
                            else source_states[0] if source_states
                            else task.state_id)
                        return (
                            f"实际 Operation {action.operation_ref} 已在当前焦点中"
                            f"成功执行，但没有完成焦点 Operation "
                            f"{task.operation_id}；不得再次执行同一替代操作。"
                            f"请返回来源 State {required_source} 后执行精确焦点，"
                            "或选择尚未成功的准备/导航操作。"
                        )
                    previous = next((
                        attempt
                        for attempt in reversed(list(
                            self.ledger.attempts.values()))
                        if attempt.task_id == task.task_id
                    ), None)
                    if (previous is not None
                            and self._near_repeated_detour(previous, action)
                            and previous.source_state_id
                            == previous.target_state_id
                            and previous.outcome in {
                                "success", "no_effect", "uncertain"}):
                        return (
                            "同一前置 owner 已在当前 Focus 中执行但没有产生 State "
                            "进展，不能立即原样重复。请改用其他当前可见 owner、"
                            "恢复动作，或继续目标 Operation。"
                        )
                return ""
            operation = self.ledger.operations.get(task.operation_id)
            source_states = {
                self.ledger.occurrences[oid].state_id
                for oid in (operation.source_occurrence_ids if operation else [])
            }
            if (action.purpose == "route"
                    and self.ledger.current_state_id in source_states
                    and operation is not None
                    and action.kind == operation.action
                    and (action.operation_ref == task.operation_id
                         or action.target == operation.target)):
                return (
                    f"当前已在操作 {task.operation_id} 的来源状态；若正在执行派发的"
                    f"“{operation.action} {operation.target}”，请使用 "
                    f"purpose=execute、operation_ref={task.operation_id}。"
                    "route 只用于尚未到达来源状态的中间步骤。"
                )
            if action.purpose == "execute" and action.operation_ref != task.operation_id:
                operation_text = (
                    f"{operation.action} {operation.target}"
                    if operation is not None else task.operation_id
                )
                return (
                    f"当前任务 {task.operation_id}（{operation_text}）仍未结束，"
                    f"本轮却提交 {action.operation_ref or '空值'}。"
                    f"若继续尝试，execute 必须使用 operation_ref={task.operation_id}；"
                    "若这是为当前任务创造条件的前置动作，请改用 purpose=route；"
                    "若已有证据决定停止尝试，请令 action=null，并用 "
                    "current_task_result=deferred/failed 释放当前任务。"
                )
            if action.purpose == "execute":
                if operation is not None and action.kind != operation.action:
                    return (
                        f"当前任务只验证“{operation.action} "
                        f"{operation.target}”，不能用 {action.kind} 替换。"
                        f"若目标仍成立，请提交 kind={operation.action}、"
                        f"purpose=execute、operation_ref={task.operation_id}；"
                        "若最新截图已证明该登记语义不成立，请用 "
                        "current_task_result=failed 记录原因并释放任务。"
                    )
                if (operation is not None
                        and operation.scope == "region"
                        and operation.direction
                        and action.direction != operation.direction):
                    return (
                        f"当前 RegionOperation 只验证 direction="
                        f"{operation.direction}，不能改为 "
                        f"{action.direction or '空值'}。请按登记方向执行，或在"
                        "最新截图已证明登记错误时将当前任务记为 failed。"
                    )
                if self.ledger.current_state_id not in source_states:
                    return (
                        "当前 State 没有该任务可执行的本地 Operation binding；"
                        "请先用 route 动作找到目标"
                    )
        return ""

    def _execute(
        self,
        *,
        task: Task,
        action: ActionRequest,
        screenshot: bytes,
    ) -> Dict[str, Any]:
        primitive = to_primitive(
            action,
            screenshot=screenshot,
            platform=self.platform,
        )
        attempt_id = self.ledger.mint("attempt")
        before_ref = self.artifacts.save_attempt_before(attempt_id, screenshot)
        attempt = ActionAttempt(
            attempt_id=attempt_id,
            task_id=task.task_id,
            source_state_id=self.ledger.current_state_id,
            purpose=action.purpose,
            action=action_dict(action),
            before_ref=before_ref,
        )
        if action.kind == "click" and action.point_1000 is not None:
            captured = capture_click_anchor(screenshot, action.point_1000)
            if captured is not None:
                attempt.anchor_ref = self.artifacts.save_attempt_anchor(
                    attempt_id, captured.png)
                attempt.anchor_offset_px = list(captured.click_offset_px)
        self.ledger.attempts[attempt_id] = attempt
        task.attempt_count += 1
        if action.operation_ref:
            operation = self.ledger.operations.get(action.operation_ref)
            if operation is not None:
                if (action.operation_ref == task.operation_id
                        and operation.status in {
                            "pending", "active", "deferred", "failed"
                        }):
                    operation.status = "active"
                operation.attempt_count += 1
        self.ledger.event(
            "action_executed",
            attempt_id=attempt_id,
            task_id=task.task_id,
            action=attempt.action,
            before_ref=before_ref,
        )
        if primitive is None:
            time.sleep(1.0)
            observation = self.env._get_obs()
        else:
            observation = self.env.step(primitive, pause=2.0)
        self.pending_action_error = str(
            (observation or {}).get("action_error") or "")
        self.actions_used += 1
        self.pending_attempt_id = attempt_id
        self.pending_before = screenshot
        self.confirmed_state_id = ""
        self.confirmed_screenshot = b""
        return observation or {}

    def run(self, initial_observation: Dict[str, Any]) -> ExplorationResult:
        observation = dict(initial_observation or {})
        stop_reason = "model_turn_limit"
        while self.model_turns < self.max_turns:
            if (self.actions_used >= self.max_actions
                    and not self.pending_attempt_id
                    and self.ledger.states):
                stop_reason = "action_limit"
                break
            screenshot = observation.get("screenshot")
            if not isinstance(screenshot, (bytes, bytearray)) or not screenshot:
                stop_reason = "screenshot_unavailable"
                break
            screenshot = bytes(screenshot)
            frame_ref = self.artifacts.save_frame(screenshot)
            system_scope = self.scope.check()
            if system_scope == "target":
                self.external_recovery_attempts = 0
            if system_scope == "external" and not self.pending_attempt_id:
                if (self.external_recovery_attempts
                        >= MAX_EXTERNAL_RECOVERY_ATTEMPTS):
                    stop_reason = "scope_recovery_exhausted"
                    self.ledger.event(
                        "external_surface_recovery_exhausted",
                        attempts=self.external_recovery_attempts,
                        reason=self.scope.last_reason,
                        screenshot_ref=frame_ref,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    break
                self.external_recovery_attempts += 1
                self.ledger.event(
                    "external_surface_recovered",
                    reason=self.scope.last_reason,
                    screenshot_ref=frame_ref,
                    attempt=self.external_recovery_attempts,
                )
                observation = self.scope.recover() or {}
                self.artifacts.checkpoint(self.ledger)
                continue

            task = self.scheduler.choose(self.ledger)
            if task is not None and not self.pending_attempt_id:
                replay_action = self._visual_anchor_route_action(
                    task=task,
                    screenshot=screenshot,
                )
                if replay_action is not None and self.actions_used < self.max_actions:
                    observation = self._execute(
                        task=task,
                        action=replay_action,
                        screenshot=screenshot,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue
            screenshots = (
                [self.pending_before, screenshot]
                if self.pending_attempt_id else [screenshot]
            )
            context = self._context(task, system_scope)
            correction_only_turn = "合同纠正卡" in context
            try:
                turn = self.agent.decide(
                    context=context,
                    screenshots=screenshots,
                    has_pending_action=bool(self.pending_attempt_id),
                    pending_attempt_id=self.pending_attempt_id,
                )
            except (TypeError, ValueError) as exc:
                if self._handle_agent_decide_failure(
                        task=task,
                        error=exc,
                        screenshot=screenshot,
                        frame_ref=frame_ref,
                ):
                    self.model_turns += 1
                    self.artifacts.checkpoint(self.ledger)
                    continue
                self.correction = str(exc)[:500]
                self.model_turns += 1
                self.artifacts.checkpoint(self.ledger)
                continue
            self.model_turns += 1
            if correction_only_turn:
                turn = replace(
                    turn,
                    page_report=None,
                    action=None,
                    current_task_result="",
                    finish=False,
                )
            if task is not None:
                task.strategy = turn.strategy

            if system_scope == "target" and turn.app_scope == "external_app":
                self.model_scope_conflicts += 1
                self.ledger.event(
                    "model_external_scope_conflict_rejected",
                    conflict_count=self.model_scope_conflicts,
                    reason=self.scope.last_reason,
                    screenshot_ref=frame_ref,
                )
                if self.model_scope_conflicts >= 3:
                    stop_reason = "model_scope_conflict_exhausted"
                    self.artifacts.checkpoint(self.ledger)
                    break
                self.correction = (
                    "系统前景已确认属于目标应用；即使界面使用系统风格、全屏"
                    "教学提示或 screensaver 外观，也必须填写 target_app，并把"
                    "当前最前景可见内容作为目标应用 surface 处理。不要再次"
                    "填写 external_app。"
                )
                self.artifacts.checkpoint(self.ledger)
                observation = self.env._get_obs() or observation
                continue
            self.model_scope_conflicts = 0
            if system_scope == "external" or turn.app_scope == "external_app":
                try:
                    self._settle_pending(
                        turn, screenshot=screenshot, frame_ref=frame_ref)
                except ValueError as exc:
                    counts = getattr(
                        self, "pending_report_rejection_counts", {})
                    counts[self.pending_attempt_id] = max(
                        counts.get(self.pending_attempt_id, 0),
                        MAX_PENDING_REPORT_CORRECTIONS - 1,
                    )
                    self.pending_report_rejection_counts = counts
                    self._handle_pending_report_rejection(
                        turn=turn,
                        task=task,
                        error=exc,
                        screenshot=screenshot,
                        frame_ref=frame_ref,
                    )
                self.ledger.event(
                    "model_reported_external_surface",
                    reason=(self.scope.last_reason
                            if system_scope == "external" else turn.reason),
                    screenshot_ref=frame_ref,
                )
                observation = self.scope.recover() or {}
                self.correction = (
                    "系统已确认上一画面属于外部应用；已恢复目标应用，"
                    "外部画面没有登记为 Page/State，请重新识别当前画面"
                )
                self.artifacts.checkpoint(self.ledger)
                continue
            if turn.app_scope != "target_app" or turn.screen is None:
                self.correction = (
                    "当前系统归属不能直接证明目标应用；请根据截图明确 target_app 或 "
                    "external_app。uncertain 不能登记页面或执行动作。"
                )
                self.artifacts.checkpoint(self.ledger)
                observation = self.env._get_obs() or observation
                continue

            if (self.pending_attempt_id
                    and turn.previous_action is not None
                    and self.pending_action_error):
                attempt_id = self.pending_attempt_id
                delivery_error = self.pending_action_error
                safe_turn = replace(
                    turn,
                    page_report=None,
                    action=None,
                    current_task_result="",
                    finish=False,
                )
                self._settle_pending(
                    safe_turn,
                    screenshot=screenshot,
                    frame_ref=frame_ref,
                )
                self.ledger.event(
                    "action_delivery_error_landing_quarantined",
                    attempt_id=attempt_id,
                    error=delivery_error,
                    inventory_quarantined=True,
                )
                self.correction = (
                    f"动作投递返回 {delivery_error}；框架已把本次结算为 "
                    "no_effect/retry，并隔离异常 landing 的 page_report 和"
                    "同轮 action，未登记新 State。请基于 fresh screenshot 先"
                    "恢复到来源状态；输入动作只有在目标字段获得真实编辑焦点"
                    "后才能重试。"
                )
                self.artifacts.checkpoint(self.ledger)
                observation = self.env._get_obs() or observation
                continue

            if (self.pending_attempt_id
                    and turn.previous_action is not None
                    and not turn.previous_action.outcome
                    and str(self.ledger.attempts[
                        self.pending_attempt_id].action.get("kind") or "")
                    == "scroll"):
                reported_owner_actions = (
                    tuple(turn.previous_action.element_actions)
                    + tuple(turn.previous_action.region_actions)
                )
                completed_owner = any(
                    item.completed for item in reported_owner_actions)
                explicitly_incomplete_owner = any(
                    not item.completed for item in reported_owner_actions)
                change_ratio = visible_change_ratio(
                    self.pending_before, screenshot)
                if (not completed_owner
                        and explicitly_incomplete_owner
                        and change_ratio is not None
                        and change_ratio >= 0.002):
                    attempt_id = self.pending_attempt_id
                    safe_report = replace(
                        turn.previous_action,
                        function_info=(),
                        parameter_info=None,
                    )
                    safe_turn = replace(
                        turn,
                        previous_action=safe_report,
                        page_report=None,
                        action=None,
                        current_task_result="",
                        finish=False,
                    )
                    self._settle_pending(
                        safe_turn,
                        screenshot=screenshot,
                        frame_ref=frame_ref,
                    )
                    self.ledger.event(
                        "scroll_visual_mismatch_quarantined",
                        attempt_id=attempt_id,
                        changed_pixel_ratio=round(change_ratio, 7),
                        inventory_quarantined=True,
                        function_info_quarantined=True,
                    )
                    self.correction = (
                        "滚动被报告为 completed=false，但前后截图仍有可见变化。"
                        "框架已把本次结算为 uncertain，并隔离本轮 function_info "
                        "和 page_report，未将最新画面合并到来源 State。请先根据 "
                        "fresh screenshot 恢复：若键盘或输入法接收了手势，先用 "
                        "back 隐藏键盘并恢复原参数；恢复前不得把当前画面复用为"
                        "旧 State 或登记新 inventory。"
                    )
                    self.artifacts.checkpoint(self.ledger)
                    observation = self.env._get_obs() or observation
                    continue

            if (self.pending_attempt_id
                    and turn.previous_action is not None
                    and turn.previous_action.outcome == "no_effect"):
                change_ratio = visible_change_ratio(
                    self.pending_before, screenshot)
                if (change_ratio is not None
                        and change_ratio >= STRONG_VISIBLE_CHANGE_RATIO):
                    self.correction = (
                        "待结算动作的前后截图存在大面积可见变化，不能填写 "
                        "no_effect。请重新比较图1和图2，并按真实变化填写 "
                        "success、failed 或 uncertain；不要根据预期猜测。"
                    )
                    self.ledger.event(
                        "no_effect_visual_change_rejected",
                        attempt_id=self.pending_attempt_id,
                        changed_pixel_ratio=round(change_ratio, 4),
                        threshold=STRONG_VISIBLE_CHANGE_RATIO,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue

            location = bind_screen(
                self.ledger,
                turn.screen,
                screenshot_ref=frame_ref,
            )
            if not location.ok:
                self.correction = location.issue
                self.artifacts.checkpoint(self.ledger)
                continue
            if self.pending_attempt_id and turn.page_report is not None:
                try:
                    page_relation_issue = self._page_relation_issue(turn)
                except (TypeError, ValueError) as exc:
                    page_relation_issue = (
                        "Page 文字关系回复不符合合同，待结算动作保持不变："
                        + str(exc)[:500]
                    )
                    self.ledger.event(
                        "page_relation_response_rejected",
                        attempt_id=self.pending_attempt_id,
                        reason=str(exc)[:500],
                    )
                if page_relation_issue:
                    conflict_counts = getattr(
                        self, "page_relation_conflict_counts", {})
                    count = conflict_counts.get(
                        self.pending_attempt_id, 0) + 1
                    conflict_counts[self.pending_attempt_id] = count
                    self.page_relation_conflict_counts = conflict_counts
                    if count >= MAX_PAGE_RELATION_CONFLICTS:
                        self._settle_page_relation_false_arrival(
                            turn,
                            screenshot=screenshot,
                            frame_ref=frame_ref,
                            issue=page_relation_issue,
                        )
                        self.correction = (
                            "同一动作的 Page 提案连续冲突，已按 false arrival "
                            "保留来源位置且未完成 owner。请只依据最新截图重新"
                            "识别当前 Page/State。"
                        )
                    else:
                        self.correction = page_relation_issue
                    self.artifacts.checkpoint(self.ledger)
                    continue
            bound_state = location.ledger.states.get(location.state_id)
            material_known_state_conflict = bool(
                self.pending_attempt_id
                and turn.screen.identity == "known"
                and turn.page_report is not None
                and bound_state is not None
                and bound_state.survey_complete
                and self._page_report_materially_differs(
                    location.ledger,
                    state_id=location.state_id,
                    report=turn.page_report,
                )
            )
            if material_known_state_conflict:
                recheck_key = (self.pending_attempt_id, location.state_id)
                if recheck_key in self.state_identity_rechecks:
                    location.ledger.event(
                        "known_state_partition_drift_ignored",
                        attempt_id=self.pending_attempt_id,
                        page_id=bound_state.page_id,
                        state_id=bound_state.state_id,
                        reason=(
                            "主 Agent 在一次明确 State 身份重判后仍确认 known；"
                            "复用旧 State 的持久 Region，并忽略重复 page_report。"
                        ),
                    )
                else:
                    self.state_identity_rechecks.add(recheck_key)
                    page = location.ledger.pages[bound_state.page_id]
                    self.correction = (
                        f"当前截图被报告为已知状态 {bound_state.state_id}"
                        f"（{bound_state.name}），但重复 page_report 的 Region/Operation "
                        "结构与该状态的持久清单不同。这只触发一次 State Identity "
                        "重判，不表示 Region 分块不同就一定是新 State。请比较当前"
                        "可见操作集合：若仍是同一状态，请继续使用 "
                        f"identity=known、page_ref={page.page_id}、"
                        f"state_ref={bound_state.state_id}，并令 page_report=null；"
                        "若确有新的弹窗、面板或操作集合，请改用 "
                        f"identity=new_state、page_ref={page.page_id}、"
                        "state_ref='' 并提交完整 page_report。待结算动作保持不变。"
                    )
                    self.ledger.event(
                        "known_state_material_structure_rejected",
                        attempt_id=self.pending_attempt_id,
                        page_id=page.page_id,
                        state_id=bound_state.state_id,
                        state_identity_recheck=1,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue
            previous_state = self.ledger.states.get(
                self.ledger.current_state_id)
            created_state = location.ledger.states.get(location.state_id)
            current_survey = self.ledger.survey_task(
                self.ledger.current_state_id)
            natural_same_page_state = bool(
                location.created_state
                and previous_state
                and created_state
                and created_state.page_id == previous_state.page_id
                and turn.page_report is not None
            )
            if (location.created_state
                    and self.ledger.current_state_id
                    and not self.pending_attempt_id
                    and not natural_same_page_state):
                self.correction = (
                    "当前没有待结算动作，不能把预期结果提前登记为新 Page/State；"
                    "同一 Page 若自然出现了新的可见结构，可提交该新 State "
                    "及完整 page_report；否则请先执行动作，再根据真实结果新建。"
                )
                self.artifacts.checkpoint(self.ledger)
                continue
            self.ledger = location.ledger
            if (natural_same_page_state
                    and current_survey is not None
                    and current_survey.status in {"pending", "active"}):
                superseded = self.ledger.tasks[current_survey.task_id]
                superseded.status = "cancelled"
                superseded.reason = (
                    "同一页面在清点期间自然进入了新的可见结构，旧状态清点已被替代。"
                )
                self.ledger.event(
                    "survey_superseded_by_natural_state",
                    task_id=superseded.task_id,
                    source_state_id=previous_state.state_id,
                    target_state_id=location.state_id,
                )
            opportunistic_issue = self._validate_opportunistic_satisfaction(
                turn.previous_action)
            if opportunistic_issue:
                self.correction = opportunistic_issue
                self.artifacts.checkpoint(self.ledger)
                continue
            try:
                self._settle_pending(
                    turn, screenshot=screenshot, frame_ref=frame_ref)
            except ValueError as exc:
                self._handle_pending_report_rejection(
                    turn=turn,
                    task=task,
                    error=exc,
                    screenshot=screenshot,
                    frame_ref=frame_ref,
                )
                self.artifacts.checkpoint(self.ledger)
                continue
            if self.restart_recovery_task_id:
                observation = self._perform_requested_restart()
                self.artifacts.checkpoint(self.ledger)
                continue
            self.confirmed_state_id = self.ledger.current_state_id
            self.confirmed_screenshot = screenshot

            page_report = turn.page_report
            redundant_page_report_ignored = False
            current_state = self.ledger.states.get(self.ledger.current_state_id)
            if (page_report is not None
                    and task is not None
                    and task.kind == "survey_page"
                    and self.ledger.current_state_id != task.state_id):
                self.correction = (
                    f"当前任务要清点 {task.state_id}，但当前位置是 "
                    f"{self.ledger.current_state_id}；不能用当前位置的重复清单结算"
                    "另一个状态。请令 page_report=null，并用当前可见 owner 逐步"
                    "返回来源状态。"
                )
                self.ledger.event(
                    "survey_report_wrong_state_rejected",
                    task_id=task.task_id,
                    source_state_id=task.state_id,
                    current_state_id=self.ledger.current_state_id,
                )
                self.artifacts.checkpoint(self.ledger)
                continue
            if (page_report is not None
                    and task is not None
                    and task.kind == "explore_operation"
                    and turn.screen.identity == "known"
                    and current_state is not None
                    and current_state.survey_complete
                    and not self._page_report_adds_known_binding(
                        self.ledger,
                        state_id=current_state.state_id,
                        report=page_report,
                    )):
                self.ledger.event(
                    "redundant_page_report_ignored",
                    state_id=current_state.state_id,
                    task_id=task.task_id,
                )
                page_report = None
                redundant_page_report_ignored = True

            if (redundant_page_report_ignored
                    and turn.previous_action is None
                    and turn.action is None
                    and not turn.current_task_result):
                issue = (
                    "当前 State 的完整清单已经保存，本轮重复 page_report 已忽略；"
                    "不能再用 action=null 等待下一轮派发。当前 Operation 已经在"
                    "页面卡片中，请令 page_report=null 并填写其 owner_ref 执行；"
                    "若确有阻挡，先用空 owner_ref 的恢复动作。"
                )
                self.ledger.event(
                    "redundant_page_report_without_progress_rejected",
                    state_id=current_state.state_id,
                    task_id=task.task_id,
                )
                self._record_action_rejection(task, issue)
                self.artifacts.checkpoint(self.ledger)
                continue

            if (page_report is not None
                    and not page_report.survey_complete
                    and turn.action is None):
                self.correction = (
                    "page_report.survey_complete=false 表示当前截图仍不足以完成"
                    "清点；本轮必须同时执行一个 owner_ref 为空的调查或恢复"
                    "动作，不能只重复提交相同的不完整清单。若后续只会出现"
                    "同质内容，说明已足以完成清点，应改为提交 "
                    "survey_complete=true 且 action=null。"
                )
                self.ledger.event(
                    "incomplete_survey_without_observation_rejected",
                    state_id=self.ledger.current_state_id,
                    task_id=(task.task_id if task is not None else ""),
                )
                self.artifacts.checkpoint(self.ledger)
                continue

            if page_report is not None:
                page_report = self._normalize_page_report_refs_for_state(
                    report=page_report,
                    state_id=self.ledger.current_state_id,
                    screen_identity=turn.screen.identity,
                )
                try:
                    page_report = self._review_page_report_element_candidates(
                        report=page_report,
                        state_id=self.ledger.current_state_id,
                        screenshot=screenshot,
                    )
                except (OSError, TypeError, ValueError) as exc:
                    self.correction = str(exc)[:500]
                    self.ledger.event(
                        "element_identity_batch_unresolved",
                        state_id=self.ledger.current_state_id,
                        reason=self.correction,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue
                inventory = apply_page_report(
                    self.ledger,
                    state_id=self.ledger.current_state_id,
                    report=page_report,
                    screenshot_ref=frame_ref,
                )
                if not inventory.ok:
                    self.correction = inventory.issue
                    self.artifacts.checkpoint(self.ledger)
                    continue
                self.ledger = inventory.ledger
                confirmed_state = self.ledger.states[
                    self.ledger.current_state_id]
                if (confirmed_state.survey_complete
                        and inventory.new_region_ids):
                    self._review_region_identity(
                        state_id=self.ledger.current_state_id,
                        current_region_ids=list(inventory.new_region_ids),
                        screenshot=screenshot,
                    )
                if (turn.action is not None
                        and (turn.action.owner_ref
                             or turn.action.purpose == "execute")):
                    if confirmed_state.survey_complete:
                        self.correction = (
                            "页面清单已保存，但不能在提交 page_report 的同一轮"
                            "执行功能操作。请下一轮从当前页面卡片填写 owner_ref。"
                        )
                    else:
                        self.correction = (
                            "本轮 page_report 仍标记 survey_complete=false，"
                            "页面调查尚未完成，框架不会派发功能操作。请继续使用 "
                            "空 owner_ref 的调查或恢复动作取得缺失证据；确认清单"
                            "完整时提交 "
                            "survey_complete=true 且 action=null。清点完成只表示可见"
                            "区块和操作已经列全，不要求先点击已列操作；若你只是想"
                            "点击清单中的下一项，说明应先完成清点。"
                        )
                    self.ledger.event(
                        "same_turn_operation_rejected",
                        state_id=self.ledger.current_state_id,
                        owner_ref=turn.action.owner_ref,
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue
            current_survey = self.ledger.survey_task(self.ledger.current_state_id)
            survey_observation = bool(
                turn.action is not None
                and not turn.action.owner_ref
                and (not turn.action.purpose
                     or turn.action.purpose in {"survey", "recover"})
            )
            if (current_survey is not None
                    and current_survey.status in {"pending", "active"}
                    and page_report is None
                    and not survey_observation):
                self.correction = (
                    "页面清点尚未完成；请提交完整 page_report，或先执行一个 "
                    "survey/recover 观察动作。"
                )
                self.artifacts.checkpoint(self.ledger)
                continue

            active_task = self.ledger.current_task()
            if (active_task is not None
                    and active_task.kind == "explore_operation"
                    and turn.previous_action is None
                    and page_report is None
                    and turn.action is None
                    and not turn.current_task_result
                    and not turn.finish):
                issue = (
                    "本轮没有结算前一动作、登记新页面事实、执行 GUI 动作或"
                    "结算当前 Operation，因此没有产生任何探索进展。请立即执行"
                    "页面卡片中的目标 owner；若目标尚不可达，先用当前可见 owner"
                    "导航或用空 owner_ref 恢复，不能只等待下一轮。"
                )
                self.ledger.event(
                    "operation_turn_without_progress_rejected",
                    task_id=active_task.task_id,
                    operation_id=active_task.operation_id,
                )
                self._record_action_rejection(active_task, issue)
                self.artifacts.checkpoint(self.ledger)
                continue

            self.correction = ""
            if turn.current_task_result:
                active_task = self.ledger.current_task()
                if active_task is None or active_task.kind != "explore_operation":
                    self.correction = (
                        "current_task_result 只能结算当前 active 的操作任务"
                    )
                    self.artifacts.checkpoint(self.ledger)
                    continue
                self._clear_action_rejections()
                self.scheduler.settle(
                    self.ledger,
                    active_task,
                    result=turn.current_task_result,
                    reason=turn.reason,
                )
                self.ledger.event(
                    "current_task_settled",
                    task_id=active_task.task_id,
                    operation_id=active_task.operation_id,
                    result=turn.current_task_result,
                    reason=turn.reason,
                )
                self.artifacts.checkpoint(self.ledger)
                observation = self.env._get_obs() or observation
                continue
            if turn.action is not None:
                active_task = self.ledger.current_task()
                try:
                    bound_action = self._bind_action(active_task, turn.action)
                except ValueError as exc:
                    self._record_action_rejection(active_task, str(exc))
                    self.artifacts.checkpoint(self.ledger)
                    continue
                if (active_task is None
                        and current_survey is not None
                        and current_survey.status in {"pending", "active"}
                        and bound_action.purpose in {"survey", "recover"}):
                    current_survey.status = "active"
                    self.ledger.current_task_id = current_survey.task_id
                    active_task = current_survey
                issue = self._validate_action(active_task, bound_action)
                if issue:
                    self._record_action_rejection(active_task, issue)
                    self.artifacts.checkpoint(self.ledger)
                    continue
                if self.actions_used >= self.max_actions:
                    stop_reason = "action_limit"
                    break
                self._clear_action_rejections()
                observation = self._execute(
                    task=active_task,
                    action=bound_action,
                    screenshot=screenshot,
                )
                self.artifacts.checkpoint(self.ledger)
                continue

            self.artifacts.checkpoint(self.ledger)
            gaps = self.scheduler.gaps(self.ledger)
            if turn.finish and not gaps and not self.pending_attempt_id:
                stop_reason = "complete"
                break
            if turn.finish and gaps:
                if (not self.pending_attempt_id
                        and not any(
                            task.status in OPEN_TASK_STATES
                            for task in self.ledger.tasks.values())):
                    stop_reason = "terminal_gaps"
                    break
                self.correction = "仍有未结算任务：" + "；".join(gaps[:6])
            observation = self.env._get_obs() or observation
        gaps = self.scheduler.gaps(self.ledger)
        status = "complete" if stop_reason == "complete" and not gaps else "partial"
        self.artifacts.checkpoint(self.ledger)
        bundle_status = "compiled"
        bundle: Dict[str, Any] = {}
        bundle_error = ""
        try:
            bundle = compile_modular_bundle(
                self.ledger,
                output_root=self.output_root,
                app_name=self.app_name,
                stop_reason=stop_reason,
            )
        except (OSError, TypeError, ValueError) as exc:
            bundle_status = "compile_failed"
            bundle_error = str(exc)[:1000]
        completion = {
            "schema": "modular_completion.v3",
            "status": status,
            "stop_reason": stop_reason,
            "actions_used": self.actions_used,
            "model_turns": self.model_turns,
            "pages": len(self.ledger.pages),
            "states": len(self.ledger.states),
            "regions": len(self.ledger.regions),
            "region_variants": len(self.ledger.region_variants),
            "elements": len(self.ledger.elements),
            "operations": len(self.ledger.canonical_operations),
            "operation_bindings": len(self.ledger.operations),
            "tasks": logical_task_count(self.ledger),
            "task_bindings": len(self.ledger.tasks),
            "transitions": len(self.ledger.transitions),
            "gaps": gaps,
            "bundle_status": bundle_status,
            "bundle": bundle,
            "bundle_error": bundle_error,
        }
        self.artifacts.write_completion(completion)
        return ExplorationResult(
            status=status,
            stop_reason=stop_reason,
            actions_used=self.actions_used,
            model_turns=self.model_turns,
            output_root=self.output_root,
            gaps=tuple(gaps),
        )


def _build_explorer_agent(
    *,
    backend: str,
    transport_agent: Any,
    model: str,
    output_root: str,
    api_config: Optional[ExploreAPIConfig] = None,
) -> Any:
    backend_name = str(backend or "").strip().casefold()
    if backend_name == "qwen_api":
        return QwenExplorerAgent(
            transport=transport_agent,
            model=model,
            output_root=output_root,
        )
    if backend_name == "codex_cli":
        return CodexExplorerAgent(
            model=model,
            output_root=output_root,
        )
    if backend_name == "openai_api":
        if not isinstance(api_config, ExploreAPIConfig):
            raise ValueError("openai_api requires validated local API config")
        return OpenAIAPIExplorerAgent(
            base_url=api_config.base_url,
            api_key=api_config.api_key,
            model=api_config.model,
            reasoning_effort=api_config.reasoning_effort,
            timeout=api_config.timeout_seconds,
            output_root=output_root,
        )
    raise ValueError(f"unknown modular explore backend: {backend}")


def run(
    *,
    env: Any,
    app_name: str,
    output_root: str,
    initial_obs: Dict[str, Any],
    model: str,
    transport_agent: Any,
    max_actions: int,
    backend: str = "qwen_api",
    desktop_window_owner: Any = None,
    relaunch_fn: Any = None,
    resume_path: str = "",
    api_config: Optional[ExploreAPIConfig] = None,
    run_checkpoint: Any = None,
    package_versions: Optional[Mapping[str, str]] = None,
    seed_plan_digest: str = "",
    save_environment: Any = None,
    delete_environment: Any = None,
) -> ExplorationResult:
    platform = str(getattr(env, "vm_platform", "desktop") or "desktop")
    agent = _build_explorer_agent(
        backend=backend,
        transport_agent=transport_agent,
        model=model,
        output_root=output_root,
        api_config=api_config,
    )
    runtime = ExplorationRuntime(
        env=env,
        app_name=app_name,
        platform=platform,
        output_root=output_root,
        agent=agent,
        max_actions=max_actions,
        desktop_window_owner=desktop_window_owner,
        relaunch_fn=relaunch_fn,
        run_checkpoint=run_checkpoint,
        package_versions=package_versions,
        seed_plan_digest=seed_plan_digest,
        save_environment=save_environment,
        delete_environment=delete_environment,
    )
    resume_observation = dict(initial_obs or {})
    if str(resume_path or "").strip():
        if runtime.scope.check() != "target":
            recovered = runtime.scope.recover()
            if isinstance(recovered, dict):
                resume_observation = dict(recovered)
        if runtime.scope.check() != "target":
            return ExplorationResult(
                status="partial",
                stop_reason="resume_scope_unresolved",
                actions_used=0,
                model_turns=0,
                output_root=output_root,
                gaps=(runtime.scope.last_reason or "resume scope unresolved",),
            )
        screenshot = resume_observation.get("screenshot")
        if (not isinstance(screenshot, (bytes, bytearray))
                or not screenshot
                or not runtime.restore(str(resume_path), bytes(screenshot))):
            return ExplorationResult(
                status="partial",
                stop_reason="resume_location_unresolved",
                actions_used=0,
                model_turns=0,
                output_root=output_root,
                gaps=(runtime.resume_error or "resume location unresolved",),
            )
    result = runtime.run(resume_observation)
    if result.status == "complete" and run_checkpoint is not None \
            and delete_environment is not None:
        run_checkpoint.clear(delete_environment=delete_environment)
    return result


__all__ = ["ExplorationResult", "ExplorationRuntime", "run"]
