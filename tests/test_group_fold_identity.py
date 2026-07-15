"""§1+§7 group-folding identity — unit test (no VLM / no VM).

Reproduces the Default-Applications 4-node split and proves the fix:
  * WITHOUT folding a dropdown-expanded frame carries 5 extra option names, so its
    discriminating-button overlap with the collapsed page drops below threshold and
    register() forks a NEW node (the 4-node split the user saw).
  * WITH folding those 5 options collapse to one ``grp:`` token, overlap goes back
    over threshold, and the expanded frames RE-IDENTIFY the same node (1 node).
Also asserts different pages still stay separate and coverage keeps full names.

Run:  python tests/test_group_fold_identity.py     (env guiwalk, cwd = repo root)
"""
import io
import os
import sys
import tempfile

sys.path.insert(0, ".")
import numpy as np
from PIL import Image

from gui_rewalk.src.core.visual_traversal.visual_state import (
    VisualStateRegistry, signature_names, normalize_button_names)


class E:
    """Minimal VisualElement stand-in (identity only needs .name / .group)."""
    def __init__(self, name, group=""):
        self.name = name
        self.group = group


def noise_png(seed):
    """Distinct textured image so pHash differs between nodes → forces the
    BUTTON-SET identity path (a solid color hashes flat and would tight-merge)."""
    rng = np.random.RandomState(seed)
    arr = rng.randint(0, 256, (200, 300, 3), dtype=np.uint8)
    b = io.BytesIO()
    Image.fromarray(arr).save(b, "PNG")
    return b.getvalue()


SIDEBAR = ["Network", "Bluetooth", "Background", "Notifications", "Search",
           "Multitasking", "Applications", "Privacy", "Online Accounts", "Sharing",
           "Sound", "Power", "Displays", "Mouse & Touchpad", "Keyboard", "Printers",
           "Removable Media", "Color", "Region & Language", "Accessibility", "Users",
           "Default Applications"]
CURRENT = [("Google Chrome", ""), ("Thunderbird Mail", ""), ("Calendar", ""),
           ("Rhythmbox", ""), ("Videos", ""), ("Image Viewer", "")]
# a realistically LONG image-handler dropdown — raw option names would drag the
# expanded viewport's overlap with the collapsed page below 0.6 (→ split).
_PO = ["ImageMagick", "Firefox Web Browser", "GNU Image Manipulation Program",
       "Shotwell Viewer", "Eye of GNOME", "Krita", "Inkscape", "Darktable"]
PHOTOS_OPTS = [(n, "photos_app_item") for n in _PO]


def els(content):
    return [E(n) for n in SIDEBAR] + [E(n, g) for n, g in content]


reg = VisualStateRegistry()
_seed = [0]


def add(content, fold=True):
    """Register a node like the engine does (distinct pixels + set_buttons union)."""
    _seed[0] += 1
    b = noise_png(_seed[0])
    p = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name
    open(p, "wb").write(b)
    e = els(content)
    names = signature_names(e) if fold else [x.name for x in e]
    sid, is_new = reg.register(b, p, judge=None, button_names=names)
    # engine unions buttons on both new AND revisit (top-up)
    reg.set_buttons(sid, e)
    return sid, is_new


# ── 4 sidebar pages first: lets _common_buttons learn the 22-row sidebar and
#    clears the identify_by_buttons floor (>=4 nodes) — the realistic state by the
#    time Default Applications is reached in a settings traversal.
add([("Wi-Fi", ""), ("VPN", ""), ("Proxy", "")])
add([("Bluetooth On", ""), ("Paired Devices", "")])
add([("Output Volume", ""), ("Input Level", "")])
add([("Resolution", ""), ("Night Light", "")])

# Default Applications — collapsed, then 3 different dropdowns expanded.
main, _ = add(CURRENT)
photos, p_new = add(CURRENT + PHOTOS_OPTS)
video, v_new = add(CURRENT + [("VLC media player", "video_app_item"),
                              ("MPV", "video_app_item"), ("Totem", "video_app_item")])
mail, m_new = add(CURRENT + [("Evolution", "mail_app_item"),
                             ("Geary", "mail_app_item")])

print("=== FOLDED (fix on) ===")
print("main  :", main[:8])
print("photos:", photos[:8], "new?", p_new)
print("video :", video[:8], "new?", v_new)
print("mail  :", mail[:8], "new?", m_new)
merged = (photos == main and video == main and mail == main)
print("=> 4 dropdown states merged into ONE node:", merged)
cov_clicked, cov_total = reg.coverage(main)
kept = normalize_button_names(["ImageMagick", "VLC media player", "Evolution"])
cov_full = reg._coverage.get(main, frozenset())
print("coverage total buttons:", cov_total,
      "| option names kept in coverage:", kept <= cov_full)

# ── contrast: what the OLD un-folded signature would have done. Overlap of the
#    expanded viewport's DISCRIMINATING buttons vs the collapsed node.
common = reg._common_buttons()
main_disc = reg._buttons[main] - common
raw_photos = normalize_button_names(
    [x.name for x in els(CURRENT + PHOTOS_OPTS)]) - common
fold_photos = normalize_button_names(
    signature_names(els(CURRENT + PHOTOS_OPTS))) - common
ov_raw = len(raw_photos & main_disc) / max(1, len(raw_photos))
ov_fold = len(fold_photos & main_disc) / max(1, len(fold_photos))
print("\n=== overlap of expanded-viewport disc-buttons vs collapsed node ===")
print("  raw (old):   %.2f  (< 0.6 -> would SPLIT)" % ov_raw)
print("  folded(new): %.2f  (>= 0.6 -> MERGES)" % ov_fold)

# negative control: the 4 sidebar pages must all be distinct nodes
ids = set()
reg2 = VisualStateRegistry()
_seed[0] = 1000
for c in ([("Wi-Fi", ""), ("VPN", "")], [("Bluetooth On", "")],
          [("Output Volume", "")], [("Resolution", "")], CURRENT):
    _seed[0] += 1
    b = noise_png(_seed[0]); p = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name
    open(p, "wb").write(b); e = els(c)
    sid, _ = reg2.register(b, p, judge=None, button_names=signature_names(e))
    reg2.set_buttons(sid, e); ids.add(sid)
print("\ndifferent pages stay distinct:", len(ids), "== 5")

ok = merged and (kept <= cov_full) and ov_raw < 0.6 <= ov_fold and len(ids) == 5
print("\nRESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
