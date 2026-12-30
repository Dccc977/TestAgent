import copy
import json
from datetime import date
from types import SimpleNamespace

import pytest
from config import Settings
from manager.project_schedule import ScheduleRequest, ProjectSchedule, build_plan, day_of, ms
from manager.project_schedule_bot import accept, execute
from manager.review_threads import ReviewThreads


def request(**changes):
    return ScheduleRequest(view_url='https://project.feishu.cn/demo/storyView/view1',iteration_id=100,
        iteration_label='1221',start='2026-12-07',end='2026-12-21',review='2026-12-14',**changes)


def story(id=1,passed=False,ready=4,linked=False):
    owners=[{'key':'qa','name':'测试员'}]+([{'key':'lead','name':'示例成员'}] if linked else [])
    return {'id':id,'name':'慢SQL优化','description':'优化查询性能','iterations':[100],'updated':1,
        'roles':[{'role':'qa_lead','owners':['lead']}] if linked else [],'nodes':[
        {'id':'write','name':'测试用例编写','status':1,'owners':owners,'roles':['qa_lead'] if linked else []},
        {'id':'review','name':'测试用例评审','status':1,'owners':owners,'roles':[]},
        {'id':'qa','name':'QA测试','status':3 if passed else 1,'owners':[owners[0]],'roles':[]},
        {'id':'smoke','name':'冒烟测试','status':1,'end':ms(date(2026,12,ready),True) if ready else None}]}


def test_qa_interleaves_before_review_and_skips_passed():
    plan=build_plan(request(),[story(),story(2,passed=True)])
    row=plan['rows'][0]
    assert row['writing']==.2 and row['qa']==.5
    assert day_of(row['schedules']['qa']['start'])==date(2026,12,7)
    assert day_of(row['schedules']['review']['start'])==date(2026,12,14)
    assert row['schedules']['review']['points']==0
    assert plan['skipped']==[{'id':2,'name':'慢SQL优化','reason':'已过QA'}]


def test_scope_guard_unknown_readiness_and_linked_changes():
    bad=story();bad['iterations']=[200]
    with pytest.raises(ValueError,match='其他迭代'):build_plan(request(),[bad])
    plan=build_plan(request(remove_person='示例成员'),[story(ready=None,linked=True)])
    assert not plan['rows'][0]['ready_date']
    assert plan['rows'][0]['linked_removals']==[{'role':'qa_lead','person':'lead'}]
    fixed=build_plan(request(overrides={1:{'writing':.2,'qa':.5,'ready_date':'2026-12-09'}}),[story(ready=None)])
    assert day_of(fixed['rows'][0]['schedules']['qa']['start'])>=date(2026,12,9)


def test_capacity_counts_writing_and_qa_and_reports_overload():
    req=request(overrides={1:{'writing':5,'qa':10,'ready_date':'2026-12-07'}})
    plan=build_plan(req,[story()])
    assert any('超载' in w for w in plan['warnings'])
    assert plan['total']==15
    assert day_of(plan['rows'][0]['schedules']['qa']['end'])==date(2026,12,21)


def test_zero_estimates_remain_zero():
    s=story();s['nodes'][0]['points']=0;s['nodes'][2]['points']=0
    plan=build_plan(request(),[s])
    assert plan['total']==0
    assert plan['rows'][0]['writing']==plan['rows'][0]['qa']==0


def test_preview_owner_binding_and_no_replay_after_partial(tmp_path):
    calls=[]
    def bridge(payload,folder):
        calls.append(payload['action'])
        return {'stories':[story(linked=True)]} if payload['action']=='read' else {'status':'partial','verified':[]}
    service=ProjectSchedule(tmp_path,bridge)
    plan=service.preview(request(remove_person='示例成员'),'alice')
    assert 'snapshot' not in plan['rows'][0]
    with pytest.raises(ValueError,match='账号'):service.apply(plan['id'],'bob',True)
    with pytest.raises(ValueError,match='角色联动'):service.apply(plan['id'],'alice')
    assert service.apply(plan['id'],'alice',True)['state']=='partial'
    with pytest.raises(ValueError,match='重复写入'):service.apply(plan['id'],'alice',True)
    assert calls==['read','apply']


def test_missing_ready_blocks_apply_and_interruption_blocks_replay(tmp_path):
    def bridge(payload,folder):
        if payload['action']=='read':return {'stories':[story(ready=None)]}
        raise RuntimeError('interrupted')
    service=ProjectSchedule(tmp_path,bridge)
    plan=service.preview(request(),'alice')
    with pytest.raises(ValueError,match='提测日期'):service.apply(plan['id'],'alice')
    plan=service.preview(request(overrides={1:{'writing':.2,'qa':.5,'ready_date':'2026-12-10'}}),'alice')
    with pytest.raises(RuntimeError):service.apply(plan['id'],'alice')
    with pytest.raises(ValueError,match='中断'):service.apply(plan['id'],'alice')


def test_incomplete_bridge_receipt_is_not_success(tmp_path):
    service=ProjectSchedule(tmp_path,lambda payload,folder:{'stories':[story()]} if payload['action']=='read'
                            else {'status':'completed','verified':[]})
    plan=service.preview(request(),'alice')
    assert service.apply(plan['id'],'alice')['state']=='partial'


def test_bot_auth_dedup_and_does_not_pollute_review_scope(tmp_path):
    settings=Settings(FEISHU_APP_ID='cli_bot',PROJECT_SCHEDULE_BOT_OPEN_IDS=['ou_qa'],_env_file=None)
    store=ReviewThreads(tmp_path/'queue.db');catalog=SimpleNamespace(path=tmp_path/'catalog.json')
    payload=SimpleNamespace(header=SimpleNamespace(app_id='cli_bot'),event=SimpleNamespace(
        sender=SimpleNamespace(sender_type='user',sender_id=SimpleNamespace(open_id='ou_qa')),
        message=SimpleNamespace(chat_type='p2p',message_type='text',message_id='om_help',chat_id='oc_qa',content='{"text":"排期帮助"}')))
    assert accept(settings,catalog,store,payload)
    assert not accept(settings,catalog,store,payload)
    job=store.next_job('cli_bot')
    assert execute(json.loads(job['context'])).startswith('需求排期命令')
    with store.db() as db:assert db.execute('SELECT count(*) FROM review_messages').fetchone()[0]==0
    payload.event.message.message_id='om_evil';payload.event.sender.sender_id.open_id='ou_other'
    assert not accept(settings,catalog,store,payload)


def test_api_routes_use_existing_qa_auth(tmp_path):
    from manager.api import create_app
    from fastapi.testclient import TestClient
    settings=Settings(MANAGER_API_TOKEN='secret',MANAGER_DATABASE_URL='sqlite:///'+str(tmp_path/'api.db'),_env_file=None)
    app=create_app(settings)
    client=TestClient(app)
    assert client.post('/v1/project-schedule/preview',json=request().model_dump(mode='json')).status_code==401
    app.state.project_schedule.bridge=lambda payload,folder:{'stories':[story()]}
    response=client.post('/v1/project-schedule/preview',json=request().model_dump(mode='json'),headers={'Authorization':'Bearer secret'})
    assert response.status_code==200 and len(response.json()['rows'])==1
