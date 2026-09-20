"""Render the stepwise framework's choice request from an existing graph; no API/GUI."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

from stepwise_flow import assemble_region_choice


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('graph', type=Path)
    parser.add_argument('observation')
    parser.add_argument('region')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    raw = args.graph.read_bytes()
    request = assemble_region_choice(root, json.loads(raw), args.observation, args.region)
    args.output.mkdir(parents=True, exist_ok=False)
    request['source']['graph'] = str(args.graph.resolve())
    request['source']['graph_sha256'] = hashlib.sha256(raw).hexdigest()
    for filename, value in [('request.json',request),('progress.json',request['progress'])]:
        (args.output / filename).write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
    (args.output / 'dynamic.prompt').write_text(request['dynamic_prompt']+'\n')
    (args.output / 'system.prompt').write_text(request['system_prompt']+'\n')
    (args.output / 'user.prompt').write_text(request['user_prompt']+'\n')
    (args.output / 'response.schema.json').write_text(json.dumps(request['response_schema'], ensure_ascii=False, indent=2)+'\n')
    for part in request['fixed_parts']:
        dest = args.output / 'fixed' / part['path']
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(part['text'])
    # This experiment's snapshot directory is directly inside its run directory.
    image = args.graph.resolve().parent.parent / request['image_refs'][0]
    shutil.copy2(image, args.output / 'attached-frame.png')
    (args.output / 'source-graph.json').write_bytes(raw)
    shutil.copy2(root / 'stepwise_flow.py', args.output / 'stepwise_flow.snapshot.py')
    shutil.copy2(Path(__file__), args.output / 'render_region_context.snapshot.py')
    report = '\n'.join([
        '# 框架生成的区块选择请求',
        '', '这是保存图的离线请求组装，没有发送模型请求，也没有执行GUI动作。',
        '固定内容按 fixed/ 中各文件顺序拼接为 system.prompt；图字段经 assemble_region_choice 生成 dynamic.prompt，直接作为 user.prompt，不附编号表。输出schema仅包含目标描述、动作及结果预期等字段，不要求编号。',
        '[固定指令](system.prompt) · [动态历史](dynamic.prompt) · [完整用户输入](user.prompt) · [进度](progress.json) · [实际附图](attached-frame.png)',
        '', '进度分母为本次观察里属于当前区块的已登记控件；不等于所有操作或完整功能清单。未提供动作列表时无记录数为null。completion始终not_assessed，本次未实现区块完成判定。',
        '模型结果原文保留来源；本次图中的背景输入阻断仍未验证。稳定ID只在后台候选和机器来源中保存，不发送给模型。',
        '', '生成命令：', '```sh',
        f'python3 experiments/clock_manual_20260919/render_region_context.py {args.graph} {args.observation} {args.region} {args.output}',
        '```', '重新运行时必须使用新的输出目录，原输出不覆盖。',
    ])
    (args.output / 'REPORT.md').write_text(report+'\n')
    print(request['dynamic_prompt'])
    print(json.dumps(request['progress'], ensure_ascii=False))


if __name__ == '__main__':
    main()
