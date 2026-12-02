import json
from pathlib import Path

import pytest

from apps.oa.approvals import batch_materials
from apps.oa.approvals.collection import cache
from tests.approvals.review_fixtures import collect_for_review, completed_review, deliver_and_submit
from tests.approvals.test_operations import service


@pytest.mark.parametrize('handoff', [False, True])
def test_closed_collection_reruns_from_source_only_on_next_pending_snapshot(tmp_path, monkeypatch, handoff):
    app, api = service(tmp_path)
    collect = app.collector
    if handoff:
        api.rows.append({**api.rows[0], 'request_id': '102', 'received_at': '2026-10-22 10:00:00'})
    shared = tmp_path / 'external' / 'attachments.sqlite3'
    monkeypatch.setenv('OA_FINANCE_PREAUDIT_CACHE_DB', str(shared))
    cache.record_attachment_file(request_id='101', flow_key='travel_expense', resource_key='file-1', entry_json={'stale': True})

    def failing(request_id, *, attachment_root, **kwargs):
        attachment_root.mkdir(parents=True)
        (attachment_root / 'partial.txt').write_text('partial')
        raise RuntimeError('attachment_content_incomplete')

    app.collector = failing
    first = app.pending(batch_size=1, hourly=True)['run_id']
    with pytest.raises(RuntimeError, match='attachment_content_incomplete'):
        app.collect(first, expected_task_id=1)
    partial = next((tmp_path / 'materials' / '1').glob('*/attachments/partial.txt'))
    assert partial.is_file()
    assert app.collect(first, expected_task_id=1)['status'] == 'done'
    closed = app.close(first, handoff=handoff)
    assert closed['cleanup']['collection_cleanup']['collection_tasks'] == [1]
    assert not partial.exists()
    assert app.inspect(1)['collection_failure']['error'] == 'attachment_content_incomplete'
    assert app.store.get_task(1)['status'] == 'failed'

    def fresh(request_id, **kwargs):
        assert cache.latest_attachment_file('101', 'travel_expense', 'file-1') is None
        return collect(request_id, **kwargs)

    app.collector = fresh
    selection = {'continue_from': first} if handoff else {'batch_size': 1}
    second = app.pending(hourly=True, **selection)['run_id']
    material = app.collect(second, expected_task_id=1)
    assert material['status'] == 'prepared'
    assert Path(material['material_file']).parent != partial.parents[1]
    assert not api.posts


@pytest.mark.parametrize('recovery_kind', ['automatic', 'explicit', 'legacy'])
def test_failed_collection_recovery_does_not_restart_again(tmp_path, recovery_kind):
    from apps.oa.approvals.client import query

    app, api = service(tmp_path)
    api.rows.append({**api.rows[0], 'request_id': '102', 'received_at': '2026-10-22 10:00:00'})

    def failing(*args, **kwargs):
        raise RuntimeError('invoice_original_coverage_incomplete')

    app.collector = failing
    recovery_args = {'recovery_request_ids': ['101']} if recovery_kind == 'explicit' else {}
    for options in ({}, recovery_args):
        started = app.pending(batch_size=1, hourly=True, **options)
        assert started['batch']['task_ids'] == [1]
        with pytest.raises(RuntimeError, match='invoice_original_coverage_incomplete'):
            app.collect(started['run_id'], expected_task_id=1)
        assert app.close(started['run_id'])['status'] == 'closed'
    if recovery_kind == 'legacy':
        with app.store.connection:
            app.store.connection.execute("UPDATE runs SET summary_json=json_remove(summary_json,'$.recovery')")

    following = app.pending(batch_size=1, hourly=True)
    assert following['batch']['task_ids'] == [2]
    task = app.store.get_task(1)
    assert task['status'] == 'failed' and task['failure_count'] == 2
    public = query(tmp_path, 'status', run_id=following['run_id'], view='batch')
    assert public['recovery_candidates'] == []
    assert [item['task_id'] for item in public['isolated_failures']['items']] == [1]
    assert not api.posts
    app.close(following['run_id'])

    authorized = app.pending(batch_size=1, hourly=True, recovery_request_ids=['101'])
    assert authorized['batch']['task_ids'] == [1]


@pytest.mark.parametrize(('status_file', 'copy_group', 'hourly'), [
    ('status-final.json', 'frozen-evidence', True), ('closed.json', 'preserved', False),
])
def test_history_preview_and_execute_require_closed_owned_copies_and_verified_submission(tmp_path, status_file, copy_group, hourly):
    app, api = service(tmp_path)
    run = app.pending(batch_size=1, hourly=hourly)['run_id']
    collect_for_review(app, run, expected_task_id=1, agent_id='agent-a', agent_workflow_key='travel_expense')
    result = deliver_and_submit(app, 1, opinion='合成意见', confirm_write=True, review_assessment=completed_review(app, 1))
    assert result['status'] == 'submitted'
    app.close(run)

    batch = tmp_path / 'hourly-check-verified'
    kept_receipt = batch / 'finish.json'
    final = batch / status_file
    copy = batch / copy_group / '1' / 'case' / 'source.txt'
    copy.parent.mkdir(parents=True)
    copy.write_text('generated test copy')
    kept_receipt.write_text(json.dumps({'run_id': run, 'status': 'closed'}))
    final.write_text(json.dumps({'run': {'id': run, 'status': 'closed'}, 'owner': {'reachable': False}}))
    unknown = batch / 'preserve-900' / 'partial.txt'
    unknown.parent.mkdir()
    unknown.write_text('unowned test copy')
    foreign = tmp_path / 'hourly-check-uncertain' / 'preserve-1' / 'source.txt'
    foreign.parent.mkdir(parents=True)
    foreign.write_text('unverified batch copy')

    preview = batch_materials.cleanup(app.store, history=True, batch=batch)
    assert preview['files'] == 1 and preview['status'] == 'preview' and copy.is_file()
    result = batch_materials.cleanup(app.store, execute=True, history=True)
    assert result['files'] == 1
    assert not copy.exists() and kept_receipt.is_file() and final.is_file()
    assert unknown.is_file() and foreign.is_file()
    assert app.inspect(1)['submissions'][0]['status'] == 'submitted'
    assert len(api.posts) == 1
    assert batch_materials.cleanup(app.store, execute=True, history=True)['files'] == 0


def test_historical_collection_with_external_symlink_is_blocked(tmp_path):
    app, _ = service(tmp_path)
    run = app.pending()['run_id']
    task = app.store.claim(run, expected_task_id=1)['task']
    app.store.fail_collection(run, task['id'], 'RuntimeError:attachment_content_incomplete')
    app.store.close(run)
    root = tmp_path / 'materials'
    root.mkdir()
    external = tmp_path / 'outside'
    external.mkdir()
    sentinel = external / 'keep'
    sentinel.write_text('keep')
    (root / '1').symlink_to(external, target_is_directory=True)
    with app.store.connection:
        app.store.connection.execute("UPDATE tasks SET collection_restart=NULL WHERE id=1")
    result = batch_materials.cleanup(app.store, execute=True, history=True)
    assert result['status'] == 'partial' and result['blocked'] == ['materials/1']
    assert sentinel.is_file() and app.store.get_task(1)['collection_restart'] is None
