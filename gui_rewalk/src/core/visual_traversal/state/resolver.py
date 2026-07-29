"""Authoritative screenshot identity resolution before semantic observation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from .map_guided import candidate_payloads


@dataclass(frozen=True)
class IdentityResolution:
    verdict: str
    state_id: str = ""
    reason: str = ""
    exact: bool = False
    variant_candidates: Tuple[str, ...] = ()

    @property
    def known(self) -> bool:
        return self.verdict == "known" and bool(self.state_id)

    @property
    def variant(self) -> bool:
        return self.verdict == "variant" and bool(self.state_id)


class IdentityResolver:
    """Resolve a screenshot as KNOWN, same-Page VARIANT, NEW, or UNRESOLVED.

    The resolver deliberately consumes only screenshot evidence plus the graph's
    expected destinations.  Whole-page semantic inventory is downstream work,
    never a prerequisite for identity.
    """

    def __init__(
        self,
        *,
        registry,
        state_data: Dict[str, Dict[str, Any]],
        judge,
        descriptor_fn: Callable[[str], Optional[Dict[str, Any]]],
        local_candidates_fn: Optional[
            Callable[[str, str], Iterable[str]]] = None,
    ):
        self.registry = registry
        self.state_data = state_data
        self.judge = judge
        self.descriptor_fn = descriptor_fn
        self.local_candidates_fn = local_candidates_fn

    def resolve(
        self,
        screenshot: bytes,
        *,
        source_id: str = "",
        clicked_label: str = "",
    ) -> IdentityResolution:
        if not screenshot:
            return IdentityResolution(
                "unresolved", reason="identity screenshot is empty")

        exact_lookup = getattr(
            self.registry, "exact_frame_state_ids", None)
        exact_ids = list(exact_lookup(screenshot)) \
            if callable(exact_lookup) else []
        if len(exact_ids) == 1:
            return IdentityResolution(
                "known", str(exact_ids[0]), "unique exact-frame match", True)
        if not self.state_data:
            return IdentityResolution(
                "new", reason="no registered State exists")
        if self.judge is None:
            return IdentityResolution(
                "unresolved", reason="page identity judge unavailable")

        global_ids = [str(state_id) for state_id in self.state_data]
        local_ids = []
        if source_id and callable(self.local_candidates_fn):
            local_ids = [
                str(state_id) for state_id in
                self.local_candidates_fn(source_id, clicked_label)
            ]
        local_ids = list(dict.fromkeys(local_ids))
        global_ids = list(dict.fromkeys([*local_ids, *global_ids]))
        initial_ids = local_ids or global_ids
        payloads = candidate_payloads(
            initial_ids, self.registry, self.descriptor_fn)
        if not payloads:
            return IdentityResolution(
                "unresolved", reason="registered States have no screenshot evidence")

        def judge(candidate_payloads):
            try:
                return self.judge.which_page(
                    screenshot, candidate_payloads, transition={
                        "source_id": source_id,
                        "clicked_label": clicked_label,
                    }, current_observation=None)
            except TypeError as exc:
                # Keep small fixtures and older judge adapters usable while the
                # authoritative resolver owns the new transition-aware contract.
                if "transition" not in str(exc):
                    raise
                return self.judge.which_page(
                    screenshot, candidate_payloads,
                    current_observation=None)

        choice = judge(payloads)
        valid_ids = {item["sid"] for item in payloads}
        reason = str(getattr(self.judge, "last_reason", "") or "")
        variant_candidates = []
        provisional_reason = ""
        if isinstance(choice, str) and choice.startswith("VARIANT:"):
            variant_of = choice.split(":", 1)[1]
            if variant_of in valid_ids:
                variant_candidates.append(variant_of)
                provisional_reason = reason
        if choice in valid_ids:
            return IdentityResolution("known", choice, reason)
        if choice == "UNRESOLVED":
            return IdentityResolution(
                "unresolved", reason=reason or "page identity unresolved")

        if initial_ids != global_ids:
            remaining_ids = [
                state_id for state_id in global_ids
                if state_id not in valid_ids
            ]
            expanded = candidate_payloads(
                remaining_ids, self.registry, self.descriptor_fn)
            if expanded:
                choice = judge(expanded)
                valid_ids = {item["sid"] for item in expanded}
                reason = str(getattr(self.judge, "last_reason", "") or "")
                if isinstance(choice, str) and choice.startswith("VARIANT:"):
                    variant_of = choice.split(":", 1)[1]
                    if (
                        variant_of in valid_ids
                        and variant_of not in variant_candidates
                    ):
                        variant_candidates.append(variant_of)
                if choice in valid_ids:
                    return IdentityResolution("known", choice, reason)
                if choice == "UNRESOLVED":
                    return IdentityResolution(
                        "unresolved",
                        reason=reason or "global page identity unresolved")
        if variant_candidates:
            return IdentityResolution(
                "variant", variant_candidates[0],
                provisional_reason or reason,
                variant_candidates=tuple(variant_candidates))
        return IdentityResolution(
            "new", reason=reason or "all registered screenshots differ")


__all__ = ["IdentityResolution", "IdentityResolver"]
