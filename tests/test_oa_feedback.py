from contextlib import closing
from unittest.mock import Mock

import pytest

from scripts import oa_feedback as feedback


@pytest.fixture
def db(tmp_path):
    with closing(feedback.ledger(tmp_path)) as connection:
        yield connection


def test_sources_include_followups_and_drafts_block_other_sessions(db, tmp_path):
    ticket = dict(number=111, body='oa-feedback-intake:v1 oa-feedback-source:lark:oc_demo:om_first',
                  state='open', labels=[], updated_at='2026-01-01T00:00:00Z')
    child = dict(ticket, number=112, body='oa-feedback-intake:v1 oa-feedback-source:github:CleverC2200/oa-approval/issues/111:part:v1')
    comments = [dict(issue_url='repo/issues/112', body='oa-feedback-source:lark:oc_demo:om_second')]
    draft = dict(number=113, title='fix', head={'ref': 'codex/oa-112-scope'}, state='open',
                 merged_at=None, draft=True, body='')
    issues = feedback.index_feedback([ticket, child], comments, [draft], 'oc_demo')
    assert issues[112]['sources'] == ['om_first', 'om_second']
    with pytest.raises(ValueError, match='existing_or_closed'):
        feedback.claim(db, 112, issues[112], 's1', 'codex/change')
    feedback.claim(db, 111, issues[111], 's1', 'codex/change')
    with closing(feedback.ledger(tmp_path)) as other:
        with pytest.raises(ValueError, match='already_claimed'):
            feedback.claim(other, 111, issues[111], 's2', 'codex/change2')
    assert feedback.claim(db, 111, issues[111], 's1', 'codex/change')['session'] == 's1'
    merged = dict(draft, state='closed', merged_at='now', body='Fixes #112')
    done = feedback.index_feedback([ticket, child], comments, [merged], 'oc_demo')
    assert feedback.audit(db, {}, done)['alerts'].count(['check_release_and_reply', 112, 113, 'om_second']) == 1


@pytest.mark.parametrize('failure', [False, True])
def test_handoff_is_durable_until_original_reply_is_verified(db, monkeypatch, failure):
    replies = []
    monkeypatch.setattr(feedback, 'thread', lambda *_: ('topic', replies))
    monkeypatch.setattr(feedback, 'release_proof', lambda pr: 'revision')
    delegate = Mock(return_value='private')
    monkeypatch.setattr(feedback, 'delegate', delegate)
    args = db, {}, 'om_first', 111, 112, '已修复。'
    assert feedback.deliver(*args)['status'] == 'preview'
    delegate.assert_not_called()
    if failure:
        delegate.side_effect = TimeoutError()
        with pytest.raises(TimeoutError):
            feedback.deliver(*args, send=True)
    else:
        assert feedback.deliver(*args, send=True)['status'] == 'awaiting_receipt'
    assert feedback.deliver(*args, send=True)['status'] == 'awaiting_receipt'
    assert feedback.audit(db, {}, {})['alerts'] == [['verify_only_no_resend', 111, 'om_first']]
    replies.append({'message_id': 'answer', 'content': '已修复。'})
    item, = feedback.audit(db, {}, {})['deliveries']
    assert item['reply'] == 'answer' and item['accepted'] is None
    assert feedback.deliver(*args, send=True)['status'] == 'confirmed'
    delegate.assert_called_once()


def test_reply_must_come_from_the_agent_in_the_original_group_and_topic(monkeypatch, db):
    root = dict(chat_id='group', message_id='om_first', thread_id='topic', thread_message_position='-1',
                deleted=False, sender={'id': 'reporter', 'sender_type': 'user', 'is_agent': False})
    reply = dict(root, message_id='answer', sender={'id': 'agent', 'is_agent': True}, content='已解决')
    messages = [root, dict(reply, chat_id='other'), dict(reply, thread_id='other'),
                dict(reply, sender={'id': 'someone'}), dict(reply, deleted=True)]
    monkeypatch.setattr(feedback, 'lark', lambda route, role, command, *args:
                        {'messages': [root] if command == '+messages-mget' else messages})
    args = db, {'group': 'group', 'agent': 'agent'}, 'om_first', 0, 0, '已解决'
    with pytest.raises(ValueError, match='receipt_mismatch'):
        feedback.deliver(*args, receipt='answer')
    messages.append(reply)
    assert feedback.deliver(*args, receipt='answer')['status'] == 'confirmed'


def test_failed_main_check_stops_before_private_handoff(monkeypatch, db):
    monkeypatch.setattr(feedback, 'thread', lambda *_: ('topic', []))
    monkeypatch.setattr(feedback, 'require_production_main', lambda: None)
    monkeypatch.setattr(feedback, 'run', lambda *args: 'sha')
    monkeypatch.setattr(feedback, 'github', lambda path:
        {'merged': True, 'base': {'ref': 'main'}, 'merge_commit_sha': 'sha'} if path.startswith('pulls/')
        else {'workflow_runs': [{'head_sha': 'sha', 'name': 'quality', 'conclusion': 'failure'}]})
    with pytest.raises(ValueError, match='main_ci_unverified'):
        feedback.deliver(db, {}, 'om_first', 111, 112, '已上线', send=True)
    assert not feedback.audit(db, {}, {})['deliveries']


def test_only_verified_private_agent_receives_the_handoff(monkeypatch):
    route = {'operator': 'owner', 'profile': 'demo', 'agent': 'agent', 'private': 'private',
             'group': 'group', 'identity_receipt': 'identity'}
    monkeypatch.setattr(feedback, 'run', lambda *args:
                        '{"verified":true,"identities":{"user":{"openId":"owner"}}}')
    receipt = {'message_id': 'identity', 'chat_id': 'wrong', 'sender': {'id': 'agent'}, 'deleted': False}
    send = Mock(return_value={'messages': [receipt]})
    monkeypatch.setattr(feedback, 'lark', send)
    with pytest.raises(ValueError, match='private_recipient_unverified'):
        feedback.delegate(route, 'om_first', 'topic', '已确认', None, 'key')
    assert send.call_count == 1
    receipt['chat_id'] = 'private'
    send.side_effect = [{'messages': [receipt]}, {'chat_id': 'private', 'message_id': 'handoff'}]
    assert feedback.delegate(route, 'om_first', 'topic', '已确认', None, 'key') == 'handoff'
    assert send.call_args.args[1:5] == ('user', '+messages-send', '--chat-id', 'private')


def test_partial_delivery_needs_later_human_reply_to_continue_open_issue(db, monkeypatch):
    ticket = dict(state='open', open_prs=[], merged_prs=[112], sources=['om_first'])
    agent = dict(message_id='delivery', thread_message_position='2')
    human = dict(message_id='clarification', thread_message_position='1')
    monkeypatch.setattr(feedback, 'thread', lambda route, source, human=None:
                        ('topic', [agent]) if human is None else messages[human])
    messages = {'clarification': human}
    args = db, 111, ticket, 'session', 'codex/continue'
    options = dict(route={}, followup=('om_first', 'clarification'))
    with pytest.raises(ValueError, match='existing_or_closed_work'):
        feedback.claim(*args)
    with pytest.raises(ValueError, match='prior_delivery_unverified'):
        feedback.claim(*args, **options)
    db.execute("INSERT INTO deliveries(source,issue,pr,result,reply) VALUES('om_first',111,112,'交付','delivery')")
    db.commit()
    with pytest.raises(ValueError, match='later_human_reply_required'):
        feedback.claim(*args, **options)
    human['thread_message_position'] = '3'
    with pytest.raises(ValueError, match='prior_delivery_unverified'):
        feedback.claim(*args, route={}, followup=('om_other', 'clarification'))
    for state, prs in [('closed', []), ('open', [113])]:
        with pytest.raises(ValueError, match='existing_or_closed_work'):
            feedback.claim(db, 111, dict(ticket, state=state, open_prs=prs), 'session', 'codex/continue', **options)
    assert feedback.claim(*args, **options)['issue'] == 111
    with pytest.raises(ValueError, match='already_claimed'):
        feedback.claim(db, 111, ticket, 'other', 'codex/parallel', **options)
    assert db.execute('SELECT accepted FROM deliveries').fetchone()[0] is None


@pytest.mark.parametrize('text', ['例' * 81, '一\n二', '@同事', 'HTTPS://example.org', '#123', '已上线'])
def test_new_reply_preview_and_send_reject_the_same_invalid_text(db, monkeypatch, text):
    monkeypatch.setattr(feedback, 'thread', lambda *_: ('topic', []))
    delegate = Mock()
    monkeypatch.setattr(feedback, 'delegate', delegate)
    for send in (False, True):
        reason = 'production_proof_required' if text == '已上线' else 'business_text_required'
        with pytest.raises(ValueError, match=reason):
            feedback.deliver(db, {}, 'om_first', 1, 0, text, send=send)
    delegate.assert_not_called()
    assert feedback.audit(db, {}, {})['deliveries'] == []


def test_limit_preview_keeps_the_ledger_empty_and_old_replies_remain_verifiable(db, monkeypatch):
    replies = []
    monkeypatch.setattr(feedback, 'thread', lambda *_: ('topic', replies))
    assert feedback.deliver(db, {}, 'om_first', 1, 0, '例' * 80)['status'] == 'preview'
    assert not feedback.audit(db, {}, {})['deliveries']
    db.execute("INSERT INTO deliveries(source,issue,pr,result) VALUES('om_first',1,0,'旧记录已上线')")
    db.commit()
    assert feedback.audit(db, {}, {})['alerts'] == [['verify_only_no_resend', 1, 'om_first']]
    replies.append(dict(message_id='verified', content='旧记录已上线'))
    assert feedback.audit(db, {}, {})['deliveries'][0]['reply'] == 'verified'


def test_topic_claim_and_receipts_distinguish_direct_and_inherited_sources(db, tmp_path):
    base = dict(state='open', labels=[], updated_at='2026-01-01T00:00:00Z')
    prefix = 'oa-feedback-intake:v1 oa-feedback-source:lark:oc_demo:'
    parent = ' oa-feedback-source:github:CleverC2200/oa-approval/issues/10:part:v1'
    items = [dict(base, number=10, body=prefix + 'om_a oa-feedback-source:lark:oc_demo:om_b'),
             dict(base, number=11, body=prefix + 'om_a' + parent),
             dict(base, number=12, body=prefix + 'om_b' + parent),
             dict(base, number=13, body=prefix + 'om_a')]
    issues = feedback.index_feedback(items, [], [], 'oc_demo')
    issues[10]['open_prs'] = [31]
    with pytest.raises(ValueError, match='same_source_pull_request:10'):
        feedback.claim(db, 11, issues[11], 's', 'codex/a', issues=issues)
    issues[10]['open_prs'] = []
    feedback.claim(db, 11, issues[11], 's', 'codex/a', issues=issues)
    with closing(feedback.ledger(tmp_path)) as other:
        with pytest.raises(ValueError, match='same_source_in_progress:11'):
            feedback.claim(other, 10, issues[10], 'other', 'codex/b')
        feedback.claim(other, 10, issues[10], 's', 'codex/a')
    db.execute('DELETE FROM claims WHERE issue=10')
    db.commit()
    feedback.claim(db, 12, issues[12], 'other', 'codex/b')
    db.execute("INSERT INTO deliveries(source,issue,pr,version,result,reply) VALUES('om_a',11,23,'v','结果','proof')")
    db.commit()
    issues[10]['merged_prs'] = [21, 22]
    issues[11]['merged_prs'] = [23]
    issues[13]['merged_prs'] = [24]
    report = feedback.audit(db, {}, issues)
    assert set(report['topics']['om_b']['issues']) == {10, 12}
    assert len(report['topics']['om_a']['compare']) == 2
    assert report['alerts'].count(['compare_existing_receipt', 'om_a']) == 1
    assert ['check_release_and_reply', 13, 24, 'om_a'] in report['alerts']
    assert ['check_release_and_reply', 10, 21, 'om_b'] in report['alerts']
    assert len(report['deliveries']) == 1 and report['deliveries'][0]['accepted'] is None
