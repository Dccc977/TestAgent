"""Publish verified execution results and screenshots to existing TmsClient plans."""
import hashlib
import html
import json
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from tools.tms import TmsPlatform


EXECUTION_PLAN_TYPES = ('TEST_SMOKE', 'TEST')


def execution_plan_membership(settings, story_id):
    membership, _ = execution_plan_snapshot(settings, story_id)
    return membership


def execution_plan_snapshot(settings, story_id):
    tms = TmsPlatform(settings)
    membership = {}
    plan_types = {}
    with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
        plans = tms._request(client, '/v1/plans/list', params={'story_id': story_id})
        for plan in plans:
            if plan['type'] not in EXECUTION_PLAN_TYPES:
                continue
            plan_types[plan['id']] = plan['type']
            rows = tms._request(client, f'/v1/plans/{plan["id"]}/cases',
                                params={'plan_id': plan['id']})
            for case in rows['case_list']:
                membership.setdefault(case['id'], set()).add(plan['type'])
    return membership, plan_types


def validate_results(rows, evidence_root, status='passed'):
    root = Path(evidence_root).resolve()
    seen = set()
    validated = []
    for row in rows:
        case_id = row.get('id')
        if type(case_id) is not int or case_id <= 0 or case_id in seen:
            raise ValueError('执行用例ID无效或重复')
        seen.add(case_id)
        if row.get('status') != status:
            continue
        if not isinstance(row.get('actual'), str) or not row['actual'].strip():
            raise ValueError('执行结果必须包含实际观察结果')
        images = []
        for name in row.get('screenshots', []):
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError('截图不存在或超出证据目录')
            raw = path.read_bytes()
            if not (raw.startswith(b'\x89PNG\r\n\x1a\n') or raw.startswith(b'\xff\xd8\xff')):
                raise ValueError('截图不是PNG或JPEG')
            images.append((path, hashlib.sha256(raw).hexdigest()))
        validated.append((row, images))
    return validated


class TmsExecutionPublisher(TmsPlatform):
    def publish(self, story_id, rows, evidence_root, *, plan_types=None, failed_run=None, single_plan=False,
                receipts=None, intent_folder=None, expected_plan_ids=None):
        if plan_types is not None and (not plan_types or len(set(plan_types)) != len(plan_types) or set(plan_types) - set(EXECUTION_PLAN_TYPES)):
            raise ValueError('仅支持TEST测试和测试冒烟结果回写')
        result = 'FAIL' if failed_run else 'SUCCESS'
        validated = validate_results(rows, evidence_root, 'failed' if failed_run else 'passed')
        receipt = receipts if receipts is not None else []
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS, trust_env=self.settings.HTTP_TRUST_ENV) as client:
            plans = self._request(client, '/v1/plans/list', params={'story_id': story_id})
            if expected_plan_ids is not None:
                current = {plan['id']: plan['type'] for plan in plans if plan['type'] in EXECUTION_PLAN_TYPES}
                if current != expected_plan_ids:
                    raise ValueError('用例平台执行计划已变化，请核对本次验收的计划 ID')
            jobs = []
            # Preflight every target before uploading or writing any result.
            targets = plan_types if plan_types is not None else tuple(t for t in EXECUTION_PLAN_TYPES if any(p.get('type') == t for p in plans))
            if single_plan:
                targets = sorted(targets, key=lambda kind: kind != 'TEST')
            for plan_type in targets:
                matches = [p for p in plans if p.get('type') == plan_type]
                if len(matches) != 1:
                    raise ValueError('执行计划不存在或不唯一')
                plan = matches[0]
                selected = self._request(client, f'/v1/plans/{plan["id"]}/cases', params={'plan_id': plan['id']})
                ids = {x['id'] for x in selected['case_list']}
                for row, images in validated:
                    if row['id'] not in ids:
                        if plan_types is None:
                            continue
                        raise ValueError('用例不属于目标执行计划')
                    if plan_type == 'TEST_SMOKE' and not images:
                        raise ValueError('测试冒烟通过必须有截图')
                    jobs.append((plan, row, images))
                if single_plan and {row['id'] for _, row, _ in jobs} == {row['id'] for row, _ in validated}:
                    break
            if {row['id'] for _, row, _ in jobs} != {row['id'] for row, _ in validated}:
                raise ValueError('用例不属于目标执行计划')
            uploaded = {}
            for plan, row, images in jobs:
                digest = hashlib.sha256(json.dumps([story_id, plan['id'], row['id'], row['actual'],
                    [value for _, value in images]], ensure_ascii=False).encode()).hexdigest()
                marker = f'[testagent-defect-run:{failed_run}]' if failed_run else f'[testagent-execution:{digest}]'
                path = f'/v1/plans/{plan["id"]}/results'
                previous = self._request(client, path, params={'case_id': row['id']})
                existing = next((r for r in previous if marker in (r.get('execute_desc') or '')
                                 and r.get('execute_result') == result
                                 and (plan['type'] != 'TEST_SMOKE' or r.get('attachments'))), None)
                pending = (intent_folder / f'tms-result-{digest}.pending') if intent_folder else None
                if existing:
                    if pending:
                        pending.unlink(missing_ok=True)
                    receipt.append({'case_id': row['id'], 'plan_id': plan['id'], 'plan_type': plan['type'],
                                    'result_id': existing['id'], 'status': 'already_published'})
                    continue
                if pending and pending.exists():
                    raise ValueError('上次用例平台回写未收到确认，请核对该用例的执行计划记录')
                attachments = []
                for image, image_hash in images:
                    if image_hash not in uploaded:
                        with image.open('rb') as handle:
                            response = client.post(self.settings.TMS_API_BASE.rstrip('/') + '/v1/attachments/upload',
                                headers={'Authorization': self.settings.TMS_TOKEN}, params={'forever': 'true'},
                                files={'img': (image.name, handle, 'image/png' if image.suffix.lower() == '.png' else 'image/jpeg')})
                        response.raise_for_status()
                        payload = response.json()
                        if payload.get('code') not in (0, '0') or not payload.get('data', {}).get('image'):
                            raise ValueError('截图上传失败')
                        uploaded[image_hash] = payload['data']['image']
                    attachments.append({'file': uploaded[image_hash], 'file_name': image.name})
                description = '<p>' + html.escape(row['actual']) + '</p><p>' + marker + '</p>'
                for attachment in attachments:
                    url = self.settings.TMS_API_BASE.rstrip('/') + '/v1/attachments/content?name=' + quote(attachment['file'], safe='')
                    description += '<p><img src="' + html.escape(url, quote=True) + '"/></p>'
                if pending:
                    pending.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        pending.touch(exist_ok=False)
                    except FileExistsError:
                        raise ValueError('上次用例平台回写未收到确认，请核对该用例的执行计划记录') from None
                try:
                    saved = self._request(client, f'/v1/plans/{plan["id"]}/result', read=False,
                        body={'case_node_id': row['id'], 'execute_result': result,
                              'execute_desc': description, 'attachments': attachments})
                except httpx.HTTPStatusError as exc:
                    if pending and exc.response.status_code in {400, 401, 403, 404, 422}:
                        pending.unlink(missing_ok=True)
                    raise
                after = self._request(client, path, params={'case_id': row['id']})
                actual = next((r for r in after if r['id'] == saved.get('execute_result_id')), None)
                if (not actual or actual.get('execute_result') != result
                        or marker not in (actual.get('execute_desc') or '')
                        or sorted((a['file'], a['file_name']) for a in actual.get('attachments', []))
                        != sorted((a['file'], a['file_name']) for a in attachments)):
                    raise ValueError('用例平台执行结果或截图回读不一致，停止后续写入')
                receipt.append({'case_id': row['id'], 'plan_id': plan['id'], 'plan_type': plan['type'], 'result_id': actual['id'],
                                'screenshots': len(attachments), 'status': result, 'readback': 'ok'})
                if pending:
                    pending.unlink(missing_ok=True)
        return receipt

    def search_assignees(self, keyword):
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS, trust_env=self.settings.HTTP_TRUST_ENV) as client:
            data = self._request(client, '/v1/users/search',
                                 body={'keyword': keyword, 'resign': False})
        return [{'id': user['id'], 'name': user['name'], 'department': user.get('dept') or ''}
                for user in data['users'][:30] if user.get('id') and user.get('name') and not user.get('resign')]

    def report_defect(self, run, row, folder, defect, *, receipt_folder=None, execution_receipts=(), intent_folder=None):
        from utils.artifacts import write_text_atomic

        receipt_folder = receipt_folder or folder
        pending = receipt_folder / 'tms-defect-pending'
        saved = receipt_folder / 'tms-defect.json'
        if saved.is_file():
            return json.loads(saved.read_text(encoding='utf-8'))
        if execution_receipts:
            receipt = min(execution_receipts, key=lambda item: item.get('plan_type') != 'TEST')
        else:
            receipt, = self.publish(run['story_id'], [row], folder, single_plan=True, failed_run=run['run_id'],
                                    **({'intent_folder': intent_folder} if intent_folder else {}))
        result_id = self._node_id(receipt['result_id'], '执行结果')
        plan_id = receipt['plan_id']
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS, trust_env=self.settings.HTTP_TRUST_ENV) as client:
            rows = self._request(client, f'/v1/plans/{plan_id}/results',
                                 params={'case_id': row['id']})
            result = next(r for r in rows if r['id'] == result_id)
            bugs = result.get('bugs') or []
            if bugs:
                bug = bugs[0]
            else:
                try:
                    with pending.open('x', encoding='utf-8') as marker:
                        marker.write(str(result_id))
                except FileExistsError:
                    raise ValueError('上次提交未收到确认，请检查用例平台执行记录中的缺陷') from None
                try:
                    description = defect['description']
                    bug = self._request(client, f'/v1/results/{result_id}/defects',
                                        body={**defect, 'env': 'TEST',
                                              'description_html': '<p>' + html.escape(description).replace('\n', '<br>') + '</p>'},
                                        read=False)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in {400, 401, 403, 404, 422}:
                        pending.unlink()
                    raise
            link = urlsplit(bug['bug_url'])
            if link.scheme != 'https' or link.netloc != 'project.feishu.cn' or not bug.get('bug_id'):
                raise ValueError('用例平台未返回有效的飞书缺陷链接')
            details = {'result_id': result_id, **{key: bug[key] for key in ('bug_id', 'bug_name', 'bug_url')}}
            write_text_atomic(str(saved), json.dumps(details, ensure_ascii=False))
            pending.unlink(missing_ok=True)
            return details
