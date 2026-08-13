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
    parser.add_argument("--capability-graph", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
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
