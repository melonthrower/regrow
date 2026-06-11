"""Compose atomic settings features into complex executable scenarios.

Input : capability_records_dedup.json (32 unique features)
Output: composed_scenarios.json  — list of scenario dicts, ready to be turned
        into Scenario objects for the local ScenarioExecutor.

Strategy (single-page first):
  1. Group features by the settings page they live on (shared entry_state).
  2. Drop combos whose options are incomplete, and the known NAV combos
     (Output/Input Device jump to a sub-page).
  3. For each page:
       - single-feature scenarios: one per feature, with a concrete target value
       - multi-feature scenarios: 2-3 features on the same page combined
  4. For each scenario, pick a concrete target value per feature
     (toggle -> 'on'/'off'; one_of_n -> a non-first option; multi_dimension ->
      one value per sub-dimension).
  5. Ask the VLM (Qwen) for a bilingual OSWorld-style high-level instruction.
  6. Emit a scenario dict with per-feature steps (low_level_instruction,
     target_page, element_id, current/candidate values).

The executor is a11y-driven (LLM picks elements from the live a11y tree by the
step instruction), so we don't need coordinates — clear step text + target
value + target page is enough.

Run:
  export PYTHONPATH='.;OSWorld'
  export DASHSCOPE_API_KEY='...'
  python.exe tools/compose_instructions.py
"""
import json
import os

DEDUP = "result_setting_qwen_0603_noopfix/capability_records_dedup.json"
OUT = "result_setting_qwen_0603_noopfix/composed_scenarios.json"

# combos that actually navigate to a sub-page rather than set a value here
NAV_FEATURES = {"Output Device", "Input Device"}

INSTR_PROMPT = """You write task instructions for a GUI agent in the EXACT tone
of real benchmarks (OSWorld). The agent will operate a Linux Settings app.

You are given a set of concrete settings changes the user wants, all on ONE
settings page. Write ONE high-level instruction that asks for ALL of them
together, in both English and Chinese.

TONE RULES (strict):
- A real user states a CONCRETE desired outcome, then a soft request. They do
  NOT ask "which option" or "how do I set" or "where is the setting".
- First-person situation/motivation is good ("我经常...", "I keep...").
- ALWAYS include the concrete target value for each change.
- The EN and ZH express the same scenario+values in each language's natural
  phrasing, not a word-for-word translation.

Desired changes (page: {page}):
{changes}

Return ONLY JSON:
{{"en": "...", "zh": "..."}}"""


CROSS_PAGE_PROMPT = """You write task instructions for a GUI agent in the EXACT
tone of real benchmarks (OSWorld). The agent operates a Linux Settings app.

You are given a set of concrete settings changes the user wants, spread across
SEVERAL different settings pages. Write ONE high-level instruction that asks for
ALL of them together as a single coherent real-life scenario, in both English
and Chinese.

TONE RULES (strict):
- A real user states CONCRETE desired outcomes, then a soft request. They do NOT
  ask "which option", "how do I set", or "where is the setting".
- Tie the changes together with a believable first-person motivation that spans
  the pages (e.g. setting up a new laptop, making it comfortable for night work,
  preparing for a presentation).
- ALWAYS include the concrete target value for each change.
- Do NOT mention page names or navigation ("go to the Sound page"); a real user
  describes WHAT they want, not the UI path.
- The EN and ZH express the same scenario+values in each language's natural
  phrasing, not a word-for-word translation.

Desired changes (each line is on a different page):
{changes}

Return ONLY JSON:
{{"en": "...", "zh": "..."}}"""


def pick_target(feat):
    """Choose a concrete target value for a feature.

    Returns (target_value_str, per_step_list) where per_step_list is one
    (label, value) pair per control to actuate."""
    shape = feat["shape"]
    if shape == "toggle":
        return "on", [(feat["feature"], "on")]
    if shape == "one_of_n":
        params = feat.get("params") or []
        # pick a non-first option when possible (more likely to require a change)
        val = params[-1] if len(params) > 1 else (params[0] if params else "")
        return val, [(feat["feature"], val)]
    if shape == "multi_dimension":
        steps = []
        for sg in feat.get("sub_groups", []):
            p = sg.get("params") or []
            v = p[-1] if len(p) > 1 else (p[0] if p else "")
            steps.append((sg.get("dimension", feat["feature"]), v))
        return "; ".join(f"{d}={v}" for d, v in steps), steps
    return "", [(feat["feature"], "")]


def feature_page(feat):
    """Stable page id = first entry_state; page text = first description."""
    es = feat.get("entry_states") or [""]
    return es[0], (feat.get("page_descriptions") or [""])[0]


def page_short_name(page_desc):
    """Extract a short page name from a long description.
    'The Multitasking settings page allows ...' -> 'Multitasking'."""
    import re
    m = re.match(r"\s*(?:The|A|An|This)\s+(.+?)\s+settings?\s+(?:page|panel)",
                 page_desc or "", re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Keyword fallback for descriptions that don't name their page directly
    # (e.g. "This state allows...", "A configuration page for input devices...").
    low = (page_desc or "").lower()
    KEYWORDS = [
        ("removable media", "Removable Media"),
        ("media insertion", "Removable Media"),
        ("default actions", "Removable Media"),
        ("privacy", "Privacy"),
        ("file history", "File History"),
        ("file manage", "Privacy"),
        ("input devices", "Mouse & Touchpad"),
        ("mouse", "Mouse & Touchpad"),
        ("touchpad", "Mouse & Touchpad"),
        ("input device", "Mouse & Touchpad"),
    ]
    for kw, name in KEYWORDS:
        if kw in low:
            return name
    # fallback: first 2-3 words
    words = (page_desc or "").split()
    return " ".join(words[:2]) if words else "settings"


def usable(feat):
    if feat.get("feature") in NAV_FEATURES:
        return False
    if feat.get("params_incomplete"):
        return False
    return True


def parse_json(resp):
    txt = resp.strip()
    if "```" in txt:
        txt = txt.split("```")[1]
        if txt.startswith("json"):
            txt = txt[4:]
        txt = txt.strip()
    return json.loads(txt)


def low_level(label, value):
    if value in ("on", "off"):
        return f"Turn {value} the '{label}' setting."
    return f"Set '{label}' to '{value}'."


def nav_instruction(page_name, label, value):
    """A step that must first navigate to another settings page, then act.
    The executor is a11y-driven, so the page intent must be explicit.
    page_name is the SHORT page name (e.g. 'Sound', 'Multitasking')."""
    act = (f"turn {value} the '{label}' setting" if value in ("on", "off")
           else f"set '{label}' to '{value}'")
    return f"Open the '{page_name}' settings page, then {act}."


def build_steps(features_with_targets, page_state, page_desc):
    """Flatten chosen features into ScenarioStep dicts."""
    steps = []
    n = 1
    for feat, (_tgt, pairs) in features_with_targets:
        # element_id valid in this page_state, if known
        mids_by_state = feat.get("member_ids_by_state") or {}
        eid = ""
        ids_here = mids_by_state.get(page_state) or feat.get("member_ids") or []
        if ids_here:
            eid = ids_here[0]
        for (label, value) in pairs:
            steps.append({
                "step_number": n,
                "low_level_instruction": low_level(label, value),
                "action_type": "CLICK",
                "target_page": page_desc,
                "graph_node_id": page_state,
                "element_id": eid,
                "element_name": label,
                "control_label": label,
                "current_value": "",
                "candidate_values": feat.get("params") or [],
                "function_scope": "node-local",
            })
            n += 1
    return steps


def build_cross_page_steps(page_groups):
    """Build steps across multiple pages. page_groups is an ordered list of
    (page_state, page_desc, [(feat, (tgt, pairs)), ...]). The FIRST control on
    each page carries an explicit navigation instruction so the a11y-driven
    executor knows to switch pages."""
    steps = []
    n = 1
    for (page_state, page_desc, fwt) in page_groups:
        page_name = page_short_name(page_desc)
        first_on_page = True
        for feat, (_tgt, pairs) in fwt:
            mids_by_state = feat.get("member_ids_by_state") or {}
            ids_here = mids_by_state.get(page_state) or feat.get("member_ids") or []
            eid = ids_here[0] if ids_here else ""
            for (label, value) in pairs:
                instr = (nav_instruction(page_name, label, value) if first_on_page
                         else low_level(label, value))
                steps.append({
                    "step_number": n,
                    "low_level_instruction": instr,
                    "action_type": "CLICK",
                    "target_page": page_desc,
                    "graph_node_id": page_state,
                    "element_id": eid,
                    "element_name": label,
                    "control_label": label,
                    "current_value": "",
                    "candidate_values": feat.get("params") or [],
                    "function_scope": "cross-page" if first_on_page else "node-local",
                })
                n += 1
                first_on_page = False
    return steps


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--target_count", type=int, default=0,
                    help="total scenarios to emit (0 = single+combo only, the "
                         "original behavior). If >current, fill with cross-page "
                         "scenarios.")
    ap.add_argument("--pages_per_combo", type=int, default=4,
                    help="settings pages chained per cross-page scenario")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    feats = [f for f in json.load(open(DEDUP, encoding="utf-8")) if usable(f)]

    # group by page (first entry_state)
    pages = {}
    for f in feats:
        ps, pd = feature_page(f)
        pages.setdefault(ps, {"desc": pd, "feats": []})["feats"].append(f)

    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    agent = GUIGenAgent(model="Qwen", model_version="qwen3.7-plus",
                        observation_type="screenshot", action_space="gen_data",
                        max_tokens=1500, use_ark=False)

    scenarios = []
    sid = 1

    def make_scenario(page_state, page_desc, chosen, structure):
        nonlocal sid
        fwt = [(f, pick_target(f)) for f in chosen]
        changes = "\n".join(
            f"  - {f['feature']}: {tgt}" for f, (tgt, _) in fwt)
        try:
            resp, *_ = agent.predict_mm(
                INSTR_PROMPT.format(page=page_desc, changes=changes), [])
            instr = parse_json(resp)
        except Exception as e:
            instr = {"en": f"Configure: {changes}", "zh": f"配置: {changes}",
                     "_error": str(e)}
        steps = build_steps(fwt, page_state, page_desc)
        sc = {
            "scenario_id": f"SETTING-{sid:03d}",
            "task_structure": structure,
            "instruction_en": instr.get("en", ""),
            "instruction_zh": instr.get("zh", ""),
            "page_state": page_state,
            "page_description": page_desc,
            "features": [f["feature"] for f in chosen],
            "targets": {f["feature"]: tgt for f, (tgt, _) in fwt},
            "steps": steps,
            "covers_pages": [page_desc],
            "apps_involved": ["setting"],
        }
        scenarios.append(sc)
        sid += 1

    for page_state, info in pages.items():
        pf = info["feats"]
        pd = info["desc"]
        # single-feature scenarios
        for f in pf:
            make_scenario(page_state, pd, [f], "sequential")
        # multi-feature combo (up to 3) when the page has >=2 features
        if len(pf) >= 2:
            combo = pf[:3]
            make_scenario(page_state, pd, combo, "sequential")

    def make_cross_page_scenario(page_groups):
        """page_groups: ordered list of (page_state, page_desc, [feat,...])."""
        nonlocal sid
        groups_fwt = [
            (ps, pd, [(f, pick_target(f)) for f in chosen])
            for (ps, pd, chosen) in page_groups
        ]
        changes = "\n".join(
            f"  - [{page_short_name(pd)}] {f['feature']}: {tgt}"
            for (_ps, pd, fwt) in groups_fwt for f, (tgt, _) in fwt)
        try:
            resp, *_ = agent.predict_mm(
                CROSS_PAGE_PROMPT.format(changes=changes), [])
            instr = parse_json(resp)
        except Exception as e:
            instr = {"en": f"Configure: {changes}", "zh": f"配置: {changes}",
                     "_error": str(e)}
        steps = build_cross_page_steps(groups_fwt)
        all_feats = [f for (_ps, _pd, fwt) in groups_fwt for f, _ in fwt]
        sc = {
            "scenario_id": f"SETTING-{sid:03d}",
            "task_structure": "cross_page",
            "instruction_en": instr.get("en", ""),
            "instruction_zh": instr.get("zh", ""),
            "page_state": "",
            "page_description": " + ".join(
                page_short_name(pd) for (_ps, pd, _) in groups_fwt),
            "features": [f["feature"] for f in all_feats],
            "targets": {f["feature"]: tgt
                        for (_ps, _pd, fwt) in groups_fwt for f, (tgt, _) in fwt},
            "steps": steps,
            "covers_pages": [page_short_name(pd) for (_ps, pd, _) in groups_fwt],
            "apps_involved": ["setting"],
        }
        scenarios.append(sc)
        sid += 1

    # ── cross-page generation to reach --target_count ──
    if args.target_count and len(scenarios) < args.target_count:
        # Merge page state-variants by SHORT NAME so the same logical page isn't
        # picked twice in one combo. Keep the state with the most features.
        by_name = {}
        for ps, info in pages.items():
            if not info["feats"]:
                continue
            nm = page_short_name(info["desc"])
            cur = by_name.get(nm)
            if cur is None or len(info["feats"]) > len(cur[2]):
                by_name[nm] = (ps, info["desc"], info["feats"])
        merged = list(by_name.values())
        # dense pages first so combos accumulate steps quickly
        merged.sort(key=lambda t: -len(t[2]))

        def combo_steps(combo):
            return sum(
                len(pick_target(f)[1]) for (_ps, _pd, fs) in combo for f in fs)

        import itertools
        ppc = max(2, args.pages_per_combo)
        # Enumerate distinct page-combinations, preferring combos whose total
        # step count lands in the 10-20 range. Try sizes around ppc for variety.
        candidates = []
        for size in (ppc, ppc + 1, ppc - 1, ppc + 2):
            if size < 2 or size > len(merged):
                continue
            for combo in itertools.combinations(merged, size):
                # take ALL features of each page
                full = [(ps, pd, list(fs)) for (ps, pd, fs) in combo]
                ns = combo_steps(full)
                candidates.append((full, ns))
        # rank: in-range [10,20] first, then by closeness to 15; stable order
        def rank(item):
            ns = item[1]
            in_range = 0 if 10 <= ns <= 20 else 1
            return (in_range, abs(ns - 15))
        candidates.sort(key=rank)
        for full, ns in candidates:
            if len(scenarios) >= args.target_count:
                break
            make_cross_page_scenario(full)

    json.dump(scenarios, open(args.out, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"composed {len(scenarios)} scenarios across {len(pages)} pages")
    print(f"wrote {args.out}")
    # quick preview
    for sc in scenarios[:6]:
        print(f"\n[{sc['scenario_id']}] {sc['task_structure']} "
              f"feats={sc['features']}")
        print(f"   EN: {sc['instruction_en']}")
        print(f"   ZH: {sc['instruction_zh']}")
        print(f"   steps: {[s['low_level_instruction'] for s in sc['steps']]}")


if __name__ == "__main__":
    main()
