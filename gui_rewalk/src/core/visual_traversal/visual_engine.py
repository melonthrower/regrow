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

import logging
import tempfile
import os
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from .visual_perception import VisualPerception, VisualElement
from .visual_state import VisualStateRegistry, assign_element_uids
from .visual_backtrack import VisualBacktracker
from .artifacts import ArtifactWriter

logger = logging.getLogger(__name__)

DEFAULT_PAUSE = 2.0
GRAPH_SAVE_INTERVAL = 10


def _click_action(elem: VisualElement) -> Dict[str, Any]:
    return {
        "action_type": "CLICK",
        "parameters": {"x": int(elem.center[0]), "y": int(elem.center[1]), "button": "left"},
    }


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
    ):
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim

        self.env = env
        self.agent = agent
        self.perception = perception
        self.app_name = app_name
        self.max_states = max_states
        self.max_actions = max_actions

        self.graph = StateGraph(app_name)
        self.registry = VisualStateRegistry()
        self.writer = ArtifactWriter(output_root)
        self.graph_save_path = os.path.join(output_root, "graph.json")
        self.backtracker = VisualBacktracker(
            env=env, perception=perception, registry=self.registry,
            ssim_fn=get_image_ssim, relaunch_fn=relaunch_fn,
        )

        # In-traversal VLM agent roles (a11y-free): semantic page identity,
        # cross-page explored-function memory, and the next-button explorer.
        from .visual_agents import (
            PageIdentityJudge, ExplorationMemory, ExplorerAgent)
        self.page_judge = PageIdentityJudge(agent)
        self.mem = ExplorationMemory()
        self.explorer = ExplorerAgent(agent, self.mem)

        # state_id -> {"elements": [VisualElement], "path": [action dicts]}
        self._state_data: Dict[str, Dict[str, Any]] = {}
        self._bfs_queue: deque[str] = deque()
        self._visited_uids: set[str] = set()
        self._action_count = 0

    # ── helpers ──────────────────────────────────────────────────────────
    def _screenshot_to_tmp(self, shot: bytes) -> str:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.write(shot)
        tmp.close()
        return tmp.name

    def _register(self, obs: Dict[str, Any], path: List[Dict[str, Any]]) -> Tuple[str, bool]:
        """Register the current screenshot as a state; persist artifacts if new."""
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        shot = obs["screenshot"]
        # Use a throwaway temp file for the SSIM comparison so we don't litter
        # the screenshots dir before the stable state_id is known.
        tmp_path = self._screenshot_to_tmp(shot)

        def _judge(cand_path: str, cur_bytes: bytes) -> bool:
            # VLM page-identity: same functional page despite data differences?
            try:
                with open(cand_path, "rb") as f:
                    cand_bytes = f.read()
            except OSError:
                return False
            return self.page_judge.same_page(cand_bytes, cur_bytes)

        try:
            state_id, is_new = self.registry.register(shot, tmp_path, judge=_judge)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        real_path = self.writer.save_screenshot(state_id, shot)
        # Re-point the registry at the stable on-disk path for future SSIM checks.
        self.registry._states[state_id] = (
            self.registry._states[state_id][0], real_path
        )

        fingerprint = StateGraph.compute_visual_fingerprint(shot)
        if is_new:
            elements = self.perception.detect_and_name(shot)
            node_local = list(self.perception.last_node_local_functions)
            assign_element_uids(shot, elements)
            self._state_data[state_id] = {"elements": elements, "path": list(path)}
            elem_dicts = [e.to_dict() for e in elements]
            self.graph.add_state(
                state_id=state_id, elements=elem_dicts, screenshot_path=real_path,
                app_name=self.app_name, action_path_from_root=list(path),
                state_type="visual", visual_fingerprint=fingerprint,
            )
            self.writer.save_node(
                state_id=state_id, screenshot_bytes=shot, elements=elem_dicts,
                visual_fingerprint=fingerprint, som_image=self.perception.last_som_image,
                action_path_from_root=list(path), node_local_functions=node_local,
            )
            self._bfs_queue.append(state_id)
            logger.info("registered NEW visual state %s (%d clickable, %d node-local)",
                        state_id, len(elements), len(node_local))
        else:
            self.graph.add_state(
                state_id=state_id, elements=[], screenshot_path=real_path,
                app_name=self.app_name, state_type="visual", visual_fingerprint=fingerprint,
            )
        return state_id, is_new

    def _unvisited_candidates(self, state_id: str) -> List[VisualElement]:
        """All still-explorable elements on a state (unvisited, interactive,
        non-dangerous) — the pool the ExplorerAgent picks from. Also drops
        elements whose function the cross-page memory already explored."""
        data = self._state_data.get(state_id)
        if not data:
            return []
        out: List[VisualElement] = []
        for e in data["elements"]:
            if not e.interactive or e.visited or e.uid in self._visited_uids:
                continue
            if e.is_dangerous():
                e.visited = True
                continue
            if self.mem.is_explored(e.name):
                # same function already explored on this or another page
                e.visited = True
                continue
            out.append(e)
        return out

    def _next_unvisited(self, state_id: str) -> Optional[VisualElement]:
        cands = self._unvisited_candidates(state_id)
        return cands[0] if cands else None

    def _maybe_save(self) -> None:
        if self._action_count % GRAPH_SAVE_INTERVAL == 0:
            self.graph.save(self.graph_save_path)

    # ── main loop ────────────────────────────────────────────────────────
    def run(self, initial_obs: Dict[str, Any]) -> "Any":
        path: List[Dict[str, Any]] = []
        current_id, _ = self._register(initial_obs, path)
        current_path = list(self._state_data[current_id]["path"])
        current_obs = initial_obs

        while self._action_count < self.max_actions:
            if self.graph.graph.number_of_nodes() >= self.max_states and not self._next_unvisited(current_id):
                logger.info("reached max_states with current state exhausted; stopping")
                break

            candidates = self._unvisited_candidates(current_id)
            if not candidates:
                # current state exhausted -> dequeue next state with work
                nxt = self._dequeue_with_work()
                if nxt is None:
                    logger.info("BFS frontier empty; traversal complete")
                    break
                target_path = self._state_data[nxt]["path"]
                tgt_shot = self.registry.known_path(nxt)
                ok, obs = self.backtracker.backtrack_to(
                    nxt, tgt_shot, target_path, current_obs=None)
                if not ok or obs is None:
                    logger.warning("backtrack to %s failed; marking unreachable", nxt)
                    self.graph.mark_unreachable(nxt)
                    continue
                current_id, _ = self._register(obs, target_path)
                current_path = list(target_path)
                current_obs = obs
                continue

            # ── ExplorerAgent decides the next button (or a seed action, or
            #    that the page is done) ────────────────────────────────────
            decision = self.explorer.decide(current_obs["screenshot"], candidates)
            if decision["action"] == "done":
                # explorer judges nothing here opens a new function page
                for e in candidates:
                    e.visited = True
                continue
            elem = decision.get("seed") or decision.get("button")
            if elem is None:
                for e in candidates:
                    e.visited = True
                continue
            is_seed = decision["action"] == "seed"

            # click the chosen element
            elem.visited = True
            self._visited_uids.add(elem.uid)
            # Record the explored FUNCTION (cross-page dedup). Seed actions are a
            # prerequisite, not a function we are checking off, so don't record.
            if not is_seed:
                self.mem.mark_explored(current_id, elem.name)
            action = _click_action(elem)
            try:
                obs = self.env.step(action, pause=DEFAULT_PAUSE)
            except Exception as e:
                logger.warning("click failed on '%s': %s", elem.name, e)
                continue
            self._action_count += 1

            new_path = current_path + [action]
            new_id, is_new = self._register(obs, new_path)
            current_obs = obs
            self.graph.add_transition(
                src=current_id, dst=new_id, action=action,
                element_id=str(elem.id), element_label=elem.name,
                semantic_description=elem.name,
            )
            if new_id == current_id:
                logger.debug("self-loop (no-op) on '%s'", elem.name)
            else:
                current_id = new_id
                current_path = new_path
            self._maybe_save()

        self.graph.save(self.graph_save_path)
        logger.info("visual traversal done: %d states, %d actions",
                    self.graph.graph.number_of_nodes(), self._action_count)
        return self.graph

    def _dequeue_with_work(self) -> Optional[str]:
        while self._bfs_queue:
            sid = self._bfs_queue[0]
            if self._next_unvisited(sid) is not None:
                return sid
            self._bfs_queue.popleft()
        return None


def run(env, agent, perception, app_name, output_root, initial_obs,
        max_states=50, max_actions=200, relaunch_fn=None):
    """Convenience entry: build the engine and run it."""
    engine = VisualTraversalEngine(
        env=env, agent=agent, perception=perception, app_name=app_name,
        output_root=output_root, max_states=max_states, max_actions=max_actions,
        relaunch_fn=relaunch_fn,
    )
    return engine.run(initial_obs)
