from tests.approvals.review_fixtures import collect_for_review, deliver_and_submit
from tests.approvals.review_fixtures import completed_review
import json
from pathlib import Path
import subprocess
import sys

import pytest

from apps.oa.approvals import cli
from apps.oa.approvals.demo import create_demo


PROJECT = Path(__file__).resolve().parents[2]


def test_public_recovery_candidates_include_only_unsubmitted_failures_in_scope(tmp_path):
    from apps.oa.approvals.client import query

    app = create_demo(tmp_path)
    run = app.pending(batch_size=1)
    task = run['tasks'][0]
    collect_for_review(app, run['run_id'], agent_id='first', expected_task_id=task['id'], agent_workflow_key=task['workflow_key'])
    app.fail(run['run_id'], task['id'], 'synthetic_read_failure')
    original = app.store.get_task(task['id'])['material_file']
    app.close(run['run_id'])
    excluded = app.pending(workflows=['travel_expense'], batch_size=1)
    public = query(tmp_path, 'status', run_id=excluded['run_id'], view='batch')
    assert [candidate['request_id'] for candidate in public['recovery_candidates']] == [task['request_id']]
    app.close(excluded['run_id'])
    restored = app.pending(workflows=['travel_expense'], batch_size=1,
                           recovery_request_ids=[candidate['request_id'] for candidate in public['recovery_candidates']])
    fresh = collect_for_review(app, restored['run_id'], agent_id='new', expected_task_id=task['id'], agent_workflow_key=task['workflow_key'])
    assert fresh['material_file'] != original and Path(original).is_file()
    app.fail(restored['run_id'], task['id'], 'synthetic_recovery_still_failed')
    assert query(tmp_path, 'status', run_id=restored['run_id'], view='batch')['recovery_candidates'] == []
    app.close(restored['run_id'])
    later = app.pending(workflows=['travel_expense'])
    assert query(tmp_path, 'status', run_id=later['run_id'], view='batch')['recovery_candidates'] == []
    assert app.api.handled == []


def test_recovery_candidates_never_automatically_resend_an_attempted_submission(tmp_path):
    from apps.oa.approvals.client import query

    app = create_demo(tmp_path)
    run = app.pending(batch_size=1)
    task = run['tasks'][0]
    collect_for_review(app, run['run_id'], agent_id='first', expected_task_id=task['id'], agent_workflow_key=task['workflow_key'])
    app.writer = type('Rejected', (), {'submit_and_verify': lambda *args, **kwargs: {
        'submit_ok': False, 'done_hit': False, 'postcheck_done_hit': False, 'failure_code': 'writer_submit_rejected'}})()
    assert deliver_and_submit(app, task['id'], opinion='Synthetic', confirm_write=True,
                      review_assessment=completed_review(app, task['id']))['status'] == 'failed'
    public = query(tmp_path, 'status', run_id=run['run_id'], view='batch')
    assert public['recovery_candidates'] == []
    assert len(app.store.details(task['id'])['submissions']) == 1


def test_scope_exclusion_remains_visible_without_automatic_recovery(tmp_path):
    from apps.oa.approvals.client import query

    app = create_demo(tmp_path)
    run = app.pending(workflows=['general_expense'], batch_size=1)
    task = run['tasks'][0]
    collect_for_review(app, run['run_id'], agent_id='reviewer', expected_task_id=task['id'],
                       agent_workflow_key=task['workflow_key'])
    app.fail(run['run_id'], task['id'], 'scope_excluded_meeting_expense')
    app.close(run['run_id'])

    next_run = app.pending(workflows=['general_expense'], batch_size=1, hourly=True)
    public = query(tmp_path, 'status', run_id=next_run['run_id'], view='batch')
    assert public['recovery_candidates'] == []
    assert [(item['task_id'], item['reason']) for item in public['isolated_failures']['items']] == [
        (task['id'], 'scope_excluded_meeting_expense')]
    assert app.api.handled == []


def test_status_exposes_version_bound_read_progress_without_completing_review(tmp_path):
    from apps.oa.approvals.client import query
    from apps.oa.materials.read import read_page
    from apps.oa.materials.read_progress import save_progress

    app = create_demo(tmp_path)
    run = app.pending(batch_size=1)
    task = run['tasks'][0]
    collected = collect_for_review(app, run['run_id'], agent_id='reviewer', expected_task_id=task['id'],
                            agent_workflow_key=task['workflow_key'])
    material = Path(collected['material_file'])
    page = read_page(material, offset=0, page_chars=20)
    progress = material.parent / 'read-progress.json'
    save_progress(progress, page)
    status = query(tmp_path, 'status', run_id=run['run_id'], view='batch')
    entry = status['review_progress'][0]
    assert entry['task_id'] == task['id'] and entry['agent_id'] == 'reviewer'
    assert entry['status'] == 'recorded' and entry['coverage'] == 'supplied_ranges_only'
    assert entry['documents'] == entry['material_documents'] == 1
    assert 'material_ranges' not in entry
    assert json.loads(Path(entry['progress_file']).read_text())['documents'][0]['next_offset'] == 20
    assert status['batch']['inflight'] == 1
    assert app.store.get_task(task['id'])['status'] == 'reviewing'
    assert app.store.details(task['id'])['review_assessments'] == []
    assert app.api.handled == []


@pytest.mark.parametrize('held_status', ['preview', 'queued', 'reviewed'])
def test_reviewed_delivery_requires_scoped_authorization_and_fresh_collection(tmp_path, held_status):
    app = create_demo(tmp_path)
    try:
        first = app.pending(batch_size=1)
        task = first['tasks'][0]
        material = collect_for_review(app, first['run_id'], agent_id='first', expected_task_id=task['id'],
                               agent_workflow_key=task['workflow_key'])
        deliver_and_submit(app, task['id'], opinion='Original preview')
        app.store.set_status(task['id'], held_status)
        original_review = app.inspect(task['id'])['reviews']
        app.close(first['run_id'])
        with pytest.raises(ValueError, match='retry_reviewed_requires_request_ids'):
            app.pending(retry_reviewed=True)
        default = app.pending(request_ids=[task['request_id']], retry_failed=True)
        assert default['tasks'] == []
        app.close(default['run_id'])
        retry = app.pending(request_ids=[task['request_id']], retry_reviewed=True, batch_size=1)
        assert [item['id'] for item in retry['tasks']] == [task['id']]
        assert retry['tasks'][0]['status'] == 'queued'
        assert app.inspect(task['id'])['reviews'] == original_review
        assert app.inspect(task['id'])['submissions'] == []
        with pytest.raises(ValueError, match='task_not_reviewable'):
            deliver_and_submit(app, task['id'], opinion='Must collect again', confirm_write=True, review_assessment=completed_review(app, task['id']))
        fresh = collect_for_review(app, retry['run_id'], agent_id='retry', expected_task_id=task['id'],
                            agent_workflow_key=task['workflow_key'])
        assert fresh['material_file'] != material['material_file']
        assert deliver_and_submit(app, task['id'], opinion='Fresh review', confirm_write=True, review_assessment=completed_review(app, task['id']))['status'] == 'submitted'
        assert len(app.inspect(task['id'])['submissions']) == 1
    finally:
        app.store.connection.close()


@pytest.mark.parametrize('arguments', [
    ['--retry-reviewed', 'YES'],
    ['--retry-reviewed', 'YES', '--request-id', '101', '--continue-from', 'old'],
])
def test_reviewed_retry_cli_requires_explicit_selection(arguments):
    with pytest.raises(SystemExit) as error:
        cli.main(['start', *arguments])
    assert error.value.code == 2


def test_status_and_show_do_not_create_a_missing_root(tmp_path, capsys):
    root = tmp_path / 'missing'
    for operation in (['status'], ['show', '--task-id', '1']):
        assert cli.main(['--root', str(root), *operation]) == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'not_initialized'
        assert not root.exists()


def test_status_and_show_read_closed_facts_without_mutation(tmp_path, capsys):
    app = create_demo(tmp_path)
    started = app.pending()
    run_id = started['run_id']
    task_id = started['tasks'][0]['id']
    app.close(run_id)
    app.store.connection.close()
    files = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert cli.main(['--root', str(tmp_path), 'status']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['run']['id'] == run_id
    assert status['run']['status'] == 'closed'
    assert status['owner']['reachable'] is False
    assert status['summary'] == {'queued': 3}
    assert cli.main(['--root', str(tmp_path), 'show', '--task-id', str(task_id)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown['task']['id'] == task_id
    assert shown['reviews'] == shown['submissions'] == []
    assert {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file() and not path.name.endswith(('-wal', '-shm'))} == files


def test_finish_is_bound_to_current_run_and_closes_through_public_cli(tmp_path):
    process = subprocess.Popen([sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'start', '--demo'],
                               cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = process.stdout.readline()
        assert line, process.stderr.read()
        started = json.loads(line)
        base = [sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path)]
        wrong = subprocess.run([*base, 'finish', '--run-id', 'wrong'], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert wrong.returncode == 1
        assert json.loads(wrong.stdout)['error'] == 'run_mismatch'
        assert process.poll() is None
        status = subprocess.run([*base, 'status'], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert json.loads(status.stdout)['owner'] == {'reachable': True, 'run_id': started['run_id'],
                                                    'phase': 'running', 'collection': None, 'writer': None}
        finished = subprocess.run([*base, 'finish', '--run-id', started['run_id']], cwd=PROJECT, capture_output=True, text=True, timeout=10)
        assert finished.returncode == 0, finished.stderr + finished.stdout
        assert json.loads(finished.stdout)['status'] == 'closed'
        process.wait(timeout=5)
        assert process.returncode == 0, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_stdin_null_reports_failure_and_continues_to_the_next_request(tmp_path):
    result = subprocess.run(
        [sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'start', '--demo'],
        cwd=PROJECT, input='null\n{"operation":"status"}\n{"operation":"finish"}\n',
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    started, failed, status = [json.loads(line) for line in result.stdout.splitlines()]
    assert failed == {'status': 'failed', 'error': 'AttributeError'}
    assert status == {'run_id': started['run_id'], 'status': 'running',
                      'phase': 'running', 'collection': None, 'writer': None}
    assert not Path(started['socket']).exists()


def test_help_does_not_import_owner_collection_or_external_adapters():
    script = '''import importlib.abc
import runpy
import sys

class LocalHelpOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'apps.oa.approvals.owner', 'apps.oa.approvals.operations'} or fullname.startswith(('apps.oa.approvals.sources', 'apps.oa.approvals.collection')):
            raise AssertionError('help imported approval runtime or external adapters')

sys.meta_path.insert(0, LocalHelpOnly())
sys.argv = ['approvals', '--help']
runpy.run_module('apps.oa.approvals', run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=PROJECT, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'start' in result.stdout and 'preview' in result.stdout


def test_batch_status_separates_frozen_prefix_from_outside_queue(tmp_path, capsys):
    app = create_demo(tmp_path)
    started = app.pending(batch_size=2)
    run_id = started['run_id']
    first, second, outside = [task['id'] for task in started['tasks']]
    app.store.claim(run_id,  expected_task_id=first,
                    )
    assert cli.main(['--root', str(tmp_path), 'status', '--run-id', run_id, '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['batch'] == {
        'mode': 'frozen', 'size': 2, 'task_ids': [first, second], 'total': 2,
        'queued': 1, 'inflight': 1, 'terminal': 0, 'remaining': 2, 'queue_exhausted': False,
        'summary': {'preparing': 1, 'queued': 1}, 'outside_count': 1,
        'outside_summary': {'queued': 1},
    }
    assert status['next_candidate'] == {
        'id': second, 'request_id': '90002', 'workflow_key': 'business_entertainment',
        'received_at': '2026-10-22 10:01:00', 'status': 'queued',
    }
    app.fail(run_id, first, 'read_failed')
    app.collect(run_id, expected_task_id=second)
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    inflight = json.loads(capsys.readouterr().out)
    assert inflight['next_candidate'] is None
    assert inflight['batch']['inflight'] == 1
    assert inflight['batch']['queue_exhausted'] is False
    app.fail(run_id, second, 'read_failed')
    app.close(run_id)
    app.store.connection.close()
    files = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    closed = json.loads(capsys.readouterr().out)
    assert closed['batch']['remaining'] == 0
    assert closed['batch']['queue_exhausted'] is True
    assert closed['batch']['outside_count'] == 1
    assert closed['batch']['terminal'] == 2
    assert closed['next_candidate'] is None
    assert closed['owner'] == {'reachable': False}
    assert {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*')
            if path.is_file() and not path.name.endswith(('-wal', '-shm'))} == files
    assert cli.main(['--root', str(tmp_path), 'status']) == 0
    default = json.loads(capsys.readouterr().out)
    assert default['summary'] == {'failed': 2, 'queued': 1}
    assert [task['id'] for task in default['tasks']] == [first, second, outside]
    assert set(default) == {'status', 'run', 'summary', 'tasks', 'owner'}


def test_batch_status_reports_actual_agent_generation_and_fifo_candidate(tmp_path, capsys):
    app = create_demo(tmp_path)
    template = app.api.rows[0]
    app.api.rows = [{**template, 'request_id': str(value)} for value in range(108, 100, -1)]
    started = app.pending(batch_size=7)
    run_id = started['run_id']
    task_ids = [task['id'] for task in started['tasks']]
    for task_id in task_ids[:5]:
        collect_for_review(app, run_id, expected_task_id=task_id, agent_id='actual-native-generation-1',
                           agent_workflow_key='travel_expense')
        app.fail(run_id, task_id, 'read_failed')
    collect_for_review(app, run_id, expected_task_id=task_ids[5], agent_id='actual-native-generation-2',
                       agent_workflow_key='travel_expense')
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['agents'] == [
        {'agent_id': 'actual-native-generation-1', 'workflow_keys': ['travel_expense'],
         'claimed_count': 5, 'inflight_task_ids': [], 'busy': False},
        {'agent_id': 'actual-native-generation-2', 'workflow_keys': ['travel_expense'],
         'claimed_count': 1, 'inflight_task_ids': [task_ids[5]], 'busy': True},
    ]
    assert {key: status['capacity'][key] for key in ('inflight', 'available', 'limit')} == {'inflight': 1, 'available': 2, 'limit': 3}
    assert status['next_candidate']['request_id'] == '107'
    assert status['batch']['outside_count'] == 1
    assert collect_for_review(app, run_id, expected_task_id=task_ids[6], agent_id='actual-native-generation-2',
                              agent_workflow_key='travel_expense')['reason'] == 'agent_busy'
    assert collect_for_review(app, run_id, expected_task_id=task_ids[6], agent_id='actual-native-generation-1',
                              agent_workflow_key='travel_expense')['status'] == 'reviewing'


def record_submission(store, task_id, *, status=None, result=None, opinion='合成意见'):
    from apps.oa.approvals.store import encoded, now

    task = store.get_task(task_id)
    with store.connection:
        store.connection.execute("UPDATE tasks SET material_file='synthetic-material.json',material_sha256='synthetic-digest',frozen_json='{}' WHERE id=?", (task_id,))
        store.connection.execute("INSERT OR IGNORE INTO reviews(task_id,run_id,opinion,recognition_json,material_sha256,material_file,frozen_json,created_at) VALUES (?,?,?,'null','synthetic-digest','synthetic-material.json','{}',?)",
                                 (task_id, task['last_run_id'], opinion, now()))
        review_id = store.connection.execute('SELECT id FROM reviews WHERE task_id=? AND opinion=?', (task_id, opinion)).fetchone()[0]
        cursor = store.connection.execute("INSERT INTO submissions(task_id,review_id,run_id,started_at,status,result_json,completed_at) VALUES (?,?,?,?,?,?,?)",
            (task_id, review_id, task['last_run_id'], now(), status or 'started', encoded(result or {}), now() if status else None))
        store.connection.execute('UPDATE tasks SET status=? WHERE id=?', (status or 'submitting', task_id))
        if status == 'unknown':
            store.connection.execute("UPDATE runs SET status='blocked' WHERE id=?", (task['last_run_id'],))
    return cursor.lastrowid


@pytest.mark.parametrize('handled', [True, False])
@pytest.mark.parametrize('stale_socket', [False, True])
@pytest.mark.parametrize('prior_close', ['closed', 'legacy_blocked', 'interrupted'])
def test_postcheck_reconciles_closed_owner_without_resubmitting(tmp_path, monkeypatch, capsys, request,
                                                               handled, stale_socket, prior_close):
    import socket

    from apps.oa.approvals import owner
    from apps.oa.approvals.client import socket_path
    from apps.oa.approvals.operations import Approval

    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    app = create_demo(tmp_path / 'round')
    started = app.pending(batch_size=1)
    task = started['tasks'][0]
    record_submission(app.store, task['id'], status='unknown')
    submission = app.store.details(task['id'])['submissions'][0]
    evidence = app.root / 'readback.json'
    evidence.write_text('{}', encoding='utf-8')
    stop = {'kind': 'execution_incomplete', 'reason': 'Synthetic unknown submission', 'evidence_file': str(evidence)}
    if prior_close != 'interrupted':
        app.close(started['run_id'], stop=stop)
    else:
        with app.store.connection:
            app.store.connection.execute('UPDATE runs SET ended_at=? WHERE id=?',
                                         (submission['started_at'], started['run_id']))
    closed_summary = app.store.run(started['run_id'])['summary_json']
    closed_at = app.store.run(started['run_id'])['ended_at']
    if prior_close == 'legacy_blocked':
        with app.store.connection:
            app.store.connection.execute("UPDATE runs SET status='blocked' WHERE id=?", (started['run_id'],))
    if stale_socket:
        path = socket_path(app.root)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.bind(str(path))
        request.addfinalizer(lambda: path.unlink(missing_ok=True))
    if handled:
        app.api.rows = [row for row in app.api.rows if row['request_id'] != task['request_id']]
        app.api.handled = [{'request_id': task['request_id'], 'handled_at': submission['started_at']}]
    reads = []

    def api(_self):
        reads.append('read')
        return app.api

    def submit(*args, **kwargs):
        pytest.fail('postcheck must not send a submission')

    monkeypatch.setattr(Approval, '_api', api)
    monkeypatch.setattr(app.api, 'submit_and_verify', submit)
    assert cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task['id'])]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == ('submitted' if handled else 'unknown')
    assert result['submit_ok'] is handled
    assert result['done_hit'] is handled
    assert result['postcheck_done_hit'] is handled
    is_closed = prior_close == 'closed' or (prior_close == 'legacy_blocked' and handled)
    assert app.store.run(started['run_id'])['status'] == ('closed' if is_closed else 'blocked')
    assert app.store.run(started['run_id'])['ended_at'] == closed_at
    assert app.store.latest_run()['id'] == started['run_id']
    assert len(app.store.details(task['id'])['submissions']) == 1
    if handled and is_closed:
        assert cli.main(['--root', str(app.root), 'status', '--view', 'batch']) == 0
        status = json.loads(capsys.readouterr().out)
        assert status['batch']['outside_count'] > 0
        assert status['closeout']['complete'] is True
        assert status['runtime_unresolved'] == []
        assert status['alerts'] == [{'code': 'batch_stopped_early', 'severity': 'warning'}]
        assert status['execution']['status'] == 'success'
        assert status['execution']['verified_count'] == 1
        assert status['execution']['unknown_count'] == 0
        assert status['execution']['archive_eligible'] is False
        assert status['execution']['stop'] == json.loads(closed_summary)['execution']['stop']
        assert app.store.run(started['run_id'])['summary_json'] == closed_summary
    if handled:
        reads.clear()
        assert cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task['id'])]) == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'submitted'
        assert not reads
    app.store.connection.close()


@pytest.mark.parametrize('locked', ['round', 'shared'])
def test_postcheck_without_owner_respects_existing_locks(tmp_path, monkeypatch, capsys, locked):
    from apps.oa.approvals import owner
    from apps.oa.approvals.operations import Approval

    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    app = create_demo(tmp_path / 'round')
    started = app.pending()
    task_id = started['tasks'][0]['id']
    record_submission(app.store, task_id, status='unknown')
    app.close(started['run_id'])
    before = app.store.details(task_id)
    monkeypatch.setattr(Approval, '_api', lambda self: pytest.fail('locked postcheck must not read OA'))
    directory = app.root if locked == 'round' else owner.PROJECT_ROOT / 'runtime'
    with owner.round_lock(directory):
        assert cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task_id)]) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'BlockingIOError'
    assert app.store.details(task_id) == before
    app.store.connection.close()


def test_postcheck_without_owner_preserves_unknown_when_read_fails(tmp_path, monkeypatch, capsys):
    from apps.oa.approvals import owner
    from apps.oa.approvals.operations import Approval

    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    app = create_demo(tmp_path / 'round')
    started = app.pending()
    task_id = started['tasks'][0]['id']
    record_submission(app.store, task_id, status='unknown')
    app.close(started['run_id'])
    before = app.store.details(task_id)

    def unavailable(_self):
        raise RuntimeError('controlled_read_failure')

    monkeypatch.setattr(Approval, '_api', unavailable)
    assert cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task_id)]) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'controlled_read_failure'
    assert app.store.details(task_id) == before
    app.store.connection.close()


def test_postcheck_without_owner_requires_published_main_before_reading(tmp_path, monkeypatch, capsys):
    from apps.oa.approvals import owner
    from apps.oa.approvals.operations import Approval

    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    app = create_demo(tmp_path / 'round')
    task_id = app.pending()['tasks'][0]['id']
    record_submission(app.store, task_id, status='unknown')
    before = app.store.details(task_id)

    def refuse_main():
        raise ValueError('production_main_not_synced')

    monkeypatch.setattr(owner, 'require_production_main', refuse_main)
    monkeypatch.setattr(Approval, '_api', lambda self: pytest.fail('unpublished code must not read OA'))
    assert cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task_id)]) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'production_main_not_synced'
    assert app.store.details(task_id) == before
    app.store.connection.close()


@pytest.mark.parametrize('current_state', ['pending', 'changed', 'handled', 'conflicting', 'wrong_attempt'])
def test_explicit_no_write_confirmation_keeps_history_and_checks_current_target(tmp_path, monkeypatch, capsys, current_state):
    from apps.oa.approvals import owner
    from apps.oa.approvals.operations import Approval

    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    app = create_demo(tmp_path / 'round')
    started = app.pending()
    task = started['tasks'][0]
    record_submission(app.store, task['id'], status='unknown', result={'failure_code': 'writer_result_unknown'})
    before = app.store.details(task['id'])
    if current_state == 'changed':
        app.api.rows[0]['received_at'] = '2026-10-23 09:00:00'
    if current_state in {'handled', 'conflicting'}:
        app.api.handled = [{'request_id': task['request_id'], 'handled_at': before['submissions'][0]['started_at']}]
        if current_state == 'handled':
            app.api.rows = app.api.rows[1:]
    monkeypatch.setattr(Approval, '_api', lambda self: app.api)
    monkeypatch.setattr(app.api, 'submit_and_verify', lambda *a, **k: pytest.fail('confirmation must not submit'))
    code = cli.main(['--root', str(app.root), 'postcheck', '--task-id', str(task['id']),
                     '--confirm-not-written', 'YES', '--confirmation-note', '用户已明确确认未提交成功',
                     '--expected-submission-id', str(before['submissions'][0]['id'] + (current_state == 'wrong_attempt'))])
    result = json.loads(capsys.readouterr().out)
    after = app.store.details(task['id'])
    if current_state in {'changed', 'conflicting', 'wrong_attempt'}:
        assert code == 1
        assert result['error'] == {'wrong_attempt': 'confirmation_submission_changed'}.get(current_state, 'confirmation_target_changed')
        assert after == before
    else:
        assert code == 0
        assert result['status'] == ('failed' if current_state == 'pending' else 'submitted')
        assert len(after['submissions']) == 1
        if current_state == 'handled':
            assert after['reviews'][0]['opinion'] == before['reviews'][0]['opinion']
            assert after['task']['material_json'] is None
            assert json.loads(after['submissions'][0]['result_json'])['postcheck_done_hit']
        if current_state == 'pending':
            assert after['reviews'] == before['reviews']
            receipt = json.loads(after['submissions'][0]['result_json'])
            assert receipt['failure_code'] == 'user_confirmed_not_written'
            assert receipt['confirmation_note'] == '用户已明确确认未提交成功'
            assert receipt['previous_result'] == {'failure_code': 'writer_result_unknown'}
            assert cli.main(['--root', str(app.root), 'status', '--view', 'batch']) == 0
            acceptance = json.loads(capsys.readouterr().out)['acceptance']
            assert acceptance['all_verified'] is False
            assert acceptance['verified_attempt_count'] == 0
            assert cli.main(['--root', str(app.root), 'finish', '--run-id', started['run_id'], '--orphaned']) == 0
            assert json.loads(capsys.readouterr().out)['status'] == 'closed'
            assert acceptance['tasks'][0]['submissions'][0]['resolved'] is True
            fresh = app.pending(request_ids=[task["request_id"]], retry_failed=True)
            assert fresh['run_id'] != started['run_id']
            assert app.store.get_task(task['id'])['status'] == 'queued'
    app.store.connection.close()


@pytest.mark.parametrize('arguments', [
    ['--confirm-not-written', 'YES'],
    ['--confirm-not-written', 'YES', '--confirmation-note', '本次确认'],
    ['--confirm-not-written', 'YES', '--expected-submission-id', '1'],
    ['--confirmation-note', '本次确认'],
    ['--expected-submission-id', '-1'],
])
def test_no_write_confirmation_requires_complete_explicit_arguments(tmp_path, arguments):
    root = tmp_path / 'missing'
    with pytest.raises(SystemExit) as caught:
        cli.main(['--root', str(root), 'postcheck', '--task-id', '1', *arguments])
    assert caught.value.code == 2
    assert not root.exists()


def test_batch_status_acceptance_uses_scoped_receipts_and_exposes_unresolved_and_duplicate_attempts(tmp_path, capsys):
    app = create_demo(tmp_path)
    template = app.api.rows[0]
    app.api.rows = [{**template, 'request_id': str(value)} for value in range(101, 105)]
    old = app.pending(batch_size=4)
    first_id = old['tasks'][0]['id']
    verified = {'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True}
    old_attempt = record_submission(app.store, first_id, status='submitted', result=verified)
    app.store.set_status(first_id, 'reviewed')
    app.close(old['run_id'])
    current = app.pending(batch_size=3)
    run_id = current['run_id']
    first, second, third, outside = [task['id'] for task in current['tasks']]
    submitted = record_submission(app.store, first, status='submitted', result=verified)
    app.store.set_status(first, 'reviewed')
    duplicate = record_submission(app.store, first, status='submitted', result=verified)
    unknown = record_submission(app.store, second, status='unknown', result={
        'submit_ok': True, 'done_hit': False, 'postcheck_done_hit': False,
        'failure_code': 'writer_postcheck_timeout'})
    unfinished = record_submission(app.store, third)
    record_submission(app.store, outside, status='submitted', result=verified)
    app.close(run_id)
    app.store.connection.close()
    assert cli.main(['--root', str(tmp_path), 'status', '--run-id', run_id, '--view', 'batch']) == 0
    acceptance = json.loads(capsys.readouterr().out)['acceptance']
    assert {key: value for key, value in acceptance.items() if key != 'tasks'} == {
        'task_count': 3, 'attempt_count': 4, 'verified_attempt_count': 2,
        'unknown_attempt_count': 1, 'unfinished_attempt_count': 1, 'unverified_attempt_count': 2,
        'duplicate_attempt_count': 1, 'tasks_with_verified_submission': 1,
        'tasks_without_verified_submission': 2, 'all_verified': False,
    }
    first_facts, second_facts, third_facts = acceptance['tasks']
    assert [item['task_id'] for item in acceptance['tasks']] == [first, second, third]
    assert [item['id'] for item in first_facts['submissions']] == [submitted, duplicate]
    assert old_attempt not in [item['id'] for item in first_facts['submissions']]
    assert first_facts['verified_attempt_count'] == 2
    assert first_facts['duplicate_attempt_count'] == 1
    assert first_facts['submissions'][0]['review_id'] == 1
    assert first_facts['submissions'][0]['verified'] is True
    assert second_facts['submissions'][0]['id'] == unknown
    assert second_facts['submissions'][0]['submit_ok'] is True
    assert second_facts['submissions'][0]['postcheck_done_hit'] is False
    assert second_facts['submissions'][0]['failure_code'] == 'writer_postcheck_timeout'
    assert second_facts['submissions'][0]['verified'] is False
    assert second_facts['unknown_attempt_count'] == 1
    assert third_facts['submissions'][0]['id'] == unfinished
    assert third_facts['submissions'][0]['completed_at'] is None
    assert third_facts['submissions'][0]['postcheck_done_hit'] is None
    assert third_facts['unfinished_attempt_count'] == 1
    assert cli.main(['--root', str(tmp_path), 'status', '--run-id', old['run_id'], '--view', 'batch']) == 0
    old_acceptance = json.loads(capsys.readouterr().out)['acceptance']
    assert old_acceptance['attempt_count'] == 1
    assert old_acceptance['tasks'][0]['submissions'][0]['id'] == old_attempt


def test_unbounded_status_requires_verification_facts_even_when_tasks_are_submitted(tmp_path, capsys):
    app = create_demo(tmp_path)
    started = app.pending()
    first, second, third = [task['id'] for task in started['tasks']]
    verified = {'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True}
    record_submission(app.store, first, status='submitted', result=verified, opinion='请退回补充材料。')
    record_submission(app.store, second, status='submitted', result={'submit_ok': True})
    record_submission(app.store, third, status='submitted', result={**verified, 'fields_match': False})
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['batch']['mode'] == 'all_queue'
    assert status['batch']['size'] is None
    assert status['batch']['outside_count'] == 0
    assert status['batch']['queue_exhausted'] is True
    assert status['next_candidate'] is None
    assert status['acceptance']['verified_attempt_count'] == 1
    assert status['acceptance']['unverified_attempt_count'] == 2
    assert status['acceptance']['all_verified'] is False
    record = status['acceptance']['tasks'][0]
    assert record['verified_attempt_count'] == 1
    assert 'business_approved' not in record


def test_batch_status_does_not_create_a_missing_root(tmp_path, capsys):
    root = tmp_path / 'missing'
    assert cli.main(['--root', str(root), 'status', '--view', 'batch']) == 0
    assert json.loads(capsys.readouterr().out) == {'status': 'not_initialized'}
    assert not root.exists()


def test_batch_queue_exhaustion_keeps_unknown_submission_blocked(tmp_path, capsys):
    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    record_submission(app.store, started['tasks'][0]['id'], status='unknown', result={
        'submit_ok': True, 'done_hit': False, 'postcheck_done_hit': False})
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['batch']['queue_exhausted'] is True
    assert 'complete' not in status['batch']
    assert status['batch']['summary'] == {'unknown': 1}
    assert status['run']['status'] == 'blocked'
    assert status['acceptance']['unknown_attempt_count'] == 1
    assert status['acceptance']['all_verified'] is False


def test_overseas_acceptance_requires_explicit_field_verification(tmp_path, capsys):
    app = create_demo(tmp_path)
    run_id = app.store.start_run([
        {'request_id': str(value), 'received_at': '2026-10-22 10:00:00', 'workflow_key': 'overseas_invoice'}
        for value in range(101, 104)], batch_size=3)
    verified = {'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True}
    for task, fields in zip(app.store.tasks(run_id), [{}, {'fields_match': False}, {'fields_match': True}]):
        record_submission(app.store, task['id'], status='submitted', result={**verified, **fields})
    assert cli.main(['--root', str(tmp_path), 'status', '--run-id', run_id, '--view', 'batch']) == 0
    acceptance = json.loads(capsys.readouterr().out)['acceptance']
    assert acceptance['verified_attempt_count'] == 1
    assert acceptance['unverified_attempt_count'] == 2
    assert acceptance['all_verified'] is False
    receipts = [task['submissions'][0] for task in acceptance['tasks']]
    assert [item['fields_match'] for item in receipts] == [None, False, True]
    assert [item['verified'] for item in receipts] == [False, False, True]


@pytest.mark.parametrize(('workflow_key', 'fields', 'stored_status', 'completed_at', 'expected_status', 'verified'), [
    ('general_expense', {}, 'submitted', 'finished', 'submitted', True),
    ('overseas_invoice', {}, 'submitted', 'finished', 'submitted', False),
    ('overseas_invoice', {'fields_match': True}, 'submitted', 'finished', 'submitted', True),
    ('general_expense', {'fields_match': False}, 'submitted', 'finished', 'submitted', False),
    ('general_expense', {'done_hit': 1}, 'submitted', 'finished', 'unknown', False),
    ('general_expense', {}, 'unknown', 'finished', 'submitted', False),
    ('general_expense', {}, 'submitted', None, 'submitted', False),
])
def test_receipt_assessment_preserves_legacy_facts_and_separates_task_status(
        workflow_key, fields, stored_status, completed_at, expected_status, verified):
    from apps.oa.approvals.receipts import assess_submission, submission_status

    receipt = {'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True,
               'legacy_evidence': {'unrecognized': ['kept']}, **fields}
    submission = {'status': stored_status, 'completed_at': completed_at, 'result_json': json.dumps(receipt)}
    original = submission.copy()

    evidence = assess_submission(submission, workflow_key=workflow_key)

    assert evidence.receipt == receipt
    assert ('fields_match' in evidence.receipt) is ('fields_match' in fields)
    assert evidence.verified is verified
    assert submission_status(evidence.receipt) == expected_status
    assert submission == original

def test_orphaned_finish_closes_killed_owner_without_changing_task_facts(tmp_path, monkeypatch, capsys):
    from apps.oa.approvals import owner
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    process = subprocess.Popen([sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'start', '--demo'],
                               cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    started = json.loads(process.stdout.readline())
    process.kill()
    process.wait(timeout=5)
    def invoke(*args):
        code = cli.main(['--root', str(tmp_path), *args])
        return code, json.loads(capsys.readouterr().out)
    before = invoke('status')[1]
    assert before['run']['status'] == 'running'
    assert before['owner']['reachable'] is False
    wrong, _ = invoke('finish', '--run-id', 'wrong', '--orphaned')
    assert wrong == 1
    finished, result = invoke('finish', '--run-id', started['run_id'], '--orphaned')
    assert finished == 0, result
    assert result['status'] == 'closed'
    after = invoke('status')[1]
    assert after['run']['status'] == 'closed'
    assert after['tasks'] == before['tasks']
    assert after['owner']['reachable'] is False


@pytest.mark.parametrize('locked', ['round', 'shared'])
@pytest.mark.parametrize('confirmation', [[], ['--collection-stopped-note', 'Processes verified stopped']])
def test_orphaned_finish_refuses_held_locks(tmp_path, monkeypatch, capsys, locked, confirmation):
    from apps.oa.approvals import owner
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    root = tmp_path / 'round'
    app = create_demo(root)
    run_id = app.pending()['run_id']
    directory = root if locked == 'round' else owner.PROJECT_ROOT / 'runtime'
    with owner.round_lock(directory):
        assert cli.main(['--root', str(root), 'finish', '--run-id', run_id, '--orphaned', *confirmation]) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'failed'
    assert app.store.run(run_id)['status'] == 'running'
    app.store.connection.close()


@pytest.mark.parametrize('state', ['preparing', 'started', 'unknown', 'unverified'])
def test_orphaned_finish_preserves_unresolved_work(tmp_path, monkeypatch, capsys, state):
    from apps.oa.approvals import owner
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    app = create_demo(tmp_path)
    started = app.pending()
    run_id, task_id = started['run_id'], started['tasks'][0]['id']
    if state == 'preparing':
        app.store.claim(run_id,  expected_task_id=task_id, )
    else:
        record_submission(app.store, task_id, status=None if state == 'started' else 'unknown' if state == 'unknown' else 'submitted')
    before = app.store.details(task_id)
    before_run = app.store.run(run_id)
    assert cli.main(['--root', str(tmp_path), 'finish', '--run-id', run_id, '--orphaned']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['error'] == ('collection_unresolved' if state == 'preparing' else 'submission_unresolved')
    assert app.store.run(run_id) == before_run
    assert app.store.details(task_id) == before
    app.store.connection.close()


def test_sigterm_closes_owner_and_releases_transport(tmp_path):
    process = subprocess.Popen([sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'start', '--demo'],
                               cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    started = json.loads(process.stdout.readline())
    process.terminate()
    process.wait(timeout=5)
    result = subprocess.run([sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'status'],
                            cwd=PROJECT, capture_output=True, text=True, timeout=5)
    assert json.loads(result.stdout)['run']['status'] == 'closed'
    assert not Path(started['socket']).exists()


@pytest.mark.parametrize('signum', ['SIGTERM', 'SIGHUP'])
def test_termination_during_submit_saves_receipt_before_closing(tmp_path, monkeypatch, capsys, signum):
    import os
    import signal
    from apps.oa.approvals import demo
    original = demo.DemoApi.submit_and_verify
    submitted = []

    def submit(api, request_id, opinion):
        submitted.append(request_id)
        result = original(api, request_id, opinion)
        os.kill(os.getpid(), getattr(signal, signum))
        return result

    monkeypatch.setattr(demo.DemoApi, 'submit_and_verify', submit)
    from tests.approvals.review_fixtures import review_input

    requests = [
        {'operation': 'collect_for_review', 'agent_id': 'reviewer', 'expected_task_id': 1, 'agent_workflow_key': 'travel_expense'},
        {'operation': 'deliver_and_submit', 'task_id': 1, 'opinion': '合成意见', 'confirm_write': True},
        {'operation': 'collect_for_review', 'agent_id': 'second', 'expected_task_id': 2, 'agent_workflow_key': 'business_entertainment'},
    ]
    monkeypatch.setattr(sys, 'stdin', review_input(tmp_path, requests))
    assert cli.main(['--root', str(tmp_path), 'start', '--demo']) == 130
    messages = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert messages[-1]['status'] == 'submitted'
    assert submitted == ['90001']
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['run']['status'] == 'closed'
    assert status['acceptance']['verified_attempt_count'] == 1
    assert status['acceptance']['unfinished_attempt_count'] == 0
    assert status['summary'] == {'submitted': 1, 'queued': 2}


@pytest.mark.parametrize('view', [None, 'batch'])
def test_status_does_not_report_a_busy_owner_as_missing(tmp_path, view):
    import socket

    from apps.oa.approvals.client import query, socket_path

    app = create_demo(tmp_path)
    app.pending()
    app.store.connection.close()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(socket_path(tmp_path)))
        server.listen()
        try:
            status = query(tmp_path, 'status', view=view)
            assert status['owner'] == {'reachable': True, 'busy': True}
            if view == 'batch':
                assert status['closeout']['drained'] is False
                assert status['alerts'] == [{'code': 'owner_unresponsive', 'severity': 'warning'}]
        finally:
            socket_path(tmp_path).unlink(missing_ok=True)


@pytest.mark.parametrize('exception', ['travel_read_exception', 'attachment_read_exception'])
def test_collect_exception_cli_sends_only_the_explicit_request(tmp_path, monkeypatch, capsys, exception):
    from apps.oa.approvals import cli

    note = {'request_id': '12', 'authorization_note': '仅本单允许受限审核'}
    if exception == 'attachment_read_exception':
        note['resource_id'] = '901'
    path = tmp_path / 'exception.json'
    path.write_text(json.dumps(note))
    requests = []
    monkeypatch.setattr(cli, 'send', lambda root, request: requests.append(request) or {'status': 'reviewing'})
    args = ['--root', str(tmp_path), 'collect', '--expected-task-id', '1']
    assert cli.main([*args, '--' + exception.replace('_', '-') + '-file', str(path)]) == 0
    assert requests[-1][exception] == note
    assert cli.main(args) == 0
    assert exception not in requests[-1]


def test_travel_exception_identity_rejected_before_claim(tmp_path):
    app = create_demo(tmp_path)
    started = app.pending()
    task = next(task for task in started['tasks'] if task['workflow_key'] == 'travel_expense')
    with pytest.raises(ValueError, match='travel_read_exception_invalid'):
        collect_for_review(app, started['run_id'], agent_id='reviewer', expected_task_id=task['id'],
                    agent_workflow_key='travel_expense',
                    travel_read_exception={'request_id': 'different', 'authorization_note': '仅本单'})
    assert app.store.get_task(task['id'])['status'] == 'queued'
    app.store.connection.close()


def test_travel_order_invoice_cli_requires_an_explicit_travel_task(tmp_path, monkeypatch):
    from apps.oa.approvals import cli, owner

    app = create_demo(tmp_path)
    started = app.pending(workflows=['general_expense'])
    task_id = started['tasks'][0]['id']
    requests = []
    monkeypatch.setattr(cli, 'send', lambda _, request: requests.append(request) or {'status': 'queued'})
    args = ['--root', str(tmp_path), 'collect', '--expected-task-id', str(task_id)]
    assert cli.main(args) == 0
    assert 'include_travel_order_invoices' not in requests[-1]
    assert cli.main([*args, '--include-travel-order-invoices']) == 0
    assert requests[-1]['include_travel_order_invoices'] is True
    with pytest.raises(ValueError, match='travel_order_invoices_require_travel_expense'):
        owner.dispatch(app, started['run_id'], requests[-1])
    with pytest.raises(ValueError, match='travel_order_invoice_selection_invalid'):
        owner.dispatch(app, started['run_id'], {**requests[-1], 'include_travel_order_invoices': 'false'})
    assert app.store.get_task(task_id)['status'] == 'queued'
    app.store.connection.close()


@pytest.mark.parametrize('unresolved_submission', [False, True])
def test_orphaned_finish_accepts_explicit_stopped_collection_only_without_unresolved_submission(
        tmp_path, monkeypatch, capsys, unresolved_submission):
    from apps.oa.approvals import owner
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path / 'project')
    app = create_demo(tmp_path)
    started = app.pending()
    run_id, task_id = started['run_id'], started['tasks'][0]['id']
    app.store.claim(run_id,  expected_task_id=task_id, )
    if unresolved_submission:
        record_submission(app.store, started['tasks'][1]['id'], status='unknown')
    before = app.store.details(task_id)
    note = 'User authorized this round closure; owner and collection processes verified stopped.'
    code = cli.main(['--root', str(tmp_path), 'finish', '--run-id', run_id, '--orphaned',
                     '--collection-stopped-note', note])
    result = json.loads(capsys.readouterr().out)
    assert app.store.details(task_id) == before
    if unresolved_submission:
        assert code == 1
        assert result['error'] == 'submission_unresolved'
        assert app.store.run(run_id)['status'] != 'closed'
    else:
        assert code == 0, result
        assert result['status'] == 'closed'
        stored = json.loads(app.store.run(run_id)['summary_json'])
        assert stored['orphaned_collection'] == {'confirmation_note': note, 'task_ids': [task_id]}
        assert cli.main(['--root', str(tmp_path), 'status']) == 0
        assert json.loads(capsys.readouterr().out)['owner']['reachable'] is False
    app.store.connection.close()


@pytest.mark.parametrize('arguments', [
    ['--collection-stopped-note', 'Stopped'],
    ['--orphaned', '--collection-stopped-note', '   '],
])
def test_collection_stopped_confirmation_requires_orphaned_and_nonempty_note(arguments):
    with pytest.raises(SystemExit) as error:
        cli.main(['finish', '--run-id', 'round', *arguments])
    assert error.value.code == 2


def test_failed_delivery_requires_explicit_scoped_retry(tmp_path):
    from apps.oa.approvals.demo import create_demo

    app = create_demo(tmp_path)
    try:
        first = app.pending(batch_size=1)
        task = first['tasks'][0]
        claimed = app.store.claim(first['run_id'],  expected_task_id=task['id'],
                                  )
        assert claimed['status'] == 'claimed'
        app.store.fail(task['id'], 'synthetic_failure_without_collection_proof', run_id=first['run_id'])
        app.close(first['run_id'])
        second = app.pending(batch_size=1)
        assert task['id'] not in [item['id'] for item in second['tasks']]
        assert app.store.get_task(task['id'])['last_run_id'] == first['run_id']
        app.close(second['run_id'])
        with pytest.raises(ValueError, match='retry_failed_requires_request_ids'):
            app.pending(retry_failed=True)
        retry = app.pending(request_ids=[task['request_id']], retry_failed=True, batch_size=1)
        assert retry['batch']['task_ids'] == [task['id']]
        assert app.store.get_task(task['id'])['failure_count'] == 1
        assert app.store.get_task(task['id'])['status'] == 'queued'
    finally:
        app.store.connection.close()


@pytest.mark.parametrize(('initial_slots', 'next_slots'), [(4, None), (3, 4)])
def test_guarded_finish_drains_before_handoff(tmp_path, initial_slots, next_slots):
    process = subprocess.Popen([sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path), 'start', '--demo',
                                '--batch-size', '1', '--review-slots', str(initial_slots)],
                               cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = process.stdout.readline()
        assert line, process.stderr.read()
        started = json.loads(line)
        base = [sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path)]
        wrong = subprocess.run([*base, 'finish', '--run-id', 'wrong'], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert wrong.returncode == 1
        assert json.loads(wrong.stdout)['error'] == 'run_mismatch'
        assert process.poll() is None
        status = subprocess.run([*base, 'status', '--view', 'batch'], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        running = json.loads(status.stdout)
        assert running['owner'] == {'reachable': True, 'run_id': started['run_id'], 'phase': 'running', 'collection': None, 'writer': None}
        assert running['capacity']['limit'] == running['capacity']['review_limit'] == initial_slots
        collected = subprocess.run([*base, 'collect', '--expected-task-id', '1'],
                                   cwd=PROJECT, capture_output=True, text=True, timeout=10)
        assert json.loads(collected.stdout)['status'] == 'prepared'
        refused = subprocess.run([*base, 'finish', '--run-id', started['run_id'], '--require-drained', '--handoff'],
                                 cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert refused.returncode == 1
        assert json.loads(refused.stdout) == {'run_id': started['run_id'], 'status': 'refused',
                                             'reason': 'run_not_drained', 'blockers': ['tasks_inflight']}
        assert process.poll() is None
        failed = subprocess.run([*base, 'fail', '--task-id', '1', '--reason', 'synthetic_read_failure'],
                                cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert json.loads(failed.stdout)['status'] == 'failed'
        finished = subprocess.run([*base, 'finish', '--run-id', started['run_id'], '--require-drained', '--handoff'],
                                  cwd=PROJECT, capture_output=True, text=True, timeout=10)
        assert finished.returncode == 0, finished.stderr + finished.stdout
        assert json.loads(finished.stdout)['status'] == 'closed'
        assert json.loads(finished.stdout)['handoff']['status'] == 'ready'
        process.wait(timeout=5)
        assert process.returncode == 0, process.stderr.read()
        checked = subprocess.run([*base, 'status', '--view', 'batch'], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        report = json.loads(checked.stdout)
        assert report['closeout'] == {'drained': True, 'blockers': [], 'batch_complete': True, 'complete': True}
        assert {alert['code'] for alert in report['alerts']} == {'technical_failures', 'continuation_pending'}
        continuation = [*base, 'start', '--demo', '--hourly', '--continue-from', started['run_id']]
        if next_slots is not None:
            continuation.extend(['--review-slots', str(next_slots)])
        continued = subprocess.run(continuation, cwd=PROJECT, input='', capture_output=True, text=True, timeout=10, check=True)
        resumed = json.loads(continued.stdout.splitlines()[0])
        assert resumed['status'] == 'ready' and resumed['run_id'] != started['run_id']
        checked = subprocess.run([*base, 'status', '--view', 'batch'], cwd=PROJECT, capture_output=True, text=True, timeout=5, check=True)
        assert json.loads(checked.stdout)['capacity']['review_limit'] == 4
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_closeout_keeps_lost_owner_and_incomplete_closed_round_visible(tmp_path, capsys):
    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    app.store.set_status(started['tasks'][0]['id'], 'reviewing')
    arguments = ['--root', str(tmp_path), 'status', '--view', 'batch']
    assert cli.main(arguments) == 0
    lost = json.loads(capsys.readouterr().out)
    assert lost['closeout'] == {'drained': False, 'blockers': ['tasks_inflight'],
                               'batch_complete': False, 'complete': False}
    assert lost['alerts'] == [{'code': 'owner_unreachable', 'severity': 'blocked'}]
    app.close(started['run_id'])
    assert cli.main(arguments) == 0
    closed = json.loads(capsys.readouterr().out)
    assert closed['closeout']['complete'] is False
    assert closed['alerts'] == [{'code': 'run_closed_with_inflight', 'severity': 'blocked'}]


def test_active_submission_prevents_closeout_without_raising_a_false_blocked_alert(tmp_path, capsys, monkeypatch):
    from apps.oa.approvals import client

    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    record_submission(app.store, started['tasks'][0]['id'])
    monkeypatch.setattr(client, 'send', lambda *args, **kwargs: {'run_id': started['run_id'], 'status': 'running'})
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['closeout']['blockers'] == ['tasks_inflight', 'submission_unresolved']
    assert status['closeout']['complete'] is False
    assert status['alerts'] == []


def test_status_and_finish_share_the_preclaim_collection_blocker(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from apps.oa.approvals import client, owner

    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    collection = SimpleNamespace(incoming=SimpleNamespace(poll=lambda: False),
                                 status=lambda: {'pid': 123, 'elapsed_seconds': 0})
    monkeypatch.setattr(owner._Collection, 'start', lambda *args: collection)
    session = owner._RoundSession(app, started['run_id'], root=tmp_path, demo=True,
                                  close_transport=lambda: pytest.fail('owner must remain open'))
    responses = []
    session.handle(lambda: {'operation': 'collect', 'agent_id': 'reviewer', 'expected_task_id': 1,
                            'agent_workflow_key': 'travel_expense'}, source='socket', respond=responses.append)
    assert app.store.get_task(1)['status'] == 'queued'

    def send(_root, request, **_options):
        result = []
        session.handle(lambda: request, source='socket', respond=result.append)
        return result[0]

    monkeypatch.setattr(client, 'send', send)
    monkeypatch.setattr(cli, 'send', send)
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['owner']['collection'] == collection.status()
    assert status['closeout']['drained'] is False
    assert cli.main(['--root', str(tmp_path), 'finish', '--run-id', started['run_id'], '--require-drained']) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused['blockers'] == status['closeout']['blockers'] == ['tasks_inflight']
    assert session._finishing is False
    assert app.store.run(started['run_id'])['status'] == 'running'
    app.store.connection.close()


@pytest.mark.parametrize('state,result,expected', [
    ('unknown', {'submit_ok': True}, 'submission_unresolved'),
    ('submitted', {'submit_ok': True}, 'submission_unresolved'),
    ('missing_receipt', {}, 'submission_unverified'),
    ('confirmed_not_written', {'failure_code': 'user_confirmed_not_written', 'confirmation_note': 'Synthetic confirmation',
                               'previous_result': {}}, None),
])
def test_closeout_requires_resolved_receipts_even_after_round_is_closed(tmp_path, capsys, state, result, expected):
    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    task_id = started['tasks'][0]['id']
    if state == 'missing_receipt':
        app.store.set_status(task_id, 'submitted')
    else:
        record_submission(app.store, task_id, status='failed' if state == 'confirmed_not_written' else state, result=result)
    app.close(started['run_id'])
    assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['closeout']['complete'] is (expected is None)
    assert status['closeout']['blockers'] == ([] if expected is None else [expected])
    assert {item['code'] for item in status['alerts']} == ({'technical_failures'} if expected is None else {expected})


@pytest.mark.parametrize('state,blocker', [('unknown', 'submission_unresolved'), ('submitted', 'submission_unverified')])
def test_guarded_finish_preserves_unresolved_submission_and_owner(tmp_path, state, blocker):
    from apps.oa.approvals.store import Store

    base = [sys.executable, '-m', 'apps.oa.approvals', '--root', str(tmp_path)]
    process = subprocess.Popen([*base, 'start', '--demo', '--batch-size', '1'], cwd=PROJECT,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        started = json.loads(process.stdout.readline())
        store = Store(tmp_path / 'approval.sqlite3')
        try:
            if state == 'unknown':
                record_submission(store, 1, status='unknown', result={'submit_ok': True})
            else:
                store.set_status(1, 'submitted')
            before = store.details(1)
            result = subprocess.run([*base, 'finish', '--run-id', started['run_id'], '--require-drained'],
                                    cwd=PROJECT, capture_output=True, text=True, timeout=5)
            assert result.returncode == 1
            assert json.loads(result.stdout)['blockers'] == [blocker]
            assert store.details(1) == before
            assert store.run(started['run_id'])['status'] in {'running', 'blocked'}
            assert process.poll() is None
        finally:
            store.connection.close()
        stopped = subprocess.run([*base, 'finish', '--run-id', started['run_id']],
                                 cwd=PROJECT, capture_output=True, text=True, timeout=5)
        assert json.loads(stopped.stdout)['status'] == 'closed'
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize('owner_state', [
    {'reachable': True, 'busy': True},
    {'reachable': None, 'reason': 'probe_timeout'},
])
def test_closeout_keeps_busy_or_uncertain_owner_unconfirmed(tmp_path, owner_state):
    from apps.oa.approvals.status import batch_status

    app = create_demo(tmp_path)
    try:
        started = app.pending(batch_size=1)
        run_id = started['run_id']
        app.store.set_status(started['tasks'][0]['id'], 'preview')
        app.close(run_id)
        result = batch_status(app.store, app.store.run(run_id), app.store.tasks(run_id), owner_state)
        assert result['closeout']['complete'] is False
        assert result['closeout']['drained'] is False
        assert result['closeout']['blockers'] == ['owner_state_unconfirmed']
        assert result['alerts'] == [{'code': 'owner_unresponsive', 'severity': 'warning'}]
    finally:
        app.store.connection.close()


def test_batch_status_error_reply_cannot_prove_owner_exit(tmp_path, monkeypatch, capsys):
    from apps.oa.approvals import client

    app = create_demo(tmp_path)
    try:
        started = app.pending(batch_size=1)
        app.store.set_status(started['tasks'][0]['id'], 'preview')
        app.close(started['run_id'])
        monkeypatch.setattr(client, 'send', lambda *_args, **_kwargs: {'status': 'failed'})
        assert cli.main(['--root', str(tmp_path), 'status', '--view', 'batch']) == 0
        status = json.loads(capsys.readouterr().out)
        assert status['owner'] == {'reachable': None, 'reason': 'invalid_response'}
        assert status['closeout']['complete'] is False
    finally:
        app.store.connection.close()


@pytest.mark.parametrize('change', ['none', 'wrong_run', 'wrong_review', 'preview', 'attempted', 'locked', 'owner'])
def test_explicit_closed_prewrite_failure_preserves_review_and_never_releases_an_attempt(tmp_path, monkeypatch, capsys, change):
    from apps.oa.approvals import owner

    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    monkeypatch.setattr(owner, 'PROJECT_ROOT', tmp_path)
    app = create_demo(tmp_path)
    started = app.pending(batch_size=1)
    task = started['tasks'][0]
    collect_for_review(app, started['run_id'], agent_id='legacy', expected_task_id=task['id'],
                agent_workflow_key=task['workflow_key'])
    current = app.store.get_task(task['id'])
    app.deliver(task['id'], agent_id=current['agent_id'], material_file=current['material_file'],
                material_sha256=current['material_sha256'], opinion='Synthetic preserved review',
                review_assessment=completed_review(app, task['id']))
    review = app.inspect(task['id'])['reviews'][-1]
    if change == 'attempted':
        app.store.begin_submission(task['id'], review['id'])
        app.store.set_status(task['id'], 'reviewed')
    elif change == 'preview':
        app.store.set_status(task['id'], 'preview')
    app.close(started['run_id'])
    original = app.inspect(task['id'])
    args = ['--root', str(tmp_path), 'fail', '--task-id', str(task['id']),
            '--closed-run-id', 'wrong' if change == 'wrong_run' else started['run_id'],
            '--expected-review-id', str(review['id'] + (1 if change == 'wrong_review' else 0)),
            '--reason', 'finance_prediction_incomplete']
    from contextlib import ExitStack
    import socket

    with ExitStack() as stack:
        if change == 'locked':
            stack.enter_context(owner.round_lock(tmp_path, shared_root=tmp_path / 'runtime'))
        elif change == 'owner':
            endpoint = owner.socket_path(tmp_path)
            endpoint.unlink(missing_ok=True)
            stack.callback(endpoint.unlink, missing_ok=True)
            server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            server.bind(str(endpoint))
            server.listen(1)
        assert cli.main(args) == (0 if change == 'none' else 1)
    output = json.loads(capsys.readouterr().out)
    after = app.inspect(task['id'])
    assert after['reviews'] == original['reviews']
    assert after['submissions'] == original['submissions']
    if change == 'none':
        assert output['status'] == 'failed'
        assert after['task']['status'] == 'failed'
        retry = app.pending(request_ids=[task['request_id']], retry_failed=True, batch_size=1)
        assert retry['batch']['task_ids'] == [task['id']]
    else:
        assert after['task']['status'] == original['task']['status']
