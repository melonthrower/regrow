"""Draw a11y boxes zoomed into toolbar and status bar areas for offset analysis."""
import requests, sys
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO

sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"
r = requests.get(f"{VM}/accessibility", timeout=30)
xml = r.json()["AT"]
elems = filter_nodes_for_app(xml, "LibreOffice Calc")

r2 = requests.get(f"{VM}/screenshot", timeout=10)
img = Image.open(BytesIO(r2.content))

# --- Crop 1: Toolbar area (y=30 to y=180) ---
crop_top = img.crop((50, 30, 700, 180))
draw1 = ImageDraw.Draw(crop_top)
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
    # Only elements in viewport
    if sy > 180 or sy + h < 30 or sx > 700 or sx < 50:
        continue
    # Adjust for crop offset
    rx, ry = sx - 50, sy - 30
    draw1.rectangle([rx, ry, rx + w, ry + h], outline="red", width=2)
    draw1.text((rx, max(0, ry - 10)), name[:15], fill="red")

# Scale up 2x for clarity
crop_top = crop_top.resize((crop_top.width * 2, crop_top.height * 2), Image.NEAREST)
crop_top.save("gui_rewalk/tools/_offset_toolbar.png")
print("Saved toolbar crop")

# --- Crop 2: Status bar area (y=770 to y=830) ---
crop_bot = img.crop((50, 770, 1460, 830))
draw2 = ImageDraw.Draw(crop_bot)
for e in elems:
    tag = getattr(e, "tag", "")
    if tag == "table-cell":
        continue
    name = getattr(e, "name", "") or ""
    text = getattr(e, "text", "") or ""
    label = name or text
    if not label:
        continue
    sx = getattr(e, "screen_x", 0)
    sy = getattr(e, "screen_y", 0)
    w = getattr(e, "width", 0)
    h = getattr(e, "height", 0)
    if sy > 830 or sy + h < 770 or sx > 1460 or sx < 50:
        continue
    rx, ry = sx - 50, sy - 770
    draw2.rectangle([rx, ry, rx + w, ry + h], outline="red", width=2)
    draw2.text((rx, max(0, ry - 10)), label[:20], fill="red")

crop_bot = crop_bot.resize((crop_bot.width * 2, crop_bot.height * 2), Image.NEAREST)
crop_bot.save("gui_rewalk/tools/_offset_statusbar.png")
print("Saved status bar crop")

# --- Print offset analysis for key elements ---
print("\n=== Key element a11y positions vs expected visual ===")
key_elements = [
    ("File menu", "menu", "File"),
    ("Bold btn", "toggle-button", "Bold"),
    ("Function Wizard", "push-button", "Function Wizard"),
    ("New btn", "push-button", "New"),
    ("Open btn", "push-button", "Open"),
    ("Save btn", "push-button", "Save"),
    ("Add btn", "push-button", "Add"),
]
for label, target_tag, target_name in key_elements:
    for e in elems:
        tag = getattr(e, "tag", "")
        name = getattr(e, "name", "") or ""
        if tag == target_tag and name == target_name:
            sx = getattr(e, "screen_x", 0)
            sy = getattr(e, "screen_y", 0)
            w = getattr(e, "width", 0)
            h = getattr(e, "height", 0)
            print(f"  {label:25s}: a11y=({sx},{sy}) {w}x{h}  center=({sx+w//2},{sy+h//2})")
            break

# Status bar labels
print("\n  Status bar labels:")
for e in elems:
    tag = getattr(e, "tag", "")
    text = getattr(e, "text", "") or ""
    if tag == "label" and text:
        sx = getattr(e, "screen_x", 0)
        sy = getattr(e, "screen_y", 0)
        w = getattr(e, "width", 0)
        h = getattr(e, "height", 0)
        print(f"    \"{text[:30]}\":  a11y=({sx},{sy}) {w}x{h}  center=({sx+w//2},{sy+h//2})")
