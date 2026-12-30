from manager.iteration_review import select_iteration_branch
from manager.qa_code_watch import prepare


def test_unique_short_date_and_ambiguity():
    assert select_iteration_branch(['0115'], '20270115')['branch'] == '0115'
    assert select_iteration_branch(['iter-0115', 'feature-0115'], '20270115')['status'] == 'ambiguous'
    assert select_iteration_branch(['10115'], '20270115')['status'] == 'missing'
    assert select_iteration_branch(['0115', 'release-20270115'], '20270115')['branch'] == 'release-20270115'


def test_non_qa_does_not_read_repositories():
    assert prepare({'story_id': 123, 'state_name': '待上线'}, [{}])['status'] == 'waiting_for_qa'


def test_qa_without_unique_iteration_blocks():
    report = prepare({'story_id': 123, 'state_name': 'QA测试', 'iterations': []}, [{}])
    assert report['status'] == 'iteration_missing_or_ambiguous'


def test_branch_without_requirement_commit_is_not_ready(monkeypatch):
    monkeypatch.setattr('manager.qa_code_watch._remote_branches', lambda p: ['0115'])
    monkeypatch.setattr('manager.qa_code_watch._commits', lambda *a: [{'sha': 'a'*40, 'subject': 'other', 'body': ''}])
    monkeypatch.setattr('manager.qa_code_watch._git', lambda *a: 'a'*40)
    story = {'story_id': 123, 'story_name': '目标需求', 'state_name': 'QA测试', 'iterations': [{'name': 'DEMO-20270115'}]}
    repos = [{'name': 'backend', 'local_path': '.'}]
    assert prepare(story, repos)['status'] == 'code_not_located'
    monkeypatch.setattr('manager.qa_code_watch._commits', lambda *a: [{'sha': 'b'*40, 'subject': 'feat:123 目标需求', 'body': ''}])
    report = prepare(story, repos)
    assert report['status'] == 'review_input_ready'
    assert report['repositories'][0]['commits'][0]['sha'] == 'b'*40


def test_qa_falls_back_to_matching_emergency_branch(monkeypatch):
    primary = 'iter-web-I20270115'
    emergency = 'emergency-demo-web-I20270115'
    monkeypatch.setattr('manager.qa_code_watch._remote_branches', lambda p: [primary, emergency])
    monkeypatch.setattr('manager.qa_code_watch._commits', lambda path, branch: [
        {'sha': 'b'*40, 'subject': 'feat(R10001): 目标需求', 'body': ''}
    ] if branch == emergency else [])
    monkeypatch.setattr('manager.qa_code_watch._git', lambda *args: 'b'*40)
    story = {'story_id': 10001, 'state_name': '测试中', 'iterations': [{'name': 'DEMO-20270115'}]}
    report = prepare(story, [{'name': 'web', 'local_path': '.'}])
    assert report['status'] == 'review_input_ready'
    assert report['repositories'][0]['branch_selection']['branch'] == emergency
