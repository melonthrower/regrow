"""Check a11y tree container structure - which parent containers hold which elements."""
import requests, sys, xml.etree.ElementTree as ET

VM = "http://192.168.190.128:5000"
r = requests.get(f"{VM}/accessibility", timeout=30)
xml_str = r.json()["AT"]

root = ET.fromstring(xml_str)
ns = {
    "cp": "https://accessibility.ubuntu.example.org/ns/component",
    "st": "https://accessibility.ubuntu.example.org/ns/state",
}

def find_app(root, name_fragment):
    for app in root.findall("application"):
        if name_fragment.lower() in (app.get("name","") or "").lower():
            return app
    return None

def walk_tree(elem, depth=0, parent_chain=""):
    """Walk and print interesting elements with their parent chain."""
    tag = elem.tag
    name = elem.get("name", "")
    coord = elem.get(f'{{{ns["cp"]}}}screencoord', "")
    size = elem.get(f'{{{ns["cp"]}}}size', "")

    # Interesting: named buttons, toolbars, panels with names
    is_interesting = (
        name and tag in ("push-button", "toggle-button", "menu", "combo-box", "tool-bar", "panel", "menu-bar")
        or (tag in ("tool-bar", "panel", "menu-bar", "filler") and name)
    )

    # Always show containers (panel, tool-bar, menu-bar, filler) for structure
    is_container = tag in ("tool-bar", "panel", "menu-bar", "filler", "frame", "scroll-pane", "page-tab-list")

    current_id = f"{tag}:{name}" if name else f"{tag}"
    new_chain = f"{parent_chain} > {current_id}" if parent_chain else current_id

    if is_interesting or (is_container and depth < 5):
        indent = "  " * depth
        print(f"{indent}{tag} name=\"{name}\" coord={coord} size={size}")

    for child in elem:
        walk_tree(child, depth + 1, new_chain)

# Find LibreOffice app
for app_name in ["soffice", "LibreOffice", "libreoffice"]:
    app = find_app(root, app_name)
    if app:
        print(f"Found app: {app.get('name')}")
        break

if not app:
    # Try listing all apps
    print("Apps found:")
    for a in root.findall("application"):
        print(f"  {a.get('name')}")
    sys.exit(1)

# Walk the tree structure
print("\n=== Container structure ===")
walk_tree(app, depth=0)
