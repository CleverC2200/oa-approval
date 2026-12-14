from __future__ import annotations

from tests.approvals.source_fakes import POLICY

import base64
import json
from io import BytesIO
import socket
import ssl
import urllib.error
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.oa.approvals.sources import oa as api
from apps.oa.approvals.sources import auth
from apps.oa.approvals.sources import overseas as overseas_invoice_api
from apps.oa.approvals.sources import writer as writer_api


class Response(BytesIO):
    def getcode(self):
        return 200


@pytest.fixture
def authentication(monkeypatch):
    values = {'OA_BASE_URL': 'https://oa.example.test', 'OA_APP_ID': 'fake-app',
              'OA_APP_SECRET': 'fake-secret', 'OA_UID': '77',
              'OA_APP_PUBLIC_KEY': base64.b64encode(b'fake-public-key').decode()}
    monkeypatch.setattr(auth, 'env', lambda name, default='': values.get(name, default))
    calls = []
    encrypted = []

    def encrypt(path, value):
        encrypted.append((Path(path).read_text(), value))
        return 'fake-cipher'

    def post(request, timeout):
        assert request.full_url.endswith('/applytoken')
        assert request.headers == {'Appid': 'fake-app', 'Secret': 'fake-cipher'}
        calls.append(request.full_url)
        return Response(b'{"token":"fake-token","status":true,"code":0}')

    monkeypatch.setattr(auth, '_openssl_encrypt', encrypt)
    monkeypatch.setattr(auth.safe_http, 'urlopen', post)
    return values, calls, encrypted


@pytest.mark.parametrize('factory', [lambda: api.build_api({}, oa_uid_override='88', source_policy=POLICY),
                                     lambda: writer_api.build_writer_api(source_policy=POLICY),
                                     lambda: overseas_invoice_api.build_api(source_policy=POLICY)])
def test_clients_reuse_configured_registration_without_registering(authentication, factory):
    _, calls, encrypted = authentication
    client = factory()
    assert client.token == 'fake-token' and client.enc_uid == 'fake-cipher'
    assert len(calls) == 1
    assert len(encrypted) == 2 and encrypted[0][0] == encrypted[1][0]
    assert encrypted[0][1] == 'fake-secret'
    assert encrypted[1][1] == ('88' if client.__class__ is api.OaApi else '77')


def test_concurrent_clients_only_apply_tokens(authentication):
    _, calls, encrypted = authentication
    with ThreadPoolExecutor(max_workers=4) as pool:
        clients = list(pool.map(lambda _: api.build_api({}, source_policy=POLICY), range(12)))
    assert len(clients) == len(calls) == 12
    assert len({key for key, _ in encrypted}) == 1


@pytest.mark.parametrize('public_key', ['', 'not a public key'])
def test_missing_or_invalid_registration_material_never_registers(authentication, public_key):
    values, calls, _ = authentication
    values['OA_APP_PUBLIC_KEY'] = public_key
    with pytest.raises(auth.AuthFailure, match='^oa_auth_configuration_invalid$'):
        api.build_api({}, source_policy=POLICY)
    assert calls == []


@pytest.mark.parametrize('response,reason', [
    ({'code': -1, 'status': False, 'msg': 'secret解密失败,请检查加密内容.'}, 'secret_decryption_failed'),
    ({'code': -2, 'status': False, 'token': 'untrusted-token'}, 'token_rejected'),
    ({'status': 'false', 'token': 'untrusted-token'}, 'token_rejected'),
    ({'data': {}}, 'token_missing'),
    ([], 'response_invalid'),
])
def test_auth_failure_is_safe_and_does_not_retry(authentication, monkeypatch, response, reason):
    calls = []

    def post(*args):
        calls.append(args)
        return response

    monkeypatch.setattr(auth, '_http_post', post)
    with pytest.raises(auth.AuthFailure, match='^oa_auth_applytoken_failed$') as caught:
        api.build_api({}, source_policy=POLICY)
    diagnostic, = caught.value.diagnostics
    assert diagnostic['stage'] == 'applytoken' and diagnostic['reason'] == reason
    assert len(diagnostic['key_fingerprint']) == 64
    assert len(calls) == 1
    report = json.dumps(caught.value.diagnostics)
    assert all(value not in report for value in ('fake-secret', 'fake-cipher', 'untrusted-token', '请检查'))


def test_transport_error_is_redacted(authentication, monkeypatch):
    def fail(*args):
        raise RuntimeError('fake-secret fake-cipher sensitive response')

    monkeypatch.setattr(auth, '_http_post', fail)
    with pytest.raises(auth.AuthFailure) as caught:
        api.build_api({}, source_policy=POLICY)
    assert caught.value.diagnostics[0]['reason'] == 'unknown_error'
    assert 'sensitive' not in str(caught.value)


def test_token_and_final_client_use_the_same_explicit_origin(authentication):
    values, calls, _ = authentication
    values['OA_BASE_URL'] = 'https://unused.example.test'
    reader = api.build_api({}, source_policy=POLICY)
    writer = writer_api.build_writer_api(source_policy=POLICY)
    overseas = overseas_invoice_api.build_api(source_policy=POLICY)
    assert calls == ['https://oa.example.test/api/ec/dev/auth/applytoken'] * 3
    assert {client.base_url for client in (reader, writer, overseas)} == {'https://oa.example.test'}


@pytest.mark.parametrize('raw_origin, expected_origin', [
    ('  https://oa.example.test/  ', 'https://oa.example.test'),
    (' \t ', None),
])
def test_loaded_origin_preserves_auth_whitespace_normalization(
    authentication, monkeypatch, raw_origin, expected_origin,
):
    from apps.oa.approvals.source_policy import load_source_policy

    monkeypatch.setenv('OA_BASE_URL', raw_origin)
    policy = load_source_policy()
    _, calls, encrypted = authentication
    if expected_origin is None:
        with pytest.raises(auth.AuthFailure, match='^oa_auth_configuration_invalid$') as caught:
            api.build_api({}, source_policy=policy)
        assert caught.value.diagnostics[0]['stage'] == 'configuration'
        assert calls == encrypted == []
        return
    reader = api.build_api({}, source_policy=policy)
    assert policy.attachments.oa_origin == reader.base_url == expected_origin
    assert calls == ['https://oa.example.test/api/ec/dev/auth/applytoken']


@pytest.mark.parametrize('error,reason', [
    (TimeoutError('private-text'), 'timeout'),
    (urllib.error.URLError(TimeoutError('private-text')), 'timeout'),
    (ConnectionResetError('private-text'), 'connection_lost'),
    (OSError('private-text'), 'transport_failed'),
    (ssl.SSLError('private-text'), 'tls_failed'),
    (auth.safe_http.HttpBoundaryError('http_redirect_refused'), 'redirect_refused'),
    (json.JSONDecodeError('private-text', 'private-text', 0), 'response_invalid'),
    (urllib.error.HTTPError('private-text', 429, 'private-text', {'Retry-After': '10'}, None), 'rate_limited'),
    (urllib.error.HTTPError('private-text', 503, 'private-text', {}, None), 'server_error'),
])
def test_ambiguous_or_rejected_token_requests_never_replay(authentication, monkeypatch, error, reason):
    calls = []

    def fail(*args):
        calls.append(1)
        raise error

    monkeypatch.setattr(auth, '_http_post', fail)
    with pytest.raises(auth.AuthFailure) as caught:
        api.build_api({}, source_policy=POLICY)
    attempt, = caught.value.diagnostics
    assert attempt['reason'] == reason
    assert attempt['retry'] is False and calls == [1]
    if reason == 'rate_limited':
        assert attempt['retry_after_present'] is True
    assert 'private-text' not in json.dumps(attempt)


def test_token_retry_budget_and_stop(authentication, monkeypatch):
    now = [0.0]
    calls = []

    def refused(url, headers, timeout, diagnostic):
        calls.append(timeout)
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(auth, '_http_post', refused)
    monkeypatch.setattr(auth.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(auth.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    with pytest.raises(auth.AuthFailure) as caught:
        api.build_api({}, source_policy=POLICY)
    assert len(calls) == 2 and 0 < calls[1] < calls[0] <= 30
    assert [d['attempt'] for d in caught.value.diagnostics] == [1, 2]
    assert caught.value.diagnostics[-1]['stop_reason'] == 'attempt_limit'
    for stop, expected in [(False, 'deadline'), (True, 'user_stop')]:
        calls.clear()
        def sleep(delay):
            now[0] += delay if stop else 31
            if stop:
                monkeypatch.setenv('OA_STOP_REQUESTED', 'yes')
        monkeypatch.setattr(auth.time, 'sleep', sleep)
        with pytest.raises(auth.AuthFailure) as caught:
            api.build_api({}, source_policy=POLICY)
        assert len(calls) == 1 and caught.value.diagnostics[-1]['stop_reason'] == expected


def test_pending_cli_keeps_invalid_response_private(tmp_path, authentication, monkeypatch, capsys):
    from apps.oa.approvals import cli, owner

    values, _, _ = authentication
    monkeypatch.setattr(owner, 'require_production_main', lambda: None)
    monkeypatch.setattr(owner, 'load_source_policy', lambda: POLICY)

    calls = []

    def open_response(request, timeout):
        calls.append(request)
        return Response(b'{"token":"raw-secret","message":"private-text"}bad')

    monkeypatch.setattr(auth.safe_http, 'urlopen', open_response)
    assert cli.main(['--root', str(tmp_path), 'start']) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result['error'] == 'oa_auth_applytoken_failed' and len(calls) == 1
    summary, = result['auth_diagnostics']
    assert summary['operation'] == 'pending' and summary['reason'] == 'response_invalid'
    path = Path(summary['diagnostics_file'])
    assert path.stat().st_mode & 0o077 == 0
    raw = path.read_text()
    attempt, = json.loads(raw)['attempts']
    assert attempt['phase'] == 'decode' and attempt['http_status'] == 200
    assert not any(value in output.out + output.err + raw for value in (
        'raw-secret', 'private-text', values['OA_APP_SECRET'], values['OA_APP_ID'], 'fake-cipher'))


def test_write_and_postcheck_only_retry_token_before_connection(tmp_path, authentication, monkeypatch):
    from apps.oa.approvals.client import failure
    from tests.approvals.review_fixtures import collect_for_review, completed_review, deliver_and_submit
    from tests.approvals.test_operations import service

    app, live = service(tmp_path)
    collect_for_review(app, app.pending(hourly=True)['run_id'], agent_id='reviewer', expected_task_id=1,
                       agent_workflow_key='travel_expense')
    app.api = None
    app.configs = [{}]
    attempts = []

    def post(*args):
        attempts.append(1)
        if len(attempts) == 2:
            raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, 'private-text'))
        if len(attempts) == 3:
            return {'token': 'raw-token'}
        raise TimeoutError('private-text')

    def interrupted(request_id, opinion):
        live.posts.append(request_id)
        raise ConnectionResetError

    monkeypatch.setattr(auth, '_http_post', post)
    monkeypatch.setattr(api.OaApi, 'pending_rows', lambda self: live.pending_rows())
    monkeypatch.setattr(live, 'submit_and_verify', interrupted)
    with pytest.raises(auth.AuthFailure) as caught:
        deliver_and_submit(app, 1, opinion='synthetic', confirm_write=True, review_assessment=completed_review(app, 1))
    assert failure(caught.value)['auth_diagnostics'][0]['operation'] == 'submit'
    assert not live.posts and not app.inspect(1)['submissions']
    result = app.submit(1, confirm_write=True)
    assert result['status'] == 'unknown' and live.posts == ['101']
    summary, = result['auth_diagnostics']
    assert summary['outcome'] == 'recovered'
    report = json.loads(Path(summary['diagnostics_file']).read_text())
    assert [item['reason'] for item in report['attempts']] == ['dns_temporary', 'token_received']
    with pytest.raises(auth.AuthFailure) as check:
        app.postcheck(1)
    assert failure(check.value)['auth_diagnostics'][0]['operation'] == 'postcheck'
    assert app.submit(1, confirm_write=True)['status'] == 'unknown'
    saved, = app.inspect(1)['submissions']
    assert saved['status'] == 'unknown' and len(attempts) == 4 and live.posts == ['101']
    assert json.loads(saved['result_json'])['auth_diagnostics'] == [summary]
    assert not any(value in saved['result_json'] + json.dumps(report)
                   for value in ('raw-token', 'private-text', 'fake-cipher', 'fake-secret'))


def test_concurrent_token_failures_keep_separate_private_reports(tmp_path, authentication, monkeypatch):
    from apps.oa.approvals import auth_diagnostics

    class Interrupted(Response):
        def read(self):
            raise ConnectionRefusedError('raw-token')

    monkeypatch.setattr(auth.safe_http, 'urlopen', lambda request, timeout: Interrupted())

    def call(operation):
        with pytest.raises(auth.AuthFailure) as caught, auth_diagnostics.capture(tmp_path, operation):
            api.build_api({}, source_policy=POLICY)
        summary, = caught.value.auth_diagnostics
        report = json.loads(Path(summary['diagnostics_file']).read_text())
        attempt, = report['attempts']
        assert report['operation'] == operation
        assert attempt['phase'] == 'read' and not attempt['retry']
        return report['trace_id']

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(set(pool.map(call, ['pending', 'postcheck']))) == 2
