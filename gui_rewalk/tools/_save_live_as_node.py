"""Save live VM a11y + screenshot simultaneously as a fake node for interactive viewer."""
import requests, json, os, sys, time

sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"

# Fetch both as close together as possible
print("Fetching a11y tree...")
t1 = time.time()
r1 = requests.get(f"{VM}/accessibility", timeout=30)
t2 = time.time()
print(f"  a11y took {t2-t1:.2f}s")

print("Fetching screenshot...")
t3 = time.time()
r2 = requests.get(f"{VM}/screenshot", timeout=10)
t4 = time.time()
print(f"  screenshot took {t4-t3:.2f}s")
print(f"  total gap: {t4-t1:.2f}s")

xml = r1.json()["AT"]
elems = filter_nodes_for_app(xml, "LibreOffice Calc")
print(f"  elements: {len(elems)}")

# Save as node directory
out_dir = "result_libre_calc_0412_v3/gen_data/Doubao/0/nodes/LIVE_SIMULTANEOUS"
os.makedirs(out_dir, exist_ok=True)

# Save screenshot
with open(os.path.join(out_dir, "screenshot.png"), "wb") as f:
    f.write(r2.content)

# Convert UIElements to dicts (same format as elements.json)
elem_dicts = []
for e in elems:
    d = {
        "id": getattr(e, "id", ""),
        "tag": getattr(e, "tag", ""),
        "name": getattr(e, "name", ""),
        "text": getattr(e, "text", ""),
        "role": getattr(e, "role", ""),
        "screen_x": getattr(e, "screen_x", 0),
        "screen_y": getattr(e, "screen_y", 0),
        "width": getattr(e, "width", 0),
        "height": getattr(e, "height", 0),
        "is_anchor": getattr(e, "is_anchor", False),
        "is_input_field": getattr(e, "is_input_field", False),
    }
    elem_dicts.append(d)

with open(os.path.join(out_dir, "elements.json"), "w", encoding="utf-8") as f:
    json.dump(elem_dicts, f, ensure_ascii=False, indent=2)

# Add to node_index.json
idx_path = "result_libre_calc_0412_v3/gen_data/Doubao/0/nodes/node_index.json"
with open(idx_path, encoding="utf-8") as f:
    idx = json.load(f)

idx["LIVE_SIMULTANEOUS"] = {
    "node_alias": "LIVE_NOW",
    "elements_count": len(elem_dicts),
    "is_new_state": True,
}

with open(idx_path, "w", encoding="utf-8") as f:
    json.dump(idx, f, ensure_ascii=False, indent=2)

print(f"Saved {len(elem_dicts)} elements + screenshot to {out_dir}")
print("Added LIVE_SIMULTANEOUS to node_index.json")

# Print key coords for verification
for d in elem_dicts:
    if d["name"] in ("Bold", "New", "Function Wizard"):
        print(f"  {d['tag']:20s} {d['name']:20s} ({d['screen_x']},{d['screen_y']}) {d['width']}x{d['height']}")
