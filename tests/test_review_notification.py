from types import SimpleNamespace

from manager.catalog import BusinessCatalog
from manager import review_notification as notification


def test_review_alerts_only_own_repository_and_keeps_other_deliveries(monkeypatch):
    calls = []

    def send(settings, notification_id, emails, text):
        calls.append((notification_id, emails, text))
        if emails == ['web@example.com']:
            raise OSError('network failure')
        return [{'sent': True}]

    monkeypatch.setattr(notification, 'send_text', send)
    repositories = [
        {'name': 'web', 'review_notification': {'role': 'frontend', 'emails': ['web@example.com']}},
        {'name': 'api', 'review_notification': {'role': 'backend', 'emails': ['api@example.com'],
                                                'qa_emails': ['qa@example.com', 'API@example.com']}},
        {'name': 'misc'},
    ]
    changes = [{'repository': repo['name'], 'changes': [{'files': ['src/file'],
                'patch': 'the actual code', 'sha': repo['name']}]} for repo in repositories]
    findings = [{'title': title, 'commit': repo, 'path': 'src/file', 'code_quote': 'actual code'}
                for repo, title in [('web', '前端竞态'), ('api', '后端校验')]]
    settings = SimpleNamespace(FEISHU_APP_ID='id', FEISHU_APP_SECRET='secret')
    results = notification.send_review(settings, repositories, 'review1', '需求',
                                       notification.findings_by_repository(changes, findings))
    assert [item['status'] for item in results] == ['failed', 'sent', 'sent', 'not_configured']
    assert calls[0][:2] == ('review:review1:web', ['web@example.com'])
    assert calls[1][:2] == ('review:review1:api', ['api@example.com'])
    assert calls[2][:2] == ('review:review1:api:qa', ['qa@example.com'])
    assert results[2]['role'] == '测试'
    assert '前端竞态' in calls[0][2] and '后端校验' not in calls[0][2]
    assert '后端校验' in calls[1][2] and '前端竞态' not in calls[1][2]
    assert '后端校验' in calls[2][2] and '可直接回复处理结果' not in calls[2][2]
    assert all('actual code' not in call[2] for call in calls)


def test_saving_legacy_repository_fields_preserves_review_owners(tmp_path):
    catalog = BusinessCatalog(tmp_path / 'lines.json')
    catalog.upsert_line('demo', 'DEMO', 'wiki')
    config = {'role': 'backend', 'emails': ['api@example.com']}
    catalog.upsert_repository('demo', 'api', 'url', '', review_notification=config)
    assert catalog.upsert_repository('demo', 'api', 'updated-url', '')['review_notification'] == config
    cleared = {'role': None, 'emails': []}
    catalog.upsert_repository('demo', 'api', 'url', '', review_notification=cleared)
    assert catalog.list()[0]['repositories'][0]['review_notification'] == cleared
