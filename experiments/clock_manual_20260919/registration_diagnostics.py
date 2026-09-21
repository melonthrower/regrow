"""Read-only acceptance diagnostics. Report independent errors before publication."""
from collections import Counter
import json
import jsonschema

class Rejected(ValueError):
    def __init__(self, report):
        self.report=report
        super().__init__(json.dumps(report,ensure_ascii=False))


def collect(stage,q,p,records,binding=None):
    errors=[];unchecked=[]
    def add(code,path,obj,actual,expected,repair):
        errors.append(dict(code=code,path=path,object=obj,actual=actual,expected=expected,repair=repair))
    schema=q.get('response_schema')
    if schema:
        for e in jsonschema.Draft202012Validator(schema).iter_errors(p):
            add('schema','/'+ '/'.join(map(str,e.absolute_path)),stage,e.instance,e.message,'按该字段格式修订，不修改其他真实证据。')
        if errors:return {'errors':errors,'unchecked':['结构不合格，依赖这些字段的身份、归属和结果校验尚未执行。']}
    if stage in ('discovery','update'):
        ctx=q.get('discovery_context',{});rids=[]
        for i,r in enumerate(p.get('regions',[])):
            previous=r.get('previous_name');rid=None
            parent=r.get('parent_index')
            if parent is not None and (not isinstance(parent,int) or not 0<=parent<len(p['regions']) or parent==i):
                add('parent_region',f'/regions/{i}/parent_index',r['name'],parent,'其他已提交区块索引或null','只登记实际容器关系，不虚构父区块。')
            if stage=='discovery':
                if r.get('identity')=='same':rid=ctx.get('region_names',{}).get(previous)
                if r.get('identity')=='uncertain' or (r.get('identity')=='same')!=bool(previous):
                    add('region_identity',f'/regions/{i}/identity',r['name'],r.get('identity'),'same需有效候选；new需新对象证据','依据截图确认身份，证据不足时补观察。')
            elif r.get('_matched_id') in records:
                rid=r['_matched_id']
            elif previous:
                ids=[k for k,v in records.items() if v['name']==previous]
                if len(ids)==1:rid=ids[0]
            if previous and rid not in records:
                add('unknown_region',f'/regions/{i}/previous_name',r['name'],previous,list(ctx.get('region_names',{})) if stage=='discovery' else [v['name'] for v in records.values()],'复用本轮可对应的区块名称。')
            rids.append(rid)
        # Every submitted parent edge must form a forest, not just avoid self-parenting.
        reported=set()
        for start in range(len(rids)):
            chain=[];node=start
            while isinstance(node,int) and 0<=node<len(rids):
                if node in chain:
                    cycle=chain[chain.index(node):];key=frozenset(cycle)
                    if key not in reported:
                        reported.add(key)
                        add('parent_cycle',f'/regions/{node}/parent_index',p['regions'][node]['name'],[p['regions'][n]['name'] for n in cycle],'无循环的父子归属','依据实际容器关系修正父级；无父容器时使用null。')
                    break
                chain.append(node);node=p['regions'][node].get('parent_index')
        groups={};seen={};bound={}
        for i,c in enumerate(p.get('controls',[])):
            path=f'/controls/{i}';idx=c['region_index'];name=c.get('name') or c.get('text','');previous=c.get('previous_name')
            if not 0<=idx<len(rids):
                add('owner',path+'/region_index',name,idx,list(range(len(rids))),'归属到本轮实际区块。');continue
            rid=rids[idx];region=records.get(rid,{});controls=region.get('controls',{})
            obj=(region.get('name') or p['regions'][idx]['name'])+' → '+name
            key=(idx,name)
            if key in seen:add('duplicate_submission',path+'/name',obj,name,seen[key],'同一对象只提交一次；不同对象需可区分名称。')
            seen[key]=path
            group=c.get('list_group','')
            if group:
                key=(idx,group)
                if key in groups:add('list_representative',path+'/list_group',obj,group,groups[key],'同类数据只选一个代表，其余写excluded，不表示其他项已经执行。')
                groups[key]=path
            cid=None
            if stage=='discovery':
                identity=c.get('identity')
                if identity=='uncertain' or (identity=='same')!=bool(previous):add('control_identity',path+'/identity',obj,identity,'same需有效对应；new需新对象证据','核对身份，不把未知编辑能力当作身份不明。')
                if identity=='same':cid=ctx.get('control_names',{}).get(previous)
            elif c.get('_matched_id') in controls:
                cid=c['_matched_id']
            elif previous:
                ids=[k for k,v in controls.items() if v['name']==previous]
                if len(ids)==1:cid=ids[0]
            if previous and cid not in controls:
                add('unknown_candidate_control',path+'/previous_name',obj,previous,list(ctx.get('control_names',{})) if stage=='discovery' else [v['name'] for v in controls.values()],'只用本轮绑定名称；历史存在但未披露时补充候选核对，不能为绕过错误重复新建。')
            if cid:
                if cid in bound:add('duplicate_binding',path+'/previous_name',obj,previous,bound[cid],'同一旧对象只绑定一次。')
                bound[cid]=path
            conflicts=[k for k,v in controls.items() if v['name']==name and k!=cid]
            if conflicts:add('existing_control_conflict',path+'/name',obj,name,{'matching_records':conflicts},'核对旧对象后复用；已重复登记用merge_into保留历史；不同对象用可区分名称。')
    if stage=='task_proposal':
        region=records.get(q.get('source',{}).get('region'),{});controls=region.get('controls',{});covered=set()
        for i,op in enumerate(p.get('operations',[])):
            ids=[k for k,c in controls.items() if c['name']==op['control']]
            if op.get('task_type')=='scroll' and not op['control']:continue
            if len(ids)!=1:add('task_owner',f'/operations/{i}/control',op['name'],op['control'],{'matches':ids},'多条匹配先核对并修订重复记录；无匹配先发现登记，不猜控件名称。')
            else:covered.add(ids[0])
        if p.get('inventory')=='complete' and covered!=set(controls):
            add('inventory_coverage','/operations',region.get('name'),sorted(covered),[c['name'] for k,c in controls.items() if k not in covered],'修订重复记录后覆盖保留控件；未清点完整填写partial并说明缺口。')
    if stage=='update' and binding:
        rid=binding.get('working_region',binding.get('region_ref'));expected=records.get(rid,{}).get('name')
        wc=p.get('working_context',{})
        if wc.get('region_name')!=expected or not wc.get('preserve_record'):
            add('working_region','/working_context',expected,wc,{'region_name':expected,'preserve_record':True},'保留原工作任务区块；当前可见区块在regions里登记，两者可不同。')
        owner=records.get(binding.get('task_region',binding.get('region_ref')),{});task=owner.get('tasks',{}).get(binding.get('task_name'),{})
        source=records.get(binding.get('region_ref'),{})
        cid=binding.get('control_ref');entry=p.get('exploration_update',{}).get('entry_name')
        if cid in source.get('controls',{}) and entry!=source['controls'][cid]['name']:
            add('action_source','/exploration_update/entry_name',source.get('name'),entry,source['controls'][cid]['name'],'使用实际执行绑定的来源控件，不能改成动作后的控件。')
        for i,previous in enumerate(p.get('previous_regions',[])):
            matches=[k for k,v in records.items() if v['name']==previous['name']]
            if len(matches)!=1:add('previous_region',f'/previous_regions/{i}/name',previous['name'],previous['name'],[v['name'] for v in records.values()],'按已有区块名称报告可见性。')
        assessment=p.get('task_result') or {}
        for i,fact in enumerate(assessment.get('findings',[])):
            old=task.get('findings',{}).get(fact['name'])
            if old and (old['conditions']!=fact['conditions'] or old['domain']['type']!=fact['domain']['type']):
                add('parameter_fact_conflict',f'/task_result/findings/{i}',fact['name'],{'conditions':fact['conditions'],'type':fact['domain']['type']},{'conditions':old['conditions'],'type':old['domain']['type']},'不同条件的观察使用具体且不同的事实名称；不要覆盖或改写旧证据。')
    return {'errors':errors,'unchecked':unchecked}


def check(stage,q,p,records,binding=None):
    report=collect(stage,q,p,records,binding)
    if report['errors']:raise Rejected(report)
    return report
