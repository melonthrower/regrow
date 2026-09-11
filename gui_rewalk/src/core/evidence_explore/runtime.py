"""One model call per frame; optional knowledge is never an action prerequisite."""
import json
import time
import io
from PIL import Image
from pathlib import Path
from .protocol import PROMPT,SCHEMA
from .records import EvidenceStore,valid_box


class EvidenceRuntime:
    def __init__(self,*,driver,agent,output,goal,max_calls=16,max_actions=12,before_action=None,separate_receipts=False,verify_before_dispatch=False):
        self.driver=driver;self.agent=agent;self.store=EvidenceStore(output);self.goal=goal
        self.max_calls=max_calls;self.max_actions=max_actions;self.before_action=before_action
        self.verify_before_dispatch=verify_before_dispatch
        self.separate_receipts=separate_receipts
        self.calls=0;self.actions=0;self.registration_error=''

    def _receipt_only(self,raw,frame,folder):
        if not self.separate_receipts or self.store.pending is None:return None
        receipt=raw.get('receipt')
        if not isinstance(receipt,dict) or set(receipt)!={'outcome','intent','description'}:return None
        if receipt['outcome'] not in {'changed','unchanged','uncertain'} or receipt['intent'] not in {'met','not_met','uncertain'} or not isinstance(receipt['description'],str):return None
        if raw.get('surface_kind') not in {'page','dialog','popup','unknown'} or not valid_box(raw['surface_box']):return None
        derived={k:raw[k] for k in ['surface','surface_kind','surface_box','receipt']}
        kind='stop' if raw['action']['kind']=='stop' else 'observe'
        derived.update(controls=[],regions=[],claims=[],links=[],uncertain=['Inventory quarantined: '+self.registration_error],
            action=dict(kind=kind,point=[0,0],direction='',reason='Receipt-only recovery; invalid inventory grants no action'))
        obs,_=self.store.accept(derived,frame)
        self.store.write(f'frames/{obs["ref"]}/derivation.json',dict(source_reply=str(folder.relative_to(self.store.root)/'response.json'),
            receipt_modified=False,inventory_admitted=False,new_model_calls=0,reason=self.registration_error))
        return obs

    def run(self):
        previous_image=Path(self.store.frames[-1]['image']).read_bytes() if self.store.frames else None
        status='call_limit';error='';consecutive_errors=0
        try:
            while self.calls<self.max_calls:
                if (self.store.root/'STOP').exists():status='supervised_stop';break
                if not self.driver.scope_ok():status='foreground_lost';break
                frame=self.driver.observe();context=self.store.context()
                context['goal']=self.goal
                if self.registration_error:context['registration_correction']=self.registration_error
                context['image_order']='If two images: first is before/comparison, last is CURRENT. If one: it is CURRENT.'
                try:
                    width,height=Image.open(io.BytesIO(frame)).size
                    context['coordinate_system']=dict(image_width=width,image_height=height,instruction='输出0..1000归一化坐标：x=像素x/图宽*1000，y=像素y/图高*1000；不要把像素y直接当归一化y。')
                except Exception:pass
                context['budget']=dict(calls_remaining=self.max_calls-self.calls,actions_remaining=self.max_actions-self.actions,
                    instruction='预留调用确认最后动作；临时改动恢复后安全取消退出。')
                if self.actions>=self.max_actions:context['budget']['instruction']='动作预算已到，只核对pending并记录，不再提出新GUI动作。'
                prompt=json.dumps(context,ensure_ascii=False,separators=(',',':'))
                if len(prompt.encode())>24000:status='context_limit';break
                self.calls+=1;folder=self.store.root/'calls'/f'{self.calls:04d}';folder.mkdir(parents=True)
                before_image=(Path(self.store.frames[int(self.store.pending['before'][1:])-1]['image']).read_bytes()
                    if self.store.pending else previous_image)
                images=([before_image] if before_image is not None else [])+[frame]
                for i,image in enumerate(images):(folder/f'input_{i}.png').write_bytes(image)
                self.store.write(str(folder.relative_to(self.store.root)/'request.json'),dict(system=PROMPT,input=context,schema=SCHEMA))
                print('CALL',self.calls,flush=True)
                raw=self.agent._call(role='evidence_explore',system_prompt=PROMPT,user_prompt=prompt,screenshots=images,response_schema=SCHEMA)
                self.store.write(str(folder.relative_to(self.store.root)/'response.json'),raw)
                try:
                    obs,action=self.store.accept(raw,frame)
                except ValueError as exc:
                    if 'semantic context' not in str(exc):raise
                    self.registration_error=str(exc)
                    self.store.write(f'calls/{self.calls:04d}/validation_error.json',dict(error=self.registration_error))
                    recovered=self._receipt_only(raw,frame,folder)
                    if recovered is not None:
                        previous_image=frame
                        if raw['action']['kind']=='stop':status='stopped_by_model';break
                        # A rejected inventory never supplies a new action. The next
                        # observation sees pending=null and the registration error.
                        continue
                    consecutive_errors+=1
                    if consecutive_errors>=2:status='local_correction_limit';break
                    continue
                self.registration_error=''
                previous_image=frame
                if action is None:
                    consecutive_errors+=1
                    if consecutive_errors>=2:status='local_correction_limit';break
                    continue
                consecutive_errors=0
                if action['kind']=='stop':status='stopped_by_model';break
                if self.actions>=self.max_actions:status='action_limit';break
                if action['kind']=='observe':continue
                if self.calls>=self.max_calls:status='reserve_receipt_budget';break
                planned=self.store.plan(action)
                if self.before_action and not self.before_action(planned,obs):status='supervised_stop';break
                if not self.driver.scope_ok():status='foreground_lost_before_dispatch';break
                if self.verify_before_dispatch:
                    from .reidentify import same_view
                    if not same_view(frame,self.driver.observe(),obs['surface_box']):status='changed_before_dispatch';break
                try:
                    delivery=self.driver.execute(action)
                    if delivery and delivery.get('action_error'):raise RuntimeError('controller reported delivery error')
                except Exception as exc:
                    self.store.delivery_failed(planned['ref'],type(exc).__name__);status='delivery_unknown';break
                self.actions+=1;self.store.delivered(planned['ref'])
                print('DELIVERED',planned['ref'],action['kind'],flush=True)
        except Exception as exc:
            status='error';error=type(exc).__name__
        finally:
            self.store.flush()
            result=dict(status=status,error=error,model_calls=self.calls,delivered_actions=self.actions,
                pending=None if not self.store.pending else self.store.pending['ref'],
                note_gaps=sum(len(f['note_errors'])+len(f['uncertain']) for f in self.store.frames),
                observation_errors=sum(bool(f['receipt_error'] or f['action_error']) for f in self.store.frames),
                scope='bounded exploration; not whole-app completion or verified canonical graph')
            self.store.write('status.json',result)
        return result
