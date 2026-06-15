#!/usr/bin/env python3
"""Verify the new container_chain extraction in filter_nodes_for_app works on
real Android a11y.xml, and that it is scroll-stable across the 8/21-element
main-page roots. Read-only against archives.
"""
import sys
sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from pathlib import Path
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

BASE = Path("result_android_overnight_20260615/gen_data/Qwen/0/nodes")


def dump(sid, label):
    xml = (BASE / sid / "a11y.xml").read_text(encoding="utf-8", errors="replace")
    els = filter_nodes_for_app(xml, "android_settings")
    print(f"=== {label} ({sid[:8]}): {len(els)} elements ===")
    out = {}
    for e in els:
        nm = (e.name or e.text or "").strip()
        out[nm] = e.container_chain
        print(f"   chain={e.container_chain:40s} name={nm[:28]}")
    return out


def main():
    a = dump("4ea30233325a74c0", "8-element (pre-scroll)")
    print()
    b = dump("a8a82dd728a11cc6", "21-element (post-scroll)")
    print("\n=== scroll stability of container_chain for shared rows ===")
    shared = [n for n in a if n in b and n]
    for nm in shared:
        ok = "OK " if a[nm] == b[nm] else "DRIFT"
        print(f"   [{ok}] {nm[:24]:24s}  {a[nm]}  |  {b[nm]}")


if __name__ == "__main__":
    main()
