import sqlite3

from fastapi.testclient import TestClient
from config import Settings
from manager.api import create_app
from manager.review_threads import ReviewThreads


def test_status_endpoint_requires_qa_and_keeps_developer_decision_separate(tmp_path, monkeypatch):
    from manager import review_threads
    threads = ReviewThreads(tmp_path / 'reviews.sqlite3')
    threads.remember('cli_bot', 'om_original', 'oc_backend', {
        'title': '示例角色控制', 'repository': 'demo-service', 'branch': '1221', 'story_id': 123456,
        'findings': [{'title': '查询范围', 'path': 'query.java'}]})
    threads.ignore_issues({'app_id': 'cli_bot', 'original_id': 'om_original'}, {1})
    monkeypatch.setattr(review_threads, 'ReviewThreads', lambda: threads)
    settings = Settings(_env_file=None, FEISHU_APP_ID='cli_bot', MANAGER_API_TOKEN='test-secret',
                        MANAGER_DATABASE_URL='sqlite:///' + (tmp_path / 'manager.db').as_posix())
    client = TestClient(create_app(settings))
    path = '/v1/review-status/123456?repository=demo-service'
    assert client.get(path).status_code == 401
    response = client.get(path, headers={'Authorization': 'Bearer test-secret'})
    assert response.status_code == 200
    body = response.json()
    assert body['discussions'][0]['issues'][0]['status'] == '无需修改'
    assert '非代码已修复' in body['note']
    assert client.get('/v1/review-status/0', headers={'Authorization': 'Bearer test-secret'}).status_code == 422


def test_migrates_legacy_reply_rows_without_inventing_sender_or_timestamp(tmp_path):
    file = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(file) as db:
        db.execute('''CREATE TABLE review_jobs(app_id TEXT,message_id TEXT,chat_id TEXT,context TEXT,
                   result TEXT,sent INTEGER,next_attempt REAL,command TEXT,original_id TEXT,
                   PRIMARY KEY(app_id,message_id))''')
        db.execute("INSERT INTO review_jobs VALUES('a','om_reply','oc_chat','{}','已记录无需修改',1,1234,'第1项无需修改','om_root')")
    store = ReviewThreads(file)
    store.remember('a', 'om_root', 'oc_chat', {'findings': [{'title': '问题'}]})
    row = store.status('a', 'om_root')['replies'][0]
    assert row['sender_id'] == '' and row['received_at'] == 0
