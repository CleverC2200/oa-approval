from __future__ import annotations

import json
import hashlib
from pathlib import Path

from PIL import Image
import pytest

from apps.oa.materials import recognize as recognition


@pytest.mark.parametrize('oversized', [None, 'material'])
def test_material_metadata_has_a_separate_bounded_read_from_images(tmp_path, monkeypatch, oversized):
    image = tmp_path / 'page.png'
    Image.new('RGB', (3, 2), 'red').save(image)
    image_bytes = image.read_bytes()
    material = tmp_path / 'material.json'
    material.write_text(json.dumps({'request_id': '101', 'page_metadata': 'x' * 2048, 'prepared': {
        'images': [{'resource_id': 'page', 'path': str(image),
                    'content_sha256': hashlib.sha256(image_bytes).hexdigest()}],
        'manifest': [{'resource_id': 'page', 'status': 'image', 'image_count': 1}],
        'structured_contents': []}}))
    original = material.read_bytes()
    monkeypatch.setattr(recognition, 'MAX_FILE_BYTES', 1024)
    monkeypatch.setattr(recognition, 'MAX_SOURCE_BYTES', len(original) - 1 if oversized == 'material' else 8192)
    monkeypatch.setenv('OA_REVIEW_API_KEY', 'fake-api-key')
    requests = []

    def post(body, **_options):
        requests.append(body)
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': 'visible text'}}]}

    monkeypatch.setattr(recognition, '_post', post)
    report = recognition.recognize(material_file=material, output_dir=tmp_path / 'report')

    assert material.read_bytes() == original and image.read_bytes() == image_bytes
    if oversized:
        assert report['status'] == 'failed'
        assert report['error_code'] == 'attachment_file_too_large'
        assert requests == []
    else:
        assert report['status'] == 'complete'
        assert len(requests) == 1
        assert report['parts'][0]['resource_id'] == 'page'
        assert report['material_binding']['material_sha256'] == hashlib.sha256(original).hexdigest()


def test_partial_failure_keeps_completed_checkpoint_and_single_request_budget(tmp_path, monkeypatch):
    files = []
    for number, color in enumerate(('red', 'blue'), 1):
        path = tmp_path / f'{number}.png'
        Image.new('RGB', (3, 2), color).save(path)
        files.append(path)
    output = tmp_path / 'report'
    ticks = iter((10, 12, 13, 14, 15, 16, 17))
    monkeypatch.setattr(recognition.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setenv('OA_REVIEW_API_KEY', 'fake-api-key')
    requests = []

    def post(body, *, key, timeout):
        checkpoint = json.loads((output / 'recognition.json').read_text())
        requests.append((timeout, checkpoint))
        return {'choices': [{'finish_reason': 'stop' if len(requests) == 1 else 'length',
                             'message': {'content': 'visible text'}}]}

    monkeypatch.setattr(recognition, '_post', post)
    report = recognition.recognize(files=files, output_dir=output, budget_seconds=10)

    assert [timeout for timeout, _ in requests] == [6, 3]
    assert requests[0][1]['status'] == 'running'
    assert requests[0][1]['parts'] == []
    assert [part['part_id'] for part in requests[1][1]['parts']] == ['image-1']
    assert report['status'] == 'failed'
    assert report['error_code'] == 'attachment_response_incomplete'
    assert [part['part_id'] for part in report['parts']] == ['image-1']
    assert report['failed_part']['part_id'] == 'image-2'
    assert report['failed_response']['finish_reason'] == 'length'
    assert json.loads(Path(report['report_file']).read_text()) == report


def test_missing_model_key_precedes_legacy_skip_metadata_error(tmp_path, monkeypatch):
    image = tmp_path / 'page.png'
    Image.new('RGB', (3, 2), 'red').save(image)
    material = tmp_path / 'material.json'
    material.write_text(json.dumps({'prepared': {
        'images': [{'resource_id': 'page', 'path': str(image),
                    'content_sha256': hashlib.sha256(image.read_bytes()).hexdigest()}],
        'manifest': [{'resource_id': 'page', 'status': 'image', 'image_count': 1,
                      'skipped_videos': None}], 'structured_contents': []}}))
    monkeypatch.setenv('OA_REVIEW_API_KEY', '')

    report = recognition.recognize(material_file=material, output_dir=tmp_path / 'report')

    assert report['status'] == 'failed'
    assert report['error_code'] == 'attachment_api_key_missing'
    assert report['material_binding']['material_file'] == str(material)
    assert 'skipped_sources' not in report
    assert 'coverage' not in report


@pytest.mark.parametrize('failures, expected_reason, retries', [
    (['timeout'], 'timeout', 1),
    (['dns_temporary'], 'dns_temporary', 1),
    (['connection_reset', 'connection_reset'], 'connection_reset', 1),
    (['http_429'], 'rate_limited', 1),
    (['http_503', 'http_503'], 'http_error', 1),
    (['http_403'], 'http_error', 0),
    (['certificate'], 'tls_error', 0),
])
def test_selected_recognition_classifies_and_retries_only_the_failed_request(
        tmp_path, monkeypatch, capsys, failures, expected_reason, retries):
    import socket
    import ssl
    from io import BytesIO
    from urllib.error import HTTPError, URLError
    from apps.oa.materials.cli import main

    image = tmp_path / 'ticket.png'
    Image.new('RGB', (8, 8), 'red').save(image)
    material = tmp_path / 'material.json'
    material.write_text(json.dumps({'request_id': '101', 'prepared': {
        'images': [{'resource_id': 'ticket', 'path': str(image),
                    'content_sha256': hashlib.sha256(image.read_bytes()).hexdigest()}],
        'manifest': [{'resource_id': 'ticket', 'status': 'image', 'image_count': 1}],
        'structured_contents': []}}))
    frozen = material.read_bytes(), image.read_bytes()
    output = tmp_path / 'report'
    monkeypatch.setenv('OA_REVIEW_API_KEY', 'fake-api-key')
    attempts = []
    temporary_errors = {
        'timeout': TimeoutError('private transport detail'),
        'dns_temporary': URLError(socket.gaierror(socket.EAI_AGAIN, 'private transport detail')),
        'connection_reset': ConnectionResetError('private transport detail'),
        'certificate': URLError(ssl.SSLCertVerificationError('private transport detail')),
    }

    class Opener:
        def open(self, request, timeout):
            attempts.append((request.data, timeout))
            if len(attempts) <= len(failures):
                failure = failures[len(attempts) - 1]
                if failure.startswith('http_'):
                    raise HTTPError(request.full_url, int(failure[5:]), 'private transport detail', {},
                                    BytesIO(b'private response'))
                raise temporary_errors[failure]
            return BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"visible text"}}]}')

    monkeypatch.setattr(recognition, 'build_opener', lambda *handlers: Opener())
    monkeypatch.setattr(recognition.time, 'sleep', lambda delay: None)
    assert main(['recognize', '--material-file', str(material), '--resource-id', 'ticket',
                 '--page', '1', '--region', '0', '0', '4', '4',
                 '--output-dir', str(output)]) == int(len(failures) > retries)

    raw = (output / 'recognition.json').read_text()
    report = json.loads(raw)
    summary = json.loads(capsys.readouterr().out)
    assert summary['last_request_failure'] == {
        'part_id': 'image-1', 'attempt': len(failures), 'reason': expected_reason, 'box': [0, 0, 4, 4],
        **({'http_status': int(failures[-1][5:])} if failures[-1].startswith('http_') else {})}
    assert report['coverage'] == 'image_region' and report['read_plan'] == ['image-1']
    assert len(attempts) == 1 + retries and all(body == attempts[0][0] for body, _ in attempts)
    assert [item['reason'] for item in report['request_failures']] == [expected_reason] * len(failures)
    assert [item['attempt'] for item in report['request_failures']] == list(range(1, len(failures) + 1))
    assert 'private transport detail' not in raw and 'private response' not in raw and 'fake-api-key' not in raw
    assert (material.read_bytes(), image.read_bytes()) == frozen
    observations = json.loads((output / 'observations.json').read_text())
    assert len(observations) == int(len(failures) <= retries)


def test_timeout_near_recognition_deadline_preserves_prior_pages_without_retry(tmp_path, monkeypatch):
    files = []
    for number, color in enumerate(('red', 'blue'), 1):
        image = tmp_path / f'{number}.png'
        Image.new('RGB', (3, 2), color).save(image)
        files.append(image)

    now = [0.0]
    attempts = []

    def post(body, **options):
        attempts.append(body)
        if len(attempts) == 1:
            return {'choices': [{'finish_reason': 'stop', 'message': {'content': 'visible first page'}}]}
        now[0] = 9.5
        raise recognition._transport_failure(TimeoutError())

    def unexpected_sleep(_seconds):
        pytest.fail('retry would exceed recognition budget')

    monkeypatch.setenv('OA_REVIEW_API_KEY', 'fake-api-key')
    monkeypatch.setattr(recognition.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(recognition.time, 'sleep', unexpected_sleep)
    monkeypatch.setattr(recognition, '_post', post)
    report = recognition.recognize(files=files, output_dir=tmp_path / 'report', budget_seconds=10)

    assert len(attempts) == 2
    assert report['status'] == 'failed'
    assert [part['part_id'] for part in report['parts']] == ['image-1']
    assert report['failed_part']['part_id'] == 'image-2'
    assert report['request_failures'] == [
        {'part_id': 'image-2', 'attempt': 1, 'reason': 'timeout', 'error_code': 'attachment_api_unavailable'}]


@pytest.mark.parametrize('late_retry', [False, True])
def test_incomplete_http_response_is_retried_and_late_response_fails(tmp_path, monkeypatch, late_retry):
    from http.client import HTTPResponse
    from io import BytesIO
    from types import SimpleNamespace

    image = tmp_path / 'page.png'
    Image.new('RGB', (3, 2), 'red').save(image)
    now = [0.0]
    attempts = []
    body = b'{"choices":[{"finish_reason":"stop","message":{"content":"visible text"}}]}'

    class Opener:
        def open(self, request, timeout):
            attempts.append(timeout)
            extra_bytes = 10 if len(attempts) == 1 else 0
            if len(attempts) == 2 and late_retry:
                now[0] = 11.0
            wire = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s' % (len(body) + extra_bytes, body)
            response = HTTPResponse(SimpleNamespace(makefile=lambda *_args: BytesIO(wire)))
            response.begin()
            return response

    monkeypatch.setenv('OA_REVIEW_API_KEY', 'fake-api-key')
    monkeypatch.setattr(recognition, 'build_opener', lambda *handlers: Opener())
    monkeypatch.setattr(recognition.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(recognition.time, 'sleep', lambda delay: None)
    report = recognition.recognize(files=[image], output_dir=tmp_path / 'report', budget_seconds=10)

    assert len(attempts) == 2
    assert report['request_failures'][0]['reason'] == 'connection_interrupted'
    if late_retry:
        assert report['status'] == 'failed'
        assert report['error_code'] == 'attachment_recognition_budget_exhausted'
        assert not report['parts']
    else:
        assert report['status'] == 'complete'
        assert report['parts'][0]['answer'] == 'visible text'
