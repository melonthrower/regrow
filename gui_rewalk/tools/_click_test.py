"""Click test: click at a11y center of 'Bold' button, take before/after screenshots."""
import requests, time
from PIL import Image
from io import BytesIO

VM = "http://192.168.190.128:5000"

def screenshot(name):
    r = requests.get(f"{VM}/screenshot", timeout=10)
    img = Image.open(BytesIO(r.content))
    # Crop formatting toolbar area for clarity
    crop = img.crop((300, 90, 600, 145))
    crop = crop.resize((crop.width * 4, crop.height * 4), Image.NEAREST)
    crop.save(f"gui_rewalk/tools/_click_{name}.png")
    print(f"Saved _click_{name}.png")

def click(x, y):
    """Click at absolute screen coordinates."""
    payload = {"action_type": "click", "coordinate": [x, y], "start_coordinate": [x, y]}
    r = requests.post(f"{VM}/execute", json=payload, timeout=10)
    print(f"Click ({x},{y}): {r.status_code}")
    time.sleep(0.5)

# Bold button a11y: (412, 105) 33x35, center = (428, 122)
print("=== Test: Click at Bold button's a11y center (428, 122) ===")
screenshot("before_bold")
click(428, 122)
screenshot("after_bold")

# Wait, then click somewhere neutral to deselect
time.sleep(0.5)
click(500, 400)  # click on empty spreadsheet area
time.sleep(0.5)

# Now try clicking at visually adjusted position (428, 137) - ~15px lower
print("\n=== Test: Click at Bold adjusted position (428, 137) ===")
screenshot("before_bold_adj")
click(428, 137)
screenshot("after_bold_adj")
