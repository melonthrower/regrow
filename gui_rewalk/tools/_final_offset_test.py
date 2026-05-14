"""Final offset test: fetch screenshot + a11y simultaneously, then click test."""
import requests, json, time, sys
from PIL import Image, ImageDraw
from io import BytesIO

sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"

def vm_exec(cmd):
    prefix = "import pyautogui; import time; pyautogui.FAILSAFE = False; {command}"
    full = prefix.format(command=cmd)
    payload = json.dumps({"command": ["python3", "-c", full], "shell": False})
    r = requests.post(f"{VM}/execute", headers={"Content-Type": "application/json"},
                      data=payload, timeout=30)
    return r.status_code

# Reset: click empty area
vm_exec("pyautogui.click(x=800, y=500)")
time.sleep(0.5)

# Fetch a11y and screenshot as close together as possible
print("Fetching a11y tree...")
r1 = requests.get(f"{VM}/accessibility", timeout=30)
xml = r1.json()["AT"]
print("Fetching screenshot...")
r2 = requests.get(f"{VM}/screenshot", timeout=10)
img = Image.open(BytesIO(r2.content))

elems = filter_nodes_for_app(xml, "LibreOffice Calc")
print(f"Elements: {len(elems)}")

# Draw a11y boxes + click crosshairs on screenshot
draw = ImageDraw.Draw(img)
key_targets = {}
for e in elems:
    tag = getattr(e, "tag", "")
    if tag == "table-cell":
        continue
    name = getattr(e, "name", "") or ""
    if not name:
        continue
    sx = getattr(e, "screen_x", 0)
    sy = getattr(e, "screen_y", 0)
    w = getattr(e, "width", 0)
    h = getattr(e, "height", 0)
    if w <= 0 or h <= 0:
        continue

    # Red box
    draw.rectangle([sx, sy, sx + w, sy + h], outline="red", width=1)
    # Green crosshair at center
    cx, cy = sx + w // 2, sy + h // 2
    draw.line([(cx - 5, cy), (cx + 5, cy)], fill="lime", width=2)
    draw.line([(cx, cy - 5), (cx, cy + 5)], fill="lime", width=2)

    if name in ("Bold", "New", "Function Wizard", "File", "Save", "Italic",
                "Open", "Underline", "Align Left", "Formula"):
        key_targets[name] = (sx, sy, w, h, cx, cy, tag)
        draw.text((sx, max(0, sy - 12)), name[:15], fill="yellow")

img.save("gui_rewalk/tools/_final_overlay.png")
print("Saved _final_overlay.png")

# Print key target positions
print("\n=== Key element a11y positions (live) ===")
for name, (sx, sy, w, h, cx, cy, tag) in sorted(key_targets.items()):
    print(f"  {name:25s}: ({sx:4d},{sy:4d}) {w:3d}x{h:3d}  click=({cx},{cy})  [{tag}]")

# Now click test: Bold at its CURRENT a11y center
print("\n=== Click test: Bold at current a11y center ===")
bold = key_targets.get("Bold")
if bold:
    sx, sy, w, h, cx, cy, tag = bold
    print(f"  Clicking at ({cx}, {cy})...")
    # Take before screenshot
    r3 = requests.get(f"{VM}/screenshot", timeout=10)
    img_before = Image.open(BytesIO(r3.content))
    crop_before = img_before.crop((300, 90, 600, 155))
    crop_before = crop_before.resize((crop_before.width * 4, crop_before.height * 4), Image.NEAREST)
    crop_before.save("gui_rewalk/tools/_final_before_bold.png")

    vm_exec(f"pyautogui.click(x={cx}, y={cy})")
    time.sleep(0.8)

    r4 = requests.get(f"{VM}/screenshot", timeout=10)
    img_after = Image.open(BytesIO(r4.content))
    crop_after = img_after.crop((300, 90, 600, 155))
    crop_after = crop_after.resize((crop_after.width * 4, crop_after.height * 4), Image.NEAREST)
    crop_after.save("gui_rewalk/tools/_final_after_bold.png")
    print("  Saved before/after crops")
