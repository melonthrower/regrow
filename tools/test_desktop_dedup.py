"""Validate COMMON-BUTTON DEDUP on the REAL desktop GNOME-Settings graph.

Every Settings panel shares the same left SIDEBAR (Network / Bluetooth / Sound /
… / Users). Without dedup, every node contains every other node's buttons (the
sidebar) so button-set identity is hopelessly ambiguous. With dedup, the sidebar
is detected as shared chrome and removed, leaving each PANEL to identify its page.

Grounds N real Settings page screenshots, registers them, and checks:
  1. the shared sidebar is detected as common,
  2. each page re-identifies as ITSELF via its panel (not confused by the sidebar),
  3. a panel-only crop (sidebar removed) still identifies its page.

Usage:  python tools/test_desktop_dedup.py <dir_of_page_pngs>
"""
import glob
import io
import os
import sys
import tempfile

sys.path.insert(0, ".")
from PIL import Image  # noqa: E402

from gui_rewalk.env.gui_gen_agent import GUIGenAgent  # noqa: E402
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception  # noqa: E402
from gui_rewalk.src.core.visual_traversal.visual_state import (  # noqa: E402
    VisualStateRegistry, normalize_button_names)

PAGES_DIR = sys.argv[1]

agent = GUIGenAgent(model="Qwen", model_version="qwen3.7-plus", use_ark=False,
                    max_tokens=2500, temperature=0.1)
perc = VisualPerception(None, agent=agent, use_ocr=False, ocr_languages=["en"])
perc.use_vlm_grounding = True


def ground(b: bytes):
    return [e.name for e in perc.detect_and_name(b)]


reg = VisualStateRegistry()
pages = {}  # state_id -> (file_tag, names, bytes)
for f in sorted(glob.glob(os.path.join(PAGES_DIR, "*.png"))):
    tag = os.path.splitext(os.path.basename(f))[0][:8]
    b = open(f, "rb").read()
    names = ground(b)
    tf = tempfile.mktemp(suffix=".png")
    open(tf, "wb").write(b)
    sid, _ = reg.register(b, tf)
    reg.set_buttons(sid, names)
    pages[sid] = (tag, names, b)
    print("registered %s (%s): %2d buttons" %
          (sid[:8], tag, len(normalize_button_names(names))))

common = reg.common_buttons()
print("\n=== 检出公共按钮 (共享侧栏) %d 个 ===" % len(common))
print(sorted(common))

print("\n=== 每页用自己的全部按钮 identify (应认回自己, 不被侧栏带偏) ===")
ok = 0
for sid, (tag, names, _b) in pages.items():
    m = reg.identify_by_buttons(names)
    disc = sorted(normalize_button_names(names) - common)
    verdict = "OK" if m == sid else ("MISS->%s" % (m[:8] if m else "None"))
    print("  %s 面板=%s  -> %s" % (sid[:8], disc[:6], verdict))
    ok += (m == sid)
print("自识别: %d/%d" % (ok, len(pages)))

# panel-only crop of the first page (sidebar removed): should still identify it
first_sid, (ftag, _n, fbytes) = next(iter(pages.items()))
im = Image.open(io.BytesIO(fbytes))
w, h = im.size
panel = im.crop((int(w * 0.22), 0, w, h))  # drop the left ~22% sidebar
buf = io.BytesIO()
panel.save(buf, format="PNG")
pnames = ground(buf.getvalue())
pm = reg.identify_by_buttons(pnames)
print("\n=== 面板裁剪(去掉侧栏)identify -> %s  期望 %s %s ===" %
      (pm[:8] if pm else None, first_sid[:8],
       "OK" if pm == first_sid else "MISS"))
