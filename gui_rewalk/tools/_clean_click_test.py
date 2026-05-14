"""Clean click test: reset Bold state, then click at a11y center."""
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
    return r

def screenshot_crop(name, x1=290, y1=95, x2=520, y2=150):
    r = requests.get(f"{VM}/screenshot", timeout=10)
    img = Image.open(BytesIO(r.content))
    crop = img.crop((x1, y1, x2, y2))
    crop = crop.resize((crop.width * 5, crop.height * 5), Image.NEAREST)
    crop.save(f"gui_rewalk/tools/_ct_{name}.png")
    return img

# Step 1: Click cell A1 to select it
vm_exec("pyautogui.click(x=113, y=190)")
time.sleep(0.5)

# Step 2: Get a11y to find Bold's current state
r1 = requests.get(f"{VM}/accessibility", timeout=30)
xml = r1.json()["AT"]
elems = filter_nodes_for_app(xml, "LibreOffice Calc")

bold = None
for e in elems:
    if getattr(e, "name", "") == "Bold" and getattr(e, "tag", "") == "toggle-button":
        bold = e
        break

if bold:
    sx = getattr(bold, "screen_x", 0)
    sy = getattr(bold, "screen_y", 0)
    w = getattr(bold, "width", 0)
    h = getattr(bold, "height", 0)
    cx = sx + w // 2
    cy = sy + h // 2
    print(f"Bold: ({sx},{sy}) {w}x{h}, center=({cx},{cy})")

    # Step 3: Screenshot before
    print("\nBEFORE (Bold should be OFF):")
    img1 = screenshot_crop("1_before")

    # Step 4: Click at a11y center
    print(f"Clicking at a11y center ({cx}, {cy})...")
    vm_exec(f"pyautogui.click(x={cx}, y={cy})")
    time.sleep(0.8)

    print("AFTER clicking a11y center:")
    img2 = screenshot_crop("2_after_a11y")

    # Step 5: Reset by clicking A1 again
    vm_exec("pyautogui.click(x=113, y=190)")
    time.sleep(0.3)

    # Step 6: Also draw where the click landed on the full screenshot
    draw = ImageDraw.Draw(img1)
    # Big green crosshair at click point
    draw.line([(cx - 15, cy), (cx + 15, cy)], fill="lime", width=3)
    draw.line([(cx, cy - 15), (cx, cy + 15)], fill="lime", width=3)
    draw.ellipse([cx - 6, cy - 6, cx + 6, cy + 6], fill="lime")
    draw.text((cx + 10, cy - 5), f"CLICK ({cx},{cy})", fill="lime")
    # Red box for a11y bounds
    draw.rectangle([sx, sy, sx + w, sy + h], outline="red", width=2)
    # Crop toolbar area with crosshair
    crop = img1.crop((290, 55, 520, 200))
    crop = crop.resize((crop.width * 3, crop.height * 3), Image.NEAREST)
    crop.save("gui_rewalk/tools/_ct_click_location.png")
    print("Saved click location visualization")
