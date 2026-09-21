"""Read-only disclosure of task-linked attempts; never infer semantic success."""


def describe(task, records):
    attempts = list(dict.fromkeys(task.get('attempts', [])))
    outcome = task.get('result_evidence')
    if task.get('status') == 'done':
        return [outcome or '任务已登记完成，未提供结果说明']
    if not attempts:
        return ['当前图中尚未执行此任务的动作']
    lines = []
    for ref in attempts:
        matches = [(r, r['actions'][ref]) for r in records.values() if ref in r.get('actions', {})]
        if len(matches) != 1:
            lines.append('已关联一次尝试，但动作记录缺失或不唯一，不能确认执行情况')
            continue
        region, action = matches[0]
        target = region.get('controls', {}).get(action.get('control'), {}).get('name', region.get('name', ''))
        delivery = '已执行' if action.get('delivery') == 'executed_receipt_zero' else '执行情况未确认'
        result = action.get('result', {}).get('description') or '尚无已登记的观察结果'
        if action.get('text_delivered') is False:result='文字尚未发送；'+result
        lines.append(f"{delivery} {action.get('operation') or '动作类型未登记'}「{target}」；观察：{result}")
    if outcome:
        lines.append('任务判断：' + outcome)
    return lines
