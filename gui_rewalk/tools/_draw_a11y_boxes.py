"""Draw a11y bounding boxes on live screenshot to visualize offset."""
import requests, sys
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO

sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"

# Get a11y tree and screenshot
r = requests.get(f"{VM}/accessibility", timeout=30)
xml = r.json()["AT"]
elems = filter_nodes_for_app(xml, "LibreOffice Calc")

r2 = requests.get(f"{VM}/screenshot", timeout=10)
img = Image.open(BytesIO(r2.content))
draw = ImageDraw.Draw(img)

# Draw only named non-table-cell elements for clarity
count = 0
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
    # Red box = a11y reported position
    draw.rectangle([sx, sy, sx + w, sy + h], outline="red", width=2)
    # Label
    draw.text((sx, sy - 12), f"{label[:20]}", fill="red")
    count += 1

print(f"Drew {count} boxes")
img.save("gui_rewalk/tools/_a11y_overlay.png")
print("Saved to gui_rewalk/tools/_a11y_overlay.png")
