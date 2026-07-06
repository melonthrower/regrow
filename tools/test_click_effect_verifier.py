"""Unit test: ClickEffectVerifier — the DEBUG agent's semantic click check
(spec C, 2026-07-06 grill Q5/Q6).

Catches the geometric-guard blind spot: clicked the box labeled 'Network' but
landed on the Bluetooth page (adjacent sidebar rows, both inside the sidebar
region -> the out-of-region guard can't see it). Takes BEFORE + clicked element +
AFTER; returns one of:
  no_change                 -> click had no effect (still same page; dead click)
  transitioned_consistent   -> new page consistent with clicking that element
  transitioned_inconsistent -> landed on a DIFFERENT page (mis-click)
  uncertain                 -> could not judge (fail-open)

The no_change sub-check is DELEGATED to PageIdentityJudge (reuse same-page
competency, spec: don't duplicate / don't replace it). Offline, mock VLM.

Usage:  python tools/test_click_effect_verifier.py
"""
import sys

sys.path.insert(0, ".")

from gui_rewalk.src.core.visual_traversal.visual_agents import (  # noqa: E402
    ClickEffectVerifier)

fails = 0


def check(desc, cond):
    global fails
    print("PASS" if cond else "FAIL", desc)
    if not cond:
        fails += 1


class FakeAgent:
    """Stubs predict_mm -> returns a preset response string."""
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0

    def predict_mm(self, prompt, images):
        self.calls += 1
        return (self.resp, None)


import io  # noqa: E402
from PIL import Image  # noqa: E402


def _png(color):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


B = _png((10, 20, 30)); A = _png((200, 100, 50))

# 1. no_change: same_page_fn says before==after -> delegated verdict, NO VLM call
ag = FakeAgent('{"consistent": true}')
v = ClickEffectVerifier(ag, same_page_fn=lambda b, a: True)
r = v.verify(B, "Network", A)
check("same page -> no_change", r["verdict"] == "no_change")
check("no_change short-circuits before VLM (0 calls)", ag.calls == 0)

# 2. transitioned + VLM says consistent -> transitioned_consistent
ag = FakeAgent('{"consistent": true, "note": "opened Network panel"}')
v = ClickEffectVerifier(ag, same_page_fn=lambda b, a: False)
r = v.verify(B, "Network", A)
check("page changed + consistent -> transitioned_consistent",
      r["verdict"] == "transitioned_consistent")
check("VLM was consulted once", ag.calls == 1)

# 3. transitioned + VLM says NOT consistent -> transitioned_inconsistent (the mis-click)
ag = FakeAgent('{"consistent": false, "note": "clicked Network but shows Bluetooth"}')
v = ClickEffectVerifier(ag, same_page_fn=lambda b, a: False)
r = v.verify(B, "Network", A)
check("page changed + inconsistent -> transitioned_inconsistent",
      r["verdict"] == "transitioned_inconsistent")

# 4. VLM garbage / parse failure -> uncertain (fail-open, never crashes traversal)
ag = FakeAgent("not json at all")
v = ClickEffectVerifier(ag, same_page_fn=lambda b, a: False)
r = v.verify(B, "Network", A)
check("unparseable VLM -> uncertain", r["verdict"] == "uncertain")

# 5. agent is None -> uncertain, no crash
v = ClickEffectVerifier(None, same_page_fn=lambda b, a: False)
r = v.verify(B, "Network", A)
check("no agent -> uncertain", r["verdict"] == "uncertain")

# 6. agent raises -> uncertain (fail-open)
class BoomAgent:
    def predict_mm(self, p, i):
        raise RuntimeError("boom")
v = ClickEffectVerifier(BoomAgent(), same_page_fn=lambda b, a: False)
r = v.verify(B, "Network", A)
check("agent error -> uncertain", r["verdict"] == "uncertain")

# 7. no same_page_fn provided -> still works, goes straight to VLM
ag = FakeAgent('{"consistent": true}')
v = ClickEffectVerifier(ag)
r = v.verify(B, "Network", A)
check("no same_page_fn -> consults VLM", r["verdict"] == "transitioned_consistent")

print("=" * 40)
if fails:
    print(f"{fails} FAILED"); sys.exit(1)
print("ALL PASS")
