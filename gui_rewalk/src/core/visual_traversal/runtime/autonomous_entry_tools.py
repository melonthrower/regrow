"""Pure entry ledger contracts for autonomous Region inspection.

This module deliberately has no GUI or model dependency.  It accepts model
observations as discoveries, while action attempts and verification remain
framework-owned facts.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


class EntryStatus(str, Enum):
    DISCOVERED = "discovered"
    ATTEMPTED = "attempted"
    VERIFIED = "verified"
    UNRESOLVED = "unresolved"
    INFERRED = "inferred"


def _key(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _required_text(value: Any, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field_name} must be non-empty")
    return text


def _bbox(value: Any) -> Optional[Tuple[float, float, float, float]]:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("temporary_bbox_1000 must be [x1,y1,x2,y2]")
    try:
        result = tuple(float(item) for item in value)
    except (TypeError, ValueError) as exc:
        raise ValueError("temporary_bbox_1000 values must be numbers") from exc
    x1, y1, x2, y2 = result
    if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000):
        raise ValueError("temporary_bbox_1000 is outside the 0..1000 frame")
    return result


@dataclass
class EntryRecord:
    entry_id: str
    page_name: str
    region_name: str
    target: str
    control_type: str = "control"
    current_value: str = ""
    status: EntryStatus = EntryStatus.DISCOVERED
    temporary_bbox_1000: Optional[Tuple[float, float, float, float]] = None
    bbox_frame_id: str = ""
    discovery_source: str = "inspect_region"
    observation_count: int = 1
    attempt_count: int = 0
    last_result: str = ""
    recent_results: List[Dict[str, str]] = field(default_factory=list)
    source_state_id: str = ""
    destination_page: str = ""
    destination_state_id: str = ""
    representative_entry_id: str = ""
    equivalence_reason: str = ""
    equivalent_occurrences: List[Dict[str, Any]] = field(default_factory=list)
    inferred_edge_recorded: bool = False
    task_eligible: bool = True

    def executable_in(self, frame_id: str) -> bool:
        """A temporary box is executable only on the frame that produced it."""
        return bool(
            self.temporary_bbox_1000
            and self.bbox_frame_id
            and self.bbox_frame_id == str(frame_id or "")
        )

    def serializable(self) -> Dict[str, Any]:
        result = asdict(self)
        result["status"] = self.status.value
        if self.temporary_bbox_1000 is not None:
            result["temporary_bbox_1000"] = list(self.temporary_bbox_1000)
        return result


@dataclass(frozen=True)
class StatusUpdate:
    entry_id: str
    before: str
    after: str
    requested: str
    reason: str


@dataclass(frozen=True)
class PossibleDuplicate:
    entry_id: str
    possible_duplicate_of: str
    reason: str


@dataclass
class InspectionDelta:
    added: List[str] = field(default_factory=list)
    matched: List[str] = field(default_factory=list)
    status_updates: List[StatusUpdate] = field(default_factory=list)
    possible_duplicates: List[PossibleDuplicate] = field(default_factory=list)

    def serializable(self) -> Dict[str, Any]:
        return {
            "added": list(self.added),
            "matched": list(self.matched),
            "status_updates": [asdict(item) for item in self.status_updates],
            "possible_duplicates": [
                asdict(item) for item in self.possible_duplicates
            ],
        }


@dataclass(frozen=True)
class PendingEntryAction:
    action_id: str
    entry_id: str
    frame_id: str
    backfilled: bool


class AutonomousEntryLedger:
    """Small in-memory ledger for autonomous entry discovery and action facts."""

    def __init__(self) -> None:
        self._entries: Dict[str, EntryRecord] = {}
        self._pending: Dict[str, PendingEntryAction] = {}
        self._next_entry = 1
        self._next_action = 1

    @property
    def entries(self) -> Tuple[EntryRecord, ...]:
        return tuple(self._entries.values())

    @property
    def pending_actions(self) -> Tuple[PendingEntryAction, ...]:
        return tuple(self._pending.values())

    def get(self, entry_id: str) -> EntryRecord:
        try:
            return self._entries[str(entry_id)]
        except KeyError as exc:
            raise KeyError(f"unknown autonomous entry: {entry_id}") from exc

    def inspect_region(
        self,
        *,
        page_name: str,
        region_name: str,
        frame_id: str,
        observations: Sequence[Mapping[str, Any]],
        source_state_id: str = "",
    ) -> InspectionDelta:
        """Merge one model Region observation and return only its incremental delta.

        Observation statuses may be ``discovered`` or ``unresolved``.  A model
        request for ``attempted`` or ``verified`` is retained in the delta as a
        rejected status update and cannot create an action fact.
        """
        page_name = _required_text(page_name, "page_name")
        region_name = _required_text(region_name, "region_name")
        frame_id = _required_text(frame_id, "frame_id")
        delta = InspectionDelta()
        for raw in observations:
            if not isinstance(raw, Mapping):
                raise ValueError("each Region observation must be an object")
            record, added, status_update = self._merge_observation(
                page_name=page_name,
                region_name=region_name,
                frame_id=frame_id,
                raw=raw,
                source="inspect_region",
                source_state_id=source_state_id,
            )
            destination = delta.added if added else delta.matched
            if record.entry_id not in destination:
                destination.append(record.entry_id)
            if status_update is not None:
                delta.status_updates.append(status_update)
        return delta

    def record_agent_update(
        self,
        *,
        page_name: str,
        region_name: str,
        frame_id: str,
        observations: Sequence[Mapping[str, Any]],
        source_state_id: str = "",
    ) -> InspectionDelta:
        """Merge entries reported directly by the persistent main Agent."""
        page_name = _required_text(page_name, "page_name")
        region_name = _required_text(region_name, "region_name")
        frame_id = _required_text(frame_id, "frame_id")
        delta = InspectionDelta()
        preexisting_entry_ids = set(self._entries)
        for raw in observations:
            if not isinstance(raw, Mapping):
                raise ValueError("each Agent entry update must be an object")
            unknown = sorted(set(raw) - {
                "region_name", "target", "bbox_1000",
                "equivalent_to_entry_id", "equivalent_occurrences",
            })
            if unknown:
                raise ValueError(
                    f"new entry has unsupported fields: {unknown}")
            equivalent_to = str(raw.get("equivalent_to_entry_id") or "").strip()
            if equivalent_to and equivalent_to not in preexisting_entry_ids:
                raise ValueError(
                    "equivalent_to_entry_id must reference an entry that existed "
                    "before this page_update")
            representative_id = ""
            if equivalent_to:
                representative_id = self.canonical_entry_id(equivalent_to)
                representative = self.get(representative_id)
                if representative.status is not EntryStatus.VERIFIED:
                    raise ValueError(
                        "equivalent_to_entry_id must reference a verified entry")
            occurrences = raw.get("equivalent_occurrences", [])
            if not isinstance(occurrences, list):
                raise ValueError("equivalent_occurrences must be an array")
            normalized_occurrences = []
            for occurrence in occurrences:
                if not isinstance(occurrence, Mapping):
                    raise ValueError("each equivalent occurrence must be an object")
                occurrence_unknown = sorted(
                    set(occurrence) - {"target", "bbox_1000"})
                if occurrence_unknown:
                    raise ValueError(
                        "equivalent occurrence has unsupported fields: "
                        f"{occurrence_unknown}")
                occurrence_target = _required_text(
                    occurrence.get("target"), "equivalent occurrence target")
                occurrence_bbox = _bbox(occurrence.get("bbox_1000"))
                normalized_occurrences.append({
                    "target": occurrence_target,
                    "bbox_1000": (
                        list(occurrence_bbox)
                        if occurrence_bbox is not None else None
                    ),
                })
            normalized = {
                "target": raw.get("target"),
                "temporary_bbox_1000": raw.get("bbox_1000"),
                "equivalent_to_entry_id": representative_id,
                "equivalent_occurrences": normalized_occurrences,
            }
            target_key = _key(_required_text(raw.get("target"), "target"))
            exact_existing = next((
                entry for entry in self._entries.values()
                if (_key(entry.page_name) == _key(page_name)
                    and _key(entry.region_name) == _key(region_name)
                    and _key(entry.target) == target_key)
            ), None)
            if exact_existing is not None:
                before = exact_existing.status.value
                exact_existing.observation_count += 1
                bbox = _bbox(raw.get("bbox_1000"))
                if bbox is not None:
                    exact_existing.temporary_bbox_1000 = bbox
                    exact_existing.bbox_frame_id = frame_id
                if source_state_id and not exact_existing.source_state_id:
                    exact_existing.source_state_id = str(source_state_id).strip()
                if "equivalent_occurrences" in raw:
                    exact_existing.equivalent_occurrences = normalized_occurrences
                if equivalent_to:
                    if representative_id == exact_existing.entry_id:
                        raise ValueError("entry cannot be equivalent to itself")
                    self.declare_equivalence(
                        exact_existing.entry_id,
                        representative_entry_id=representative_id,
                        reason=(
                            "Agent linked this visible entry to the verified "
                            "shared-Region candidate during page survey."),
                    )
                if exact_existing.entry_id not in delta.matched:
                    delta.matched.append(exact_existing.entry_id)
                if before != exact_existing.status.value:
                    delta.status_updates.append(StatusUpdate(
                        entry_id=exact_existing.entry_id,
                        before=before,
                        after=exact_existing.status.value,
                        requested=EntryStatus.DISCOVERED.value,
                        reason="agent_declared_equivalence",
                    ))
                continue
            record, added, status_update = self._merge_observation(
                page_name=page_name,
                region_name=region_name,
                frame_id=frame_id,
                raw=normalized,
                source="main_agent_page_update",
                source_state_id=source_state_id,
            )
            if equivalent_to:
                record = self.declare_equivalence(
                    record.entry_id,
                    representative_entry_id=representative_id,
                    reason=(
                        "Agent linked this visible entry to the verified "
                        "shared-Region candidate during page survey."),
                )
            destination = delta.added if added else delta.matched
            if record.entry_id not in destination:
                destination.append(record.entry_id)
            if status_update is not None:
                delta.status_updates.append(status_update)
        return delta

    def canonical_entry_id(self, entry_id: str) -> str:
        """Resolve only Agent-declared equivalence links; never infer by text."""
        current = self.get(entry_id)
        seen = {current.entry_id}
        while current.representative_entry_id:
            next_id = current.representative_entry_id
            if next_id in seen:
                raise ValueError("entry equivalence cycle")
            seen.add(next_id)
            current = self.get(next_id)
        return current.entry_id

    def task_candidates(self) -> Tuple[EntryRecord, ...]:
        return tuple(
            record for record in self._entries.values()
            if not record.representative_entry_id
            and record.task_eligible
            and record.status in {EntryStatus.DISCOVERED, EntryStatus.UNRESOLVED}
        )

    @staticmethod
    def _remember_result(
        record: EntryRecord,
        *,
        outcome: str,
        result: str,
        destination_page: str = "",
        classification: str = "",
    ) -> None:
        item = {
            "outcome": str(outcome or "uncertain").strip()[:80],
            "result": str(result or "").strip()[:500],
        }
        if destination_page:
            item["destination_page"] = str(destination_page).strip()[:160]
        if classification:
            item["classification"] = str(classification).strip()[:80]
        record.recent_results = [
            *record.recent_results[-1:], item,
        ]

    def declare_equivalence(
        self,
        entry_id: str,
        *,
        representative_entry_id: str,
        reason: str,
    ) -> EntryRecord:
        """Apply one explicit task-local Agent judgment of stable semantics."""
        record = self.get(entry_id)
        representative_id = self.canonical_entry_id(representative_entry_id)
        if representative_id == record.entry_id:
            raise ValueError("entry cannot be equivalent to itself")
        representative = self.get(representative_id)
        if representative.status is not EntryStatus.VERIFIED:
            raise ValueError("representative entry must have a verified result")
        record.representative_entry_id = representative_id
        record.equivalence_reason = str(reason or "").strip()[:500]
        record.destination_page = representative.destination_page
        record.destination_state_id = representative.destination_state_id
        record.status = EntryStatus.INFERRED
        record.task_eligible = False
        record.last_result = (
            str(reason or "Agent judged the two entry semantics stable").strip()
            [:500]
        )
        self._remember_result(
            record,
            outcome="inferred",
            result=record.last_result,
            destination_page=record.destination_page,
        )
        return record

    def agent_reference_view(self) -> List[Dict[str, Any]]:
        """Compact explicit IDs the specialist may cite when declaring sameness."""
        return [
            {
                "entry_id": record.entry_id,
                "page_name": record.page_name,
                "region_name": record.region_name,
                "target": record.target,
                "status": record.status.value,
                "last_result": record.last_result,
                "destination_page": record.destination_page,
            }
            for record in self._entries.values()
            if not record.representative_entry_id
            and (
                record.status is EntryStatus.VERIFIED
                or (
                    record.task_eligible
                    and record.status in {
                        EntryStatus.DISCOVERED,
                        EntryStatus.UNRESOLVED,
                    }
                )
            )
        ]

    def executable_target(
        self, entry_id: str, *, frame_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return an execution carrier only while its temporary box is fresh."""
        record = self.get(entry_id)
        if not record.executable_in(frame_id):
            return None
        return {
            "entry_id": record.entry_id,
            "target": record.target,
            "temporary_bbox_1000": list(record.temporary_bbox_1000 or ()),
            "frame_id": record.bbox_frame_id,
        }

    def begin_registered_action(
        self, entry_id: str, *, frame_id: str,
    ) -> PendingEntryAction:
        """Start a real attempt using a fresh registered temporary target."""
        record = self.get(entry_id)
        if not record.executable_in(frame_id):
            raise ValueError("entry has no temporary bbox for the current frame")
        return self._begin(record, frame_id=frame_id, backfilled=False)

    def begin_explicit_action(
        self,
        entry_id: str,
        *,
        frame_id: str,
        page_name: str,
    ) -> PendingEntryAction:
        """Bind a model click to an explicit ledger ID without text matching."""
        record = self.get(entry_id)
        if _key(record.page_name) != _key(page_name):
            raise ValueError(
                f"entry {entry_id} belongs to page {record.page_name!r}, "
                f"not {page_name!r}"
            )
        return self._begin(record, frame_id=frame_id, backfilled=False)

    def begin_direct_action(
        self,
        *,
        page_name: str,
        region_name: str,
        target: str,
        frame_id: str,
        control_type: str = "control",
        current_value: str = "",
        temporary_bbox_1000: Optional[Sequence[float]] = None,
        entry_id: str = "",
        source_state_id: str = "",
    ) -> PendingEntryAction:
        """Backfill a visible unregistered target selected directly by the Agent.

        This call represents the start of a framework-dispatched GUI attempt, so
        it may create ``attempted`` evidence.  It never creates ``verified``.
        """
        frame_id = _required_text(frame_id, "frame_id")
        page_name = _required_text(page_name, "page_name")
        region_name = _required_text(region_name, "region_name")
        target = _required_text(target, "target")
        if str(entry_id or "").strip():
            return self.begin_explicit_action(
                str(entry_id).strip(), frame_id=frame_id, page_name=page_name)
        raw = {
            "target": target,
            "control_type": control_type,
            "current_value": current_value,
            "temporary_bbox_1000": temporary_bbox_1000,
        }
        record, added, _update = self._merge_observation(
            page_name=page_name,
            region_name=region_name,
            frame_id=frame_id,
            raw=raw,
            source="direct_action_backfill",
            source_state_id=source_state_id,
        )
        return self._begin(record, frame_id=frame_id, backfilled=added)

    def finish_action(
        self,
        action_id: str,
        *,
        action_executed: bool,
        outcome_verified: bool,
        result: str = "",
        destination_page: str = "",
        destination_state_id: str = "",
    ) -> EntryRecord:
        """Apply a framework-observed action result to its pending entry."""
        try:
            pending = self._pending.pop(str(action_id))
        except KeyError as exc:
            raise KeyError(f"unknown pending autonomous action: {action_id}") from exc
        record = self.get(pending.entry_id)
        record.last_result = str(result or "").strip()[:500]
        record.destination_page = str(destination_page or "").strip()[:160]
        record.destination_state_id = str(destination_state_id or "").strip()[:200]
        record.status = (
            EntryStatus.VERIFIED
            if bool(action_executed) and bool(outcome_verified)
            else EntryStatus.UNRESOLVED
        )
        record.task_eligible = (
            record.status is EntryStatus.UNRESOLVED
            and record.discovery_source != "direct_action_backfill"
        )
        self._remember_result(
            record,
            outcome=("verified" if record.status is EntryStatus.VERIFIED
                     else "unresolved"),
            result=record.last_result,
            destination_page=record.destination_page,
        )
        return record

    def mark_unsafe_to_execute(
        self, entry_id: str, *, reason: str,
    ) -> EntryRecord:
        """Keep an independently rejected entry as evidence without rescheduling it."""
        record = self.get(entry_id)
        record.status = EntryStatus.UNRESOLVED
        record.task_eligible = False
        record.last_result = str(reason or "unsafe to execute").strip()[:500]
        self._remember_result(
            record, outcome="unsafe", result=record.last_result)
        return record

    def mark_no_effect_probe(
        self, entry_id: str, *, result: str, classification: str,
    ) -> EntryRecord:
        """Record one reviewed no-effect probe and stop redispatching it."""
        normalized_classification = str(classification or "").strip().casefold()
        if normalized_classification not in {
            "temporarily_unavailable", "not_interactive",
        }:
            raise ValueError(
                "no-effect classification must be temporarily_unavailable "
                "or not_interactive"
            )
        record = self.get(entry_id)
        record.status = EntryStatus.UNRESOLVED
        record.task_eligible = False
        record.last_result = str(
            result or "exact target probed; no visible effect"
        ).strip()[:500]
        self._remember_result(
            record,
            outcome="no_visible_change",
            result=record.last_result,
            classification=normalized_classification,
        )
        return record

    def mark_unreachable(
        self, entry_id: str, *, evidence: str,
    ) -> EntryRecord:
        """Retire one exact Agent-declared unreachable task without verifying it."""
        record = self.get(entry_id)
        record.status = EntryStatus.UNRESOLVED
        record.task_eligible = False
        record.last_result = str(evidence or "declared unreachable").strip()[:500]
        self._remember_result(
            record, outcome="unreachable", result=record.last_result)
        return record

    def snapshot(self) -> Dict[str, Any]:
        return {
            "schema": "gui_rewalk.autonomous_entries.v3",
            "next_action": self._next_action,
            "entries": [entry.serializable() for entry in self.entries],
            "pending_actions": [asdict(item) for item in self.pending_actions],
        }

    @classmethod
    def from_snapshot(
        cls,
        payload: Mapping[str, Any],
        *,
        prior_action_ids: Sequence[str] = (),
    ) -> "AutonomousEntryLedger":
        ledger = cls()
        max_entry = 0
        for raw in payload.get("entries") or []:
            if not isinstance(raw, Mapping):
                continue
            entry_id = str(raw.get("entry_id") or "").strip()
            if not entry_id:
                continue
            try:
                status = EntryStatus(str(raw.get("status") or "discovered"))
            except ValueError:
                status = EntryStatus.UNRESOLVED
            record = EntryRecord(
                entry_id=entry_id,
                page_name=str(raw.get("page_name") or "").strip(),
                region_name=str(raw.get("region_name") or "").strip(),
                target=str(raw.get("target") or "").strip(),
                control_type=str(raw.get("control_type") or "control").strip(),
                current_value=str(raw.get("current_value") or "").strip(),
                status=status,
                temporary_bbox_1000=None,
                bbox_frame_id="",
                discovery_source=str(raw.get("discovery_source") or "resume"),
                observation_count=max(1, int(raw.get("observation_count") or 1)),
                attempt_count=max(0, int(raw.get("attempt_count") or 0)),
                last_result=str(raw.get("last_result") or "").strip(),
                recent_results=[
                    {
                        key: str(item.get(key) or "").strip()
                        for key in ("outcome", "result", "destination_page")
                        if item.get(key) not in (None, "")
                    }
                    for item in (raw.get("recent_results") or [])[-2:]
                    if isinstance(item, Mapping)
                ],
                source_state_id=str(raw.get("source_state_id") or "").strip(),
                destination_page=str(raw.get("destination_page") or "").strip(),
                destination_state_id=str(raw.get("destination_state_id") or "").strip(),
                representative_entry_id=str(
                    raw.get("representative_entry_id") or "").strip(),
                equivalence_reason=str(raw.get("equivalence_reason") or "").strip(),
                equivalent_occurrences=[
                    dict(item) for item in raw.get("equivalent_occurrences") or []
                    if isinstance(item, Mapping)
                ],
                inferred_edge_recorded=bool(raw.get("inferred_edge_recorded")),
                task_eligible=bool(raw.get(
                    "task_eligible",
                    str(raw.get("discovery_source") or "")
                    != "direct_action_backfill",
                )),
            )
            if record.discovery_source == "direct_action_backfill":
                record.task_eligible = False
            ledger._entries[entry_id] = record
            if entry_id.startswith("ae") and entry_id[2:].isdigit():
                max_entry = max(max_entry, int(entry_id[2:]))
        pending_payload = [
            item for item in payload.get("pending_actions") or []
            if isinstance(item, Mapping)
        ]
        pending_by_entry = {
            str(item.get("entry_id") or ""): item
            for item in pending_payload
        }
        for entry_id, pending_item in pending_by_entry.items():
            if entry_id in ledger._entries:
                ledger._entries[entry_id].status = EntryStatus.UNRESOLVED
                if (
                    not bool(pending_item.get("backfilled"))
                    and ledger._entries[entry_id].discovery_source
                    != "direct_action_backfill"
                ):
                    ledger._entries[entry_id].task_eligible = True
        ledger._next_entry = max_entry + 1
        action_ids = list(prior_action_ids) + [
            str(item.get("action_id") or "") for item in pending_payload
        ]
        max_action = max((
            int(action_id[2:])
            for action_id in action_ids
            if action_id.startswith("aa") and action_id[2:].isdigit()
        ), default=0)
        ledger._next_action = max(
            max_action + 1,
            int(payload.get("next_action") or 1),
        )
        return ledger

    def _begin(
        self, record: EntryRecord, *, frame_id: str, backfilled: bool,
    ) -> PendingEntryAction:
        action_id = f"aa{self._next_action}"
        self._next_action += 1
        record.status = EntryStatus.ATTEMPTED
        record.attempt_count += 1
        pending = PendingEntryAction(
            action_id=action_id,
            entry_id=record.entry_id,
            frame_id=str(frame_id),
            backfilled=backfilled,
        )
        self._pending[action_id] = pending
        return pending

    def _merge_observation(
        self,
        *,
        page_name: str,
        region_name: str,
        frame_id: str,
        raw: Mapping[str, Any],
        source: str,
        source_state_id: str = "",
    ) -> Tuple[EntryRecord, bool, Optional[StatusUpdate]]:
        target = _required_text(raw.get("target"), "target")
        control_type = str(raw.get("control_type") or "control").strip().casefold()
        bbox = _bbox(raw.get("temporary_bbox_1000"))
        requested = str(raw.get("status") or EntryStatus.DISCOVERED.value).strip().casefold()
        if requested not in {status.value for status in EntryStatus}:
            raise ValueError(f"invalid entry status: {requested}")
        observable_status = (
            EntryStatus.UNRESOLVED
            if requested == EntryStatus.UNRESOLVED.value
            else EntryStatus.DISCOVERED
        )
        entry_id = str(raw.get("entry_id") or "").strip()
        added = not entry_id
        if added:
            entry_id = f"ae{self._next_entry}"
            self._next_entry += 1
            record = EntryRecord(
                entry_id=entry_id,
                page_name=page_name,
                region_name=region_name,
                target=target,
                control_type=control_type,
                current_value=str(raw.get("current_value") or "").strip()[:160],
                status=observable_status,
                temporary_bbox_1000=bbox,
                bbox_frame_id=frame_id if bbox is not None else "",
                discovery_source=source,
                source_state_id=str(source_state_id or "").strip(),
                task_eligible=(source in {
                    "inspect_region", "main_agent_page_update",
                }),
            )
            self._entries[entry_id] = record
            before = ""
        else:
            record = self.get(entry_id)
            if _key(record.page_name) != _key(page_name):
                raise ValueError(
                    "entry_id does not belong to the inspected Page")
            if _key(record.region_name) != _key(region_name):
                may_refine_direct_placeholder = (
                    source == "inspect_region"
                    and record.discovery_source == "direct_action_backfill"
                    and _key(record.region_name) in {
                        "", "full screen", "full_screen", "unbound",
                    }
                )
                if not may_refine_direct_placeholder:
                    raise ValueError(
                        "entry_id does not belong to the inspected Region")
                record.region_name = region_name
            before = record.status.value
            record.observation_count += 1
            if source in {"inspect_region", "main_agent_page_update"}:
                record.task_eligible = True
                if source_state_id:
                    record.source_state_id = str(source_state_id).strip()
            record.target = target
            record.current_value = str(
                raw.get("current_value") or record.current_value
            ).strip()[:160]
            if bbox is not None:
                record.temporary_bbox_1000 = bbox
                record.bbox_frame_id = frame_id
            if (record.status == EntryStatus.DISCOVERED
                    and observable_status == EntryStatus.UNRESOLVED):
                record.status = EntryStatus.UNRESOLVED

        occurrences = raw.get("equivalent_occurrences") or []
        if isinstance(occurrences, Sequence) and not isinstance(
                occurrences, (str, bytes)):
            record.equivalent_occurrences = [
                dict(item) for item in occurrences if isinstance(item, Mapping)
            ]
        equivalent_to = str(raw.get("equivalent_to_entry_id") or "").strip()
        if equivalent_to:
            representative_id = self.canonical_entry_id(equivalent_to)
            if representative_id == record.entry_id:
                raise ValueError("entry cannot be equivalent to itself")
            record.representative_entry_id = representative_id
            record.equivalence_reason = str(
                raw.get("equivalence_reason") or "").strip()[:500]
            declared_destination = str(
                raw.get("equivalent_destination_page") or "").strip()[:160]
            if declared_destination:
                record.destination_page = declared_destination
            if record.status is not EntryStatus.VERIFIED:
                record.status = EntryStatus.INFERRED
            record.task_eligible = False

        if record.status in {EntryStatus.VERIFIED, EntryStatus.INFERRED}:
            record.task_eligible = False

        if requested in {
                EntryStatus.ATTEMPTED.value, EntryStatus.VERIFIED.value}:
            reason = "observation_cannot_record_action"
            if requested == EntryStatus.VERIFIED.value:
                reason = "observation_cannot_verify"
            return record, added, StatusUpdate(
                entry_id=record.entry_id,
                before=before,
                after=record.status.value,
                requested=requested,
                reason=reason,
            )
        if before and before != record.status.value:
            return record, added, StatusUpdate(
                entry_id=record.entry_id,
                before=before,
                after=record.status.value,
                requested=requested,
                reason="region_observation",
            )
        return record, added, None

__all__ = [
    "AutonomousEntryLedger",
    "EntryRecord",
    "EntryStatus",
    "InspectionDelta",
    "PendingEntryAction",
    "PossibleDuplicate",
    "StatusUpdate",
]
