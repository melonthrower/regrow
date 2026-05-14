"""Click test using correct VM API format (pyautogui via /execute)."""
import requests, json, time
from PIL import Image
from io import BytesIO

VM = "http://192.168.190.128:5000"

def screenshot(name):
    r = requests.get(f"{VM}/screenshot", timeout=10)
    img = Image.open(BytesIO(r.content))
    # Full image
    img.save(f"gui_rewalk/tools/_click_{name}_full.png")
    # Crop formatting toolbar
    crop = img.crop((300, 90, 600, 150))
    crop = crop.resize((crop.width * 4, crop.height * 4), Image.NEAREST)
    crop.save(f"gui_rewalk/tools/_click_{name}.png")
    print(f"  Saved {name}")

def vm_exec(pyautogui_cmd):
    """Execute pyautogui command on VM."""
    prefix = "import pyautogui; import time; pyautogui.FAILSAFE = False; {command}"
    full_cmd = prefix.format(command=pyautogui_cmd)
    payload = json.dumps({"command": ["python3", "-c", full_cmd], "shell": False})
    r = requests.post(f"{VM}/execute", headers={"Content-Type": "application/json"},
                      data=payload, timeout=30)
    print(f"  exec '{pyautogui_cmd[:60]}': {r.status_code}")
    return r

def click(x, y):
    vm_exec(f"pyautogui.click(x={x}, y={y})")
    time.sleep(0.8)

# First click neutral area to reset any selection state
click(500, 400)
time.sleep(0.5)

# --- Test 1: Click at Bold's a11y center (428, 122) ---
print("\n=== Test 1: Click Bold at a11y center (428, 122) ===")
screenshot("1_before")
click(428, 122)
screenshot("1_after")

# Reset
click(500, 400)
time.sleep(0.5)

# --- Test 2: Click Bold at visually adjusted position (428, 137) ---
print("\n=== Test 2: Click Bold at adjusted (428, 137) - 15px lower ===")
screenshot("2_before")
click(428, 137)
screenshot("2_after")

# Reset
click(500, 400)
time.sleep(0.5)

# --- Test 3: Click Function Wizard at a11y center (267, 160) ---
print("\n=== Test 3: Click Function Wizard at a11y center (267, 160) ===")
screenshot("3_before")
click(267, 160)
screenshot("3_after")
