"""Explicit private-chat scheduling commands; reuse the durable reply queue."""
import json
import re

from manager.project_schedule import ProjectSchedule, ScheduleRequest
from manager.enterprise_login import EnterpriseLogin

HELP = ('需求排期命令：\n排期 飞书storyView链接 迭代=10001 标签=1221 '
        '开始=2026-12-07 结束=2026-12-21 评审=2026-12-14 移除=示例成员\n'
        '先返回预览；保存排期 编号 接受角色联动\n'
        '补提测或改估分：调整排期 编号 需求=需求ID 编写=0.2 QA=0.5 提测=2026-12-10\n'
        '已过QA跳过；QA按提测时间穿插，不等评审。缺提测日期须先补齐。')


def accept(settings, catalog, store, payload):
    event, header = payload.event, payload.header
    if not event or not header or not event.message or not event.sender:
        return False
    m, sender = event.message, event.sender
    if (header.app_id != settings.FEISHU_APP_ID or sender.sender_type != 'user'
            or m.chat_type != 'p2p' or m.message_type != 'text' or not sender.sender_id
            or not re.fullmatch(r'om_[A-Za-z0-9]+', m.message_id or '') or not m.chat_id):
        return False
    try:
        text=json.loads(m.content).get('text', '').strip()
    except (ValueError, TypeError, AttributeError):
        return False
    if not re.match(r'^(?:排期(?:\s|帮助|$)|保存排期\s|调整排期\s)', text) or len(text)>2000:
        return False
    who=sender.sender_id.open_id
    enterprise=EnterpriseLogin(settings, catalog.path.with_name('workbench_access.sqlite3'))
    allowed=set(settings.PROJECT_SCHEDULE_BOT_OPEN_IDS)|set(settings.MANAGER_FEISHU_ADMIN_OPEN_IDS)
    allowed.update(m['open_id'] for m in enterprise.members() if m['role'] in {'qa','admin'})
    if who not in allowed:
        return False
    context={'kind':'project_schedule','actor':f'feishu:{who}','command':text,
             'line':'schedule','repository':'schedule','story_id':m.message_id,'branch':'schedule'}
    return store.enqueue_command(settings.FEISHU_APP_ID,m.message_id,m.chat_id,context,text)


def execute(context, service=None):
    service=service or ProjectSchedule()
    text,actor=context['command'],context['actor']
    tokens=text.split()
    if tokens[0]=='排期帮助':
        return HELP
    try:
        if tokens[0]=='保存排期':
            if len(tokens) not in (2,3) or (len(tokens)==3 and tokens[2]!='接受角色联动'):
                return HELP
            result=service.apply(tokens[1],actor,accept_linked=len(tokens)==3)
            return f"排期{result['state']}。已回读核对 {len(result.get('result',{}).get('verified',[]))} 条；部分失败请重新预览。"
        if tokens[0]=='调整排期':
            if len(tokens)<3 or not re.fullmatch('[0-9a-f]{32}',tokens[1]):
                return HELP
            plan=json.loads((service.root/tokens[1]/'plan.json').read_text(encoding='utf8'))
            if plan['actor']!=actor:
                raise ValueError('仅生成排期的账号可调整')
            args=dict(token.split('=',1) for token in tokens[2:])
            if set(args)!={'需求','编写','QA','提测'}:
                return HELP
            request=ScheduleRequest.model_validate(plan['request'])
            from manager.project_schedule import Estimate
            story_id=int(args['需求'])
            if story_id not in {r['id'] for r in plan['rows']}:
                raise ValueError('需求不在原排期范围内')
            request.overrides[story_id]=Estimate(writing=args['编写'],qa=args['QA'],ready_date=args['提测'])
        else:
            if len(tokens)<7:
                return HELP
            args=dict(token.split('=',1) for token in tokens[2:])
            if set(args)-{'迭代','标签','开始','结束','评审','移除'} or not {'迭代','标签','开始','结束','评审'}<=set(args):
                return HELP
            request=ScheduleRequest(view_url=tokens[1],iteration_id=args['迭代'],iteration_label=args['标签'],
                                    start=args['开始'],end=args['结束'],review=args['评审'],remove_person=args.get('移除',''))
        plan=service.preview(request,actor)
        lines=[f"排期预览 {plan['id']}：{len(plan['rows'])}条，跳过{len(plan['skipped'])}条，共{plan['total']}人天。"]
        from manager.project_schedule import day_of
        for row in plan['rows']:
            qa=next(s for s in row['schedules'].values() if s['name']=='QA测试')
            lines.append(f"{row['id']} {row['name']}：编写{row['writing']} / QA{row['qa']}人天；QA {day_of(qa['start'])}—{day_of(qa['end'])}")
        lines.extend(plan['warnings'])
        linked=sum(bool(row['linked_removals']) for row in plan['rows'])
        if linked:
            lines.append(f'{linked}条移除人员涉及角色联动，会影响评审、发版等绑定该角色的节点。')
        lines.append('保存排期 '+plan['id']+(' 接受角色联动' if linked else ''))
        return '\n'.join(lines)[:16000]
    except (ValueError, OSError, KeyError):
        return '排期未完成。请核对命令、提测日期、人员联动及浏览器登录；写入中断请重新预览，勿重复保存。\n'+HELP
