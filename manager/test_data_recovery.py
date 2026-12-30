"""Find reusable test data and retry data-blocked cases with scoped fixtures."""

import json
import os
import subprocess
from pathlib import Path

from sqlalchemy.engine import make_url

from manager.test_knowledge import TestKnowledge
from manager.test_data_profiles import TestDataProfiles
from utils.artifacts import write_text_atomic


ROOT = Path(__file__).resolve().parents[1]


def history_for_case(knowledge, case):
    query = ' '.join(case.get(key, '') for key in ('case_name', 'precondition_name'))
    return [{key: item[key] for key in ('title', 'content', 'source')}
            for item in knowledge.search(query, limit=4)]


def fixture_call(command, action, request_path):
    process = subprocess.run([*command, action, str(request_path)], cwd=ROOT, shell=False,
                             capture_output=True, encoding='utf-8', timeout=45, check=True)
    response = json.loads(process.stdout)
    if not isinstance(response, dict):
        raise ValueError('无效的测试数据回执')
    return response


def run_with_test_data(run, payload, folder, settings, *, target, knowledge=None, profiles=None):
    data_root = ROOT / 'results'
    manager_url = getattr(settings, 'MANAGER_DATABASE_URL', '')
    if manager_url:
        url = make_url(manager_url)
        if url.get_backend_name() == 'sqlite' and url.database not in (None, ':memory:'):
            data_root = Path(url.database).resolve().parent
    knowledge = knowledge or TestKnowledge(data_root / 'test_knowledge.sqlite3')
    history = {str(case['id']): history_for_case(knowledge, case) for case in payload['cases']}
    configured = {}
    if payload.get('story_id'):
        profiles = profiles or TestDataProfiles(data_root / 'test_data_profiles.sqlite3')
        for case in payload['cases']:
            profile = profiles.match(payload['story_id'], target, case['id'])
            if profile:
                configured[str(case['id'])] = profile
    request = {**payload, 'test_data_history': history, 'test_data_profiles': configured}
    command = getattr(settings, 'QA_TEST_DATA_COMMAND', [])
    if payload.get('prepare_test_data') and command:
        prepared_rows = []
        for case in payload['cases']:
            row = {'id': case['id'], 'status': 'blocked', 'actual': '执行前准备独立测试数据',
                   'test_data_missing': True, 'data_recovery': {'history': []}}
            retry_data_case(run, request, folder, command, target, case, row)
            if row['data_recovery']['status'] in {'no_matching_fixture', 'fixture_change_not_configured'}:
                observed = run({**request, 'cases': [case]}, folder)
                result_row = next((item for item in observed.get('cases', []) if item.get('id') == case['id']), None)
                if result_row is None:
                    row.update(reason='execution_interrupted_check_required', actual='执行器未返回用例回执')
                else:
                    row = result_row
            prepared_rows.append(row)
        return {'status': 'completed', 'cases': prepared_rows}
    result = run(request, folder)
    if configured:
        result['test_data_configurations'] = [profile['name'] for profile in configured.values()]
    rows = result.get('cases', [])
    blocked = {row['id']: row for row in rows
               if row.get('status') == 'blocked' and row.get('test_data_missing')}
    if not blocked:
        return result

    for case in payload['cases']:
        row = blocked.get(case['id'])
        if not row:
            continue
        references = [{'title': x['title'], 'source': x['source']} for x in history[str(case['id'])]]
        row['data_recovery'] = {'history': references, 'status': 'fixture_adapter_missing'}
        if command:
            retry_data_case(run, request, folder, command, target, case, row)
    return result


def retry_data_case(run, request, folder, command, target, case, row):
    attempt = folder / f'retry-{case["id"]}'
    attempt.mkdir()
    request_path = attempt / 'fixture-request.json'
    note_path = attempt / 'fixture-result.json'
    recovery = row['data_recovery']
    recovery.update(status='fixture_lookup')
    original_result = row['actual']
    profile = request['test_data_profiles'].get(str(case['id']))
    write_text_atomic(str(request_path), json.dumps({
        'target': target, 'story_id': request.get('story_id'), 'device': request.get('udid'),
        'case': case, 'blocker': original_result,
        'history': request['test_data_history'][str(case['id'])],
        'profile': profile,
    }, ensure_ascii=False))
    lock = ROOT / 'results' / 'qa-test-data.lock'
    try:
        with lock.open('x', encoding='utf-8') as handle:
            handle.write(str(request_path.resolve()))
    except FileExistsError:
        recovery['status'] = 'fixture_busy_or_restore_pending'
        return

    needs_restore = False
    restored = False
    retry_result = None
    try:
        found = fixture_call(command, 'lookup', request_path)
        fixture = found.get('fixture')
        if not isinstance(fixture, str) or not fixture.strip():
            recovery['status'] = 'no_matching_fixture'
            if isinstance(found.get('reason'), str):
                recovery['detail'] = found['reason'][:300]
            return
        if found.get('status') == 'needs_configuration':
            if profile is not None and found.get('change') not in profile['allowed_changes']:
                recovery['status'] = 'fixture_change_not_configured'
                return
            # The local adapter snapshots its narrowly scoped fixture before any mutation.
            needs_restore = True
            prepared = fixture_call(command, 'apply', request_path)
            if prepared.get('status') != 'ready':
                raise ValueError('测试数据配置未确认')
            fixture = prepared.get('fixture')
            if not isinstance(fixture, str) or not fixture.strip():
                raise ValueError('缺少已配置的测试数据说明')
        elif found.get('status') != 'ready':
            recovery['status'] = 'no_matching_fixture'
            return
        out = run({**request, 'cases': [case], 'test_data_fixture': fixture[:2000]}, attempt)
        retry_result = next((entry for entry in out.get('cases', []) if entry.get('id') == case['id']), None)
        if retry_result is None:
            recovery.update(status='fixture_retry_failed', error='executor_case_result_missing')
            row.update(reason='execution_interrupted_check_required', actual='执行器未返回用例回执')
        else:
            recovery.update(status='retried', original_result=original_result)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        recovery.update(status='fixture_retry_failed', error=type(exc).__name__)
        row.update(reason='execution_interrupted_check_required', actual='数据准备或执行中断，需核对现场')
    finally:
        if needs_restore:
            try:
                restored = fixture_call(command, 'restore', request_path).get('status') == 'restored'
            except (OSError, ValueError, subprocess.SubprocessError):
                restored = False
        if not needs_restore or restored:
            os.unlink(lock)
        else:
            recovery.update(status='fixture_restore_pending', recovery_file=str(request_path.resolve()))
            row.update(reason='execution_interrupted_check_required', actual='测试数据恢复未确认')
        write_text_atomic(str(note_path), json.dumps(recovery, ensure_ascii=False))
    if retry_result is not None and (not needs_restore or restored):
        recovery['restored'] = restored
        retry_result['screenshots'] = [f'{attempt.name}/{name}' for name in retry_result.get('screenshots', [])]
        row.clear()
        row.update(retry_result, data_recovery=recovery)
