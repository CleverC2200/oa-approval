import json
from pathlib import Path
import subprocess
import sys

import pytest

from apps.oa.approvals import batch_materials, cli, material_copies, owner
from apps.oa.approvals.collection import cache
from apps.oa.approvals.review import file_digest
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
    ('status-final.json', 'retained-frozen', True), ('closed.json', 'preserved-materials', False),
])
def test_history_preview_and_execute_require_closed_owned_copies_and_verified_submission(tmp_path, status_file, copy_group, hourly):
    app, api = service(tmp_path)
    collect = app.collector

    def collect_hashed(*args, **kwargs):
        material = collect(*args, **kwargs)
        resource = material['resources'][0]
        resource['content_sha256'] = file_digest(resource['local_readonly_path'])
        return material

    app.collector = collect_hashed
    run = app.pending(batch_size=1, hourly=hourly)['run_id']
    collect_for_review(app, run, expected_task_id=1, agent_id='agent-a', agent_workflow_key='travel_expense')
    task = app.store.get_task(1)
    material = Path(task['material_file'])
    registered = material_copies.copy(app.store, run, 1, task['material_sha256'])
    registered_directory = Path(registered['directory'])
    frozen_bytes = material.read_bytes()
    attachment_bytes = (material.parent / 'attachments' / 'invoice.txt').read_bytes()
    result = deliver_and_submit(app, 1, opinion='合成意见', confirm_write=True, review_assessment=completed_review(app, 1))
    assert result['status'] == 'submitted'
    app.store.close(run)

    batch = tmp_path / ('hourly-check-verified' if hourly else 'manual-recovery-synthetic')
    kept_receipt = batch / 'finish.json'
    final = batch / status_file
    copy = batch / copy_group / '1' / 'material.json'
    copy.parent.mkdir(parents=True)
    copy.write_bytes(frozen_bytes)
    attachment = copy.parent / 'attachments' / 'invoice.txt'
    attachment.parent.mkdir()
    attachment.write_bytes(attachment_bytes)
    kept_receipt.write_text(json.dumps({'run_id': run, 'status': 'closed'}))
    final.write_text(json.dumps({'run': {'id': run, 'status': 'closed'}, 'owner': {'reachable': False}}))
    unknown = batch / 'preserve-900' / 'partial.txt'
    unknown.parent.mkdir()
    unknown.write_text('unowned test copy')
    foreign = tmp_path / 'hourly-check-uncertain' / 'preserve-1' / 'source.txt'
    foreign.parent.mkdir(parents=True)
    foreign.write_text('unverified batch copy')
    mismatch = batch / 'retained-originals' / '1' / 'material.json'
    mismatch.parent.mkdir(parents=True)
    mismatch.write_bytes(frozen_bytes + b'\n')
    other_run = app.store.start_run([], batch_size=0)
    app.store.close(other_run)
    crossed = tmp_path / 'hourly-check-crossed'
    foreign_version = crossed / 'retained-frozen' / '1' / 'material.json'
    foreign_version.parent.mkdir(parents=True)
    foreign_version.write_bytes(frozen_bytes)
    (crossed / 'finish.json').write_text(json.dumps({'run_id': other_run, 'status': 'closed'}))
    (crossed / 'status-final.json').write_text(json.dumps(
        {'run': {'id': other_run, 'status': 'closed'}, 'owner': {'reachable': False}}))

    def invoke(*args, code=0):
        process = subprocess.run([sys.executable, '-m', 'apps.oa', 'approvals', '--root', str(tmp_path),
                                  'cleanup', '--finished-runtime', *args], text=True, capture_output=True, timeout=15)
        assert process.returncode == code, process.stdout + process.stderr
        return json.loads(process.stdout)

    preview = invoke('--batch-directory', str(batch))
    assert preview['files'] == 2 and preview['status'] == 'preview' and copy.is_file() and attachment.is_file()
    assert set(preview['batch_copies'][0]['files']) == {str(path.relative_to(tmp_path)) for path in (copy, attachment)}
    assert {item['reason'] for item in preview['unprocessed_copies']} == {'frozen_bytes_differ', 'material_identity_missing'}
    result = invoke('--batch-directory', str(batch), '--execute', code=1)
    assert result['files'] == 2 and result['status'] == 'partial'
    assert not copy.exists() and not attachment.exists() and kept_receipt.is_file() and final.is_file()
    assert registered_directory.is_dir()
    result = invoke('--execute', code=1)
    assert result['files'] == registered['files'] and not registered_directory.exists()
    assert {'copy_run_mismatch', 'batch_close_unverified'} <= {item['reason'] for item in result['unprocessed_copies']}
    assert all(path.is_file() for path in (unknown, foreign, mismatch, foreign_version))
    assert app.inspect(1)['submissions'][0]['status'] == 'submitted'
    assert len(api.posts) == 1
    assert invoke('--execute', code=1)['files'] == 0
    empty = tmp_path / 'empty-batch'
    empty.mkdir()
    (empty / 'finish.json').write_bytes(kept_receipt.read_bytes())
    (empty / 'status-final.json').write_bytes(final.read_bytes())
    assert invoke('--batch-directory', str(empty))['status'] == 'no_candidates'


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


def test_finished_copies_keep_live_references_and_recover_after_closed_postcheck(tmp_path, monkeypatch, capsys):
    from apps.oa.approvals.operations import Approval

    app, api = service(tmp_path)
    api.rows.append({**api.rows[0], 'request_id': '102'})
    run = app.pending(batch_size=2)['run_id']
    first = collect_for_review(app, run, expected_task_id=1, agent_id='first', agent_workflow_key='travel_expense')
    copy = Path(material_copies.copy(app.store, run, 1, first['material_sha256'])['directory'])
    assert app.collect(run, expected_task_id=2)['status'] == 'prepared'
    following = app.store.get_task(2)
    kept_attachment = copy / 'attachments' / 'invoice.txt'
    frozen = json.loads(following['frozen_json'])
    frozen[str(kept_attachment)] = frozen[next(name for name in frozen if name.endswith('/invoice.txt'))]
    with app.store.connection:
        app.store.connection.execute('UPDATE tasks SET frozen_json=? WHERE id=2', (json.dumps(frozen),))

    def pending_receipt(*_args):
        return {'failure_code': 'writer_result_unknown'}

    monkeypatch.setattr(api, 'submit_and_verify', pending_receipt)
    assert deliver_and_submit(app, 1, opinion='合成意见', confirm_write=True,
                              review_assessment=completed_review(app, 1))['status'] == 'unknown'
    assert app.close(run)['cleanup']['copy_cleanup']['status'] == 'deferred'
    assert copy.is_dir()
    attempt = app.inspect(1)['submissions'][0]
    api.rows = [api.rows[1]]
    api.handled = [{'request_id': '101', 'handled_at': attempt['started_at']}]
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    monkeypatch.setattr(owner, 'load_source_policy', lambda: app.source_policy)
    monkeypatch.setattr(Approval, '_api', lambda self: api)
    assert cli.main(['--root', str(tmp_path), 'postcheck', '--task-id', '1']) == 0
    postcheck = json.loads(capsys.readouterr().out)
    assert postcheck['postcheck_done_hit'] is True
    assert postcheck['cleanup']['copy_cleanup']['unprocessed_copies'] == [
        {'path': str(kept_attachment.relative_to(tmp_path)), 'reason': 'shared_material_in_use'}]
    assert kept_attachment.is_file() and not (copy / 'material.json').exists()
    frozen.pop(str(kept_attachment))
    with app.store.connection:
        app.store.connection.execute('UPDATE tasks SET frozen_json=? WHERE id=2', (json.dumps(frozen),))
    assert cli.main(['--root', str(tmp_path), 'postcheck', '--task-id', '1']) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated['cleanup']['copy_cleanup']['files'] == 1
    assert not copy.exists() and len(app.inspect(1)['submissions']) == 1
