"""Create one M13 instruction from an evidence-backed capability graph."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gui_rewalk.src.core.scenario.capability_induction import load_capability_graph
from gui_rewalk.src.core.scenario.capability_task_synthesis import (
    synthesize_cleanup_cycle_instructions,
    synthesize_single_capability_instructions,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capability-graph")
    parser.add_argument("--region-ledger", help="Generate a Region-guided task from discovered functions")
    parser.add_argument("--request", default="")
    parser.add_argument("--model-backend", choices=["openai_api", "codex_cli", "qwen_api"], default="openai_api")
    parser.add_argument("--model-version", default=None)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--capability-id")
    selection.add_argument("--relation-id")
    parser.add_argument("--output", required=True)
    return parser


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.region_ledger:
        from gui_rewalk.src.core.explore.ledger import ExplorationLedger
        from gui_rewalk.src.core.scenario.function_collection_research import (
            build_region_model_agent, design_region_instruction)
        source = Path(args.region_ledger).expanduser().resolve()
        output = Path(args.output).expanduser().resolve()
        if source == output:
            raise ValueError("Task output must not overwrite the exploration ledger")
        ledger = ExplorationLedger.load(source)
        agent = build_region_model_agent(args.model_backend, args.model_version, str(output.parent))
        task = design_region_instruction(ledger, agent, args.request)
        import hashlib
        task["source_ledger_digest"] = hashlib.sha256(source.read_bytes()).hexdigest()
        task["instruction_id"] = output.stem
        _write_json(output, task)
        return 0
    if not args.capability_graph or not (args.capability_id or args.relation_id):
        raise ValueError("Use --region-ledger, or --capability-graph with a capability/relation id")
    graph_path = Path(args.capability_graph).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    try:
        if graph_path == output:
            raise ValueError("--output must not overwrite --capability-graph")
        capability_graph = load_capability_graph(str(graph_path))
        if args.capability_id:
            instructions = synthesize_single_capability_instructions(
                capability_graph)
            matches = [
                instruction for instruction in instructions
                if instruction.capability_refs[0].capability_id
                == args.capability_id
            ]
            missing = f"capability {args.capability_id!r}"
        else:
            instructions = synthesize_cleanup_cycle_instructions(
                capability_graph)
            matches = [
                instruction for instruction in instructions
                if instruction.instruction_id == args.relation_id
            ]
            missing = f"relation {args.relation_id!r}"
        if len(matches) != 1:
            raise ValueError(
                f"{missing} is absent or not task-eligible")
        _write_json(output, matches[0].to_dict())
    except (OSError, ValueError) as exc:
        print(f"capability task synthesis error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
