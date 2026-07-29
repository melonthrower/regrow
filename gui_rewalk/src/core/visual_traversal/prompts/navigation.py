"""Navigation and safety prompt catalog for visual traversal."""

import json

from ..action_space import action_prompt_lines, is_android


APP_FOCUS_PROMPT = (
    "Judge whether the current foreground interactive interface is still owned "
    "by the target application: {app}.\n"
    "Return on_app=true when the target application owns the current interactive "
    "surface. An ordinary page, detail view, dialog, or menu inside the target "
    "application remains on-app even if its visual style resembles a common or "
    "system application.\n"
    "Return on_app=false only when visible evidence shows that the target "
    "application is gone, crashed, or interaction has been taken over by the "
    "system or a different application. If ownership cannot be established, use "
    "kind=unknown.\n"
    "Kinds: on_app, target_missing, crash_dialog, external_app, system_overlay, "
    "unknown.\n"
    "Output JSON only: {{\"on_app\":true|false,\"kind\":\"on_app|target_missing|"
    "crash_dialog|external_app|system_overlay|unknown\",\"reason\":\"one concise "
    "sentence\"}}"
)


def build_app_focus_prompt(app: str, context=None) -> str:
    """Build a focus judgment with optional source-action continuity."""
    prompt = APP_FOCUS_PROMPT.format(app=app)
    if not context:
        return prompt
    source = str(context.get("source_interface") or "(unknown)")
    control = str(context.get("activated_control") or "(unknown)")
    purpose = str(context.get("control_purpose") or "(unknown)")
    expected_effect = str(
        context.get("expected_immediate_effect") or "(unknown)")
    return "\n".join([
        "Image 1 is a confirmed screen of the target application immediately "
        "before an action. Image 2 is the fresh screen immediately after it.",
        f"Source interface: {source}.",
        f"Activated control: {control}. Purpose: {purpose}.",
        f"Expected immediate effect: {expected_effect}.",
        "Use the transition continuity as evidence. If image 2 is a plausible "
        "direct destination or surface opened by that control and has no explicit "
        "different-owner evidence, treat it as part of the target application. "
        "Visual resemblance to another familiar application is not ownership "
        "evidence by itself.",
        prompt,
    ])

INTERRUPTION_DISMISS_PROMPT = (
    "判断当前前景界面是否是临时打断层，以及候选是否会直接关闭该层并返回被打断的"
    "界面。\n"
    "只有同时确认这两点时才允许 click。会继续当前流程、接受其后果、进入其他功能，"
    "或者本身不是可操作控件的候选，都不是关闭动作。\n"
    "画面上探测到的可点元素(编号 + 名字 + 用途 + 预期即时效果):\n{candidates}\n\n"
    "一次只判断并关闭当前最前层。若不存在临时打断层、没有能直接关闭它的候选，"
    "或者因果结果不确定，返回 done。\n"
    "只输出 JSON:{{\"action\": \"click\" 或 \"done\", "
    "\"surface_is_temporary\": true 或 false, "
    "\"target_is_close_control\": true 或 false, "
    "\"button_id\": <要点的元素编号, action=click 时必填>, \"reason\": \"一句话\"}}。\n"
    "action=click 只有在 surface_is_temporary=true 且 target_is_close_control=true 时有效；"
    "不确定时两个字段都填 false 并返回 done。"
)

STATEFUL_RISK_PROMPT = (
    "You are the independent safety gate for a GUI exploration agent. The screenshot "
    "shows the full current application page. The upstream perception model proposed "
    "clicking this reversible state control:\n{element}\n\n"
    "Do not trust the upstream risk label and do not decide from the control's name alone. "
    "Judge its causal consequences together with the page, nearby title, and current "
    "execution environment. DENY if changing it can disrupt any transport/control channel "
    "used by the automation, terminate or suspend the session/application/device, mutate "
    "or destroy user data, cross an authentication/permission/security boundary, commit an "
    "irreversible external effect, or if the consequence is uncertain. ALLOW only when the "
    "visible evidence establishes that it is a local reversible feature gate whose change "
    "can be observed and inverted without affecting those boundaries. Fail closed. Output "
    "JSON only: "
    "{\"allow\":true/false,\"risk\":\"none|connectivity|destructive|authentication|"
    "permission|unknown\",\"reason\":\"one concise sentence\"}"
)

def build_return_path_prompt(source_name, target_name, transition, candidates,
                             *, platform: str = "desktop") -> str:
    """Ask for one native platform action that may return image 2 to image 1."""
    mobile = is_android(platform)
    action_space = action_prompt_lines(platform)
    return "\n".join([
        "Image 1 is the previous application page. Image 2 is the current page.",
        "The agent just navigated from image 1 to image 2 and must verify a safe return path.",
        f"Previous page: {source_name or '(unknown)'}. Current page: {target_name or '(unknown)' }.",
        f"Action that opened image 2: {transition!r}.",
        "Choose exactly one atomic action from the current platform's native action space, NO_ACTION, or DEFER.",
        *action_space,
        "Use the screenshot as primary evidence. Explicit on-screen exit instructions such as swipe/drag/key gestures take precedence over generic Back conventions.",
        "NO_ACTION means the transition just observed was itself already a return/dismiss action, so an immediate inverse probe would be redundant.",
        "DEFER when returning could lose form/input/transient state, cause an irreversible effect, or the correct return is uncertain.",
        "Choose only an action that directly reverses the observed entry transition, dismisses the current frontmost interface, or performs the platform's native return behavior.",
        "Do not choose an action that opens another feature or moves forward merely because it changes the interface.",
        "Any control-targeted action must identify one supplied choice_id.",
        f"Allowed controls: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        'Output JSON only: {"decision":"EXECUTE|NO_ACTION|DEFER","action":{"action_type":"native platform action","parameters":{}},"choice_id":"c0 or empty","reason":"one concise sentence"}',
    ])


__all__ = [
    "APP_FOCUS_PROMPT",
    "build_app_focus_prompt",
    "INTERRUPTION_DISMISS_PROMPT",
    "STATEFUL_RISK_PROMPT",
    "build_return_path_prompt",
]
