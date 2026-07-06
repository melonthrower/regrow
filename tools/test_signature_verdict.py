"""Unit test: signature_verdict — double-threshold signature identity decider
(2026-07-06 用户: 按钮集+内容文字判身份, VLM 只兜中间带). Offline.

Usage:  python tools/test_signature_verdict.py
"""
import sys

sys.path.insert(0, ".")

from gui_rewalk.src.core.visual_traversal.visual_state import (  # noqa: E402
    signature_verdict)

fails = 0


def check(desc, cond):
    global fails
    print("PASS" if cond else "FAIL", desc)
    if not cond:
        fails += 1


# clearly different pages (Network content vs Bluetooth content) -> different
net = ["wired", "add wired connection", "vpn", "network proxy"]
bt = ["bluetooth turned off", "turn on to connect devices"]
check("different pages -> different",
      signature_verdict(net, bt) == "different")

# same page, subset viewport (mid-scroll shows fewer of the same) -> same
full = ["ipv4 method", "dns", "routes", "metered connection"]
subset = ["ipv4 method", "dns"]
check("subset viewport of same page -> same",
      signature_verdict(full, subset) == "same")

# sparse pages distinguished by CONTENT TEXT (the user's key point) -> different
bt_off = ["bluetooth turned off", "turn on to connect devices"]
tb_off = ["no thunderbolt support", "thunderbolt security could not be determined"]
check("sparse pages distinguished by content text -> different",
      signature_verdict(bt_off, tb_off) == "different")

# genuinely same page, tiny grounding jitter (one extra/missing name) -> same
a = ["screen lock", "blank screen delay", "automatic screen lock", "lock on suspend"]
b = ["screen lock", "blank screen delay", "automatic screen lock"]
check("same page with grounding jitter -> same", signature_verdict(a, b) == "same")

# ambiguous middle band -> defer to VLM
x = ["alpha", "beta", "gamma", "delta"]
y = ["alpha", "beta", "omega", "psi"]   # overlap 2/4 = 0.5 (between 0.3 and 0.7)
check("middle-band overlap -> ambiguous (VLM)", signature_verdict(x, y) == "ambiguous")

# too sparse to trust (1 term each) -> ambiguous (fall back to VLM)
check("too few terms -> ambiguous",
      signature_verdict(["only one"], ["single"]) == "ambiguous")

# chrome/generic names are normalized out and don't inflate overlap to false same
check("generic chrome doesn't create false same",
      signature_verdict(["back", "wired", "vpn", "network proxy"],
                        ["back", "bluetooth off", "turn on", "paired devices"])
      == "different")

# only shared chrome + 1 distinct term each -> too sparse -> ambiguous (correct)
check("1 discriminating term each -> ambiguous",
      signature_verdict(["back", "network"], ["back", "bluetooth"]) == "ambiguous")

print("=" * 40)
if fails:
    print(f"{fails} FAILED"); sys.exit(1)
print("ALL PASS")
