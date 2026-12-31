import json
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock

import pytest

from apps.oa.approvals import cli, owner
from apps.oa.approvals.operations import Approval
from apps.oa.approvals.sources import official_sql
from tests.approvals.collection.test_empty_attachments import TRAVEL_CONFIG, travel_source
from tests.approvals.source_fakes import POLICY
from tests.approvals.test_operations import FakeOA


@pytest.fixture
def travel_sql_source(travel_source):
    workflow, _, source = travel_source
    fields = workflow['workflowMainTableInfo']['requestRecords'][0]['workflowRequestTableFields']
    fields.extend([
        {'fieldName': 'bxrzj', 'fieldShowName': '报销人职级', 'fieldValue': '9182736401'},
        {'fieldName': 'bxr', 'fieldShowName': '报销人', 'fieldValue': '9182736402'},
    ])
    return workflow, source


@pytest.fixture
def travel_sql(tmp_path, monkeypatch, travel_sql_source):
    workflow, source = travel_sql_source
    api = FakeOA()
    api.rows[0]['request_id'] = workflow['requestId']
    api.request_context = source.request_context
    app = Approval(tmp_path, api=api, writer=api, configs=[TRAVEL_CONFIG], source_policy=POLICY)
    run = app.pending()['run_id']
    monkeypatch.setattr(cli, 'send', lambda _root, request: owner.dispatch(app, run, request))
    try:
        yield api
    finally:
        app.store.connection.close()


@pytest.mark.parametrize('query', ['travel_job_level', 'travel_responsible_regions'])
@pytest.mark.parametrize(('phase', 'exception_type'), [
    ('render', 'ValueError'), ('connect', 'TimeoutError'), ('configure', 'OSError'),
    ('cursor', 'ConnectionError'), ('description', 'TypeError'),
    ('execute', 'DatabaseError'), ('fetch', 'Exception'), ('decode', 'TypeError'),
    ('cursor_close', 'RuntimeError'),
])
def test_travel_sql_collection_receipt(tmp_path, travel_sql, monkeypatch, capsys, query, phase, exception_type):
    first = MagicMock()
    first.cursor.return_value.__enter__.return_value.fetchmany.return_value = []
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    connections = [first] if query == 'travel_responsible_regions' else []
    secret = 'synthetic_private_error'
    if phase == 'render':
        render = official_sql.sql_templates.render_query

        def render_query(name, params):
            if name == query:
                raise ValueError(secret)
            return render(name, params)

        monkeypatch.setattr(official_sql.sql_templates, 'render_query', render_query)
    elif phase == 'connect':
        connections.append(TimeoutError(secret))
    else:
        connections.append(connection)
        if phase == 'configure':
            type(connection).call_timeout = PropertyMock(side_effect=OSError(secret))
        elif phase == 'cursor':
            connection.cursor.side_effect = ConnectionError(secret)
        elif phase == 'execute':
            cursor.execute.side_effect = type('DatabaseError', (Exception,), {})(secret)
        elif phase == 'description':
            cursor.description = [None]
        elif phase == 'fetch':
            cursor.fetchmany.side_effect = type('SyntheticPrivateClass', (Exception,), {})(secret)
        elif phase == 'decode':
            cursor.fetchmany.return_value = [None]
        else:
            connection.cursor.return_value.__exit__.side_effect = RuntimeError(secret)
    connect = MagicMock(side_effect=connections)
    monkeypatch.setattr(official_sql, '_connect', connect)

    root = ['--root', str(tmp_path)]
    assert cli.main([*root, 'collect', '--expected-task-id', '1']) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure['error'] == 'official_sql_read_failed'
    report = Path(failure['diagnostics_file']).read_text()
    assert cli.main([*root, 'show', '--task-id', '1', '--full']) == 0
    shown = capsys.readouterr().out
    details = json.loads(shown)
    receipt = details['collection_failure']
    assert receipt['error'] == failure['error']
    assert receipt['diagnostics'] == [{
        'stage': 'official_sql_' + phase, 'query_name': query,
        'reason': failure['error'], 'exception_type': exception_type,
    }]
    assert receipt == {**json.loads(report), 'diagnostics_file': failure['diagnostics_file']}
    task = details['task']
    assert task['status'] == 'failed' and task['failure_count'] == 1
    assert task['error'] == 'RuntimeError:official_sql_read_failed'
    assert task['collection_restart'] == 'purge'
    assert task['material_file'] is None and task['material_json'] is None
    assert not list(tmp_path.rglob('material.json'))
    assert details['submissions'] == details['reviews'] == travel_sql.posts == []
    assert connect.call_count == len(connections)
    for opened in connections:
        if not isinstance(opened, Exception):
            opened.close.assert_called_once_with()
    for private in (secret, 'SyntheticPrivateClass', '9182736401', '9182736402', 'ecology.', ':job_level_id', ':person_id'):
        assert private not in shown + report + json.dumps(failure)
    original = (Path(receipt['material_directory']) / 'collection-input.json').read_text()
    assert '9182736401' in original and '9182736402' in original and secret not in original


def test_travel_sql_success_and_optional_connection(travel_sql_source, monkeypatch):
    workflow, _ = travel_sql_source
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.description = [('FZQY',), ('LCBH',), ('SQRQ',)]
    cursor.fetchmany.return_value = [('合成区域', 'SYNTHETIC', '2026-01-01')]
    connect = MagicMock(side_effect=[None, connection])
    monkeypatch.setattr(official_sql, '_connect', connect)

    fact, = official_sql.travel_extra_fields(workflow)
    assert fact['name'] == '负责区域' and fact['value'] == '合成区域'
    assert fact['subject_ref'] == 'SYNTHETIC' and fact['observed_at'] == '2026-01-01'
    assert cursor.execute.call_args.args[1] == {'person_id': 9182736402}
    connection.close.assert_called_once_with()


@pytest.mark.parametrize('code', ['official_sql_read_failed', 'official_sql_unavailable'])
def test_travel_sql_rewraps_driver_error_without_original_chain(travel_sql_source, monkeypatch, code):
    workflow, _ = travel_sql_source
    error = RuntimeError(code)
    error.diagnostics = [{'reason': 'synthetic_private_reason'}]
    monkeypatch.setattr(official_sql, '_connect', MagicMock(side_effect=error))

    with pytest.raises(RuntimeError, match=f'^{code}$') as caught:
        official_sql.travel_extra_fields(workflow)
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert caught.value.diagnostics == [{
        'stage': 'official_sql_connect', 'query_name': 'travel_job_level',
        'reason': code, 'exception_type': 'RuntimeError',
    }]
