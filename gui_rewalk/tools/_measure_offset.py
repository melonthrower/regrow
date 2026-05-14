"""Measure a11y vs visual offset on live VM: draw crosshairs at a11y center on screenshot."""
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

# Crop toolbar area (y=40 to y=170, x=50 to x=700)
crop = img.crop((50, 40, 700, 170))
draw = ImageDraw.Draw(crop)
ox, oy = 50, 40  # crop offset

# Draw a11y boxes (red) + click crosshairs (green) for named toolbar elements
targets = []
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
    # Only in crop region
    if sy + h < oy or sy > 170 or sx + w < ox or sx > 700:
        continue
    rx, ry = sx - ox, sy - oy
    # Red box = a11y bbox
    draw.rectangle([rx, ry, rx + w, ry + h], outline="red", width=1)
    # Green crosshair = click target
    cx, cy = rx + w // 2, ry + h // 2
    draw.line([(cx - 6, cy), (cx + 6, cy)], fill="lime", width=2)
    draw.line([(cx, cy - 6), (cx, cy + 6)], fill="lime", width=2)
    draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill="lime")
    # Tiny label
    draw.text((rx, max(0, ry - 10)), name[:12], fill="yellow")
    targets.append((name, sx, sy, w, h))

# Scale up 3x
crop = crop.resize((crop.width * 3, crop.height * 3), Image.NEAREST)
crop.save("gui_rewalk/tools/_offset_toolbar_live.png")
print(f"Saved toolbar area with {len(targets)} elements")

# Also do formatting toolbar area (y=95 to y=155)
crop2 = img.crop((300, 95, 900, 155))
draw2 = ImageDraw.Draw(crop2)
ox2, oy2 = 300, 95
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
    if sy + h < oy2 or sy > 155 or sx + w < ox2 or sx > 900:
        continue
    rx, ry = sx - ox2, sy - oy2
    draw2.rectangle([rx, ry, rx + w, ry + h], outline="red", width=1)
    cx, cy = rx + w // 2, ry + h // 2
    draw2.line([(cx - 6, cy), (cx + 6, cy)], fill="lime", width=2)
    draw2.line([(cx, cy - 6), (cx, cy + 6)], fill="lime", width=2)
    draw2.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill="lime")
    draw2.text((rx, max(0, ry - 10)), name[:15], fill="yellow")

crop2 = crop2.resize((crop2.width * 3, crop2.height * 3), Image.NEAREST)
crop2.save("gui_rewalk/tools/_offset_formatting_live.png")
print("Saved formatting toolbar area")
