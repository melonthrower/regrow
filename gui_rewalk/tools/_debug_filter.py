"""Debug: trace exactly what filter_nodes_for_app does for Bold, New, FunctionWizard."""
import requests, ast, xml.etree.ElementTree as ET, uuid, sys
sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")

from gui_rewalk.src.core.graph.app_filter import (
    COMPONENT_NS_UBUNTU, STATE_NS_UBUNTU, judge_node,
    _find_app_subtree, _pick_active_frame, _parse_coord,
)

VM = "http://192.168.190.128:5000"
r = requests.get(f"{VM}/accessibility", timeout=30)
xml_str = r.json()["AT"]
root = ET.fromstring(xml_str)

comp_ns = COMPONENT_NS_UBUNTU
state_ns = STATE_NS_UBUNTU

app_subtree = _find_app_subtree(root, "LibreOffice Calc")
print(f"App subtree tag: {app_subtree.tag}, name: {app_subtree.get('name')}")

explore_subtree = _pick_active_frame(app_subtree, state_ns)
print(f"Explore subtree tag: {explore_subtree.tag}, name: {explore_subtree.get('name')}")
explore_coord = explore_subtree.get(f"{{{comp_ns}}}screencoord", "NONE")
print(f"Explore subtree coord: {explore_coord}")

# Walk like filter_nodes_for_app does, trace target elements
targets = {"Bold", "New", "Function Wizard", "File"}
for node in explore_subtree.iter():
    name = node.get("name", "")
    if name not in targets:
        continue
    tag = node.tag

    # Get raw attribute
    coord_attr = node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)")
    size_attr = node.get(f"{{{comp_ns}}}size", "(-1, -1)")

    coords = _parse_coord(coord_attr)
    sizes = _parse_coord(size_attr)

    passes = judge_node(node, "ubuntu", False)

    print(f"\n<{tag}> name=\"{name}\" text=\"{node.text or ''}\"")
    print(f"  raw coord attr: {coord_attr!r}")
    print(f"  parsed coords:  {coords}")
    print(f"  raw size attr:  {size_attr!r}")
    print(f"  parsed sizes:   {sizes}")
    print(f"  judge_node:     {passes}")

    # Also check all attributes
    all_attrs = dict(node.attrib)
    coord_keys = [k for k in all_attrs if 'coord' in k.lower() or 'position' in k.lower()]
    if coord_keys:
        print(f"  coord-related attrs: {coord_keys}")
        for k in coord_keys:
            print(f"    {k} = {all_attrs[k]}")
