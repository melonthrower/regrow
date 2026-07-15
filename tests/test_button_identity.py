"""Validate BUTTON-SET CONTAINMENT identity: a mid-scroll viewport (different
top-frame pHash, but its grounded buttons are a subset of the page's full set)
re-identifies the full-page node.

Usage:
  python tests/test_button_identity.py <full_composite.png> <top_frame.png>
"""
import io
import sys
import tempfile

sys.path.insert(0, ".")
from PIL import Image  # noqa: E402

from gui_rewalk.env.gui_gen_agent import GUIGenAgent  # noqa: E402
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception  # noqa: E402
from gui_rewalk.src.core.visual_traversal.visual_state import (  # noqa: E402
    VisualStateRegistry, normalize_button_names)

if "pytest" in sys.modules and len(sys.argv) != 3:
    import pytest
    pytest.skip("manual image fixture script", allow_module_level=True)

if len(sys.argv) != 3:
    raise SystemExit(
        "Usage: python tests/test_button_identity.py <composite.png> <topframe.png>"
    )

COMPOSITE, TOPFRAME = sys.argv[1], sys.argv[2]

agent = GUIGenAgent(model="Qwen", model_version="qwen3.7-plus", use_ark=False,
                    max_tokens=2500, temperature=0.1)
perc = VisualPerception(None, agent=agent, use_ocr=False, ocr_languages=["en"])
perc.use_vlm_grounding = True


def ground_names(b: bytes):
    return [e.name for e in perc.detect_and_name(b)]


# 1. FULL page (the stitched composite) -> the node's full button universe
full_names = ground_names(open(COMPOSITE, "rb").read())
print("FULL page buttons (%d): %s" % (len(full_names),
                                      sorted(normalize_button_names(full_names))))

# 2. Register the HOME node from its TOP frame; store its full button set.
reg = VisualStateRegistry()
top_bytes = open(TOPFRAME, "rb").read()
tf = tempfile.mktemp(suffix=".png")
open(tf, "wb").write(top_bytes)
home_id, _ = reg.register(top_bytes, tf)
reg.set_buttons(home_id, full_names)
print("HOME node id: %s  (full set size %d)" % (home_id[:10], len(reg._buttons[home_id])))

# 3. A MID-PAGE viewport: crop a device-sized slice from the middle of the page.
im = Image.open(COMPOSITE)
w, h = im.size
y0 = 1800
mid = im.crop((0, y0, w, min(h, y0 + 1920)))
buf = io.BytesIO()
mid.save(buf, format="PNG")
mid_bytes = buf.getvalue()
mf = tempfile.mktemp(suffix=".png")
mid.save(mf)
mid_names = ground_names(mid_bytes)
print("MID viewport buttons (%d): %s" % (len(mid_names),
                                         sorted(normalize_button_names(mid_names))))

# 4a. pHash alone CANNOT match a mid viewport to the top-frame node.
ph_match = reg.identify(mid_bytes, mf)
print("[pHash]  identify(mid) -> %s  (expect None)" % ph_match)

# 4b. Button-set containment DOES.
btn_match = reg.identify_by_buttons(mid_names)
print("[button] identify_by_buttons(mid) -> %s  (expect %s)"
      % (btn_match[:10] if btn_match else None, home_id[:10]))

# 4c. register() routes through the same containment layer.
mid_id, mid_new = reg.register(mid_bytes, mf, button_names=mid_names)
print("[register] (mid, buttons) -> %s  is_new=%s  (expect %s False)"
      % (mid_id[:10], mid_new, home_id[:10]))

ok = (ph_match is None and btn_match == home_id and mid_id == home_id and not mid_new)
print("\nRESULT: %s" % ("PASS — mid viewport re-identified as HOME via buttons"
                        if ok else "FAIL"))
