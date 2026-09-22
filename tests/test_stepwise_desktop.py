import json
import pytest

@pytest.fixture(autouse=True)
def module_path(monkeypatch):
 monkeypatch.syspath_prepend(str(ROOT))

from tests.test_recovery_discovery import mod,ROOT


def action(kind,**kw):
 return dict(target='control',action=kind,x=12,y=24,text=None,end_x=None,end_y=None,reason='test',**{})|kw


def test_desktop_commands_are_not_adb_and_back_is_escape():
 m=mod('desktop_transport')
 assert "press('esc')" in m.commands(action('back'))[0]
 code=m.commands(action('input_text',text="a'b"))
 assert len(code)==3 and "hotkey('ctrl','a')" in code[1]
 compile(code[2],'<input>','exec')
 assert 'scroll(' in m.commands(action('scroll',end_x=12,end_y=4))[0]


def test_desktop_receipt_checks_process_exit():
 m=mod('desktop_transport')
 assert m.receipt({'returncode':1,'output':'','error':'failed'}).returncode==1
 assert m.receipt({'status':'success','output':''}).returncode!=0


def test_desktop_call_platform_context():
 m=mod('desktop_transport')
 q={'system_prompt':'shared','user_prompt':json.dumps({'平台':'Android触屏，不支持hover'}),'fixed_parts':[]}
 r=m.prepare_request(ROOT,q)
 assert json.loads(r['user_prompt'])['平台']=='OSWorld Linux桌面'
 assert 'Esc' in r['system_prompt']
 assert q['system_prompt']=='shared'


def test_existing_executor_dispatches_desktop_without_adb(tmp_path):
 m=mod('action_commands');d=mod('desktop_transport')
 class Fake:
  platform='desktop'
  account={'gui_started':0,'max_gui_commands':6}
  sent=[]
  def save(self):pass
  def send_command(self,code):
   self.sent.append(code);return d.receipt({'returncode':0,'output':'','error':''})
 t=Fake();r=m.execute(t,action('click'),tmp_path/'execution')
 assert t.sent==['pyautogui.click(12,24)']
 assert t.account['gui_started']==1 and r['exit_code']==0
 assert r['executed_steps'][0]['action']=='click'


def test_screenshot_retries_bad_image_without_actions(tmp_path,monkeypatch):
 from io import BytesIO
 from PIL import Image
 from types import SimpleNamespace
 m=mod('desktop_transport');buf=BytesIO();Image.new('RGB',(8,8)).save(buf,format='PNG')
 replies=iter([b'',b'\x89PNGbroken',buf.getvalue()]);calls=[]
 def get(*a,**k):
  calls.append(a);return SimpleNamespace(content=next(replies),status_code=200,raise_for_status=lambda:None)
 monkeypatch.setattr(m.requests,'get',get);monkeypatch.setattr(m.time,'sleep',lambda _:None)
 t=m.DesktopRun.__new__(m.DesktopRun);t.endpoint='http://test'
 t.screenshot(tmp_path/'frame.png')
 assert len(calls)==3 and (tmp_path/'frame.png').read_bytes()==buf.getvalue()
 assert len(json.loads((tmp_path/'frame.png.capture.json').read_text())['failures'])==2


def test_screenshot_stops_after_three_invalid_responses(tmp_path,monkeypatch):
 from types import SimpleNamespace
 m=mod('desktop_transport');calls=[]
 def get(*a,**k):
  calls.append(a);return SimpleNamespace(content=b'bad',status_code=200,raise_for_status=lambda:None)
 monkeypatch.setattr(m.requests,'get',get);monkeypatch.setattr(m.time,'sleep',lambda _:None)
 t=m.DesktopRun.__new__(m.DesktopRun);t.endpoint='http://test'
 with pytest.raises(ValueError):t.screenshot(tmp_path/'frame.png')
 assert len(calls)==3 and not (tmp_path/'frame.png').exists()


@pytest.mark.parametrize('exhausted',[False,True])
def test_screenshot_transport_failure_retries_reads_only(tmp_path,monkeypatch,exhausted):
 from io import BytesIO
 from PIL import Image
 from types import SimpleNamespace
 m=mod('desktop_transport');buf=BytesIO();Image.new('RGB',(8,8)).save(buf,format='PNG');calls=[]
 def get(*a,**k):
  calls.append(a)
  if exhausted or len(calls)==1:raise m.requests.exceptions.ChunkedEncodingError('incomplete image')
  return SimpleNamespace(content=buf.getvalue(),raise_for_status=lambda:None)
 monkeypatch.setattr(m.requests,'get',get);monkeypatch.setattr(m.time,'sleep',lambda _:None)
 monkeypatch.setattr(m.requests,'post',lambda *a,**k:pytest.fail('capture must not send actions'))
 t=m.DesktopRun.__new__(m.DesktopRun);t.endpoint='http://test'
 if exhausted:
  with pytest.raises(m.requests.exceptions.ChunkedEncodingError):t.screenshot(tmp_path/'frame.png')
  assert len(calls)==3
 else:
  t.screenshot(tmp_path/'frame.png');assert len(calls)==2
  assert (tmp_path/'frame.png').read_bytes()==buf.getvalue()
 assert json.loads((tmp_path/'frame.png.capture.json').read_text())['failures'][0]['error_type']=='ChunkedEncodingError'
