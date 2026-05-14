"""
Task Atom Extractor: scan each graph node's UI elements and generate
atomic task descriptions based on element type and graph edge destinations.

Step 1 of the bottom-up task generation pipeline.

When available, uses VLM analysis from the traversal phase
(``llm_unseen_candidates.json``) to get accurate element names and
filter non-interactive elements.  Falls back to tag-based templates
only when VLM data is missing.
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from ..graph.state_graph import StateGraph

logger = logging.getLogger("desktopenv.scenario.atom_extractor")


@dataclass
class AtomicTask:
    """A single atomic interaction on a specific UI element."""
    node_id: str
    page_name: str
    element_id: str
    element_name: str
    element_tag: str
    action_type: str                        # CLICK, TYPE, SCROLL, DRAG
    description: str                        # human-readable task description
    destination_node: Optional[str] = None  # where clicking leads (if any)
    destination_page: Optional[str] = None
    vlm_category: Optional[str] = None      # VLM classification: navigation/shallow/display/dangerous
    canonical_task: str = ""                # stable internal intent, e.g. Set X to Y
    surface_instruction: str = ""           # user-facing/actionable wording
    affordance_type: str = ""               # setting_option/node_local_shallow/etc.
    candidate_values: List[str] = field(default_factory=list)
    current_value: str = ""
    control_label: str = ""
    function_scope: str = ""
    executable: bool = True


# tag -> (default_action_type, description_template)
_TAG_ACTIONS: Dict[str, Tuple[str, str]] = {
    "toggle-button": ("CLICK", 'Toggle "{name}"'),
    "push-button":   ("CLICK", 'Click "{name}" button'),
    "entry":         ("TYPE",  'Type into "{name}" field'),
    "combo-box":     ("CLICK", 'Change "{name}" dropdown selection'),
    "check-box":     ("CLICK", 'Toggle "{name}" checkbox'),
    "radio-button":  ("CLICK", 'Select "{name}" option'),
    "slider":        ("DRAG",  'Adjust "{name}" slider'),
    "spin-button":   ("CLICK", 'Adjust "{name}" value'),
    "scroll-bar":    ("SCROLL", "Scroll content"),
    "scroll-pane":   ("SCROLL", "Scroll content"),
}

# Element names that are navigation chrome, not page content
_SKIP_NAMES = {"Primary Menu", "Search", "Settings"}

# VLM categories that indicate non-interactive elements
_VLM_SKIP_CATEGORIES = {"display", "dangerous"}

_VALUE_SETTING_SCOPES = {"node-local-visible-setting"}
_VALUE_OPTION_SCOPES = {"node-local-value-option"}
_LOCAL_SHALLOW_SCOPES = {"node-local"}


class TaskAtomExtractor:
    """Extracts atomic tasks from every graph node's UI elements."""

    def __init__(self, graph: StateGraph, node_dir: str,
                 agent: Any = None):
        self.graph = graph
        self.G = graph.graph
        self.node_dir = node_dir
        self.agent = agent  # optional LLM agent for supplementing missing VLM data
        self._page_names: Dict[str, str] = {}
        self._nav_uids: Set[str] = set()
        # VLM analysis from traversal phase: {node_id: {element_id: vlm_candidate}}
        self._vlm_elements: Dict[str, Dict[str, Dict]] = {}
        self._vlm_page_summaries: Dict[str, str] = {}

    # ── public API ────────────────────────────────────────────────────

    def extract_all(self) -> Dict[str, List[AtomicTask]]:
        """Return {node_id: [AtomicTask, ...]} for every node."""
        self._identify_nav_elements()
        self._supplement_missing_vlm_data()
        self._load_vlm_data()
        self._load_page_names()

        result: Dict[str, List[AtomicTask]] = {}
        for node_id in self.G.nodes():
            atoms = self._extract_node(node_id)
            if atoms:
                result[node_id] = atoms

        total = sum(len(v) for v in result.values())
        logger.info("Extracted %d atomic tasks from %d/%d nodes",
                     total, len(result), self.G.number_of_nodes())
        return result

    def get_page_name(self, node_id: str) -> str:
        return self._page_names.get(node_id, "")

    @property
    def page_names(self) -> Dict[str, str]:
        return self._page_names

    @property
    def nav_uids(self) -> Set[str]:
        return self._nav_uids

    # ── VLM data loading ──────────────────────────────────────────────

    def _supplement_missing_vlm_data(self) -> None:
        """Generate VLM analysis for nodes that lack llm_unseen_candidates.json.

        Reuses the same prompt and processing pipeline as the traversal phase.
        Requires ``self.agent`` to have a ``predict_mm(prompt, [np.ndarray])``
        method returning ``(response, prompt_tokens, completion_tokens, ...)``.
        """
        if self.agent is None:
            return

        missing: List[str] = []
        for node_id in self.G.nodes():
            report_path = os.path.join(
                self.node_dir, node_id, "llm_unseen_candidates.json")
            if not os.path.exists(report_path):
                # Must have a screenshot to call VLM
                ss_path = os.path.join(self.node_dir, node_id, "screenshot.png")
                if os.path.exists(ss_path):
                    missing.append(node_id)

        if not missing:
            return

        logger.info("Supplementing VLM data for %d nodes missing reports", len(missing))

        from ..graph.traversal import (
            _maybe_generate_llm_unseen_candidates_report,
        )

        for node_id in missing:
            ndata = self.G.nodes[node_id]
            elements = ndata.get("elements", [])
            app_name = ndata.get("app_name", "")

            # Read screenshot bytes
            ss_path = os.path.join(self.node_dir, node_id, "screenshot.png")
            try:
                with open(ss_path, "rb") as f:
                    screenshot_bytes = f.read()
            except Exception:
                continue

            obs = {"screenshot": screenshot_bytes}
            unseen_candidates = elements  # treat all elements as unseen

            try:
                _maybe_generate_llm_unseen_candidates_report(
                    agent=self.agent,
                    obs=obs,
                    app_name=app_name,
                    state_id=node_id,
                    unseen_candidates=unseen_candidates,
                    node_artifact_dir=self.node_dir,
                )
                logger.info("  Generated VLM report for node %s", node_id[:8])
            except Exception as e:
                logger.warning("  Failed VLM supplement for node %s: %s",
                               node_id[:8], e)

    def _load_vlm_data(self) -> None:
        """Load VLM analysis from traversal-phase llm_unseen_candidates.json."""
        loaded = 0
        for node_id, ndata in self.G.nodes(data=True):
            report_path = os.path.join(
                self.node_dir, node_id, "llm_unseen_candidates.json")
            if not os.path.exists(report_path):
                graph_node_vlm = self._vlm_from_node_local_functions(ndata)
                if graph_node_vlm:
                    self._vlm_elements[node_id] = graph_node_vlm
                    loaded += 1
                continue
            try:
                with open(report_path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue

            # Build element_id -> VLM candidate mapping
            elem_map: Dict[str, Dict] = {}
            for cand in data.get("llm_unseen_candidates_mapped", []):
                fw_id = cand.get("mapped_framework_id", "")
                if fw_id:
                    elem_map[fw_id] = cand

            # Propagate VLM category to deduplicated elements
            # (don't copy element_name — duplicates may represent different items)
            for dg in data.get("duplicate_groups", []):
                kept = dg.get("kept_id", "")
                if kept not in elem_map:
                    continue
                kept_data = elem_map[kept]
                for dup_id in dg.get("duplicates", []):
                    if dup_id not in elem_map:
                        elem_map[dup_id] = {
                            "category": kept_data.get("category"),
                            "action": kept_data.get("action", "CLICK"),
                            "_from_duplicate": True,
                        }

            for fw_id, cand in self._vlm_from_node_local_functions(ndata).items():
                elem_map.setdefault(fw_id, cand)

            if elem_map:
                self._vlm_elements[node_id] = elem_map

            summary = data.get("page_summary", "")
            if summary:
                self._vlm_page_summaries[node_id] = summary

            loaded += 1

        logger.info("Loaded VLM data for %d/%d nodes",
                     loaded, self.G.number_of_nodes())

    @staticmethod
    def _vlm_from_node_local_functions(ndata: Dict[str, Any]) -> Dict[str, Dict]:
        elem_map: Dict[str, Dict] = {}
        for fn in ndata.get("node_local_functions", []) or []:
            if (fn.get("vlm_category") or "").lower() != "shallow":
                continue
            fw_id = str(fn.get("element_id", "") or fn.get("mapped_framework_id", ""))
            if not fw_id:
                continue
            elem_map[fw_id] = {
                "category": "shallow",
                "action": fn.get("action", "CLICK"),
                "element_name": fn.get("name", ""),
                "reason": fn.get("reason", ""),
                "_from_graph_node_local_function": True,
            }
        return elem_map

    # ── navigation element filtering ─────────────────────────────────

    def _identify_nav_elements(self) -> None:
        """Mark global_uids that appear in >30 % of nodes as sidebar nav."""
        uid_count: Counter = Counter()
        total = self.G.number_of_nodes()
        for _, ndata in self.G.nodes(data=True):
            seen: Set[str] = set()
            for e in ndata.get("elements", []):
                uid = e.get("global_uid", "")
                if uid and uid not in seen:
                    uid_count[uid] += 1
                    seen.add(uid)
        threshold = max(total * 0.3, 3)
        self._nav_uids = {uid for uid, cnt in uid_count.items()
                          if cnt >= threshold}
        logger.info("Navigation UIDs: %d (threshold %.0f/%d)",
                     len(self._nav_uids), threshold, total)

    # ── page name loading ────────────────────────────────────────────

    def _load_page_names(self) -> None:
        for node_id in self.G.nodes():
            # Priority 1: VLM page_summary (already loaded)
            name = self._name_from_vlm_summary(node_id)
            # Priority 2: heading / frame elements
            if not name:
                name = self._page_name_from_elements(node_id)
            self._page_names[node_id] = name

    def _name_from_vlm_summary(self, node_id: str) -> str:
        """Extract a short page name from VLM page_summary."""
        summary = self._vlm_page_summaries.get(node_id, "")
        if not summary:
            return ""
        # Extract the core subject: strip "This is (the) ..." prefix
        name = summary.split(".")[0].split(",")[0].strip()
        for prefix in ("This is the ", "This is a ", "This is "):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        if name:
            name = name[0].upper() + name[1:]
        return name[:50] if len(name) <= 50 else name[:47] + "..."

    def _page_name_from_elements(self, node_id: str) -> str:
        ndata = self.G.nodes[node_id]
        elements = ndata.get("elements", [])
        app_name = ndata.get("app_name", "")

        # Try heading / frame tags
        for e in elements:
            if e.get("tag") in ("heading", "frame") and e.get("name"):
                return e["name"]

        # Fallback: first substantive label (contains letters, length >= 2)
        for e in elements:
            if e.get("tag") != "label":
                continue
            lname = (e.get("name") or "").strip()
            if len(lname) >= 2 and any(c.isalpha() for c in lname):
                if app_name:
                    return f"{app_name} — {lname}"
                return lname

        return ""  # no meaningful name found

    # ── per-node extraction ──────────────────────────────────────────

    def _extract_node(self, node_id: str) -> List[AtomicTask]:
        ndata = self.G.nodes[node_id]
        elements = ndata.get("elements", [])
        page_name = self.get_page_name(node_id)
        local_functions = list(
            ndata.get("node_local_functions")
            or ndata.get("shallow_node_local_functions")
            or []
        )
        local_fn_by_eid: Dict[str, Dict[str, Any]] = {}
        for fn in local_functions:
            if not isinstance(fn, dict):
                continue
            fw_id = str(fn.get("element_id", "") or fn.get("mapped_framework_id", "") or "")
            if fw_id and fw_id not in local_fn_by_eid:
                local_fn_by_eid[fw_id] = fn

        # element_id -> destination node (from outgoing edges)
        edge_dst = self._build_edge_dst_map(node_id, elements)

        # VLM analysis for this node (may be empty)
        vlm_elems = self._vlm_elements.get(node_id, {})

        # labels list for inferring unnamed element context (fallback only)
        labels = [e for e in elements
                  if e.get("tag") == "label" and e.get("name")]

        atoms: List[AtomicTask] = []
        emitted_element_ids: Set[str] = set()
        for e in elements:
            if e.get("global_uid", "") in self._nav_uids:
                continue

            eid = e.get("id", "")
            tag = e.get("tag", "")
            name = e.get("name", "")
            vlm = vlm_elems.get(eid)
            local_fn = local_fn_by_eid.get(eid, {})
            function_scope = str(
                local_fn.get("function_scope")
                or (vlm.get("function_scope") if vlm else "")
                or ""
            ).strip()
            list_group_type = str(local_fn.get("list_group_type", "") or "").strip()
            current_value = str(
                local_fn.get("current_value")
                or local_fn.get("option_value")
                or name
                or ""
            ).strip()
            candidate_values = (
                self._extract_candidate_values(local_fn) if local_fn else []
            )
            control_label = str(
                local_fn.get("control_label")
                or local_fn.get("name")
                or name
                or ""
            ).strip()
            affordance_type = self._infer_affordance_type(
                local_fn=local_fn,
                vlm=vlm,
                tag=tag,
                list_group_type=list_group_type,
                function_scope=function_scope,
            )
            canonical_task = (
                self._build_node_local_canonical_task(
                    control_label=control_label,
                    value=current_value or name,
                    scope=function_scope,
                )
                if (function_scope or local_fn) else ""
            )
            surface_instruction = (
                self._build_node_local_description(
                    control_label=control_label,
                    value=current_value or name,
                    scope=function_scope,
                    action=self._normalize_action_type(
                        local_fn.get("action", "CLICK") if local_fn else "CLICK"
                    ),
                )
                if (function_scope or local_fn) else ""
            )
            executable = bool(local_fn.get("executable", True)) if local_fn else True

            # ── VLM path: use traversal-phase analysis ──────────
            if vlm:
                category = (vlm.get("category") or "").lower()
                if category in _VLM_SKIP_CATEGORIES:
                    continue  # VLM says non-interactive or dangerous

                display = vlm.get("element_name", "") or name
                if not display:
                    continue

                action_type = vlm.get("action", "CLICK")
                # Build description from VLM element_name
                desc = self._vlm_description(vlm, tag, display)

            # ── Fallback: template-based extraction ──────────────
            else:
                if name in _SKIP_NAMES or tag not in _TAG_ACTIONS:
                    continue
                action_type, tmpl = _TAG_ACTIONS[tag]
                display = name if name else self._infer_name(e, labels)
                if not display:
                    continue
                desc = tmpl.format(name=display)

            # ── Edge destination enrichment ──────────────────────
            dst_node = edge_dst.get(eid)
            dst_page: Optional[str] = None
            if dst_node and dst_node != node_id:
                dst_page = self.get_page_name(dst_node)
                if dst_page and tag == "push-button":
                    desc = (f'Click "{display}" to open {dst_page}'
                            if display else f"Open {dst_page}")

            vlm_cat = (vlm.get("category") or "").lower() if vlm else None
            if affordance_type == "node_local_shallow":
                canonical_out = desc
                surface_out = desc
            else:
                canonical_out = canonical_task or desc
                surface_out = surface_instruction or desc
            atoms.append(AtomicTask(
                node_id=node_id,
                page_name=page_name,
                element_id=eid,
                element_name=display,
                element_tag=tag,
                action_type=action_type,
                description=desc,
                destination_node=dst_node,
                destination_page=dst_page,
                vlm_category=vlm_cat,
                canonical_task=canonical_out,
                surface_instruction=surface_out,
                affordance_type=affordance_type,
                candidate_values=candidate_values,
                current_value=current_value,
                control_label=control_label,
                function_scope=function_scope,
                executable=executable,
            ))
            if eid:
                emitted_element_ids.add(str(eid))

        atoms.extend(self._extract_node_local_function_atoms(
            node_id=node_id,
            ndata=ndata,
            page_name=page_name,
            emitted_element_ids=emitted_element_ids,
        ))
        return atoms

    def _extract_node_local_function_atoms(
        self,
        node_id: str,
        ndata: Dict[str, Any],
        page_name: str,
        emitted_element_ids: Set[str],
    ) -> List[AtomicTask]:
        """Turn node-local VLM functions into reusable task atoms."""
        functions = list(
            ndata.get("node_local_functions")
            or ndata.get("shallow_node_local_functions")
            or []
        )
        if not functions:
            return []

        atoms: List[AtomicTask] = []
        seen: Set[Tuple[str, str]] = set()
        for index, fn in enumerate(functions):
            if not isinstance(fn, dict):
                continue
            fw_id = str(fn.get("element_id", "") or fn.get("mapped_framework_id", "") or "")
            if fw_id and fw_id in emitted_element_ids:
                continue
            scope = str(fn.get("function_scope", "") or "").strip().lower()
            category = str(fn.get("vlm_category", "") or "").strip().lower()
            tag = str(fn.get("tag", "") or fn.get("mapped_framework_tag", "") or "node-local-function").strip()
            name = str(fn.get("name", "") or "").strip()
            control_label = str(fn.get("control_label", "") or name).strip()
            current_value = str(fn.get("current_value", "") or fn.get("option_value", "") or fn.get("text", "") or "").strip()
            list_group_type = str(fn.get("list_group_type", "") or "").strip().lower()
            options = self._extract_candidate_values(fn)
            executable = bool(fn.get("executable", True))

            if scope == "node-local-group" or (
                category == "display"
                and scope not in _VALUE_SETTING_SCOPES
                and scope not in _VALUE_OPTION_SCOPES
                and list_group_type not in {
                    "value_option_group", "value_option",
                    "repeated_detail_item", "data_item",
                }
            ):
                # Group-level data is useful for inventory summaries, but not a
                # direct action target.
                continue

            if scope in _VALUE_SETTING_SCOPES or list_group_type == "value_option_group":
                atoms.extend(self._build_value_setting_atoms(
                    node_id=node_id,
                    page_name=page_name,
                    fn=fn,
                    index=index,
                    tag=tag,
                    control_label=control_label,
                    current_value=current_value,
                    options=options,
                    executable=executable,
                    seen=seen,
                ))
                continue

            if scope in _VALUE_OPTION_SCOPES or list_group_type in {"value_option", "repeated_detail_item", "data_item"}:
                atom = self._build_node_local_atom(
                    node_id=node_id,
                    page_name=page_name,
                    fn=fn,
                    index=index,
                    element_id=fw_id or f"{node_id}:local:{index}",
                    element_name=name or current_value,
                    element_tag=tag,
                    action_type=self._normalize_action_type(fn.get("action", "CLICK")),
                    description=self._build_node_local_description(
                        control_label=control_label,
                        value=current_value or name,
                        scope=scope,
                        action=self._normalize_action_type(fn.get("action", "CLICK")),
                    ),
                    canonical_task=self._build_node_local_canonical_task(
                        control_label=control_label,
                        value=current_value or name,
                        scope=scope,
                    ),
                    affordance_type="value_option",
                    candidate_values=options,
                    current_value=current_value,
                    control_label=control_label,
                    function_scope=scope,
                    executable=executable,
                )
                if atom:
                    key = (atom.element_id, atom.description.lower())
                    if key not in seen:
                        seen.add(key)
                        atoms.append(atom)
                continue

            if (category == "shallow" or scope in _LOCAL_SHALLOW_SCOPES) and name:
                atom = self._build_node_local_atom(
                    node_id=node_id,
                    page_name=page_name,
                    fn=fn,
                    index=index,
                    element_id=fw_id or f"{node_id}:local:{index}",
                    element_name=name,
                    element_tag=tag,
                    action_type=self._normalize_action_type(fn.get("action", "CLICK")),
                    description=self._build_node_local_description(
                        control_label=control_label,
                        value=current_value or name,
                        scope=scope,
                        action=self._normalize_action_type(fn.get("action", "CLICK")),
                    ),
                    canonical_task=self._build_node_local_canonical_task(
                        control_label=control_label,
                        value=current_value or name,
                        scope=scope,
                    ),
                    affordance_type="node_local_shallow",
                    candidate_values=options,
                    current_value=current_value,
                    control_label=control_label,
                    function_scope=scope,
                    executable=executable,
                )
                if atom:
                    key = (atom.element_id, atom.description.lower())
                    if key not in seen:
                        seen.add(key)
                        atoms.append(atom)

        return atoms

    @staticmethod
    def _normalize_action_type(action: Any) -> str:
        action_type = str(action or "CLICK").strip().upper()
        if action_type in {
            "CLICK", "TYPE", "SCROLL", "DRAG", "HOTKEY",
            "NAVIGATE_BACK", "COMPLETE",
        }:
            return action_type
        return "CLICK"

    @staticmethod
    def _infer_affordance_type(
        local_fn: Dict[str, Any],
        vlm: Optional[Dict[str, Any]],
        tag: str,
        list_group_type: str,
        function_scope: str,
    ) -> str:
        scope = str(function_scope or "").strip().lower()
        group_type = str(list_group_type or "").strip().lower()
        category = str(
            local_fn.get("vlm_category")
            or (vlm.get("category") if vlm else "")
            or ""
        ).strip().lower()
        if scope in _VALUE_SETTING_SCOPES or group_type == "value_option_group":
            return "setting_option"
        if scope in _VALUE_OPTION_SCOPES or group_type == "value_option":
            return "value_option"
        if category == "shallow" or scope.startswith("node-local"):
            return "node_local_shallow"
        if tag in {"combo-box", "radio-button", "check-box", "toggle-button"}:
            return "stateful_control"
        return ""

    @staticmethod
    def _extract_candidate_values(fn: Dict[str, Any]) -> List[str]:
        values: List[str] = []
        for key in ("option_values", "options"):
            raw = fn.get(key, [])
            if isinstance(raw, list):
                for item in raw:
                    text = str(item or "").strip()
                    if text:
                        values.append(text)
            elif raw:
                text = str(raw).strip()
                if text:
                    values.append(text)
        if not values:
            current_value = str(fn.get("current_value", "") or fn.get("option_value", "") or "").strip()
            if current_value:
                values.append(current_value)
        seen: Set[str] = set()
        deduped: List[str] = []
        for value in values:
            key = value.lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(value)
        return deduped

    def _build_value_setting_atoms(
        self,
        node_id: str,
        page_name: str,
        fn: Dict[str, Any],
        index: int,
        tag: str,
        control_label: str,
        current_value: str,
        options: List[str],
        executable: bool,
        seen: Set[Tuple[str, str]],
    ) -> List[AtomicTask]:
        atoms: List[AtomicTask] = []
        base_id = str(fn.get("element_id", "") or fn.get("mapped_framework_id", "") or f"{node_id}:setting:{index}")
        current_norm = current_value.strip().lower()
        if options:
            for opt_index, option in enumerate(options):
                if current_norm and option.lower() == current_norm:
                    continue
                atom = self._build_node_local_atom(
                    node_id=node_id,
                    page_name=page_name,
                    fn=fn,
                    index=index * 100 + opt_index,
                    element_id=f"{base_id}:{opt_index}",
                    element_name=option,
                    element_tag="value-option",
                    action_type="CLICK",
                    description=f'Set "{control_label or base_id}" to "{option}"',
                    canonical_task=f'Set "{control_label or base_id}" to "{option}"',
                    affordance_type="setting_option",
                    candidate_values=options,
                    current_value=current_value,
                    control_label=control_label,
                    function_scope=str(fn.get("function_scope", "") or "").strip().lower(),
                    executable=executable,
                )
                if not atom:
                    continue
                key = (atom.element_id, atom.description.lower())
                if key in seen:
                    continue
                seen.add(key)
                atoms.append(atom)
        elif control_label:
            atom = self._build_node_local_atom(
                node_id=node_id,
                page_name=page_name,
                fn=fn,
                index=index,
                element_id=base_id,
                element_name=control_label,
                element_tag=tag or "combo-box",
                action_type="CLICK",
                description=f'Change "{control_label}"',
                canonical_task=f'Change "{control_label}"',
                affordance_type="setting",
                candidate_values=options,
                current_value=current_value,
                control_label=control_label,
                function_scope=str(fn.get("function_scope", "") or "").strip().lower(),
                executable=executable,
            )
            if atom:
                key = (atom.element_id, atom.description.lower())
                if key not in seen:
                    seen.add(key)
                    atoms.append(atom)
        return atoms

    def _build_node_local_atom(
        self,
        node_id: str,
        page_name: str,
        fn: Dict[str, Any],
        index: int,
        element_id: str,
        element_name: str,
        element_tag: str,
        action_type: str,
        description: str,
        canonical_task: str,
        affordance_type: str,
        candidate_values: List[str],
        current_value: str,
        control_label: str,
        function_scope: str,
        executable: bool,
    ) -> Optional[AtomicTask]:
        element_id = str(element_id or "").strip()
        element_name = str(element_name or "").strip()
        description = str(description or "").strip()
        if not description:
            return None
        if not element_id:
            element_id = f"{node_id}:local:{index}"
        return AtomicTask(
            node_id=node_id,
            page_name=page_name,
            element_id=element_id,
            element_name=element_name or control_label or element_id,
            element_tag=element_tag or "node-local-function",
            action_type=action_type or "CLICK",
            description=description,
            destination_node=None,
            destination_page=None,
            vlm_category=str(fn.get("vlm_category", "") or "").lower() or None,
            canonical_task=canonical_task or description,
            surface_instruction=description,
            affordance_type=affordance_type,
            candidate_values=list(candidate_values or []),
            current_value=current_value,
            control_label=control_label,
            function_scope=function_scope,
            executable=bool(executable),
        )

    @staticmethod
    def _build_node_local_description(
        control_label: str,
        value: str,
        scope: str,
        action: str,
    ) -> str:
        label = control_label.strip()
        value = value.strip()
        action = (action or "CLICK").upper()
        if scope in _VALUE_SETTING_SCOPES:
            if label and value:
                return f'Set "{label}" to "{value}"'
            if label:
                return f'Change "{label}"'
        if scope in _VALUE_OPTION_SCOPES:
            if label and value and label.lower() != value.lower():
                return f'Select "{value}" for "{label}"'
            if value:
                return f'Select "{value}"'
        if label:
            return f'{action.title()} "{label}"'
        if value:
            return f'{action.title()} "{value}"'
        return action.title()

    @staticmethod
    def _build_node_local_canonical_task(
        control_label: str,
        value: str,
        scope: str,
    ) -> str:
        label = control_label.strip()
        value = value.strip()
        if scope in _VALUE_SETTING_SCOPES and label and value:
            return f'Set "{label}" to "{value}"'
        if scope in _VALUE_OPTION_SCOPES and value:
            if label and label.lower() != value.lower():
                return f'Select "{value}" for "{label}"'
            return f'Select "{value}"'
        if label:
            return f'Interact with "{label}"'
        if value:
            return f'Interact with "{value}"'
        return "Interact with setting"

    @staticmethod
    def _vlm_description(vlm: Dict, tag: str, display: str) -> str:
        """Build a task description from VLM element analysis."""
        # Use tag-specific templates with VLM's human-readable name
        if tag in _TAG_ACTIONS:
            _, tmpl = _TAG_ACTIONS[tag]
            return tmpl.format(name=display)
        # For tags not in _TAG_ACTIONS but VLM says interactive
        action = vlm.get("action", "CLICK")
        return f"{action} {display}"

    # ── name inference ────────────────────────────────────────────────

    @staticmethod
    def _infer_name(
        element: Dict, labels: List[Dict],
    ) -> str:
        """Infer unnamed element's purpose from the nearest label above/left."""
        ex = element.get("screen_x", 0)
        ey = element.get("screen_y", 0)
        best_label = ""
        best_dist = float("inf")
        for lb in labels:
            lx = lb.get("screen_x", 0)
            ly = lb.get("screen_y", 0)
            lname = lb.get("name", "")
            if not lname or lname in _SKIP_NAMES:
                continue
            # label should be above or to the left (within 200px)
            dx = ex - lx
            dy = ey - ly
            if dy < -20 or dx < -200:  # label is below or far right
                continue
            dist = abs(dx) + abs(dy)
            if dist < best_dist and dist < 300:
                best_dist = dist
                best_label = lname
        return best_label

    # ── edge helpers ─────────────────────────────────────────────────

    def _build_edge_dst_map(
        self, node_id: str, elements: List[Dict],
    ) -> Dict[str, str]:
        """Map element_id -> destination node_id using outgoing edges."""
        edge_dst: Dict[str, str] = {}
        for _, dst, edata in self.G.out_edges(node_id, data=True):
            # edges store the source element_id directly
            eid = edata.get("element_id", "")
            if eid:
                edge_dst[eid] = dst
                continue
            # fallback: match by label "Click {tag}: {name}"
            label = edata.get("element_label", "")
            if ": " not in label:
                continue
            parts = label.split(": ", 1)
            etag = parts[0].replace("Click ", "").strip()
            ename = parts[1]
            for e in elements:
                if e.get("tag") == etag and e.get("name") == ename:
                    edge_dst[e["id"]] = dst
                    break
        return edge_dst
