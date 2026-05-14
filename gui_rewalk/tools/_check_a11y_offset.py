"""Fetch live a11y tree from VM and print element coordinates for offset analysis."""
import requests, sys
sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"
r = requests.get(f"{VM}/accessibility", timeout=30)
xml = r.json()["AT"]

elems = filter_nodes_for_app(xml, "LibreOffice Calc")
print(f"Elements found: {len(elems)}")
for i, e in enumerate(elems[:40]):
    name = (getattr(e, "name", "") or "")[:35]
    tag = getattr(e, "tag", "")
    sx = getattr(e, "screen_x", 0)
    sy = getattr(e, "screen_y", 0)
    w = getattr(e, "width", 0)
    h = getattr(e, "height", 0)
    print(f"  [{i:3d}] {tag:20s} ({sx:4d},{sy:4d}) {w:4d}x{h:3d}  \"{name}\"")
