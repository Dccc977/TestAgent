import json
from types import SimpleNamespace

from config import Settings
from manager import feishu_rereview as review
from manager.review_threads import ReviewThreads


def event(message_id, parent, chat, *, sender='ou_frontend', chat_type='p2p', app_id='cli_bot'):
    return SimpleNamespace(header=SimpleNamespace(app_id=app_id), event=SimpleNamespace(
        sender=SimpleNamespace(sender_type='user', sender_id=SimpleNamespace(open_id=sender)),
        message=SimpleNamespace(message_id=message_id, parent_id=parent, root_id=None, chat_id=chat,
                                chat_type=chat_type, message_type='text', content='{"text":"已修复，复审"}'),
    ))


def test_accepts_only_linked_private_replies_and_deduplicates(tmp_path):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    store.remember('cli_bot', 'om_front', 'oc_front', {'repository': 'web'})
    store.remember('cli_bot', 'om_backend', 'sender:ou_backend', {'repository': 'api'})
    assert not review.accept_reply(store, 'cli_bot', event('om_wrong', 'om_front', 'oc_other'))
    assert not review.accept_reply(store, 'cli_bot', event('om_group', 'om_front', 'oc_front', chat_type='group'))
    assert not review.accept_reply(store, 'cli_bot', event('om_unknown', None, 'oc_other'))
    assert not review.accept_reply(store, 'cli_bot', event('om_impersonate', 'om_backend', 'oc_front'))
    assert review.accept_reply(store, 'cli_bot', event('om_frontreply', 'om_front', 'oc_front'))
    assert not review.accept_reply(store, 'cli_bot', event('om_frontreply', 'om_front', 'oc_front'))
    assert review.accept_reply(store, 'cli_bot', event('om_backreply', 'om_backend', 'oc_backend', sender='ou_backend'))
    assert json.loads(store.next_job('cli_bot')['context'])['repository'] == 'web'
    assert json.loads(store.next_job('cli_bot')['context'])['repository'] == 'api'
    assert store.next_job('cli_bot') is None


def test_private_command_without_quote_requires_one_owned_scope(tmp_path):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    ctx = {'line': 'DEMO', 'repository': 'web', 'story_id': 123, 'branch': '1209', 'base': 'older'}
    store.remember('cli_bot', 'om_first', 'sender:ou_frontend', ctx)
    store.remember('cli_bot', 'om_second', 'oc_front', {**ctx, 'base': 'latest'})
    assert not review.accept_reply(store, 'cli_bot', event('om_wrong', 'om_unrelated', 'oc_front'))
    assert review.accept_reply(store, 'cli_bot', event('om_direct', None, 'oc_front'))
    assert json.loads(store.next_job('cli_bot')['context'])['base'] == 'latest'
    store.remember('cli_bot', 'om_other', 'oc_front', {**ctx, 'story_id': 456})
    assert not review.accept_reply(store, 'cli_bot', event('om_ambiguous', None, 'oc_front'))


def test_job_delivers_only_as_reply_to_trigger_message(tmp_path, monkeypatch):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    store.remember('cli_bot', 'om_front', 'oc_front', {'repository': 'web'})
    review.accept_reply(store, 'cli_bot', event('om_frontreply', 'om_front', 'oc_front'))
    calls = []
    monkeypatch.setattr(review, 'rereview', lambda settings, catalog, store, ctx: ctx['repository'] + ' 复审')
    monkeypatch.setattr(review, 'reply', lambda _, message_id, text: not calls.append((message_id, text)))
    review.process_job(Settings(_env_file=None), SimpleNamespace(path=tmp_path / 'config.json'),
                       store, store.next_job('cli_bot'))
    assert calls == [('om_frontreply', 'web 复审')]
    assert store.next_job('cli_bot') is None


def test_mixed_intent_keeps_numbering_and_skips_only_marked_item(tmp_path, monkeypatch):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    settings = Settings(_env_file=None)
    catalog = SimpleNamespace(path=tmp_path / 'config.json')
    context = {'repository': 'web', 'findings': [{'title': '问题1'}, {'title': '问题2'}]}
    store.remember('cli_bot', 'om_front', 'oc_front', context)
    calls = []
    def rereview(*args):
        calls.append(args[-1]['ignored'])
        return '已复审剩余项'
    responses = []
    def reply(_, message_id, text):
        responses.append((message_id, text))
        return 'om_botanswer' + str(len(responses))
    monkeypatch.setattr(review, 'rereview', rereview)
    monkeypatch.setattr(review, 'reply', reply)
    assert store.enqueue('cli_bot', 'om_intro', 'oc_front', ['om_front'], command='研发评估第一条保留。1不需要修改，2改好了麻烦再过一眼')
    review.process_job(settings, catalog, store, store.next_job('cli_bot'))
    assert calls == [[1]] and '第 1 项后续跳过' in responses[0][1]
    assert store.enqueue('cli_bot', 'om_followup', 'oc_front', ['om_botanswer1'], command='有新提交，再看下')
    review.process_job(settings, catalog, store, store.next_job('cli_bot'))
    assert calls == [[1], [1]]
    assert store.enqueue('cli_bot', 'om_quiet', 'oc_front', ['om_front'], command='收到')
    review.process_job(settings, catalog, store, store.next_job('cli_bot'))
    assert len(responses) == 2


def test_intent_leaves_questions_and_unfinished_work_unmodified():
    settings = Settings(_env_file=None)
    for message in ('第1项不用改吗', '还没修好，先别复审', '谢谢'):
        intent = review.interpret(settings, message, [{'title': '问题1'}])
        assert not intent.rereview and not intent.ignored


def test_status_question_uses_recorded_decision_without_model_or_new_review(tmp_path, monkeypatch):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    context = {'title': '示例角色控制', 'repository': 'api', 'branch': '1221', 'story_id': 123,
               'findings': [{'title': '入职范围扩大', 'path': 'one.java'}, {'title': '角色查询', 'path': 'two.java'}]}
    store.remember('cli_bot', 'om_review', 'oc_front', context)
    store.enqueue('cli_bot', 'om_decision', 'oc_front', ['om_review'], sender_id='ou_developer',
                  command='第1项无需修改，第2项无需修改')
    replies = []
    monkeypatch.setattr(review, 'reply', lambda _, mid, text: replies.append((mid, text)) or 'om_ack')
    monkeypatch.setattr(review, 'rereview', lambda *_: (_ for _ in ()).throw(AssertionError('must not review')))
    settings = Settings(_env_file=None)
    catalog = SimpleNamespace(path=tmp_path / 'config.json')
    review.process_job(settings, catalog, store, store.next_job('cli_bot'))
    store.enqueue('cli_bot', 'om_status', 'oc_front', ['om_review'], command='这两个问题有没有修复')
    monkeypatch.setattr(review, 'interpret', lambda *_: (_ for _ in ()).throw(AssertionError('must not classify')))
    review.process_job(settings, catalog, store, store.next_job('cli_bot'))
    text = replies[-1][1]
    assert '1. 无需修改' in text and '2. 无需修改' in text
    assert '第1项无需修改，第2项无需修改' in text and '不等于代码已修复' in text
    assert '本次未重新拉取代码' in text
    state = store.status('cli_bot', 'om_review')
    assert state['replies'][0]['sender_id'] == 'ou_developer'
    assert state['replies'][0]['received_at'] > 0


def test_status_never_merges_apps_original_discussions_or_mismatched_checks(tmp_path):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    context = {'story_id': 123, 'repository': 'api', 'branch': '1221',
               'findings': [{'title': 'current', 'path': 'a.java'}],
               'code_checks': [{'index': 1, 'title': 'old', 'path': 'a.java', 'status': '已修复'}]}
    store.remember('a', 'om_1', 'oc_1', context)
    store.remember('a', 'om_2', 'oc_2', {**context, 'branch': 'other'})
    store.remember('b', 'om_1', 'oc_3', context)
    store.ignore_issues({'app_id': 'a', 'original_id': 'om_1'}, {1})
    assert store.status('a', 'om_1')['issues'][0]['status'] == '无需修改'
    assert store.status('a', 'om_2')['issues'][0]['status'] == '待核实'
    assert store.status('b', 'om_1')['issues'][0]['status'] == '待核实'
    assert len(store.statuses('a', 123, 'api')) == 2
    assert store.statuses('a', 999) == []


def test_status_includes_unfinished_developer_reply_even_when_no_ack_was_needed(tmp_path, monkeypatch):
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    store.remember('cli_bot', 'om_root', 'oc_front', {'findings': [{'title': '问题'}]})
    store.enqueue('cli_bot', 'om_unfixed', 'oc_front', ['om_root'], command='还没修好，先别复审')
    monkeypatch.setattr(review, 'reply', lambda *_: 'om_ack')
    review.process_job(Settings(_env_file=None), SimpleNamespace(path=tmp_path / 'config.json'),
                       store, store.next_job('cli_bot'))
    text = review.status_text(store, {'app_id': 'cli_bot', 'original_id': 'om_root', 'message_id': 'om_query'})
    assert '还没修好，先别复审' in text and '暂无已处理的后端回复' not in text


def test_status_query_intent_does_not_claim_fix_or_trigger_review():
    settings = Settings(_env_file=None)
    for text in ('后端有回复吗', '这两个问题有没有修复', '第1项是否已经修复？', '看看处理状态',
                 '这个Review修复了吗', '上次复审后，这两个问题修好了吗'):
        intent = review.interpret(settings, text, [{'title': '问题'}])
        assert intent.status_query and not intent.rereview and not intent.ignored
    assert review.interpret(settings, '已修复，帮我复审', [{'title': '问题'}]).rereview
    for text in ('帮我看一下修复状态', '请看下处理进度', '帮我看看后端有回复吗',
                 '请问上次复审后修好了吗', '请问复审后的处理状态', '帮我复审后的处理状态'):
        intent = review.interpret(settings, text, [{'title': '问题'}])
        assert intent.status_query and not intent.rereview


def test_unchanged_branch_fetches_exact_ref_without_reading_or_reviewing(tmp_path, monkeypatch):
    steps = []
    monkeypatch.setattr(review, 'repository_path', lambda *_: tmp_path)
    def git(path, *args, **kwargs):
        steps.append(args)
        return 'a' * 40 if args[0] == 'rev-parse' else ''
    monkeypatch.setattr(review, '_git', git)
    catalog = SimpleNamespace(path=tmp_path / 'config.json', list=lambda: [{'key': 'demo', 'repositories': [{'name': 'web'}]}])
    text = review.rereview(Settings(REVIEW_EXTERNAL_ALLOWED=True, _env_file=None), catalog, None, {
        'line': 'demo', 'repository': 'web', 'branch': 'iteration-1209', 'base': 'a'*40, 'title': '需求',
    })
    assert steps[1][-1] == '+refs/heads/iteration-1209:refs/remotes/origin/iteration-1209'
    assert len(steps) == 3 and '暂无新提交' in text


def test_changed_branch_loads_tms_cases_and_reuses_verified_result(tmp_path, monkeypatch):
    # This test exercises re-review/caching, not requirement heading discovery.
    monkeypatch.setattr(review, '_section_text', lambda content, title: content)
    store = ReviewThreads(tmp_path / 'store.sqlite3')
    monkeypatch.setattr(review, 'repository_path', lambda *_: tmp_path)
    old, new = 'a' * 40, 'b' * 40
    patch = 'diff --git a/web.ts b/web.ts\n--- a/web.ts\n+++ b/web.ts\n-oldCode();\n+latestCode();'
    def git(path, *args, **kwargs):
        if args[0] == 'rev-parse':
            return new
        if 'diff' in args:
            return patch
        if args[0] == 'show':
            return 'latestCode();'
        return ''
    monkeypatch.setattr(review, '_git', git)
    monkeypatch.setattr(review, 'read_feishu_doc_value', lambda *_a, **_kw: '需求\n最新规则')
    monkeypatch.setattr(review, 'read_cases', lambda _, story_id: [{'id': story_id, 'case_name': '主流程'}])
    calls = []
    def model(**kwargs):
        calls.append(json.loads(kwargs['input']))
        return SimpleNamespace(output_text=json.dumps({'previous': [
            {'index': 1, 'status': '已修复', 'title': '问题', 'path': 'web.ts', 'quote': 'latestCode();', 'detail': '已验证'},
        ], 'findings': [{'title': '伪造问题', 'path': 'web.ts', 'quote': 'oldCode();', 'detail': '已删除'}]}))
    monkeypatch.setattr(review, 'qa_client', lambda *_a, **_kw: (SimpleNamespace(responses=SimpleNamespace(create=model)), 'model'))
    catalog = SimpleNamespace(path=tmp_path / 'config.json', list=lambda: [{'key': 'demo', 'repositories': [{'name': 'web'}]}])
    context = {'line': 'demo', 'repository': 'web', 'branch': 'iteration-1209', 'base': old, 'title': '需求',
               'story_id': 123, 'requirement_url': 'wiki', 'files': ['web.ts'],
               'findings': [{'title': '原问题', 'path': 'web.ts', 'code_quote': 'oldCode();'}]}
    settings = Settings(REVIEW_EXTERNAL_ALLOWED=True, _env_file=None)
    result = review.rereview(settings, catalog, store, context)
    assert review.rereview(settings, catalog, store, context) == result
    assert len(calls) == 1 and calls[0]['cases'][0]['id'] == 123 and calls[0]['commit'] == new
    assert '已修复 · 原问题' in result and '新问题 0 项' in result and '伪造问题' not in result
    assert context['code_checks'][0]['status'] == '已修复'
    assert context['code_checks'][0]['commit'] == new
