"""Rich-based real-time observability for graph exploration.

Uses the ``rich`` library for formatted console output.  Falls back to
plain ``logging`` if ``rich`` is not installed so the system never
crashes on a missing optional dependency.
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("desktopenv.graph.explorer")

try:
    from rich.console import Console
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.progress_bar import ProgressBar
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

_console: Optional[Any] = Console(stderr=True) if RICH_AVAILABLE else None


# ═════════════════════════════════════════════════════════════════════════════
# State-entry / memory-filter log
# ═════════════════════════════════════════════════════════════════════════════

def log_state_entry(
    state_id: str,
    total_elements: int,
    actionable: int,
    memory_filtered: int,
    blacklisted: int,
    filtered_examples: List[str],
    new_examples: List[str],
) -> None:
    """Log a state-entry summary with memory filtering stats."""
    if not RICH_AVAILABLE:
        logger.info(
            "[Memory] State %s: %d total, %d actionable, "
            "%d memory-filtered, %d blacklisted",
            state_id[:8], total_elements, actionable,
            memory_filtered, blacklisted,
        )
        return

    filtered_str = ", ".join(filtered_examples[:5]) if filtered_examples else "none"
    new_str = ", ".join(new_examples[:5]) if new_examples else "none"

    msg = (
        f"[bold]State[/bold] [cyan]{state_id[:8]}[/cyan]\n"
        f"Total elements: {total_elements}  →  "
        f"[green]{actionable} actionable[/green], "
        f"[yellow]{memory_filtered} memory-filtered[/yellow], "
        f"[red]{blacklisted} blacklisted[/red]\n"
    )
    if memory_filtered > 0:
        msg += f"[yellow]Filtered (known):[/yellow] {filtered_str}\n"
    if actionable > 0:
        msg += f"[green]Focusing on:[/green] {new_str}"

    _console.print(Panel(msg, title="[bold blue]Memory Filter[/bold blue]",
                         border_style="blue"))


# ═════════════════════════════════════════════════════════════════════════════
# List-probing log
# ═════════════════════════════════════════════════════════════════════════════

def log_list_probing(
    list_tag: str,
    list_size: int,
    is_data_list: bool,
    skipped: int,
) -> None:
    """Log list isomorphism probing results."""
    if not RICH_AVAILABLE:
        kind = "Data List" if is_data_list else "Functional List"
        logger.info(
            "[Pruning] %s (%s, %d items, %d skipped)",
            kind, list_tag, list_size, skipped,
        )
        return

    if is_data_list:
        msg = (
            f"[bold red]Data List detected[/bold red] ({list_tag})\n"
            f"Items: {list_size}  |  [red]Skipped: {skipped}[/red]\n"
            f"Probed 2 items → same destination structure → homogeneous data."
        )
        style = "red"
    else:
        msg = (
            f"[bold green]Functional List detected[/bold green] ({list_tag})\n"
            f"Items: {list_size}  |  All items will be explored.\n"
            f"Probed 2 items → different destination structures."
        )
        style = "green"

    _console.print(Panel(msg, title="[bold]List Probing[/bold]",
                         border_style=style))


# ═════════════════════════════════════════════════════════════════════════════
# Action log
# ═════════════════════════════════════════════════════════════════════════════

def log_action(
    action_num: int,
    src_state: str,
    dst_state: str,
    element_label: str,
    action_type: str,
) -> None:
    if not RICH_AVAILABLE:
        logger.info(
            "Action %d: %s → %s  (%s, %s)",
            action_num, src_state[:8], dst_state[:8],
            element_label, action_type,
        )
        return

    _console.print(
        f"  [bold]#{action_num}[/bold] "
        f"[cyan]{src_state[:8]}[/cyan] → [cyan]{dst_state[:8]}[/cyan]  |  "
        f"[yellow]{element_label}[/yellow] ([dim]{action_type}[/dim])"
    )


def log_backtrack(src: str, dst: str, method: str) -> None:
    if not RICH_AVAILABLE:
        logger.info("[Backtrack] %s → %s via %s", src[:8], dst[:8], method)
        return

    _console.print(
        f"  [bold magenta]↩ Backtrack[/bold magenta] "
        f"[cyan]{src[:8]}[/cyan] → [cyan]{dst[:8]}[/cyan] via {method}"
    )


# ═════════════════════════════════════════════════════════════════════════════
# Exploration summary
# ═════════════════════════════════════════════════════════════════════════════

def log_exploration_summary(
    states: int,
    edges: int,
    actions: int,
    memory_filtered_total: int,
    blacklisted_total: int,
    list_skipped_total: int,
) -> None:
    if not RICH_AVAILABLE:
        logger.info(
            "Exploration done: %d states, %d edges, %d actions.  "
            "Savings: %d memory-filtered, %d blacklisted, %d list-skipped",
            states, edges, actions,
            memory_filtered_total, blacklisted_total, list_skipped_total,
        )
        return

    table = Table(title="Exploration Summary", show_header=False,
                  border_style="green")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("States discovered", str(states))
    table.add_row("Edges (transitions)", str(edges))
    table.add_row("Actions executed", str(actions))
    table.add_row("[yellow]Memory-filtered elements[/yellow]",
                  str(memory_filtered_total))
    table.add_row("[red]Blacklisted elements[/red]",
                  str(blacklisted_total))
    table.add_row("[red]List items skipped[/red]",
                  str(list_skipped_total))
    saved = memory_filtered_total + blacklisted_total + list_skipped_total
    table.add_row("[bold green]Total interactions saved[/bold green]",
                  f"[bold]{saved}[/bold]")
    _console.print(table)


# ═════════════════════════════════════════════════════════════════════════════
# Live progress dashboard
# ═════════════════════════════════════════════════════════════════════════════

def derive_page_name(
    elements: List[Dict[str, Any]],
    app_name: str = "",
    state_id: str = "",
) -> str:
    """Derive a human-readable page name from element list.

    Scans for ``heading`` or ``frame`` elements and uses the first
    non-empty name.  Falls back to ``app_name (state_id[:8])``.
    """
    for e in elements:
        tag = (e.get("tag", "") or "").lower() if isinstance(e, dict) else getattr(e, "tag", "").lower()
        name = (e.get("name", "") or "") if isinstance(e, dict) else getattr(e, "name", "")
        if tag in ("heading", "frame") and name:
            return name
    if app_name:
        suffix = f" ({state_id[:8]})" if state_id else ""
        return f"{app_name}{suffix}"
    return state_id[:8] if state_id else "Unknown"


@dataclass
class DashboardState:
    """Mutable snapshot of exploration progress for dashboard rendering."""
    app_name: str = ""
    actions_taken: int = 0
    max_actions: int = 200
    states_discovered: int = 0
    states_unreachable: int = 0
    elements_explored: int = 0
    elements_total: int = 0
    current_state_id: str = ""
    current_page_name: str = ""
    remaining_on_page: int = 0
    next_action: str = ""
    phase: str = "Initializing"
    recent_actions: List[str] = field(default_factory=list)


class ExplorationDashboard:
    """Live-updating terminal dashboard for graph exploration.

    Wraps ``rich.Live`` for in-place terminal updates.  When Rich is not
    available, falls back to periodic ``logger.info`` lines.
    """

    MAX_RECENT = 5

    # Throttle interval (seconds) for non-Live fallback on Windows.
    _PRINT_INTERVAL = 3.0

    def __init__(self, app_name: str, max_actions: int) -> None:
        self.state = DashboardState(app_name=app_name, max_actions=max_actions)
        self._live: Optional[Any] = None
        self._use_live = RICH_AVAILABLE and sys.platform != "win32"
        self._last_print_ts: float = 0.0
        if self._use_live:
            self._live = Live(
                self._render(),
                console=_console,
                refresh_per_second=2,
                transient=False,
            )

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._live:
            self._live.start()

    def stop(self) -> None:
        if self._live:
            self._live.stop()
        elif RICH_AVAILABLE:
            # Print final dashboard frame on non-Live mode
            _console.print(self._render())

    # ── Update methods (called from traversal.py) ─────────────────────────

    def update_state(
        self,
        state_id: str,
        elements: List[Dict[str, Any]],
        actionable_count: int,
        states_discovered: int,
        states_unreachable: int = 0,
    ) -> None:
        s = self.state
        s.current_state_id = state_id
        s.current_page_name = derive_page_name(elements, s.app_name, state_id)
        s.remaining_on_page = actionable_count
        s.states_discovered = states_discovered
        s.states_unreachable = states_unreachable
        s.phase = "Deciding"
        self._refresh()

    def update_next_action(self, element_label: str) -> None:
        self.state.next_action = element_label
        self._refresh()

    def update_phase(self, phase: str) -> None:
        self.state.phase = phase
        self._refresh()

    def update_progress(
        self,
        actions_taken: int,
        elements_explored: int,
        elements_total: int,
    ) -> None:
        s = self.state
        s.actions_taken = actions_taken
        s.elements_explored = elements_explored
        s.elements_total = elements_total
        self._refresh()

    def record_action(
        self,
        action_num: int,
        src_name: str,
        dst_name: str,
        label: str,
    ) -> None:
        entry = f"#{action_num}  {src_name} -> {dst_name}  ({label})"
        self.state.recent_actions.append(entry)
        if len(self.state.recent_actions) > self.MAX_RECENT:
            self.state.recent_actions = self.state.recent_actions[-self.MAX_RECENT:]
        self.state.phase = "Deciding"
        self._refresh()
        self._log_fallback()

    def record_backtrack(self, src_name: str, dst_name: str, method: str) -> None:
        entry = f"     {src_name} -> {dst_name}  (Backtrack: {method})"
        self.state.recent_actions.append(entry)
        if len(self.state.recent_actions) > self.MAX_RECENT:
            self.state.recent_actions = self.state.recent_actions[-self.MAX_RECENT:]
        self.state.phase = "Deciding"
        self._refresh()

    # ── Rendering ─────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        if self._live:
            self._live.update(self._render())
        elif RICH_AVAILABLE:
            # Windows fallback: throttled print to avoid ghost frames
            now = time.monotonic()
            if now - self._last_print_ts >= self._PRINT_INTERVAL:
                self._last_print_ts = now
                _console.print(self._render())

    def _render(self) -> Any:
        """Build the dashboard as a Rich Panel containing a Table."""
        s = self.state

        table = Table(
            show_header=False,
            expand=True,
            box=None,
            padding=(0, 1),
        )
        table.add_column("key", style="bold", width=14)
        table.add_column("value")

        # Progress bar
        pct = s.actions_taken / max(s.max_actions, 1)
        bar_width = 30
        filled = int(pct * bar_width)
        bar = "=" * filled + ">" + "-" * max(0, bar_width - filled - 1)
        table.add_row(
            "Progress",
            f"[{bar}]  {s.actions_taken}/{s.max_actions} actions",
        )

        # Pages
        unreachable_str = f", {s.states_unreachable} unreachable" if s.states_unreachable else ""
        table.add_row(
            "Pages",
            f"{s.states_discovered} discovered{unreachable_str}",
        )

        # Elements
        if s.elements_total > 0:
            elem_pct = s.elements_explored / s.elements_total * 100
            table.add_row(
                "Elements",
                f"{s.elements_explored}/{s.elements_total} explored ({elem_pct:.0f}%)",
            )
        else:
            table.add_row("Elements", "0 discovered")

        table.add_row("", "")  # spacer

        # Current state
        table.add_row(
            "Current",
            f"{s.current_page_name}  [dim]({s.current_state_id[:8]})[/dim]",
        )
        table.add_row("Remaining", f"{s.remaining_on_page} elements on this page")

        # Phase + Next action
        phase_style = {
            "Deciding": "green",
            "Executing": "yellow",
            "Waiting for UI": "yellow",
            "Backtracking": "magenta",
            "Initializing": "cyan",
        }.get(s.phase, "white")
        next_str = f"[{phase_style}]{s.phase}[/{phase_style}]"
        if s.next_action:
            next_str += f"  {s.next_action}"
        table.add_row("Next", next_str)

        table.add_row("", "")  # spacer

        # Recent actions
        if s.recent_actions:
            table.add_row("[dim]Recent[/dim]", "")
            for entry in s.recent_actions[-self.MAX_RECENT:]:
                table.add_row("", f"[dim]{entry}[/dim]")

        title = f"Graph Explorer: {s.app_name}"
        return Panel(table, title=f"[bold]{title}[/bold]", border_style="blue")

    def _log_fallback(self) -> None:
        """Plain-text log line for file loggers (always emitted)."""
        s = self.state
        pct = (
            f"{s.elements_explored}/{s.elements_total}"
            if s.elements_total > 0
            else "0"
        )
        logger.info(
            "[Dashboard] #%d/%d | Page: %s (%s) | %d pages | %s explored | Next: %s",
            s.actions_taken,
            s.max_actions,
            s.current_page_name,
            s.current_state_id[:8],
            s.states_discovered,
            pct,
            s.next_action or s.phase,
        )
