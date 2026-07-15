"""Unit test: ClickEffectVerifier — semantic ACTION-EFFECT judge (2026-07 用户重构).

The VLM judges before+action+after -> did clicking `elem` TAKE EFFECT, and if so
is it consistent? Verdicts:
  no_effect                 -> effect="no": dead click (clicked IPv4 tab but dialog
                               stayed on Identity; clicked something, nothing changed)
  transitioned_consistent   -> effect="yes" + consistent: took effect, right result
  blocked                   -> effect="yes" + explicit same-feature environment block
  transitioned_inconsistent -> effect="yes" + not consistent: took effect, mis-click
  uncertain                 -> no agent / VLM error / unparseable

NO registry-id short-circuit — the verifier ALWAYS judges (that shortcut previously
architected the verifier out of the exact dead-click case). Offline, mock VLM.

Usage:  python tests/test_click_effect_verifier.py
"""
import io
import sys

sys.path.insert(0, ".")
from PIL import Image  # noqa: E402

from gui_rewalk.src.core.visual_traversal.visual_agents import (  # noqa: E402
    ClickEffectVerifier)

fails = 0


def check(desc, cond):
    global fails
    print("PASS" if cond else "FAIL", desc)
    if not cond:
        fails += 1


class FakeAgent:
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0

    def predict_mm(self, prompt, images):
        self.calls += 1
        return (self.resp, None)


def _png(color):
    b = io.BytesIO(); Image.new("RGB", (8, 8), color).save(b, format="PNG")
    return b.getvalue()


B = _png((10, 20, 30)); A = _png((200, 100, 50))

# 1. DEAD CLICK: clicked IPv4 but nothing changed -> effect=no -> no_effect (ANOMALY)
ag = FakeAgent('{"effect":"no","consistent":null,"note":"点了IPv4但还停在Identity标签"}')
v = ClickEffectVerifier(ag)
r = v.verify(B, "IPv4", A)
check("dead click (effect=no) -> no_effect", r["verdict"] == "no_effect")
check("verifier WAS consulted (no id short-circuit)", ag.calls == 1)

# 2. took effect + consistent -> transitioned_consistent
ag = FakeAgent('{"effect":"yes","consistent":true,"note":"进入Network面板"}')
r = ClickEffectVerifier(ag).verify(B, "Network", A)
check("effect=yes + consistent -> transitioned_consistent",
      r["verdict"] == "transitioned_consistent")

# 3. took effect + NOT consistent -> transitioned_inconsistent (mis-click)
ag = FakeAgent('{"effect":"yes","consistent":false,"note":"点Network却是Bluetooth"}')
r = ClickEffectVerifier(ag).verify(B, "Network", A)
check("effect=yes + inconsistent -> transitioned_inconsistent",
      r["verdict"] == "transitioned_inconsistent")

# 4. action reached the same feature but an explicit environment state blocked it.
ag = FakeAgent(
    '{"effect":"yes","consistent":false,"blocked":true,'
    '"note":"same Bluetooth page says airplane mode prevents enabling"}')
r = ClickEffectVerifier(ag).verify(B, "Enable Bluetooth", A)
check("explicit same-feature environment gate -> blocked",
      r["verdict"] == "blocked")

# 5. unparseable / missing effect -> uncertain (fail-closed)
r = ClickEffectVerifier(FakeAgent("not json")).verify(B, "X", A)
check("unparseable -> uncertain", r["verdict"] == "uncertain")

# 6. no agent -> uncertain
r = ClickEffectVerifier(None).verify(B, "X", A)
check("no agent -> uncertain", r["verdict"] == "uncertain")

# 7. agent raises -> uncertain
class Boom:
    def predict_mm(self, p, i): raise RuntimeError("boom")
r = ClickEffectVerifier(Boom()).verify(B, "X", A)
check("agent error -> uncertain", r["verdict"] == "uncertain")

print("=" * 40)
if fails:
    print(f"{fails} FAILED"); sys.exit(1)
print("ALL PASS")
