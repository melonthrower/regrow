# Repository working rules

Before changing framework code, read `design/CURRENT_FRAMEWORK.md`.

For every code change under `gui_rewalk/`, or a behavior-affecting change under
`ops/` or `tools/`:

1. Append an entry to the change log in `design/CURRENT_FRAMEWORK.md`.
2. Update the affected current-state section when an entry point, default,
   architecture, data contract, output layout, supported platform, or known-risk
   status changes.
3. Update the matching `design/modules/*.md` file when module behavior changes.
4. Record the verification command and result. Do not claim runtime validation
   when only static or offline checks were run.

Never place API keys, tokens, passwords, private endpoints, or other credentials
in documentation or source defaults. Historical documents under `research/` are
snapshots, not the current source of truth.

## Sol-to-Terra implementation workflow

For implementation tasks, the root agent is the planner and reviewer. It must:

1. Investigate the repository and produce a concrete implementation plan before
   delegating code changes.
2. Split the plan into work packages with an objective, dependencies, permitted
   files, prohibited scope, contracts, acceptance criteria, and verification
   commands.
3. Delegate code writing and tests to the custom `terra_implementer` agent.
4. Parallelize only work packages whose file and behavioral scopes do not
   overlap. Prefer a single implementer when changes share contracts or files.
5. Review the resulting diff and verification evidence. Send corrections back
   to the same implementer instead of silently rewriting its implementation.
6. Keep delegation one level deep: implementers must not spawn more agents.
7. Do not use GPT-5.3 Codex Spark or GPT-5.4-mini in this workflow.

The root agent may make only small integration edits that cannot reasonably be
assigned as a separate work package; it remains responsible for final validation
and reporting.
