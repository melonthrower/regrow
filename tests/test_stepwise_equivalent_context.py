from copy import deepcopy
from types import SimpleNamespace
from tests.test_recovery_discovery import mod


def test_correction_discloses_effective_equivalent_status(monkeypatch):
    m=mod('repair_stages')
    representative={'control':'c','status':'done','handling':'explore','reason':'代表性验证','result_evidence':'已选择 Silent','action':'click'}
    alias={'control':'c','status':'pending','handling':'equivalent','equivalent_to':'选择代表项','reason':'同类入口','action':'click'}
    records={'r':{'name':'声音','description':'列表','controls':{'c':{'name':'声音项'}},'tasks':{'选择代表项':representative,'另一个名称':alias}}}
    before=deepcopy(records)
    original=m.helper
    monkeypatch.setattr(m,'related',lambda *a:deepcopy(records))
    monkeypatch.setattr(m,'helper',lambda name:SimpleNamespace(load=lambda *a:(None,records,{})) if name=='discovery_step' else original(name))
    result=m.context(None,{'stage':'action','request':{'source':{'region':'r'}}})
    task=result['区块'][0]['任务'][1]
    assert task['状态']=='done'
    assert task['覆盖任务']=='选择代表项'
    assert task['处理方式']=='equivalent'
    assert task['尝试事实']==['已选择 Silent']
    assert records==before
