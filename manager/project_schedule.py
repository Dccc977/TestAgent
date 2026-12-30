"""Feishu test scheduling: immutable previews, live checks, and explicit writes."""
import json
import re
import shutil
import subprocess
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator
from utils.artifacts import write_text_atomic

TZ = timezone(timedelta(hours=8))
NAMES = ('测试用例编写', '测试用例评审', 'QA测试')
ROOT = Path(__file__).resolve().parents[1] / 'results' / 'project_schedule'
LOCK = Lock()


class Estimate(BaseModel):
    writing: float = Field(ge=0, le=30, allow_inf_nan=False)
    qa: float = Field(ge=0, le=60, allow_inf_nan=False)
    ready_date: date | None = None


class ScheduleRequest(BaseModel):
    view_url: str = Field(max_length=2048)
    iteration_id: int = Field(gt=0)
    iteration_label: str = Field(min_length=1, max_length=80)
    start: date
    end: date
    review: date
    remove_person: str = Field(default='', max_length=100)
    overrides: dict[int, Estimate] = Field(default_factory=dict, max_length=500)

    @model_validator(mode='after')
    def validate_scope(self):
        if not re.fullmatch(r'https://project\.feishu\.cn/[A-Za-z0-9_-]+/storyView/[A-Za-z0-9_-]+', self.view_url):
            raise ValueError('请输入飞书项目 storyView 链接，不含查询参数')
        if not self.start <= self.review <= self.end or (self.end-self.start).days > 90:
            raise ValueError('评审日期须在排期范围内，范围不超过90天')
        return self


def ms(day, end=False):
    return int(datetime.combine(day, time.max if end else time.min, TZ).timestamp()*1000)


def day_of(value):
    return datetime.fromtimestamp(value/1000, TZ).date() if value else None


def estimate(story):
    text = story['name'] + ' ' + story.get('description', '')
    if '数据库' in text or '权限管理' in text:
        return .5, 1., '跨模块数据或权限回归'
    if re.search(r'慢\s*sql|安全|sonar|TTI', text, re.I):
        return .2, .5, '技术改造：功能回归与性能/安全验证'
    if re.search(r'导入|排课|报表|统计', text):
        return .3, .5, '多分支、数据校验与关联流程'
    if re.search(r'同步|清洗|视野', text):
        return .2, .4, '数据范围、边界与幂等回归'
    return .1, .2, '单接口或筛选项变更'


def build_plan(request, stories):
    days = [request.start+timedelta(days=i) for i in range((request.end-request.start).days+1)
            if (request.start+timedelta(days=i)).weekday() < 5]
    if not days:
        raise ValueError('范围内没有工作日')
    load = {d: {} for d in days}
    warnings, skipped, rows = [], [], []

    def allocate(points, earliest, owners):
        candidates = [d for d in days if d >= earliest]
        if not candidates:
            raise ValueError('提测时间或用例编写结束时间超出排期范围')
        if points == 0:
            return candidates[0], candidates[0]
        remaining, used = round(points, 3), []
        owners = owners or ['未分配QA']
        for d in candidates:
            free = max(0, min(1-load[d].get(o, 0) for o in owners))
            amount = round(min(free, remaining), 3)
            if amount:
                used.append(d)
                for o in owners:
                    load[d][o] = round(load[d].get(o, 0)+amount, 3)
                remaining = round(remaining-amount, 3)
            if remaining <= 0:
                break
        if remaining:
            d = candidates[-1]
            used.append(d)
            for o in owners:
                load[d][o] = round(load[d].get(o, 0)+remaining, 3)
            warnings.append(f'{owners[0]}在{d}有{remaining:g}人天超载，需协调资源')
        return used[0], used[-1]

    selected = []
    for story in stories:
        if request.iteration_id not in story['iterations']:
            raise ValueError('读取结果混入其他迭代，停止排期')
        nodes = {n['name']: n for n in story['nodes']}
        qa = nodes.get('QA测试')
        if not qa or qa['status'] == 3:
            skipped.append({'id': story['id'], 'name': story['name'], 'reason': '已过QA' if qa else '无QA节点'})
            continue
        if any(name not in nodes for name in NAMES):
            raise ValueError(f"{story['name']}缺少用例编写或评审节点")
        writing, testing, basis = estimate(story)
        if nodes['测试用例编写'].get('points') is not None or qa.get('points') is not None:
            writing = nodes['测试用例编写'].get('points') if nodes['测试用例编写'].get('points') is not None else writing
            testing = qa.get('points') if qa.get('points') is not None else testing
            basis = '沿用已有估分；缺失部分按需求规模建议'
        override = request.overrides.get(story['id'])
        if override:
            writing, testing, basis = override.writing, override.qa, '人工调整估分'
        upstream = [n for n in story['nodes'] if '冒烟' in n['name']]
        if not upstream:
            upstream = [n for n in story['nodes'] if '开发' in n['name'] or '联调' in n['name']]
        unknown = not upstream or any(n['status'] != 3 and not n.get('end') for n in upstream)
        ready = override.ready_date if override and override.ready_date else None
        if ready is None and not unknown:
            ready = max((day_of(n.get('end')) or request.start for n in upstream), default=request.start)
        if ready is None:
            warnings.append(f"{story['name']}缺提测日期：暂排窗口后段，保存前须补日期")
        selected.append((story, nodes, writing, testing, basis, ready))
    selected.sort(key=lambda x: (x[5] or request.end, x[0]['id']))
    for story, nodes, writing, testing, basis, ready in selected:
        w = nodes['测试用例编写']
        removals = [o['key'] for o in w['owners'] if o['name'] == request.remove_person and request.remove_person]
        if request.remove_person and len(removals) > 1:
            raise ValueError('指定人员重名，请先在飞书核对')
        owners = [o['key'] for o in w['owners'] if o['key'] not in removals]
        if not owners:
            raise ValueError(f"{story['name']}移除后没有用例编写负责人")
        linked = [{'role': role['role'], 'person': key} for key in removals for role in story['roles']
                  if key in role['owners'] and role['role'] in w['roles']]
        ws, we = allocate(writing, request.start, owners)
        if we > request.review:
            warnings.append(f"{story['name']}用例编写晚于评审，需协调资源")
        qs, qe = allocate(testing, max(ready or request.end, we), [o['key'] for o in nodes['QA测试']['owners']])
        schedules = {}
        for name, points, start, end in [(NAMES[0], writing, ws, we), (NAMES[1], 0, request.review, request.review), (NAMES[2], testing, qs, qe)]:
            schedules[nodes[name]['id']] = {'name': name, 'points': points, 'start': ms(start), 'end': ms(end)}
        rows.append({'id': story['id'], 'name': story['name'], 'basis': basis, 'ready_date': ready.isoformat() if ready else None,
                     'writing': writing, 'qa': testing, 'schedules': schedules, 'linked_removals': linked,
                     'direct_removals': [key for key in removals if not any(x['person'] == key for x in linked)],
                     'snapshot': story})
    return {'request': request.model_dump(mode='json'), 'rows': rows, 'skipped': skipped,
            'warnings': warnings, 'total': round(sum(r['writing']+r['qa'] for r in rows), 2)}


def browser_call(payload, folder):
    folder.mkdir(parents=True, exist_ok=True)
    executable = shutil.which('ego-browser')
    if not executable:
        raise ValueError('未安装ego-browser；请先安装并登录飞书项目')
    request_file, result_file = folder/'request.json', folder/'result.json'
    session_file = folder.parents[1]/'browser-session.json'
    if session_file.exists():
        payload = {**payload, 'space_id': json.loads(session_file.read_text(encoding='utf-8'))['space_id']}
    write_text_atomic(str(request_file), json.dumps(payload, ensure_ascii=False))
    module = Path(__file__).with_name('project_schedule_browser.mjs')
    entry = folder/'run.mjs'
    write_text_atomic(str(entry), f"import {{run}} from {json.dumps(module.as_uri())};\nawait run({json.dumps(str(request_file))},{json.dumps(str(result_file))});")
    try:
        result = subprocess.run([executable, 'nodejs', '-e', f"await import('{entry.as_uri()}')"],
                                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300)
    except subprocess.TimeoutExpired:
        raise ValueError('浏览器执行超时；写入可能部分完成，先回读飞书，勿自动重试') from None
    if result_file.exists():
        data = json.loads(result_file.read_text(encoding='utf-8'))
        if data.get('space_id') and data.get('error'):
            write_text_atomic(str(session_file), json.dumps({'space_id': data['space_id']}))
        else:
            if session_file.exists():
                session_file.unlink()
            if data.get('space_id'):
                finish = folder/'finish.mjs'
                write_text_atomic(str(finish), f"const task=await taskSpace({int(data['space_id'])});await task.finish({{keep:[]}});")
                try:
                    subprocess.run([executable,'nodejs','-e',f"await import('{finish.as_uri()}')"],
                                   capture_output=True,timeout=30)
                except subprocess.TimeoutExpired:
                    pass  # The persisted operation result remains authoritative.
        return data
    raise ValueError('浏览器任务未完成，请检查ego-browser控制权或飞书登录状态')


class ProjectSchedule:
    def __init__(self, root=ROOT, bridge=browser_call):
        self.root, self.bridge = Path(root), bridge

    def preview(self, request, actor):
        with LOCK:
            plan_id = uuid4().hex
            folder = self.root/plan_id
            result = self.bridge({'action': 'read', 'request': request.model_dump(mode='json')}, folder/'read')
            if result.get('error'):
                raise ValueError(result['error'])
            plan = build_plan(request, result['stories'])
            plan.update(id=plan_id, actor=actor, state='preview', created=datetime.now(TZ).isoformat())
            self._save(plan)
            return self.public(plan)

    def _save(self, plan):
        write_text_atomic(str(self.root/plan['id']/'plan.json'), json.dumps(plan, ensure_ascii=False))

    def apply(self, plan_id, actor, accept_linked=False):
        if not re.fullmatch('[0-9a-f]{32}', plan_id):
            raise ValueError('排期编号无效')
        with LOCK:
            path = self.root/plan_id/'plan.json'
            if not path.is_file():
                raise ValueError('排期不存在')
            plan = json.loads(path.read_text(encoding='utf-8'))
            if plan['actor'] != actor:
                raise ValueError('仅生成排期的账号可保存')
            if plan['state'] != 'preview':
                raise ValueError('此排期已执行或中断，请重新预览，勿重复写入')
            if datetime.now(TZ)-datetime.fromisoformat(plan['created']) > timedelta(hours=24):
                raise ValueError('预览已过期，请重新读取')
            if any(not row['ready_date'] for row in plan['rows']):
                raise ValueError('请先补齐缺失的提测日期后重新预览')
            if not accept_linked and any(row['linked_removals'] for row in plan['rows']):
                raise ValueError('人员由角色联动，须明确接受关联节点同步变化')
            try:
                with (path.parent/'apply.claim').open('x', encoding='utf-8') as claim:
                    claim.write(actor)
            except FileExistsError:
                raise ValueError('此排期已在执行或曾中断，请重新预览') from None
            plan['state'] = 'applying'
            self._save(plan)
            try:
                result = self.bridge({'action': 'apply', 'request': plan['request'], 'rows': plan['rows']}, self.root/plan_id/'apply')
                verified = result.get('verified', [])
                complete = (result.get('status') == 'completed' and isinstance(verified, list)
                            and len(verified) == len(plan['rows'])
                            and set(verified) == {row['id'] for row in plan['rows']})
                plan['state'] = 'completed' if complete else 'partial'
                plan['result'] = result
            except Exception:
                plan['state'] = 'interrupted'
                self._save(plan)
                raise
            self._save(plan)
            return self.public(plan)

    @staticmethod
    def public(plan):
        return {key: ([{k:v for k,v in row.items() if k != 'snapshot'} for row in value] if key == 'rows' else value)
                for key,value in plan.items() if key != 'actor'}
