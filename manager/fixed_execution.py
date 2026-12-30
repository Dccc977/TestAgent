"""Fixed QA execution policy: smoke first, scoped data, evidence and defects."""

import json
import sys

from manager.test_data_recovery import run_with_test_data
from utils.artifacts import write_text_atomic


POLICY_VERSION = 1
EXECUTION_RULES = (
    '仅在 TEST 环境执行。优先在用例范围内创建独立测试数据，记录创建结果并在执行后恢复。'
    'Web 使用 Ego，App 使用指定模拟器，不操作 Windows 桌面。'
    '按真实页面逐步执行并保留截图；数据不足标记 test_data_missing，环境或权限受阻标记 blocked。'
    '仅观察到业务行为与预期不符才标记 failed，代码 Review 和接口响应不替代页面验证。'
)


def runner_command(target, options):
    return options.get('command') or [sys.executable, '-m', f'manager.{"ego" if target == "ego" else "app"}_executor']


def ordered_cases(cases, membership):
    """Execute overlap once, with smoke members before remaining TEST cases."""
    unique = {case['id']: case for case in cases if case['id'] in membership}
    return sorted(unique.values(), key=lambda case: (
        'TEST_SMOKE' not in membership[case['id']], case['id']))


def execute_cases(run, payload, folder, settings, *, target, confirmed=()):
    rows = []
    for case in payload['cases']:
        directory = folder / f'case-{case["id"]}'
        directory.mkdir(parents=True, exist_ok=True)
        receipt = directory / 'case-result.json'
        # Resume completed business observations without repeating mutations.
        previous = json.loads(receipt.read_text(encoding='utf-8')) if receipt.exists() else {}
        attempts = len(list(directory.glob('attempt-*')))
        if previous.get('status') in {'passed', 'failed'}:
            rows.append(previous)
            continue
        interrupted = (attempts > previous.get('attempt', attempts if previous else 0)
                       or previous.get('reason') == 'execution_interrupted_check_required')
        if interrupted and case['id'] not in confirmed:
            rows.append({'id': case['id'], 'status': 'blocked', 'reason': 'execution_interrupted_check_required'})
            continue
        attempt = directory / f'attempt-{attempts + 1}'
        attempt.mkdir()
        try:
            result = run_with_test_data(run, {**payload, 'cases': [case],
                'rules': EXECUTION_RULES, 'prepare_test_data': True}, attempt, settings, target=target)
            row = next(item for item in result.get('cases', []) if item.get('id') == case['id'])
            row = {**row, 'screenshots': [f'{directory.name}/{attempt.name}/{name}' for name in row.get('screenshots', [])]}
        except Exception as exc:
            row = {'id': case['id'], 'status': 'blocked', 'actual': type(exc).__name__,
                   'reason': 'execution_interrupted_check_required'}
        row['attempt'] = attempts + 1
        write_text_atomic(str(receipt), json.dumps(row, ensure_ascii=False, indent=2))
        rows.append(row)
    return {'status': 'completed', 'cases': rows}


def execute_workload(cases, membership, classify, versions, config, folder, settings, executor, models, story_id,
                     *, progress=None, confirmed=()):
    results = {target: {'status': 'skipped', 'reason': f'no_{target}_cases'} for target in ('ego', 'app')}
    options = {'ego': config.get('browser', {}), 'app': config.get('app', {})}
    for case in ordered_cases(cases, membership):
        target = classify(case) or 'ego'
        if target not in results:
            continue
        result = results[target]
        directory = folder if target == 'ego' else folder / 'app'
        receipt = directory / f'case-{case["id"]}' / 'case-result.json'
        saved = {}
        if receipt.is_file():
            saved = json.loads(receipt.read_text(encoding='utf-8'))
            if saved.get('status') in {'passed', 'failed'}:
                result.setdefault('cases', []).append(saved)
                if result['status'] == 'skipped':
                    result.update(status='completed', reason=None)
                if progress:
                    progress(results, None)
                continue
        if options[target].get('deployed_commits') != versions:
            result.update(status='blocked', reason='deployment_version_unverified' if target == 'ego' else 'app_version_unverified')
            if progress:
                progress(results, None)
            continue
        directory.mkdir(exist_ok=True)
        payload = {'story_id': story_id, 'cases': [case], 'commits': versions, **models(target)}
        if target == 'ego':
            payload['url'] = options[target].get('url') or getattr(settings, 'TEST_WEB_URL', '')
        else:
            payload.update(udid=options[target].get('udid', ''),
                           package=options[target].get('package', ''),
                           driver=options[target].get('driver', 'adb'),
                           appium_url=options[target].get('appium_url', 'http://127.0.0.1:4723'))
        if progress:
            progress(results, case['id'])
        command = runner_command(target, options[target])
        if target == 'ego' and not options[target].get('command') and saved.get('login_required'):
            try:
                state = receipt.parent / f'attempt-{saved["attempt"]}' / 'browser_state.json'
                space = json.loads(state.read_text(encoding='utf-8'))['space']
                if type(space) is int and space >= 0:
                    command = [*command, '--resume-space', str(space)]
            except (OSError, ValueError, KeyError):
                pass
        output = execute_cases(lambda request, path: executor(command, request, path),
                               payload, directory, settings, target=target, confirmed=confirmed)
        result.update(status='completed')
        result.pop('reason', None)
        result.setdefault('cases', []).extend(output['cases'])
        if progress:
            progress(results, None)
    return results['ego'], results['app']


def publication_record(folder, case_id):
    receipt = folder / f'case-{case_id}' / 'publication.json'
    return json.loads(receipt.read_text(encoding='utf-8')) if receipt.is_file() else None


def publish_outcomes(writer, story_id, cases, executions, config, run_key, *, knowledge=None, previous=(), progress=None,
                     membership=None, plan_ids=None):
    """A failed case must have an observed mismatch and evidence before filing."""
    snapshots = {case['id']: case for case in cases}
    receipts = []
    saved_by_id = {row['case_id']: row for row in previous}
    for result, folder in executions:
        for row in result.get('cases', []):
            if row.get('status') not in {'passed', 'failed'} or row.get('test_data_missing'):
                receipts.append({'case_id': row['id'], 'status': row.get('status'), 'tms_results': []})
                continue
            saved = publication_record(folder, row['id']) or saved_by_id.get(row['id']) or {}
            if (saved.get('status') == row['status'] and saved.get('publication_status') != 'pending'
                    and (saved.get('tms_results') if row['status'] == 'passed' else saved.get('defect'))):
                receipts.append(saved)
                continue
            plan_receipts = []
            record = {'case_id': row['id'], 'status': row.get('status'), 'tms_results': plan_receipts}
            evidence = folder / f'case-{row["id"]}'
            if progress:
                progress(receipts, row['id'])
            plan_scope = {'plan_types': sorted(membership[row['id']]), 'expected_plan_ids': plan_ids} if membership else {}
            try:
                if row.get('status') == 'passed':
                    record['tms_results'] = writer.publish(story_id, [row], folder, receipts=plan_receipts,
                                                           intent_folder=evidence, **plan_scope)
                elif row.get('status') == 'failed' and not row.get('test_data_missing'):
                    if not row.get('screenshots') or not row.get('actual', '').strip():
                        raise ValueError('defect_evidence_missing')
                    failure_run = f'{run_key}:{row["id"]}'
                    record['tms_results'] = writer.publish(story_id, [row], folder, failed_run=failure_run,
                                                           receipts=plan_receipts, intent_folder=evidence, **plan_scope)
                    assignee = str(config.get('assignee_id') or '').strip()
                    if not assignee and config.get('assignee_name'):
                        matches = [user for user in writer.search_assignees(config['assignee_name'])
                                   if user['name'] == config['assignee_name']]
                        if len(matches) == 1:
                            assignee = str(matches[0]['id'])
                    if not assignee:
                        raise ValueError('defect_assignee_not_configured')
                    case = snapshots[row['id']]
                    defect = {
                        'name': case.get('case_name', str(row['id']))[:200],
                        'description': '\n\n'.join([
                            f'TEST / 需求 {story_id} / 用例 {row["id"]}',
                            '前置条件\n' + case.get('precondition_name', ''),
                            '复现步骤\n' + case.get('action_name', ''),
                            '预期结果\n' + case.get('expected_name', ''),
                            '实际结果\n' + row['actual']])[:10000],
                        'assignee_id': assignee, 'level': 'MAJOR', 'prob': 'ALWAYS'}
                    # A separate ledger prevents different failed cases sharing one bug receipt.
                    defect_folder = folder / f'defect-{row["id"]}'
                    defect_folder.mkdir(exist_ok=True)
                    record['defect'] = writer.report_defect(
                        {'story_id': story_id, 'run_id': failure_run}, row, folder, defect,
                        receipt_folder=defect_folder, execution_receipts=record['tms_results'], intent_folder=evidence)
                    if knowledge is not None:
                        knowledge.remember_defect({'story_id': story_id, 'case_id': row['id'],
                            'case_snapshot': case, 'executor': 'app' if folder.name == 'app' else 'ego'},
                            record['defect'])
            except Exception as exc:
                record.update(publication_status='pending', reason=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            write_text_atomic(str(evidence / 'publication.json'), json.dumps(record, ensure_ascii=False))
            receipts.append(record)
            if progress:
                progress(receipts, None)
    return receipts


def workflow_case_details(cases, membership, classify, output):
    """Collect plan membership and execution evidence without treating a plan overlap as another run."""
    snapshots = {case['id']: case for case in cases}
    executions = {'ego': output.get('execution', {}), 'app': output.get('app_execution', {})}
    observations = {row['id']: row for execution in executions.values() for row in execution.get('cases', [])}
    unsupported = {row['id']: row for row in output.get('unsupported_cases', [])}
    details = []
    for case_id, plans in sorted(membership.items()):
        case = snapshots.get(case_id)
        target = (classify(case) or 'ego') if case else None
        observation = observations.get(case_id) or unsupported.get(case_id)
        execution = executions.get(target, {})
        reason = output.get('reason') or (execution.get('reason') if execution.get('status') == 'blocked' else None)
        if not case and not reason:
            reason = '用例在执行计划中，但需求用例快照缺少此项。'
        status = 'blocked' if reason and (case or output.get('reason')) else 'not_run'
        details.append({'id': case_id, 'name': case.get('case_name') if case else None, 'plans': sorted(plans),
                        'target': target, 'status': observation['status'] if observation else status,
                        'actual': observation.get('actual') if observation else None,
                        'reason': (observation.get('reason') or observation.get('actual'))
                        if observation and observation['status'] == 'blocked' else (reason if not observation else None),
                        'login_required': bool(observation and observation.get('login_required')),
                        'screenshots': observation.get('screenshots', []) if observation else []})
    return details
