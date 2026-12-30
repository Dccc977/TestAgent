"""Route completed code reviews to the owners configured for each repository."""

from manager.result_notification import send_text
from manager.review_threads import ReviewThreads


ROLE_NAMES = {"frontend": "前端", "backend": "后端"}


def send_review(settings, repositories, notification_id, requirement, findings_by_repo, *, contexts=None):
    configurations = {repo['name']: repo.get('review_notification') or {} for repo in repositories}
    results = []
    for repository, findings in findings_by_repo.items():
        config = configurations.get(repository, {})
        role = ROLE_NAMES.get(config.get('role'))
        emails = config.get('emails') or []
        owners = {email.casefold() for email in emails}
        qa_emails = [email for email in config.get('qa_emails') or [] if email.casefold() not in owners]
        if role and emails:
            results.append(_deliver(settings, notification_id, repository, requirement, findings, role, emails,
                                    (contexts or {}).get(repository)))
        if qa_emails:
            results.append(_deliver(settings, notification_id, repository, requirement, findings, '测试', qa_emails,
                                    None, delivery_suffix=':qa'))
        if not (role and emails) and not qa_emails:
            results.append({'repository': repository, 'status': 'not_configured', 'sent': 0, 'total': 0})
    return results


def _deliver(settings, notification_id, repository, requirement, findings, role, emails, context, *, delivery_suffix=''):
    if not settings.FEISHU_APP_ID or not settings.FEISHU_APP_SECRET:
        return {'repository': repository, 'role': role, 'status': 'bot_not_configured',
                'sent': 0, 'total': len(emails)}
    title = '接口 Review 完成（测试同步）' if role == '测试' else f'{role}代码 Review 完成'
    lines = [title, '', requirement[:300], f'仓库 {repository}', f'有代码依据、待核实的问题 {len(findings)} 项']
    for index, finding in enumerate(findings[:20], 1):
        severity = f"{finding['severity']} " if finding.get('severity') else ''
        location = (finding.get('path') or finding['code_path'])[:180]
        commit = (finding.get('commit') or finding.get('commit_sha') or '')[:12]
        if commit:
            location += f' · {commit}'
        lines.extend(['', f"{index}. {severity}{finding['title'][:180]}", f'   位置 {location}'])
        if finding.get('impact'):
            lines.append(f"  影响 {finding['impact'][:280]}")
        if finding.get('fix'):
            lines.append(f"  建议 {finding['fix'][:280]}")
    if len(findings) > 20:
        lines.append(f'另有 {len(findings) - 20} 项见完整报告。')
    lines.extend(['', '完整报告请在 TestAgent 核对。'])
    if context:
        lines.append('可直接回复处理结果，例如「第 1 项无需修改」「改好了，帮我再看下」。')
    message_ids = []
    try:
        receipts = send_text(settings, f'review:{notification_id}:{repository}{delivery_suffix}', emails, '\n'.join(lines))
        sent = sum(row['sent'] for row in receipts)
        message_ids = [row['message_id'] for row in receipts if row.get('message_id')]
        if context:
            store = ReviewThreads()
            for row in receipts:
                if row.get('message_id') and row.get('chat_id'):
                    store.remember(settings.FEISHU_APP_ID, row['message_id'], row['chat_id'], context)
    except Exception:
        sent = 0
    return {'repository': repository, 'role': role, 'status': 'sent' if sent == len(emails) else 'failed',
            'sent': sent, 'total': len(emails), 'message_ids': message_ids}


def findings_by_repository(repositories, findings):
    """Route each finding by path and fixed commit, skipping ambiguous ownership."""
    groups = {repo['repository']: [] for repo in repositories}
    for finding in findings:
        matches = {repo['repository'] for repo in repositories for change in repo['changes']
                   if change['sha'] == finding['commit'] and finding['path'] in change['files']
                   and finding['code_quote'] in change['patch']}
        if len(matches) == 1:
            groups[next(iter(matches))].append(finding)
    return groups
