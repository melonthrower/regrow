"""Side-by-side: v3 coords on v3 screenshot vs live coords on live screenshot."""
import json, os, requests, sys, time
from PIL import Image, ImageDraw
from io import BytesIO

sys.path.insert(0, "C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk")
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

VM = "http://192.168.190.128:5000"

# --- V3 stored data ---
nodes_dir = "result_libre_calc_0412_v3/gen_data/Doubao/0/nodes"
root_id = "ea243525d1f6e8df"
img_v3 = Image.open(os.path.join(nodes_dir, root_id, "screenshot.png")).convert("RGB")
with open(os.path.join(nodes_dir, root_id, "elements.json"), encoding="utf-8") as f:
    elems_v3 = json.load(f)

# --- Live data (fetch simultaneously) ---
# Fetch screenshot FIRST this time, then a11y
r2 = requests.get(f"{VM}/screenshot", timeout=10)
img_live = Image.open(BytesIO(r2.content)).convert("RGB")
time.sleep(0.1)
r1 = requests.get(f"{VM}/accessibility", timeout=30)
xml = r1.json()["AT"]
elems_live_raw = filter_nodes_for_app(xml, "LibreOffice Calc")
elems_live = []
for e in elems_live_raw:
    elems_live.append({
        "tag": getattr(e, "tag", ""), "name": getattr(e, "name", ""),
        "screen_x": getattr(e, "screen_x", 0), "screen_y": getattr(e, "screen_y", 0),
        "width": getattr(e, "width", 0), "height": getattr(e, "height", 0),
    })

# Draw Bold box on both
def draw_bold_box(img, elems, label):
    draw = ImageDraw.Draw(img)
    for e in elems:
        if e.get("name") == "Bold" and e.get("tag") == "toggle-button":
            sx, sy = e["screen_x"], e["screen_y"]
            w, h = e["width"], e["height"]
            cx, cy = sx + w // 2, sy + h // 2
            # Red box
            draw.rectangle([sx, sy, sx + w, sy + h], outline="red", width=3)
            # Green crosshair
            draw.line([(cx - 10, cy), (cx + 10, cy)], fill="lime", width=3)
            draw.line([(cx, cy - 10), (cx, cy + 10)], fill="lime", width=3)
            draw.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill="lime")
            # Label
            draw.text((sx, sy - 15), f"{label}: Bold ({sx},{sy}) click=({cx},{cy})", fill="red")
            return sx, sy, w, h, cx, cy
    return None

v3_info = draw_bold_box(img_v3, elems_v3, "V3")
live_info = draw_bold_box(img_live, elems_live, "LIVE")

print(f"V3 Bold:   {v3_info}")
print(f"LIVE Bold: {live_info}")

# Crop the Bold area from both, side by side
y_start, y_end = 60, 175
x_start, x_end = 300, 560

crop_v3 = img_v3.crop((x_start, y_start, x_end, y_end))
crop_live = img_live.crop((x_start, y_start, x_end, y_end))

# Stack: V3 on top, LIVE below
w, h = crop_v3.size
combined = Image.new("RGB", (w, h * 2 + 10), (40, 40, 40))
combined.paste(crop_v3, (0, 0))
combined.paste(crop_live, (0, h + 10))
draw_c = ImageDraw.Draw(combined)
draw_c.text((5, h - 12), "V3 coords on V3 screenshot", fill="yellow")
draw_c.text((5, h * 2 + 10 - 12), "LIVE coords on LIVE screenshot", fill="yellow")

combined = combined.resize((combined.width * 3, combined.height * 3), Image.NEAREST)
combined.save("gui_rewalk/tools/_bold_sidebyside.png")
print("Saved _bold_sidebyside.png")
