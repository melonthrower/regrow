"""Single in-memory and JSON-serializable source of traversal truth."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Type, TypeVar
import copy
import json

from .models import (
    ActionAttempt,
    HistoryItem,
    Operation,
    Page,
    PageState,
    Region,
    RegionOccurrence,
    Task,
    Transition,
    record_dict,
)


T = TypeVar("T")


class ExplorationLedger:
    """Mutable records with stable framework-owned identifiers.

    Semantic decisions arrive from the Agent.  This class only allocates IDs,
    stores accepted records, and exposes deterministic queries.
    """

    schema = "modular_exploration.v1"

    def __init__(self) -> None:
        self.pages: Dict[str, Page] = {}
        self.states: Dict[str, PageState] = {}
        self.regions: Dict[str, Region] = {}
        self.occurrences: Dict[str, RegionOccurrence] = {}
        self.operations: Dict[str, Operation] = {}
        self.tasks: Dict[str, Task] = {}
        self.attempts: Dict[str, ActionAttempt] = {}
        self.transitions: List[Transition] = []
        self.history: List[HistoryItem] = []
        self.events: List[Dict[str, Any]] = []
        self.current_page_id = ""
        self.current_state_id = ""
        self.current_task_id = ""
        self._counters: Dict[str, int] = {
            key: 1 for key in (
                "page", "state", "region", "occurrence", "operation",
                "task", "attempt", "transition", "event", "history",
            )
        }

    def clone(self) -> "ExplorationLedger":
        return copy.deepcopy(self)

    def mint(self, kind: str) -> str:
        prefixes = {
            "page": "p", "state": "s", "region": "r",
            "occurrence": "ro", "operation": "o", "task": "t",
            "attempt": "a", "transition": "e", "event": "ev",
            "history": "h",
        }
        number = self._counters[kind]
        self._counters[kind] = number + 1
        return f"{prefixes[kind]}{number}"

    def event(self, kind: str, **payload: Any) -> Dict[str, Any]:
        event = {
            "event_id": self.mint("event"),
            "seq": len(self.events) + 1,
            "kind": kind,
            "payload": payload,
        }
        self.events.append(event)
        return event

    def current_task(self) -> Optional[Task]:
        return self.tasks.get(self.current_task_id)

    def page_states(self, page_id: str) -> List[PageState]:
        page = self.pages.get(page_id)
        return [self.states[sid] for sid in (page.state_ids if page else [])]

    def state_occurrences(self, state_id: str) -> List[RegionOccurrence]:
        state = self.states.get(state_id)
        return [
            self.occurrences[oid]
            for oid in (state.region_occurrence_ids if state else [])
        ]

    def region_operations(self, region_id: str) -> List[Operation]:
        region = self.regions.get(region_id)
        return [
            self.operations[oid]
            for oid in (region.operation_ids if region else [])
        ]

    def operation_task(self, operation_id: str) -> Optional[Task]:
        return next(
            (task for task in self.tasks.values()
             if task.kind == "explore_operation"
             and task.operation_id == operation_id),
            None,
        )

    def survey_task(self, state_id: str) -> Optional[Task]:
        return next(
            (task for task in self.tasks.values()
             if task.kind == "survey_page" and task.state_id == state_id),
            None,
        )

    def add_history(
        self,
        *,
        task_id: str,
        purpose: str,
        action: str,
        target: str,
        parameters: Mapping[str, Any],
        result: str,
        source_state_id: str,
        target_state_id: str = "",
    ) -> HistoryItem:
        item = HistoryItem(
            seq=self._counters["history"],
            task_id=task_id,
            purpose=purpose,
            action=action,
            target=target,
            parameters=dict(parameters),
            result=result,
            source_state_id=source_state_id,
            target_state_id=target_state_id,
        )
        self._counters["history"] += 1
        self.history.append(item)
        return item

    def snapshot(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "current_page_id": self.current_page_id,
            "current_state_id": self.current_state_id,
            "current_task_id": self.current_task_id,
            "counters": dict(self._counters),
            "pages": [record_dict(item) for item in self.pages.values()],
            "states": [record_dict(item) for item in self.states.values()],
            "regions": [record_dict(item) for item in self.regions.values()],
            "occurrences": [record_dict(item) for item in self.occurrences.values()],
            "operations": [record_dict(item) for item in self.operations.values()],
            "tasks": [record_dict(item) for item in self.tasks.values()],
            "attempts": [record_dict(item) for item in self.attempts.values()],
            "transitions": [record_dict(item) for item in self.transitions],
            "history": [record_dict(item) for item in self.history],
            "events": copy.deepcopy(self.events),
        }

    def save(self, path: str | Path) -> None:
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(
            json.dumps(self.snapshot(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(output)

    @staticmethod
    def _restore_record(record_type: Type[T], raw: Mapping[str, Any]) -> T:
        allowed = {item.name for item in fields(record_type)}
        return record_type(**{key: value for key, value in raw.items()
                              if key in allowed})

    @classmethod
    def load(cls, path: str | Path) -> "ExplorationLedger":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if raw.get("schema") != cls.schema:
            raise ValueError("unsupported modular exploration ledger schema")
        ledger = cls()
        collections: Iterable[tuple[str, Type[Any], str]] = (
            ("pages", Page, "page_id"),
            ("states", PageState, "state_id"),
            ("regions", Region, "region_id"),
            ("occurrences", RegionOccurrence, "occurrence_id"),
            ("operations", Operation, "operation_id"),
            ("tasks", Task, "task_id"),
            ("attempts", ActionAttempt, "attempt_id"),
        )
        for name, record_type, key in collections:
            restored = [cls._restore_record(record_type, item)
                        for item in raw.get(name, [])]
            setattr(ledger, name, {getattr(item, key): item for item in restored})
        ledger.transitions = [
            cls._restore_record(Transition, item)
            for item in raw.get("transitions", [])
        ]
        ledger.history = [
            cls._restore_record(HistoryItem, item)
            for item in raw.get("history", [])
        ]
        ledger.events = list(raw.get("events") or [])
        ledger.current_page_id = str(raw.get("current_page_id") or "")
        ledger.current_state_id = str(raw.get("current_state_id") or "")
        ledger.current_task_id = str(raw.get("current_task_id") or "")
        for key, value in dict(raw.get("counters") or {}).items():
            if key in ledger._counters and isinstance(value, int) and value > 0:
                ledger._counters[key] = value
        return ledger


__all__ = ["ExplorationLedger"]
