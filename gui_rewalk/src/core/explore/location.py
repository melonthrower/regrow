"""Current application Page and material State binding."""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import ScreenReport
from .ledger import ExplorationLedger
from .models import Page, PageState, Task


@dataclass(frozen=True)
class LocationResult:
    ok: bool
    ledger: ExplorationLedger
    page_id: str = ""
    state_id: str = ""
    issue: str = ""
    created_state: bool = False


def bind_screen(
    ledger: ExplorationLedger,
    screen: ScreenReport,
    *,
    screenshot_ref: str,
) -> LocationResult:
    """Bind a model observation without deriving identity from its wording."""
    staged = ledger.clone()
    if screen.identity == "uncertain":
        return LocationResult(
            False, ledger, issue=(
                "当前页面身份仍不确定；请根据截图与已知页面记录明确复用或新建，"
                "不要在身份未定时登记区块或执行功能动作。"
            ),
        )

    created_state = False
    exact_page = staged.pages.get(screen.page_ref)
    exact_state = staged.states.get(screen.state_ref)
    exact_known = (
        exact_page is not None
        and exact_state is not None
        and exact_state.page_id == exact_page.page_id
    )
    if screen.identity == "known" or exact_known:
        page = staged.pages.get(screen.page_ref)
        state = staged.states.get(screen.state_ref)
        if page is None:
            return LocationResult(False, ledger, issue=(
                f"未知页面编号 {screen.page_ref}；请使用状态栏中存在的编号。"))
        if state is None:
            return LocationResult(False, ledger, issue=(
                f"未知状态编号 {screen.state_ref}；请使用状态栏中存在的编号。"))
        if state.page_id != page.page_id:
            owner = staged.pages.get(state.page_id)
            owner_text = (
                f"{state.page_id}（{owner.name}）" if owner else state.page_id
            )
            return LocationResult(False, ledger, issue=(
                f"状态 {screen.state_ref} 属于页面 {owner_text}，不是 "
                f"{screen.page_ref}；若当前截图是该状态，请改用正确的 "
                "page_ref。"))
        page_id, state_id = page.page_id, state.state_id
    else:
        if screen.identity == "new_state":
            page = staged.pages.get(screen.page_ref)
            if page is None:
                return LocationResult(False, ledger, issue=(
                    f"要新增状态的页面编号 {screen.page_ref} 不存在。"))
            page_id = page.page_id
        else:
            page_id = staged.mint("page")
            staged.pages[page_id] = Page(
                page_id=page_id,
                name=screen.page_name,
                summary=screen.page_summary,
            )
        state_id = staged.mint("state")
        staged.states[state_id] = PageState(
            state_id=state_id,
            page_id=page_id,
            name=screen.state_name,
            summary=screen.state_summary,
            screenshot_ref=screenshot_ref,
        )
        staged.pages[page_id].state_ids.append(state_id)
        task_id = staged.mint("task")
        staged.tasks[task_id] = Task(
            task_id=task_id,
            kind="survey_page",
            status="pending",
            state_id=state_id,
            created_seq=len(staged.tasks) + 1,
        )
        staged.event(
            "state_registered",
            page_id=page_id,
            state_id=state_id,
            screenshot_ref=screenshot_ref,
        )
        created_state = True

    staged.current_page_id = page_id
    staged.current_state_id = state_id
    return LocationResult(
        True,
        staged,
        page_id=page_id,
        state_id=state_id,
        created_state=created_state,
    )


__all__ = ["LocationResult", "bind_screen"]
