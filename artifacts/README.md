# Runtime artifacts

This directory is the single boundary for generated runtime material. Source
code, maintained tests, canonical datasets, and credentials do not belong here.
Raw traversal evidence may live with its run here; it is not disposable merely
because it is under `artifacts/`.

- `runs/`: visual traversal runs. New runs default to `artifacts/runs/<date>/<app>`.
- `logs/`: runtime logs and monitor output.
- `diagnostics/`: generated screenshots, HTML dumps, JSON reports, and similar
  inspection output.
- `archives/`: runtime or deployment archives retained without unpacking.
- `tmp_tests/<unique-task-or-run>/`: disposable test scripts, probes, temporary
  fixtures, and outputs. Point pytest `--basetemp` inside the unique run folder.
- `scratch/`: historical scratch material; new temporary tests use `tmp_tests/`.

Pre-existing root outputs were moved without rewriting their contents to the
matching `*/legacy/<original-basename>` directory. Historical commands and
documents may therefore still show their original root paths; those references
are evidence, not current defaults.

The legacy boundary is category based: screenshot/debug viewers are under
`diagnostics/legacy/`, upload bundles under `archives/legacy/`, temporary demos
under `scratch/legacy/`, and cost/runtime logs under `logs/legacy/`. Imported
graphs and evaluation corpora are durable data under `data/imported/` and
`data/evaluation/`, not runtime artifacts.

Retention is category-specific: archives and legacy runs are retained until an
owner explicitly approves deletion; diagnostics/logs may be pruned after their
associated issue or run is closed; scratch content is disposable after tests or
probes finish. Never clean `data/`, `collections/`, `research/`, or `issues/` as
part of runtime-artifact cleanup.
