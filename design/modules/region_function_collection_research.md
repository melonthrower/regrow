# Region-function collection research prototype

## Scope

This is an offline-first research path beside the existing capability and M13
modules. It does not alter traversal, graph persistence, or live collection.
The two implementation files are:

- `gui_rewalk/src/core/scenario/region_function_research.py`
- `gui_rewalk/src/core/scenario/function_collection_research.py`
- `gui_rewalk/src/core/scenario/agent_trajectory_audit.py`

There is intentionally no CLI yet. Callers inject VLM-like objects exposing
`predict_mm(prompt, images)` and supply a directed NetworkX routing graph.

## Region function extraction

`read_region_artifacts()` reads existing node directories. It aggregates
`semantic_blocks.json` and `elements.json` by stable `region_id` and records the
node ids where each Region occurs. It prefers `region_<region_id>.png`, retains
`region_<role>.png` as a legacy read fallback, and never substitutes the whole
node `screenshot.png`. An observation without either Region image is omitted
from the VLM input; a Region with no usable image in any node is skipped with a
warning. Missing semantic blocks still fall back to the `region_id` already
stored on elements.

`RegionFunctionExtractor` sends Region role/note, member names/types/
interactivity, locations, and images to the injected VLM. Elements are prompt
context only. Code supplies the authoritative Region and node locations and
normalizes each result to exactly:

```json
{
  "name": "Adjust system volume",
  "description": "Changes the overall system output volume.",
  "region_id": "r-volume",
  "parameters": [
    {"name": "level", "type": "ordinal", "values": ["minimum", "middle", "maximum"]}
  ],
  "locations": ["sound-page"]
}
```

Controls, element ids, fixed user wording, execution hints, and verification
status are not saved. `save_function_inventory()` writes the resulting list as
UTF-8 JSON.

## Instruction and shortest-path planning

`FunctionInstructionDesigner` makes two separate VLM calls:

1. select one to five inventory functions and legal parameter values;
2. after planning, write one natural instruction in the chosen execution order.

References use only `region_id + name`. Conditional selection accepts a caller
supplied `branch_taken` boolean and plans only that branch, while final wording
still describes the complete if/else task. Simple `before` / `after` constraints
can restrict otherwise reorderable functions and remain active when the
coordinator replans the unfinished functions.

`ShortestFunctionPlanner` derives the default start from the one graph node with
an empty `action_path_from_root`, unless the caller supplies an explicit start.
For one to five functions it enumerates function permutations and candidate
locations, computes unweighted directed shortest paths, and returns the lowest
total hop plan. Sorted candidates and successors give deterministic ties.

## Collection coordination

`PageArrivalJudge` asks only whether the live screenshot has reached the target
node screenshot. While it returns false, `navigation_guidance` exposes the
planned node route. On arrival the coordinator enters execution and removes all
navigation guidance.

The collector can then act freely. `GoalCompletionJudge` receives only the
target function, parameters, and current screenshot; false keeps execution
active. After true, the caller supplies or re-identifies the current graph node,
and remaining functions are replanned from it. A missing/unknown node, missing
target screenshot, or unavailable directed route fails the small state machine.
The coordinator never executes GUI actions.

## Agent-caused trajectory failure audit

`audit_agent_trajectory()` consumes facts written by the collector rather than
guessing from an action label. It compares actual action ids with the current
expected set, desired and observed outcomes, graph distance, transaction commit
and step verification. Scroll actions are considered agent failures only after
repeated no-progress evidence or after the configured consecutive-scroll budget;
legitimate progressing scrolls on long pages are not rejected.

The audit reports `unexpected_action`, `wrong_outcome`, `route_regression`,
`uncommitted_action`, `verification_failed`, `no_effect_action`,
`repeated_scroll_no_progress`, and `excessive_consecutive_scroll`. Any error-level
issue sets `agent_failure=true`; warning-only evidence lowers the quality score
without declaring the rollout failed. Accurate live use therefore requires the
collector to persist expected action ids and before/after outcome, scroll, graph,
commit, and verification facts.

## Verification and current gap

Focused tests use temporary node artifacts, generated test images, fake VLMs,
and in-memory NetworkX graphs. No VM, device, GUI action, external VLM, or
network call is exercised. A later experiment must connect these helpers to a
collector callback loop and validate real screenshots before claiming live
collection behavior.

Verification (offline only): `python -B -m pytest -q
tests/test_region_function_research.py tests/test_function_collection_research.py`
-> `11 passed`; targeted `python -m py_compile` and `git diff --check` both
exited 0. A read-only smoke call to `read_region_artifacts()` on the existing
Android Clock run loaded 6 Regions; it made no VLM or GUI call.

Region-image persistence follow-up (offline only): semantic registration now
persists its already-localized transient crops as
`node_artifacts/<state_id>/region_<region_id>.png` for new states, without an
additional VLM call or persisted bbox. `tests/test_region_image_persistence.py`
covers stable-id naming, same-role non-collision, one-call crop mapping, invalid
bbox omission, reader precedence, legacy fallback, no full-page fallback, and
whole-Region skip/warning.
