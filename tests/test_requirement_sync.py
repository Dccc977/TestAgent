import copy,json,os,uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config import Settings
from manager.api import create_app
from manager.store import TaskStore
import manager.requirement_sync as mod


def old_case(id=11,name='主流程',priority='L0'):
    return dict(id=id,case_name=name,precondition_name='前置数据',action_name='操作步骤',expected_name='验证结果',priority=priority)


class TmsClient:
    def __init__(self):self.cases=[old_case(),old_case(12,'旧分支','L1')];self.smoke=[11];self.mutations=[]
    def tree(self):
        return {'id':1,'type':'DIR','story_id':100,'name':'【人事】测试', 'children':[
            {'id':c['id'],'type':'CASE','name':c['case_name'],'case_level':c['priority'],'children':[
                {'type':'STEP','sub_type':t,'name':c[k]} for t,k in [('PREPARE','precondition_name'),('OPERATE','action_name'),('RESULT','expected_name')]]}
            for c in self.cases]}
    def request(self,method,path,body=None,params=None):
        if path=='/stories/search':return {'stories':[{'story_id':100,'story_name':'【人事】测试'}],'total_pages':1}
        if path=='/stories/tree':return self.tree()
        if path=='/plans/list':return [{'id':20,'type':'DEVELOP_SMOKE'}]
        if path=='/plans/20/cases':
            if method=='POST':self.smoke=list(body['case_ids']);self.mutations.append(('smoke',self.smoke))
            return {'case_list':[{'id':x} for x in self.smoke]}
        if path=='/users/me':return {'id':'owner','name':'tester'}
        if path=='/cases/remove':
            self.mutations.append(('delete',body['id']));self.cases=[c for c in self.cases if c['id']!=body['id']];return {}
        raise AssertionError(path)
    def close(self):pass


@pytest.fixture
def harness(tmp_path,monkeypatch):
    tms=TmsClient(); document={'text':'原始需求','assets':[]}; calls=[]
    def reader(*a):
        s={'title':'【人事】测试','text':document['text'],'assets':document['assets']}
        return {'sections':[s],'hash':mod.digest(s)}
    def generator(settings,old,new,existing,confirmed):
        calls.append(confirmed)
        c=copy.deepcopy(existing[0]); c['expected_name']='更新后的验证结果'
        return {'summary':'规则更新','cases':[c,{**old_case(None,'新增分支','L1')}], 'questions':['是否适用历史记录？']}
    def publish(n,requirement,directory,owner,c):
        previous=next((x for x in n.cases if x['case_name']==c.get('legacy_title',c['title'])),None)
        cid=previous['id'] if previous else max([x['id'] for x in n.cases]+[0])+1
        row={'id':cid,'case_name':c['title'],'precondition_name':c['prepare'],'action_name':c['operate'],'expected_name':c['result'],'priority':c['level']}
        n.cases=[x for x in n.cases if x['id']!=cid]+[row];n.mutations.append(('case',cid))
        return cid,previous is None
    monkeypatch.setattr(mod,'create_or_reuse_case',publish)
    service=mod.RequirementSync(Settings(_env_file=None),tmp_path/'sync.sqlite3',reader=reader,generator=generator,tms_factory=lambda:tms)
    body={'document_url':'https://test.feishu.cn/docx/doc','iteration_id':1,'confirmed_rules':None}
    def run(overrides=None):
        b={**body,**(overrides or {})};job=uuid.uuid4().hex
        with service.db() as db:db.execute('INSERT INTO sync_jobs(id,scope,status,body,result,target) VALUES(?,?,?,?,?,?)',(job,service.scope(b),'running',json.dumps(b),'{}',1))
        service.run(job,service.scope(b),b)
        return service.get(job)
    return SimpleNamespace(service=service,tms=tms,doc=document,calls=calls,run=run,body=body)


def test_baseline_then_change_updates_and_smoke_then_noop(harness):
    h=harness
    events=[]
    h.service.operator_audit=lambda *event: events.append(event)
    assert h.run()['status']=='completed' and not h.calls and not h.tms.mutations
    h.doc['text']='最新需求'
    changed=h.run({'operator':'feishu:ou_qa'})
    assert changed['status']=='completed' and changed['requirements'][0]['removed']==1
    assert {c['case_name'] for c in h.tms.cases}=={'主流程','新增分支'}
    assert h.tms.smoke==[11]
    assert [(actor,action,status) for actor,action,status,_ in events]==[
        ('feishu:ou_qa','tms.sync','started'),('feishu:ou_qa','tms.sync','completed')]
    assert events[-1][3]['story_id']==100 and events[-1][3]['removed']==1
    backup=next(h.service.path.parent.glob('requirement_sync/*/100.json'))
    assert json.loads(backup.read_text(encoding='utf-8'))['development_smoke_before']['case_list']==[{'id':11}]
    count=len(h.tms.mutations)
    unchanged=h.run()
    assert unchanged['requirements'][0]['status']=='unchanged'
    assert unchanged['questions']==changed['questions']
    assert len(h.calls)==1 and len(h.tms.mutations)==count


def test_confirmations_survive_missing_input(harness):
    h=harness;h.run({'confirmed_rules':'按操作人权限，与入职对象无关'})
    h.doc['text']='新文档'
    out=h.run()
    assert h.calls==['按操作人权限，与入职对象无关']
    assert out['confirmed_rules']==h.calls[0]


def test_asset_change_is_reported_without_model_or_writes(harness):
    h=harness;h.run();h.doc['assets']=[{'kind':'image','token':'changed'}]
    out=h.run()
    assert out['warnings'] and not h.calls and not h.tms.mutations


@pytest.mark.parametrize('kind',['foreign_id','title_collision','duplicate','no_main'])
def test_invalid_proposal_has_no_writes(harness,kind):
    h=harness;h.run();h.doc['text']='新文档'
    c=old_case()
    if kind=='foreign_id':c['id']=999
    if kind=='title_collision':c['case_name']='旧分支'
    if kind=='no_main':c['priority']='L1'
    cases=[c,c] if kind=='duplicate' else [c]
    h.service.generator=lambda *a:{'summary':'test','cases':cases,'questions':[]}
    out=h.run()
    assert out['status']=='failed' and not h.tms.mutations


def test_model_failure_never_advances_baseline(harness):
    h=harness;h.run();h.doc['text']='新文档'
    original=h.service.generator
    def failed(*a):raise RuntimeError('provider unavailable')
    h.service.generator=failed
    assert h.run()['status']=='failed' and not h.tms.mutations
    h.service.generator=original
    assert h.run()['requirements'][0]['status']=='updated'


def test_source_changes_during_generation_prevent_writes(harness):
    h=harness;h.run();h.doc['text']='版本2'
    original=h.service.generator
    def changing(*args):
        proposal=original(*args);h.doc['text']='版本3';return proposal
    h.service.generator=changing
    assert h.run()['status']=='failed' and not h.tms.mutations


def test_other_person_edits_tms_before_apply_is_preserved(harness):
    h=harness;h.run();h.doc['text']='版本2'
    original=h.service.generator
    def changing(*args):
        proposal=original(*args);h.tms.cases[0]['expected_name']='人工修改';return proposal
    h.service.generator=changing
    assert h.run()['status']=='failed' and not h.tms.mutations
    assert h.tms.cases[0]['expected_name']=='人工修改'


def test_concurrent_edit_during_smoke_write_is_not_reported_success(harness):
    h=harness;h.run();h.doc['text']='版本2'
    original=h.tms.request
    def request(method,path,**kw):
        out=original(method,path,**kw)
        if path=='/plans/20/cases' and method=='POST':
            h.tms.cases[0]['expected_name']='人工在写入期间修改'
        return out
    h.tms.request=request
    out=h.run()
    assert out['status']=='failed'
    # No delete may proceed on an unexpected snapshot.
    assert not any(m[0]=='delete' for m in h.tms.mutations)


def test_same_iteration_different_documents_cannot_run_concurrently(harness,monkeypatch):
    h=harness;monkeypatch.setattr(h.service.pool,'submit',lambda *a:None)
    first=h.service.start(h.body)
    assert h.service.start(h.body)['id']==first['id']
    with pytest.raises(ValueError,match='已有检查任务'):
        h.service.start({**h.body,'document_url':'https://test.feishu.cn/docx/other'})


def test_dead_process_job_is_recoverable(harness,monkeypatch):
    h=harness;monkeypatch.setattr(h.service.pool,'submit',lambda *a:None)
    job=h.service.start(h.body)
    monkeypatch.setattr(mod,'alive',lambda pid:False)
    recovered=mod.RequirementSync(h.service.settings,h.service.path)
    assert recovered.get(job['id'])['status']=='interrupted'


def test_deleted_text_is_ignored_and_never_downloaded(monkeypatch):
    blocks=[{'block_id':'root','children':['heading','body','img']},
        {'block_id':'heading','parent_id':'root','text':{'elements':[{'text_run':{'content':'【人事】测试'}}]}},
        {'block_id':'body','parent_id':'root','text':{'elements':[{'text_run':{'content':'旧规则','text_element_style':{'strikethrough':True}}},{'text_run':{'content':'新规则'}}]}},
        {'block_id':'img','parent_id':'root','image':{'token':'image'}}]
    monkeypatch.setattr(mod,'FeishuClient',lambda c:SimpleNamespace())
    monkeypatch.setattr(mod,'list_blocks',lambda *a:blocks)
    out=mod.read_document(Settings(_env_file=None),'https://test.feishu.cn/docx/doc')
    assert out['sections'][0]['text']=='【人事】测试\n新规则'
    assert out['sections'][0]['assets']==[{'kind':'image','token':'image','name':'图片'}]
    before=mod.digest(mod.effective(out['sections'][0]));blocks[2]['text']['elements'][0]['text_run']['content']='另一个已删除规则'
    after=mod.read_document(Settings(_env_file=None),'https://test.feishu.cn/docx/doc')
    assert mod.digest(mod.effective(after['sections'][0]))==before


def test_routes_require_auth_and_validate_target(tmp_path):
    settings=Settings(MANAGER_API_TOKEN='local-test',MANAGER_DATABASE_URL='sqlite:///'+str(tmp_path/'qa.db'),_env_file=None)
    app=create_app(settings,TaskStore(settings.MANAGER_DATABASE_URL));client=TestClient(app)
    assert client.get('/v1/requirement-sync/settings').status_code==401
    response=client.post('/v1/requirement-sync/jobs',headers={'Authorization':'Bearer local-test'},json={'document_url':'https://evil.test/docx/a','iteration_id':1})
    assert response.status_code==422
