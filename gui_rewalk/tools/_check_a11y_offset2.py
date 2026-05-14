"""Fetch live a11y tree - show toolbar buttons and key named elements for offset analysis."""
import requests, sys
sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"
r = requests.get(f"{VM}/accessibility", timeout=30)
xml = r.json()["AT"]

elems = filter_nodes_for_app(xml, "LibreOffice Calc")
print(f"Total elements: {len(elems)}")

# Filter interesting elements (not table-cells)
print("\n=== Non-table-cell elements (toolbar buttons, menus, etc) ===")
for i, e in enumerate(elems):
    tag = getattr(e, "tag", "")
    if tag == "table-cell":
        continue
    name = (getattr(e, "name", "") or "")[:40]
    text = (getattr(e, "text", "") or "")[:20]
    sx = getattr(e, "screen_x", 0)
    sy = getattr(e, "screen_y", 0)
    w = getattr(e, "width", 0)
    h = getattr(e, "height", 0)
    cx = sx + w // 2
    cy = sy + h // 2
    print(f"  [{i:4d}] {tag:20s} ({sx:4d},{sy:4d}) {w:4d}x{h:3d}  cx,cy=({cx:4d},{cy:4d})  \"{name}\"  text=\"{text}\"")

# Save screenshot for comparison
print("\n=== Saving screenshot ===")
r2 = requests.get(f"{VM}/screenshot", timeout=10)
with open("gui_rewalk/tools/_live_screenshot.png", "wb") as f:
    f.write(r2.content)
print("Saved to gui_rewalk/tools/_live_screenshot.png")
