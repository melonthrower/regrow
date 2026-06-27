"""Priority-1 offline test: danger net narrowed + display/shallow no longer dropped.

No emulator, no VLM. Exercises the pure helpers in visual_filter that decide
which rows reach the ExplorerAgent. Validates:
  1. The narrowed _DANGER_NAMES net no longer wipes Reset/Delete/Erase/Remove/
     Uninstall/Format rows (they used to be force-dropped before any VLM look),
     while truly-irreversible-on-tap verbs (shutdown/reboot/factory reset/sign
     out) are STILL forced dangerous.
  2. is_enqueueable keeps navigation/shallow/display and excludes only dangerous.
  3. candidate_priority orders nav < unknown < shallow < display (explore-order
     hint, not a keep/drop signal).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.visual_traversal import visual_filter as vf


def main():
    # 1a. rows that USED to be force-dropped by the danger net must now survive
    #     (the VLM/explorer will judge them; tapping only opens a sub-page).
    recovered = [
        ("Reset options", "navigation"),
        ("Erase all data", "navigation"),   # 'erase' alone no longer danger
        ("Reset network settings", "navigation"),  # 'reset' alone no longer danger
        ("Delete account", "navigation"),
        ("Remove account", "navigation"),
        ("Uninstall", "navigation"),
        ("Format SD card", "navigation"),
        ("重置选项", "navigation"),
        ("删除账号", "navigation"),
        ("移除", "shallow"),
        ("卸载", "navigation"),
    ]
    for name, cat in recovered:
        eff = vf.effective_category(cat, name)
        assert eff != vf.DANGEROUS_CATEGORY, \
            f"{name!r} wrongly forced dangerous (eff={eff})"
        assert vf.is_enqueueable(cat, name), f"{name!r} should be enqueueable"
    print(f"[1a] {len(recovered)} reset/delete/remove/uninstall/format rows "
          f"recovered (no longer force-dropped)")

    # 1b. truly-irreversible-on-tap verbs are STILL forced dangerous regardless
    #     of the VLM category.
    still_danger = [
        ("Shut down", "navigation"),
        ("Power off", "shallow"),
        ("Reboot", "navigation"),
        ("Restart", "navigation"),
        ("Sign out", "navigation"),
        ("Log out", "navigation"),
        ("Factory reset", "navigation"),
        ("关机", "navigation"),
        ("注销", "navigation"),
        ("恢复出厂", "navigation"),
    ]
    for name, cat in still_danger:
        assert vf.effective_category(cat, name) == vf.DANGEROUS_CATEGORY, \
            f"{name!r} must stay dangerous"
        assert not vf.is_enqueueable(cat, name), f"{name!r} must NOT be enqueueable"
    print(f"[1b] {len(still_danger)} truly-irreversible verbs still dangerous")

    # 2. display/shallow are KEPT (enqueueable) — the dominant silent drop is gone.
    for cat in ("display", "shallow", "navigation", ""):
        assert vf.is_enqueueable(cat, "Some Row"), f"category {cat!r} should be kept"
    assert not vf.is_enqueueable("dangerous", "Some Row")
    print("[2] display/shallow/navigation/unknown all kept; only dangerous dropped")

    # 3. explore-order priority hint
    # NOTE: an EMPTY/unknown category resolves to 'navigation' (explore rather
    # than miss), so its priority equals nav's; shallow/display sort strictly
    # after. That is the intended explore-order: never bury an unknown row.
    p_nav = vf.candidate_priority("navigation", "X")
    p_unk = vf.candidate_priority("", "X")
    p_sh = vf.candidate_priority("shallow", "X")
    p_dis = vf.candidate_priority("display", "X")
    assert p_nav == p_unk < p_sh < p_dis, (p_nav, p_unk, p_sh, p_dis)
    print(f"[3] priority order nav({p_nav}) == unknown({p_unk}) < "
          f"shallow({p_sh}) < display({p_dis})")

    print("ALL PASS — danger net narrowed to irreversible-on-tap; display/shallow "
          "rows now reach the ExplorerAgent as low-priority candidates.")


if __name__ == "__main__":
    main()
