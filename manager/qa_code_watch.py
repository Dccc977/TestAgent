"""Read QA state via existing TmsClient integration and prepare pinned review inputs.

No Qingzhou API, state transition, code checkout, deployment or UI execution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from pathlib import Path

import httpx

from config import get_settings
from manager.catalog import BusinessCatalog
from manager.iteration_review import _commits, _git, _normalize, _remote_branches, select_iteration_branch
from manager.qa_scan import QA_STATES, is_qa_state
from utils.artifacts import write_text_atomic


def read_story(settings, story_id):
    if not settings.TMS_TOKEN:
        raise ValueError('缺少用例平台读取授权')
    with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
        response = client.post(settings.TMS_API_BASE.rstrip('/') + '/v1/stories/detail',
                               headers={'Authorization': settings.TMS_TOKEN}, json={'story_id': story_id})
        response.raise_for_status()
        payload = response.json()
    if payload.get('code') not in (0, '0') or not isinstance(payload.get('data'), dict):
        raise ValueError('需求状态读取失败')
    data = payload['data']
    if data.get('story_id') != story_id:
        raise ValueError('返回需求与请求不一致')
    return data


def prepare(story, repositories, *, iteration=None, qa_states=QA_STATES):
    """Do not treat a branch or a QA node alone as evidence of a requirement commit."""
    result = {'story_id': story['story_id'], 'name': story.get('story_name'),
              'state': story.get('state_name'), 'repositories': []}
    if not is_qa_state(story.get('state_name'), qa_states):
        return {**result, 'status': 'waiting_for_qa'}
    dates = sorted(set(re.findall(r'20\d{6}', ' '.join(
        str(row.get('name', '')) for row in story.get('iterations', [])))))
    if iteration:
        dates = [iteration]
    if len(dates) != 1:
        return {**result, 'status': 'iteration_missing_or_ambiguous', 'candidates': dates}
    result['iteration'] = dates[0]
    for repo in repositories:
        row = {'repository': repo['name'], 'path': repo['local_path']}
        try:
            path = Path(repo['local_path']).resolve()
            branches = _remote_branches(path)
            selection = select_iteration_branch(branches, dates[0])
            row['branch_selection'] = selection
            if selection['status'] != 'selected':
                row['status'] = 'branch_' + selection['status']
            else:
                pattern = re.compile(r'(?<!\d)' + str(story['story_id']) + r'(?!\d)')
                title = _normalize(story.get('story_name', ''))
                def match(branch):
                    commits = _commits(path, branch)
                    by_id = [c for c in commits if pattern.search(c['subject'] + ' ' + c['body'])]
                    if by_id:
                        return by_id, 'story_id'
                    return [c for c in commits if title and title in _normalize(c['subject'] + ' ' + c['body'])], 'full_title'

                matched, method = match(selection['branch'])
                if not matched:
                    emergency = sorted(b for b in branches if b != selection['branch']
                                       and re.fullmatch(rf'emergency-.+-I{dates[0]}', b, re.I))
                    alternatives = [(b, *match(b)) for b in emergency]
                    hits = [(b, commits, how) for b, commits, how in alternatives if commits]
                    if len(hits) > 1:
                        row.update(status='branch_ambiguous', branch_selection={
                            'status': 'ambiguous', 'branch': None, 'candidates': [b for b, _, _ in hits]})
                        result['repositories'].append(row)
                        continue
                    if hits:
                        branch, matched, method = hits[0]
                        selection = {'status': 'selected', 'branch': branch, 'candidates': emergency}
                        row['branch_selection'] = selection
                row.update(status='ready_for_review' if matched else 'requirement_commit_missing',
                           branch_sha=_git(path, 'rev-parse', 'refs/remotes/origin/' + selection['branch']).strip(),
                           match_method=method if matched else None,
                           commits=[{'sha': c['sha'], 'subject': c['subject']} for c in matched])
        except Exception as exc:
            row.update(status='repository_read_failed', error_type=type(exc).__name__)
        result['repositories'].append(row)
    result['status'] = 'review_input_ready' if any(r['status'] == 'ready_for_review' for r in result['repositories']) else 'code_not_located'
    return result


def main():
    parser = argparse.ArgumentParser(description='需求进入QA后定位迭代分支和需求提交')
    parser.add_argument('--story', type=int, required=True)
    parser.add_argument('--line', required=True)
    parser.add_argument('--repository', action='append', help='限定仓库，可重复；默认业务线所有已绑定仓库')
    parser.add_argument('--iteration', help='显式 YYYYMMDD，默认从需求迭代读取')
    parser.add_argument('--qa-state', action='append', help='精确QA节点名称，可重复')
    parser.add_argument('--watch', action='store_true')
    parser.add_argument('--interval', type=int, default=300)
    args = parser.parse_args()
    if args.interval < 30:
        parser.error('检查间隔至少30秒')
    if args.iteration and not re.fullmatch(r'20\d{6}', args.iteration):
        parser.error('代码迭代须为 YYYYMMDD')
    line = next((x for x in BusinessCatalog().list() if x['key'] == args.line), None)
    if not line:
        parser.error('业务线未配置')
    repos = line['repositories']
    if args.repository:
        repos = [r for r in repos if r['name'] in args.repository]
        if set(args.repository) != {r['name'] for r in repos}:
            parser.error('存在未绑定仓库')
    if not repos:
        parser.error('未绑定代码仓库')
    settings = get_settings()
    output = Path(__file__).resolve().parents[1] / 'results' / f'qa_code_{args.story}.json'
    previous = None
    while True:
        story = read_story(settings, args.story)
        kwargs = {'qa_states': tuple(args.qa_state)} if args.qa_state else {}
        report = prepare(story, repos, iteration=args.iteration, **kwargs)
        digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
        if digest != previous:
            write_text_atomic(str(output), json.dumps(report, ensure_ascii=False, indent=2))
            print(json.dumps(report, ensure_ascii=False), flush=True)
            previous = digest
        if not args.watch:
            return
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
