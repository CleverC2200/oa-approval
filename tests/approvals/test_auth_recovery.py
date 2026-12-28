from functools import partial
import json
from pathlib import Path

import pytest

from apps.oa.approvals.client import query
from apps.oa.approvals.sources.auth import AuthFailure
from tests.approvals.review_fixtures import collect_for_review, completed_review
from tests.approvals.test_operations import collect, service


def review(app, run_id, task_id, opinion):
    info = collect_for_review(app, run_id, expected_task_id=task_id, agent_id=f'reviewer-{task_id}',
                              agent_workflow_key=app.store.get_task(task_id)['workflow_key'])
    return app.deliver(task_id, agent_id=f'reviewer-{task_id}', opinion=opinion, material_file=info['material_file'],
                       material_sha256=info['material_sha256'], review_assessment=completed_review(app, task_id))


def unavailable():
    raise AuthFailure('oa_auth_applytoken_failed', {'stage': 'applytoken'})


def interrupted(tmp_path, count=1, *, extra_material=None):
    app, api = service(tmp_path)
    api.rows = [dict(api.rows[0], request_id=str(101 + index)) for index in range(count)]
    api.node = '10'
    api.request_context = lambda rid: ({'requestId': rid, 'currentNodeId': api.node}, [])
    if count == 3:
        api.rows[0]['workflow_key'] = 'tpm_small_marketing_fee'

    def collector(rid, **options):
        row = next(row for row in api.rows if row['request_id'] == rid)
        return dict(collect(rid, **options), current_node_id=api.node, workflow_key=row['workflow_key'], **(extra_material or {}))

    app.collector = collector
    run = app.pending(hourly=True, batch_size=count)
    ids = [review(app, run['run_id'], task['id'], 'original')['review_id'] for task in run['tasks']]
    pending = api.pending_rows

    api.pending_rows = unavailable
    with pytest.raises(AuthFailure):
        app.submit(1, confirm_write=True)
    api.pending_rows = pending
    evidence = tmp_path / 'failure.json'
    evidence.write_text('{"error":"oa_auth_applytoken_failed"}')
    stop = dict(kind='execution_incomplete', reason='token unavailable', evidence_file=str(evidence),
                auth_write_review_ids=ids)
    return app, api, run['run_id'], stop


def status(app):
    return query(app.root, 'status', view='batch')['auth_recovery']


def test_auth_failure_recovers_trigger_and_waiting_reviews_once_in_fifo(tmp_path, monkeypatch):
    app, api, run, stop = interrupted(tmp_path, 3)
    app.close(run, stop=stop)
    assert [item['status'] for item in status(app)] == ['pending'] * 3
    start = partial(app.pending, hourly=True, recover_auth_workflows=['tpm_small_marketing_fee', 'travel_expense'])
    with monkeypatch.context() as patch:
        patch.setattr(api, 'pending_rows', unavailable)
        with pytest.raises(AuthFailure):
            start()
    assert all(item['recovery_count'] == 0 for item in status(app))
    for size, expected in [(1, [1]), (3, [2, 3])]:
        restored = start(batch_size=size)
        assert restored['batch']['task_ids'] == expected
        for task_id in expected:
            old = app.store.latest_review(task_id)
            fresh = review(app, restored['run_id'], task_id, 'new')
            assert old['id'] != fresh['review_id'] and Path(old['material_file']).is_file()
            assert app.submit(task_id, confirm_write=True)['status'] == 'submitted'
            assert app.submit(task_id, confirm_write=True)['status'] == 'submitted'
            assert app.inspect(task_id)['reviews'][0]['opinion'] == 'original'
            assert Path(old['material_file']).is_file()
        app.close(restored['run_id'])
        assert [i['task_id'] for i in status(app) if i['status'] == 'verified'] == expected
    assert start()['tasks'] == []
    assert api.posts == [('101', 'new'), ('102', 'new'), ('103', 'new')]


def test_auth_stop_requires_confirmed_failure_and_explicit_unwritten_reviews(tmp_path):
    app, api, run, stop = interrupted(tmp_path, 3)
    api.rows.pop(1)
    with pytest.raises(ValueError, match='submission_target_changed'):
        app.submit(2, confirm_write=True)
    api.rows.append(dict(api.rows[-1], request_id='102'))
    with pytest.raises(ValueError, match='auth_stop_unverified'):
        app.close(run, stop=stop)
    stop['auth_write_review_ids'].remove(2)
    app.submit(3)
    with pytest.raises(ValueError, match='auth_review_unverified'):
        app.close(run, stop=stop)
    with pytest.raises(ValueError, match='auth_stop_unverified'):
        app.close(run, stop=dict(stop, auth_write_review_ids=[2]))
    app.close(run, stop=dict(stop, auth_write_review_ids=[1]))
    for workflows in (None, ['general_expense']):
        held = app.pending(hourly=True, recover_auth_workflows=workflows)
        assert held['tasks'] == []
        assert {item['reason'] for item in status(app)} == {'auth_recovery_not_authorized', 'auth_evidence_missing'}
        app.close(held['run_id'])
    restored = app.pending(hourly=True, recover_auth_workflows=['travel_expense', 'tpm_small_marketing_fee'])
    assert [task['id'] for task in restored['tasks']] == [1]
    assert not api.posts


@pytest.mark.parametrize('change', ['node', 'file', 'form', 'evidence'])
def test_recovery_requires_unchanged_evidence_and_cannot_be_retried_automatically(tmp_path, change):
    app, api, run, stop = interrupted(tmp_path)
    app.close(run, stop=stop)
    start = partial(app.pending, hourly=True, recover_auth_workflows=['travel_expense'])
    restored = start()
    original = app.store.latest_review(1)
    if change == 'node':
        api.node = '11'
    if change == 'evidence':
        Path(original['material_file']).write_text('{}')
    collector = app.collector

    def changed(*args, **kwargs):
        result = collector(*args, **kwargs)
        if change == 'file':
            result['resources'][0]['local_readonly_path'].write_text('different')
        if change == 'form':
            result['declared_fields'][0]['value'] = '200'
        return result

    app.collector = changed
    with pytest.raises(ValueError, match='auth_recovery_(material|node)_changed|frozen_material_changed'):
        app.collect(restored['run_id'], expected_task_id=1)
    app.close(restored['run_id'])
    assert status(app)[0]['status'] == 'manual'
    assert query(tmp_path, 'status', view='batch')['recovery_candidates'] == []
    assert start(recovery_request_ids=['101'])['tasks'] == []
    assert status(app)[0]['recovery_count'] == 1
    assert app.store.latest_review(1) == original and not api.posts


def test_recovery_rechecks_node_and_stop_before_write_and_never_resends_unknown(tmp_path, monkeypatch):
    app, api, run, stop = interrupted(tmp_path)
    app.close(run, stop=stop)
    restored = app.pending(hourly=True, recover_auth_workflows=['travel_expense'])
    review(app, restored['run_id'], 1, 'fresh')
    api.node = '11'
    with pytest.raises(ValueError, match='auth_recovery_node_changed'):
        app.submit(1, confirm_write=True)
    api.node = '10'
    monkeypatch.setenv('OA_STOP_REQUESTED', 'yes')
    with pytest.raises(ValueError, match='user_stop'):
        app.submit(1, confirm_write=True)
    assert not api.posts and not app.inspect(1)['submissions']
    monkeypatch.delenv('OA_STOP_REQUESTED')

    def timeout(request_id, opinion):
        api.posts.append(request_id)
        raise TimeoutError

    api.submit_and_verify = timeout
    for _ in range(2):
        assert app.submit(1, confirm_write=True)['status'] == 'unknown'
    assert api.posts == ['101'] and status(app)[0]['status'] == 'postcheck'
    assert len(app.inspect(1)['submissions']) == 1


def test_interrupted_recollection_is_not_picked_up_as_ordinary_work(tmp_path):
    app, api, run, stop = interrupted(tmp_path)
    app.close(run, stop=stop)
    restored = app.pending(hourly=True, recover_auth_workflows=['travel_expense'])
    assert app.collect(restored['run_id'], expected_task_id=1)['status'] == 'prepared'
    app.close(restored['run_id'])
    assert app.pending(hourly=True, recover_auth_workflows=['travel_expense'])['tasks'] == []
    assert status(app)[0]['reason'] == 'recovery_exhausted' and not api.posts


def test_hourly_cli_rechecks_authorization_after_closed_owner(tmp_path, monkeypatch, capsys):
    import io
    import json
    import sys

    from apps.oa.approvals import cli, demo
    from tests.approvals.test_hourly import stopped_run_file

    app, api, run, stop = interrupted(tmp_path)
    app.close(run, stop=stop)
    proof = stopped_run_file(tmp_path, run, 'orphan_close_receipt')
    monkeypatch.setattr(demo, 'create_demo', lambda root: app)
    monkeypatch.setattr(sys, 'stdin', io.StringIO('{"operation":"finish"}\n'))
    assert cli.main(['--root', str(tmp_path), 'start', '--demo', '--hourly', '--workflow', 'travel_expense',
                     '--recover-auth-workflow', 'travel_expense', '--stopped-run-file', str(proof)]) == 0
    ready = json.loads(capsys.readouterr().out)
    closed = query(tmp_path, 'status', view='batch')['run']
    assert ready['recovered_run']['run_id'] == run
    assert ready['tasks'][0]['id'] == 1 and closed['status'] == 'closed'
    assert status(app)[0]['recovery_count'] == 0 and not api.posts


@pytest.mark.parametrize('change', ['timing_and_midnight', 'address', 'calendar_day', 'page', 'read_status', 'raw'])
def test_travel_recovery_compares_business_facts_across_midnight(tmp_path, change):
    def evidence(elapsed, labels):
        week = '1\n' + ''.join(f'{label}\t{day}\n' for day, label in enumerate(labels, 2)) + '初七'
        page = '出差今天\n日\t一\t二\t三\t四\t五\t六\n' + week
        hotel = json.dumps({'hotel_address': 'A', 'diagnostics': {'elapsed_ms': elapsed}})
        return dict(attachment_scan={'diagnostics': [{'stage': 'hotel_detail', 'elapsed_ms': elapsed, 'read_status': 'read'}]},
                    authority_facts=[dict(name='商旅页面内容', source='travel_platform', value=page),
                                     dict(name='商旅住宿订单详情', source='travel_platform', table='travel_order',
                                          value=hotel, raw_value=hotel)])

    data = evidence(120, ['初一', '今天', '明天', '后天', '初五', '初六'])
    app, api, run, stop = interrupted(tmp_path, extra_material=data)
    app.close(run, stop=stop)
    data.update(evidence(230, ['初一', '初二', '今天', '明天', '后天', '初六']))
    page, hotel = data['authority_facts']
    if change == 'address':
        hotel['value'] = hotel['value'].replace('A', 'B')
    if change == 'raw':
        hotel['raw_value'] = hotel['raw_value'].replace('A', 'B')
    if change == 'calendar_day':
        page['value'] = page['value'].replace('\t3', '\t4')
    if change == 'page':
        page['value'] = page['value'].replace('出差今天', '出差明天')
    if change == 'read_status':
        data['attachment_scan']['diagnostics'][0]['read_status'] = 'failed'
    restored = app.pending(hourly=True, recover_auth_workflows=['travel_expense'])
    if change == 'timing_and_midnight':
        review(app, restored['run_id'], 1, 'updated')
        saved = json.loads(Path(app.store.latest_review(1)['material_file']).read_text())
        assert saved['authority_facts'] == data['authority_facts']
        assert app.submit(1, confirm_write=True)['status'] == 'submitted'
        assert api.posts == [('101', 'updated')]
    else:
        with pytest.raises(ValueError, match='auth_recovery_material_changed'):
            app.collect(restored['run_id'], expected_task_id=1)
        assert not api.posts
    app.close(restored['run_id'])
