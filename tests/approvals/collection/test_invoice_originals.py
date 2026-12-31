from __future__ import annotations

from apps.oa.approvals.sources.travel_evidence import TravelEvidence

from tests.approvals.source_fakes import POLICY

from functools import partial
from io import BytesIO
from pathlib import Path

from copy import deepcopy
from hashlib import sha256

import json

from types import SimpleNamespace

from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import fitz

import pytest

from apps.oa.approvals.sources import oa as api
from apps.oa.approvals.collection import downloads as attachments
from apps.oa.approvals.sources import downloads as remote
from apps.oa.approvals.sources import originals as original_source
from apps.oa.approvals.sources import auth
from apps.oa.approvals import flows as flow
from apps.oa.approvals.sources import invoices as invoice_buyers
from apps.oa.approvals.sources import official_sql
from apps.oa.approvals.operations import Approval

from apps.oa.approvals.collection.case import collect_case
from tests.approvals.invoice_fakes import CONFIG, NUMBER, InvoiceApi

@pytest.fixture
def original_transport(monkeypatch, tmp_path):
    client = InvoiceApi()
    workflow, _ = client.request_context('101')
    workflow['requestId'] = '101'
    client.request_context = lambda _request_id: (workflow, [])
    original_get = client.get
    client.get = lambda path, params=None, *, retry=True: (
        {'status': '1', 'targetIds': '9001'} if path == invoice_buyers.MAPPING_PATH
        else original_get(path, params)
    )
    document = fitz.open()
    page = document.new_page()
    page.insert_text((40, 40), 'Original invoice ' + NUMBER)
    state = SimpleNamespace(
        client=client, workflow=workflow, initialized=False, requests=[], actor='77', account_data=None,
        account_redirect=None,
        main_file='202', still_denied=False, pdf=document.tobytes(), cloud_pdf=None,
        after_native_download=None, after_cloud_download=None, cloud_failure=None, cloud_headers={}, content_type='application/pdf',
        detail={'id': '9001', 'fid': '9001', 'number': NUMBER,
                'flist': [{'id': '8001', 'type': 'pdf', 'size': 0, 'del': 0}],
                'modify_info': {'pdf': '8001', 'furl': '8001'},
                'oa': {'doc_id': '303', 'img_id': '202'}},
    )
    document.close()
    monkeypatch.setattr(api, 'build_api', lambda _config, **kwargs: client)
    monkeypatch.setattr(flow, 'load_all_configs', lambda: [CONFIG])
    monkeypatch.setattr(official_sql, 'workflow_attachment_document', lambda *_args: '')
    monkeypatch.setattr(remote.DownloadTransfer, '_rpa_cookie_header', staticmethod(lambda *_a, **_kw: 'session=fixed'))
    monkeypatch.setattr(auth, 'env', lambda key, default='': '77' if key == 'OA_UID' else default)
    monkeypatch.setenv('OA_FINANCE_PREAUDIT_CACHE_DB', str(tmp_path / 'cache.sqlite3'))

    class Response(BytesIO):
        def __init__(self, body, url):
            super().__init__(body)
            self.url = url
            self.headers = {'Content-Type': state.content_type, 'Content-Length': str(len(body))}

        def geturl(self):
            return self.url

        def getcode(self):
            return 206 if state.cloud_failure == 'partially_reported' else 200

    def open_request(request, *, handlers=(), **_kwargs):
        path = urlsplit(request.full_url).path
        params = parse_qs(urlsplit(request.full_url).query)
        state.requests.append((path, params, request.get_header('Cookie')))
        if request.full_url == invoice_buyers.DETAIL_URL:
            body = {'actionMsg': {'code': '0'}, 'data': state.detail}
        elif path == '/invoiceApi/file/download':
            assert urlsplit(request.full_url).hostname == 'api.mypiaojia.com'
            assert params == {'id': [state.detail['modify_info'].get('pdf') or state.detail['modify_info']['furl']], 'fid': ['9001'], 'dataId': ['101'],
                              'token': ['synthetic-token']}
            assert request.get_header('Cookie') is None
            if state.cloud_failure == 'http':
                from urllib.error import HTTPError
                raise HTTPError(request.full_url, 403, 'forbidden', {}, None)
            if state.cloud_failure == 'redirect':
                from apps.oa.approvals.sources.originals import _NoCloudRedirect
                return _NoCloudRedirect().redirect_request(request, None, 302, '', {}, 'https://other.invalid/collect')
            if state.after_cloud_download:
                state.after_cloud_download()
            body = state.cloud_pdf if state.cloud_pdf is not None else b'{"actionMsg":{"code":"denied"}}'
            response = Response(body, request.full_url)
            response.headers.update(state.cloud_headers)
            return response
        elif path == '/api/hrm/login/getAccountList':
            if state.account_redirect:
                handler, = handlers
                return handler.redirect_request(request, None, 302, '', {}, state.account_redirect)
            body = {'data': {'userid': state.actor} if state.account_data is None else state.account_data}
        elif path == '/api/doc/detail/basicInfo':
            assert params.get('docid') == ['303']
            if 'requestid' in params:
                assert params['requestid'] == ['101'] and params['isrequest'] == ['1']
                state.initialized = True
            body = {'status': 1, 'mainimagefile': state.main_file,
                    'data': {'docMain': getattr(state, 'doc_main', '')}}
        else:
            assert path == '/weaver/weaver.file.FileDownload'
            assert params == {'fileid': ['202']}
            if not state.initialized or state.still_denied:
                return Response(b'<html>permission denied</html>', 'https://oa.example.test/notice/noright.jsp')
            if state.after_native_download:
                state.after_native_download()
            return Response(state.pdf, request.full_url)
        return Response(json.dumps(body).encode(), request.full_url)

    monkeypatch.setattr(remote.safe_http, 'urlopen', open_request)
    monkeypatch.setattr(original_source.urllib.request, 'build_opener',
                        lambda *handlers: SimpleNamespace(open=partial(open_request, handlers=handlers)))
    monkeypatch.setattr(remote.DownloadTransfer, 'browser', staticmethod(lambda *_a, **_kw: pytest.fail('classified denial must stop')))
    return state

def collect_original(state, tmp_path):
    return collect_case('101', oa_api=state.client, configs=[state.client.config],
                        allow_browser_download=True, attachment_root=tmp_path / 'attachments',
                        prepared_root=tmp_path / 'prepared', source_policy=POLICY)

@pytest.mark.parametrize('fid', ['9001', None, '9999'])
def test_numberless_pdf_requires_the_same_oa_and_cloud_record(original_transport, tmp_path, fid):
    state = original_transport
    state.client.rows[0][0]['fieldShowValue'] = '9001'
    state.detail.update(number='', fid=fid)
    state.detail['modify_info']['fileType'] = '2'

    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['invoice_no'] == ''
    assert invoice['oa_display_record_id'] == '9001'
    assert invoice['fields']['invoice_number'] == {'value': '', 'read_status': 'not_provided'}
    if fid == '9001':
        assert invoice['body_read_status'] == 'content_read'
        assert invoice['files'][0]['resource_id'] == '202'
    else:
        assert invoice['body_read_status'] == 'not_read'
        assert not any(path.endswith('FileDownload') for path, _, _ in state.requests)


def test_numberless_pdf_rechecks_native_document_after_download(original_transport, tmp_path):
    state = original_transport
    state.client.rows[0][0]['fieldShowValue'] = '9001'
    state.detail['number'] = ''
    state.detail['modify_info']['fileType'] = '2'
    state.initialized = True
    state.after_native_download = lambda: setattr(state, 'main_file', '999')

    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert any(path.endswith('FileDownload') for path, _, _ in state.requests)
    assert not (tmp_path / 'prepared').exists()


def test_collect_reads_linked_original_body_via_native_context(original_transport, tmp_path):
    state = original_transport
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'content_read'
    assert invoice['files'][0]['resource_id'] == '202'
    assert len(material['resources']) == 1
    assert material['resources'][0]['source_field_path'] == 'detail[0].row[0].field[0]'
    assert material['prepared']['manifest'][0]['page_count'] == 1
    assert NUMBER in material['prepared']['structured_contents'][0]['key_text'][0]
    assert state.initialized
    downloads = [r for r in state.requests if r[0] == '/weaver/weaver.file.FileDownload']
    assert len(downloads) == 2 and downloads[0] == downloads[1]
    assert 'session=fixed' not in json.dumps(material, default=str)


@pytest.fixture
def page_original(original_transport):
    state = original_transport
    state.detail['oa'] = {'doc_id': None, 'img_id': None}
    state.detail['modify_info']['fileType'] = 2
    state.cloud_pdf = state.pdf
    return state


@pytest.mark.parametrize('account_data', [None, {'accountlist': [{'userid': 77, 'iscurrent': 1}]}],
                         ids=['top_level', 'current_list_only'])
def test_collect_prepares_official_page_pdf_when_native_ids_are_absent(page_original, tmp_path, account_data):
    state = page_original
    state.account_data = account_data
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    app = Approval(tmp_path / 'runtime', api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        app.collect(app.pending()['run_id'], expected_task_id=1)
        result = app.inspect(1)
    finally:
        app.store.connection.close()

    assert result['task']['status'] == 'prepared' and not result['submissions']
    material = json.loads(Path(result['task']['material_file']).read_text())
    invoice = material['invoice_evidence']['invoices'][0]
    source = invoice['files'][0]['original_source']
    resource = material['resources'][0]
    assert invoice['invoice_no'] == NUMBER
    assert invoice['body_read_status'] == 'content_read'
    assert source['cloud_record_id'] == '9001'
    assert source['cloud_file_id'] == '8001'
    assert 'document_id' not in source and 'native_file_id' not in source
    assert invoice['files'][0]['resource_id'] == resource['resource_id'] == 'invoice_cloud:9001:8001'
    assert resource['source_field_path'] == 'detail[0].row[0].field[0]'
    assert resource['owner_detail_id'] == 'detail[0].row[0]'
    assert resource['source_system'] == 'invoice_cloud'
    assert Path(resource['local_readonly_path']).read_bytes() == state.pdf
    assert material['prepared']['manifest'][0]['page_count'] == 1
    assert NUMBER in material['prepared']['structured_contents'][0]['key_text'][0]
    paths = [route for route, _, _ in state.requests]
    assert paths.count('/invoiceApi/file/download') == 1
    assert '/api/hrm/login/getAccountList' in paths
    assert '/api/doc/detail/basicInfo' not in paths
    assert '/weaver/weaver.file.FileDownload' not in paths
    assert 'synthetic-token' not in json.dumps(material)


@pytest.mark.parametrize('change,reason', [
    ('missing_oa', 'invoice_original_native_identity_missing'),
    ('partial', 'invoice_original_native_identity_invalid'),
    ('malformed', 'invoice_original_native_identity_invalid'),
    ('blank', 'invoice_original_native_identity_invalid'),
    ('unlinked', 'invoice_original_native_identity_invalid'),
    ('other_pdf', 'invoice_original_candidate_ambiguous'),
    ('other_format', 'invoice_original_candidate_ambiguous'),
    ('malformed_inventory', 'invoice_original_inventory_invalid'),
    ('fileType', 'invoice_original_file_mapping_mismatch'),
    ('pdf', 'invoice_original_file_mapping_mismatch'),
    ('furl', 'invoice_original_file_mapping_mismatch'),
])
def test_official_page_pdf_requires_unambiguous_link_and_file_mapping(page_original, tmp_path, monkeypatch, change, reason):
    state = page_original
    if change == 'missing_oa':
        state.detail.pop('oa')
    elif change == 'partial':
        state.detail['oa']['doc_id'] = '303'
    elif change == 'malformed':
        state.detail['oa']['img_id'] = []
    elif change == 'blank':
        state.detail['oa']['img_id'] = ''
    elif change == 'unlinked':
        config = {**CONFIG, 'flow_key': 'general_expense'}
        state.client.config = config
        monkeypatch.setattr(flow, 'load_all_configs', lambda: [config])
        field = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords'][0]['workflowRequestTableFields'][0]
        field.update(fieldName='fphm', fieldShowName='发票号码')
    elif change in {'other_format', 'other_pdf'}:
        state.detail['flist'].append({'id': '8002', 'type': 'pdf' if change == 'other_pdf' else 'ofd', 'del': 0})
    elif change == 'malformed_inventory':
        state.detail['flist'].append({'id': '8002', 'type': 'pdf', 'del': []})
    else:
        state.detail['modify_info'][change] = '8002'
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'not_read'
    assert invoice['original_binding_diagnostic']['reason'] == reason
    assert material['resources'] == []
    assert not any(route == '/invoiceApi/file/download' for route, _, _ in state.requests)


@pytest.mark.parametrize('failure,code,cloud_reads', [
    ('account', 'rpa_session_invalid', 0),
    ('foreign_current_account', 'rpa_session_invalid', 0),
    ('multiple_current_accounts', 'rpa_session_invalid', 0),
    ('actor_after_download', 'rpa_session_invalid', 1),
    ('current_account_after_download', 'rpa_session_invalid', 1),
    ('http', 'attachment_access_denied', 1),
    ('redirect', 'attachment_download_failed', 1),
    ('partially_reported', 'attachment_content_incomplete', 1),
    ('invalid_pdf', 'attachment_content_incomplete', 1),
    ('changed_workflow', 'resource_ownership_untrusted', 1),
    ('changed_source_field', 'resource_ownership_untrusted', 1),
    ('changed_file', 'resource_ownership_untrusted', 1),
    ('native_mapping_appears', 'resource_ownership_untrusted', 1),
])
def test_official_page_pdf_failure_cannot_prepare_an_invoice(page_original, tmp_path, failure, code, cloud_reads):
    state = page_original

    def source_changed():
        if failure == 'actor_after_download':
            state.actor = '88'
        elif failure == 'current_account_after_download':
            state.account_data['accountlist'][0]['userid'] = '88'
        elif failure == 'changed_workflow':
            state.workflow['workflowBaseInfo']['workflowId'] = '22222'
        elif failure == 'changed_source_field':
            fields = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords'][0]['workflowRequestTableFields']
            fields.insert(0, {'fieldName': 'unrelated', 'fieldShowValue': 'detail'})
        elif failure == 'changed_file':
            state.detail['flist'][0]['id'] = '8002'
            state.detail['modify_info'].update(pdf='8002', furl='8002')
        elif failure == 'native_mapping_appears':
            state.detail['oa'] = {'doc_id': '303', 'img_id': '202'}

    state.after_cloud_download = source_changed
    if failure == 'account':
        state.actor = '88'
    elif failure in {'foreign_current_account', 'multiple_current_accounts', 'current_account_after_download'}:
        state.account_data = {'userid': '77', 'accountlist': [
            {'userid': '88' if failure == 'foreign_current_account' else '77', 'iscurrent': 1},
        ]}
        if failure == 'multiple_current_accounts':
            state.account_data['accountlist'].append({'userid': '88', 'iscurrent': 1})
    elif failure in {'http', 'redirect', 'partially_reported'}:
        state.cloud_failure = failure
    elif failure == 'invalid_pdf':
        state.cloud_pdf = b'{"status": "not a PDF"}'
    with pytest.raises(RuntimeError, match=f'^{code}$'):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))
    routes = [route for route, _, _ in state.requests]
    assert routes.count('/invoiceApi/file/download') == cloud_reads
    assert '/api/doc/detail/basicInfo' not in routes
    assert '/weaver/weaver.file.FileDownload' not in routes


@pytest.mark.parametrize('scenario,code,session_failure', [
    ('empty_cookie', 'rpa_session_invalid', 'missing_cookie'),
    ('account_mismatch', 'rpa_session_invalid', 'account_mismatch'),
    ('unknown_redirect', 'rpa_session_invalid', 'unrecognized_redirect'),
    ('login_redirect', 'oa_session_expired', None),
    ('denial_redirect', 'attachment_access_denied', None),
])
def test_invoice_original_session_failure_receipt(page_original, tmp_path, monkeypatch, scenario, code, session_failure):
    state = page_original
    if scenario == 'empty_cookie':
        monkeypatch.setattr(remote.DownloadTransfer, '_rpa_cookie_header', lambda *_a, **_kw: '')
    elif scenario == 'account_mismatch':
        state.actor = 'private-account-id'
    else:
        redirect_path = {
            'unknown_redirect': '/session-transition',
            'login_redirect': '/login.jsp',
            'denial_redirect': '/notice/noright.jsp',
        }[scenario]
        state.account_redirect = f'https://oa.example.test{redirect_path}?id=private-redirect-id'

    assert_session_receipt(state, tmp_path, session_failure, code=code)
    if scenario == 'empty_cookie':
        assert not any(route == '/api/hrm/login/getAccountList' for route, _, _ in state.requests)


@pytest.mark.parametrize('transport', ['original_transport', 'page_original'])
@pytest.mark.parametrize('session_failure', ['account_mismatch', 'unrecognized_redirect', 'identity_unconfirmed'])
def test_session_failure_after_cloud_download(request, tmp_path, transport, session_failure):
    state = request.getfixturevalue(transport)
    state.still_denied = True
    state.cloud_pdf = state.pdf
    if session_failure == 'account_mismatch':
        state.after_cloud_download = lambda: setattr(state, 'actor', 'private-account-id')
    elif session_failure == 'unrecognized_redirect':
        redirect = 'https://oa.example.test/transition?id=private-redirect-id'
        state.after_cloud_download = lambda: setattr(state, 'account_redirect', redirect)
    else:
        state.after_cloud_download = lambda: setattr(state, 'account_data', {})

    assert_session_receipt(state, tmp_path, session_failure, stage='download', cloud_reads=1)
    routes = [route for route, _, _ in state.requests]
    assert routes.count('/weaver/weaver.file.FileDownload') == (2 if transport == 'original_transport' else 0)


@pytest.mark.parametrize('account_data,session_failure', [
    ({}, 'identity_unconfirmed'),
    ({'userid': '  '}, 'identity_unconfirmed'),
    ({'userid': ' 77 '}, 'identity_unconfirmed'),
    ({'userid': ['private-account-id']}, 'identity_unconfirmed'),
    ({'userid': '77', 'accountlist': 'invalid'}, 'identity_unconfirmed'),
    ({'userid': '77', 'accountlist': [{'iscurrent': 1}]}, 'identity_unconfirmed'),
    ({'userid': '77', 'accountlist': [
        {'userid': '77', 'iscurrent': 1}, {'userid': 'private-account-id', 'iscurrent': 1},
    ]}, 'identity_unconfirmed'),
    ({'userid': '77', 'accountlist': [{'userid': 'private-account-id', 'iscurrent': 1}]}, 'account_mismatch'),
])
def test_session_receipt_requires_a_unique_account_for_mismatch(page_original, tmp_path, account_data, session_failure):
    page_original.account_data = account_data
    assert_session_receipt(page_original, tmp_path, session_failure)


def test_session_receipt_requires_configured_identity(page_original, tmp_path, monkeypatch):
    monkeypatch.setattr(auth, 'env', lambda key, default='': default)
    assert_session_receipt(page_original, tmp_path, 'identity_unconfirmed')


def assert_session_receipt(state, tmp_path, session_failure, *, code='rpa_session_invalid',
                           stage='verification', cloud_reads=0):
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    root = tmp_path / 'runtime'
    app = Approval(root, api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        pending = app.pending()
        task_id = pending['tasks'][0]['id']
        with pytest.raises(RuntimeError, match=f'^{code}$'):
            app.collect(pending['run_id'], expected_task_id=task_id)

        inspection = app.inspect(task_id)
        assert inspection['task']['status'] == 'failed' and not inspection['task']['material_file']
        assert not inspection['reviews'] and not inspection['submissions']
        report = root / 'collection-errors' / pending['run_id'] / f'{task_id}.json'
        receipt = report.read_text()
        diagnostic, = json.loads(receipt)['diagnostics']
        assert diagnostic == inspection['collection_failure']['diagnostics'][0]
        assert diagnostic.pop('elapsed_ms') >= 0
        assert diagnostic == {
            'stage': f'invoice_original_{stage}', 'reason': code,
            'source': 'invoice_original', 'source_path': 'invoice_evidence.invoices[0]',
            **({'session_failure': session_failure} if session_failure else {}),
        }
        assert sum(route == '/invoiceApi/file/download' for route, _, _ in state.requests) == cloud_reads
        for private_value in ('private-account-id', 'private-redirect-id', 'session=fixed', 'synthetic-token'):
            assert private_value not in receipt
    finally:
        app.store.connection.close()


def test_ordinary_attachment_cannot_claim_official_page_pdf_resource_id(page_original, tmp_path):
    state = page_original
    state.client.request_context = lambda _request_id: (state.workflow, [{
        'id': 'invoice_cloud:9001:8001', 'name': 'ordinary.pdf',
        'downloadUrl': 'https://api.mypiaojia.com/invoiceApi/file/download',
    }])
    with pytest.raises(RuntimeError, match='^attachment_resource_identity_conflict$'):
        collect_original(state, tmp_path)
    assert not any(route == '/invoiceApi/file/download' for route, _, _ in state.requests)


@pytest.mark.parametrize('damage', ['truncated', 'missing_eof', 'encrypted', 'permissions_only'])
def test_official_page_pdf_requires_an_intact_unencrypted_document(page_original, tmp_path, damage):
    state = page_original
    with fitz.open(stream=state.pdf, filetype='pdf') as document:
        assert document.page_count == 1 and not document.is_repaired
        if damage == 'truncated':
            document.new_page().insert_text((40, 40), 'Page two')
            full_pdf = document.tobytes()
            state.cloud_pdf = full_pdf[:full_pdf.index(b'\nxref\n') + 1]
        elif damage == 'missing_eof':
            state.cloud_pdf = state.pdf.removesuffix(b'%%EOF\n')
            assert state.cloud_pdf != state.pdf
        else:
            state.cloud_pdf = document.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw='owner',
                                              user_pw='reader' if damage == 'encrypted' else '')
    with fitz.open(stream=state.cloud_pdf, filetype='pdf') as damaged:
        if damage == 'truncated':
            assert damaged.is_repaired and damaged.page_count == 2
        elif damage == 'missing_eof':
            assert not damaged.is_repaired and damaged.page_count == 1
        else:
            assert bool(damaged.needs_pass) is (damage == 'encrypted')
    state.cloud_headers['Content-Length'] = str(len(state.cloud_pdf))

    with pytest.raises(RuntimeError, match='^attachment_content_incomplete$') as caught:
        collect_original(state, tmp_path)

    diagnostic, = caught.value.diagnostics
    assert diagnostic['reason'] == 'cloud_pdf_invalid'
    assert diagnostic['source_path'] == 'invoice_evidence.invoices[0]'
    assert not list((tmp_path / 'prepared').rglob('*.png'))


def test_official_page_pdf_allows_trailing_pdf_whitespace(page_original, tmp_path):
    page_original.cloud_pdf = page_original.pdf + b'\x00\t\n\f\r '
    material = collect_original(page_original, tmp_path)
    resource, = material['resources']
    assert Path(resource['local_readonly_path']).read_bytes() == page_original.cloud_pdf
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'


@pytest.fixture(params=['jpg', 'png'])
def image_kind(request):
    return request.param


@pytest.fixture
def jpg_original(original_transport, image_kind):
    state = original_transport
    with fitz.open(stream=state.pdf, filetype='pdf') as document:
        state.pdf = document[0].get_pixmap().tobytes('jpeg' if image_kind == 'jpg' else 'png')
    state.content_type = 'image/jpeg' if image_kind == 'jpg' else 'image/png'
    state.detail['flist'][0]['type'] = image_kind
    state.detail['modify_info']['pdf'] = ''
    return state


@pytest.mark.parametrize('cloud', [False, True])
def test_collect_prepares_linked_jpg_original(jpg_original, tmp_path, cloud):
    state = jpg_original
    state.still_denied = cloud
    state.cloud_pdf = state.pdf if cloud else None
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'content_read'
    assert invoice['files'][0]['resource_id'] == '202'
    assert material['resources'][0]['local_readonly_path'].endswith('.' + state.detail['flist'][0]['type'])
    assert material['prepared']['manifest'][0]['status'] == 'image'
    assert len(material['prepared']['images']) == 1


@pytest.mark.parametrize('truncated', [False, True])
def test_collect_preserves_and_prepares_every_mpo_frame(jpg_original, tmp_path, truncated):
    from PIL import Image

    state = jpg_original
    state.detail['flist'][0]['type'] = 'jpg'
    state.content_type = 'image/jpeg'
    body = BytesIO()
    first = Image.new('RGB', (48, 32), 'red')
    second = Image.new('L', (24, 16), 180)
    first.save(body, format='MPO', save_all=True, append_images=[second])
    original = body.getvalue()
    state.pdf = original[:-100] if truncated else original
    if truncated:
        with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
            collect_original(state, tmp_path)
        return
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'content_read'
    assert invoice['files'][0]['page_count'] == 2
    assert material['prepared']['manifest'][0]['page_count'] == 2
    images = material['prepared']['images']
    assert len(images) == 2
    assert {image['resource_id'] for image in images} == {'202'}
    from pathlib import Path

    assert Path(material['resources'][0]['local_readonly_path']).read_bytes() == original
    for image, size in zip(images, [(48, 32), (24, 16)]):
        with Image.open(image['path']) as prepared:
            assert prepared.format == 'JPEG'
            assert prepared.size == size
            prepared.load()


@pytest.mark.parametrize('cloud', [False, True])
@pytest.mark.parametrize('body', ['truncated', 'pdf'])
def test_unreadable_jpg_original_stops_collection(jpg_original, tmp_path, cloud, body):
    state = jpg_original
    if body == 'truncated':
        state.pdf = state.pdf[:100]
    else:
        with fitz.open() as document:
            document.new_page()
            state.pdf = document.tobytes()
    state.still_denied = cloud
    state.cloud_pdf = state.pdf if cloud else None
    with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
        collect_original(state, tmp_path)


@pytest.mark.parametrize('change', ['furl', 'pdf', 'multiple'])
def test_jpg_original_requires_unambiguous_matching_reference(jpg_original, tmp_path, change):
    state = jpg_original
    if change == 'multiple':
        state.detail['flist'].append({'id': '8002', 'type': 'jpg', 'del': 0})
    else:
        state.detail['modify_info'][change] = '8002'
    material = collect_original(state, tmp_path)
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'not_read'
    assert not material['resources']
    assert not any(r[0] in {'/weaver/weaver.file.FileDownload', '/invoiceApi/file/download'}
                   for r in state.requests)


@pytest.mark.parametrize('body', ['valid', 'truncated', 'pdf'])
def test_browser_fallback_validates_jpg_original(jpg_original, tmp_path, monkeypatch, body):
    state = jpg_original
    if body == 'truncated':
        state.pdf = state.pdf[:100]
    elif body == 'pdf':
        with fitz.open() as document:
            document.new_page()
            state.pdf = document.tobytes()

    def browser(_resource, *, dest_dir, **_kwargs):
        path = dest_dir / ('browser-original.' + state.detail['flist'][0]['type'])
        path.write_bytes(state.pdf)
        return original_source.Downloaded(path)

    monkeypatch.setattr(remote.DownloadTransfer, 'native', lambda *_a, **_kw: original_source.Unavailable())
    monkeypatch.setattr(remote.DownloadTransfer, 'browser', staticmethod(browser))
    if body == 'valid':
        material = collect_original(state, tmp_path)
        assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'
    else:
        with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
            collect_original(state, tmp_path)

def test_collect_reads_cloud_original_when_native_document_remains_denied(original_transport, tmp_path):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = state.pdf
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'content_read'
    assert invoice['files'][0]['original_source']['cloud_file_id'] == '8001'
    assert material['prepared']['manifest'][0]['page_count'] == 1
    assert NUMBER in material['prepared']['structured_contents'][0]['key_text'][0]
    assert sum(r[0] == '/invoiceApi/file/download' for r in state.requests) == 1
    assert 'synthetic-token' not in json.dumps(material, default=str)
    assert not any('synthetic-token' in p.read_text(errors='ignore')
                   for p in (tmp_path / 'attachments').rglob('*.json'))

@pytest.mark.parametrize('kind', ['valid_prefix', 'late_header', 'invalid_body'])
def test_cloud_pdf_preamble_is_parsed_without_changing_original(original_transport, tmp_path, kind):
    state = original_transport
    state.still_denied = True
    prefix = b'\x00\x01synthetic-preamble\x00\x01'
    state.cloud_pdf = (prefix + state.pdf if kind == 'valid_prefix' else
                       b'x' * 1024 + state.pdf if kind == 'late_header' else
                       prefix + b'%PDF-1.7 invalid document %%EOF')
    if kind != 'valid_prefix':
        with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
            collect_original(state, tmp_path)
        assert not list((tmp_path / 'prepared').rglob('*.png'))
        return
    material = collect_original(state, tmp_path)
    resource, = material['resources']
    assert Path(resource['local_readonly_path']).read_bytes() == state.cloud_pdf
    assert resource['resource_id'] == '202'
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'
    assert material['prepared']['manifest'][0]['page_count'] == 1
    assert NUMBER in material['prepared']['structured_contents'][0]['key_text'][0]

def test_cloud_body_is_not_prepared_after_linked_file_changes(original_transport, tmp_path):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = state.pdf
    state.after_cloud_download = lambda: state.detail['modify_info'].update(furl='8002')
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'attachments').rglob('*.cloud.part'))
    assert not list((tmp_path / 'prepared').rglob('*.png'))

@pytest.mark.parametrize('change,expected', [
    ('main_file', 'resource_ownership_untrusted'),
    ('actor', 'rpa_session_invalid'),
    ('data_id', 'resource_ownership_untrusted'),
])
@pytest.mark.parametrize('preamble', [b'', b'\x00synthetic-prefix\x01'])
def test_cloud_download_rechecks_live_identity_before_preparation(original_transport, tmp_path, change, expected, preamble):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = preamble + state.pdf
    if change == 'data_id':
        field = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords'][0]['workflowRequestTableFields'][0]
        state.after_cloud_download = lambda: field.update(fieldValue='102')
    else:
        state.after_cloud_download = lambda: setattr(state, change, '999')
    with pytest.raises(RuntimeError, match='^' + expected + '$'):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'attachments').rglob('*.cloud.part'))
    assert not list((tmp_path / 'prepared').rglob('*.png'))

@pytest.mark.parametrize('failure', ['json', 'truncated', 'oversized', 'http', 'redirect'])
def test_cloud_failure_keeps_collection_unavailable(original_transport, tmp_path, monkeypatch, failure):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = b'{}' if failure == 'json' else state.pdf
    if failure == 'truncated':
        state.cloud_headers['Content-Length'] = str(len(state.pdf) + 1)
    if failure == 'oversized':
        monkeypatch.setattr(original_source, '_MAX_ORIGINAL_BYTES', 16)
    state.cloud_failure = failure
    expected = {'http': 'attachment_access_denied', 'redirect': 'attachment_download_failed'}.get(
        failure, 'attachment_content_incomplete')
    with pytest.raises(RuntimeError, match='^' + expected + '$'):
        collect_original(state, tmp_path)
    assert sum(r[0] == '/invoiceApi/file/download' for r in state.requests) == 1
    assert not list((tmp_path / 'attachments').rglob('*.cloud.part'))

@pytest.mark.parametrize('change', ['request', 'record', 'number', 'cloud_file', 'doc', 'main_file', 'actor'])
def test_untrusted_original_never_reaches_body_preparation(original_transport, tmp_path, change):
    state = original_transport
    if change == 'request':
        state.workflow['requestId'] = '999'
    elif change == 'record':
        state.detail['id'] = '999'
    elif change == 'number':
        state.detail['number'] = '999'
    elif change == 'cloud_file':
        state.detail['modify_info']['furl'] = '999'
    elif change == 'doc':
        state.detail['oa']['doc_id'] = '999'
    elif change == 'main_file':
        state.main_file = '999'
    else:
        state.actor = '88'
    if change == 'cloud_file':
        material = collect_original(state, tmp_path)
        assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'not_read'
        assert not material['resources']
    else:
        with pytest.raises(RuntimeError, match='resource_ownership_untrusted|invoice_buyer_read_failed|rpa_session_invalid'):
            collect_original(state, tmp_path)
    assert not state.initialized
    assert not any(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)

@pytest.mark.parametrize('failure', ['denied', 'invalid_pdf'])
def test_bound_original_download_or_preparation_failure_stops_collection(original_transport, tmp_path, failure):
    state = original_transport
    if failure == 'denied':
        state.still_denied = True
    else:
        state.pdf = b'broken PDF'
    with pytest.raises(RuntimeError):
        collect_original(state, tmp_path)
    assert state.initialized
    assert sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests) == 2

def test_forged_original_hint_cannot_initialize_unlinked_document(original_transport, tmp_path):
    state = original_transport
    state.detail.pop('oa')
    download_result = attachments.download_resources([
        {'id': '202', 'name': 'original.pdf',
         'downloadUrl': 'https://oa.example.test/weaver/weaver.file.FileDownload?fileid=202',
         '_invoice_original': {'document_id': '303', 'native_file_id': '202'}},
    ], dest_dir=tmp_path / 'files', timeout_sec=1, allow_browser_download=True,
        request_id='101', flow_key=CONFIG['flow_key'], sources=attachments.build_download_sources(POLICY))
    files = list(download_result.items)
    errors = [error.to_record() for error in download_result.errors]
    assert not files and errors[0]['code'] == 'resource_ownership_untrusted'
    assert not state.initialized
    assert not any(r[0] == '/api/doc/detail/basicInfo' for r in state.requests)

@pytest.mark.parametrize('other_type', ['ofd', 'jpg'])
def test_multiple_file_records_keep_partial_body_coverage(original_transport, tmp_path, other_type):
    state = original_transport
    state.detail['flist'].append({'id': '8002', 'type': other_type, 'del': 0})
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'partial_read'
    assert [f['body_read_status'] for f in invoice['files']] == ['content_read', 'not_read']
    from apps.oa.approvals.collection.invoice_originals import body_coverage
    assert body_coverage(invoice, material['resources'], material['prepared']) == 'partial_read'


def test_invoice_body_rejects_parent_only_prepared_pages():
    from apps.oa.materials.prepared import read_prepared
    from apps.oa.approvals.collection.invoice_originals import bind_prepared_bodies

    evidence = {'invoices': [{'files': [{'original_source': {'native_file_id': 'receipt'}}]}]}
    prepared = read_prepared({
        'manifest': [{'resource_id': 'receipt', 'status': 'pdf_rendered', 'page_count': 1, 'image_count': 1}],
        'images': [{'resource_id': 'child', 'parent_resource_id': 'receipt', 'source_content_sha256': 'a' * 64}],
    })
    with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
        bind_prepared_bodies(evidence, [{'resource_id': 'receipt', 'media_type': 'application/pdf'}], prepared)

@pytest.mark.parametrize('mapping', ['missing_document', 'multiple_pdfs', 'deleted_pdf'])
def test_unmapped_original_keeps_authoritative_invoice_without_guessing_download(original_transport, tmp_path, mapping):
    state = original_transport
    if mapping == 'missing_document':
        state.detail.pop('oa')
    elif mapping == 'multiple_pdfs':
        state.detail['flist'].append({'id': '8002', 'type': 'pdf', 'del': 0})
        state.detail['modify_info']['pdf'] = '8999'
    else:
        state.detail['flist'][0]['del'] = 1
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['invoice_no'] == NUMBER
    assert invoice['body_read_status'] == 'not_read'
    assert not material['resources'] and not material['prepared']['images']
    assert not state.initialized
    assert not any(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)

def test_explicit_original_pdf_is_read_without_selecting_the_other_pdf(original_transport, tmp_path):
    state = original_transport
    state.detail['flist'].append({'id': '8002', 'type': 'pdf', 'del': 0})
    state.detail['modify_info']['fileType'] = '2'
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    selected, other = invoice['files']
    assert invoice['body_read_status'] == 'partial_read'
    assert selected['original_source']['cloud_file_id'] == '8001'
    assert selected['body_read_status'] == 'content_read'
    assert other['file_id'] == '8002' and other['body_read_status'] == 'not_read'
    assert 'original_source' not in other
    assert material['prepared']['manifest'][0]['page_count'] == 1

@pytest.mark.parametrize('change', ['conflict', 'missing', 'deleted', 'duplicate'])
def test_multiple_pdf_selection_rejects_inconsistent_official_mapping(original_transport, tmp_path, change):
    state = original_transport
    state.detail['flist'].append({'id': '8002', 'type': 'pdf', 'del': 0})
    state.detail['modify_info']['fileType'] = '2'
    if change == 'conflict':
        state.detail['modify_info']['furl'] = '8002'
    elif change == 'missing':
        state.detail['modify_info']['pdf'] = '8999'
    elif change == 'deleted':
        state.detail['flist'][0]['del'] = 1
    else:
        state.detail['flist'].append(deepcopy(state.detail['flist'][0]))
    material = collect_original(state, tmp_path)
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'not_read'
    assert not material['resources']

def test_original_prepares_every_page_before_claiming_complete_body(original_transport, tmp_path):
    state = original_transport
    with fitz.open(stream=state.pdf, filetype='pdf') as document:
        document.new_page().insert_text((40, 40), 'Invoice continuation page')
        state.pdf = document.tobytes()
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['body_read_status'] == 'content_read'
    assert invoice['files'][0]['page_count'] == 2
    assert material['prepared']['manifest'][0]['page_count'] == 2
    assert len(material['prepared']['images']) == 2
    assert 'Invoice continuation page' in material['prepared']['structured_contents'][0]['key_text'][1]

def test_existing_exact_native_resource_is_downloaded_once(original_transport, tmp_path):
    state = original_transport
    resource = {'id': '202', 'name': 'ordinary.pdf',
                'downloadUrl': 'https://oa.example.test/weaver/weaver.file.FileDownload?fileid=202'}
    state.client.request_context = lambda _request_id: (state.workflow, [resource])
    material = collect_original(state, tmp_path)
    assert len(material['resources']) == 1
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'
    assert sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests) == 2

@pytest.mark.parametrize('workflow_key', [
    'travel_expense', 'business_entertainment', 'business_support_fee',
    'small_marketing_fee', 'tpm_small_marketing_fee', 'general_expense',
])
def test_original_body_uses_shared_finance_collection(workflow_key, original_transport, tmp_path, monkeypatch):
    from apps.oa.approvals.collection import case as case_bundle
    state = original_transport
    config = {**CONFIG, 'flow_key': workflow_key}
    state.client.config = config
    monkeypatch.setattr(flow, 'load_all_configs', lambda: [config])
    monkeypatch.setattr(official_sql, 'travel_extra_fields', lambda _workflow: [])
    monkeypatch.setattr(case_bundle, '_travel_resources', lambda **_kwargs: TravelEvidence.empty())
    material = collect_original(state, tmp_path)
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'
    assert material['prepared']['images']

def test_invoice_document_warning_clears_only_for_exact_read_document(original_transport, tmp_path):
    state = original_transport
    fields = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords'][0]['workflowRequestTableFields']
    for docid in ('303', '404'):
        fields.append({'fieldName': 'fpfj', 'fieldShowName': '发票附件',
                       'fieldValue': docid, 'filedHtmlShow': f'<a onclick="toDocument({docid})">原件</a>'})
    material = collect_original(state, tmp_path)
    assert [w['source_field_path'] for w in material['warnings']] == ['detail[0].row[0].field[2]']

@pytest.mark.parametrize('change', ['binding', 'cached_document'])
def test_original_binding_is_rechecked_even_when_download_is_already_readable(original_transport, tmp_path, change):
    state = original_transport
    state.initialized = True
    if change == 'binding':
        original_context = state.client.request_context
        calls = []

        def context(request_id):
            calls.append(request_id)
            if len(calls) > 1:
                state.detail['oa']['doc_id'] = '404'
            return original_context(request_id)

        state.client.request_context = context
    else:
        collect_original(state, tmp_path)
        state.main_file = '999'
    before = sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests) == before

def test_exact_native_deduplication_retains_original_verification(original_transport, tmp_path):
    state = original_transport
    state.initialized = True
    state.main_file = '999'
    state.client.request_context = lambda _request_id: (state.workflow, [
        {'id': '202', 'name': 'ordinary.pdf',
         'downloadUrl': 'https://oa.example.test/weaver/weaver.file.FileDownload?fileid=202'},
    ])
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert not any(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)

@pytest.fixture
def many_originals(request, original_transport, monkeypatch):
    state = original_transport
    state.details = {}
    state.detail_reads = []
    state.cloud_reads = []
    state.cloud_bodies = {}
    state.cloud_errors = {}
    state.native_responses = {}
    state.after_body = None
    rows = []
    for index in range(getattr(request, 'param', 27)):
        data_id = str(1000 + index)
        number = str(1000 + index).zfill(20)
        detail = deepcopy(state.detail)
        detail.update(id=str(9000 + index), fid=str(9000 + index), number=number)
        detail['flist'][0]['id'] = str(8000 + index)
        detail['modify_info'] = {'pdf': str(8000 + index), 'furl': str(8000 + index)}
        detail['oa'] = {'doc_id': str(3000 + index), 'img_id': str(2000 + index)}
        state.details[data_id] = detail
        rows.append({'workflowRequestTableFields': [{
            'fieldName': 'glfp', 'fieldShowName': '关联发票',
            'fieldValue': data_id, 'fieldShowValue': number,
        }]})
    state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords'] = rows
    original_get = state.client.get
    state.client.get = lambda path, params=None, *, retry=True: (
        {'status': '1', 'targetIds': state.details[params['ids']]['id']}
        if path == invoice_buyers.MAPPING_PATH else original_get(path, params)
    )
    original_open = remote.safe_http.urlopen

    class Response(BytesIO):
        def __init__(self, body, url):
            super().__init__(body)
            self.url = url
            self.headers = {'Content-Length': str(len(body))}

        def geturl(self):
            return self.url

        def getcode(self):
            return 200

    def open_request(request, **kwargs):
        path = urlsplit(request.full_url).path
        params = parse_qs(urlsplit(request.full_url).query)
        if request.full_url == invoice_buyers.DETAIL_URL:
            data_id = json.loads(request.data)['dataId']
            state.detail_reads.append(data_id)
            body = json.dumps({'actionMsg': {'code': '0'}, 'data': state.details[data_id]}).encode()
        elif path == '/invoiceApi/file/download':
            data_id = params['dataId'][0]
            state.cloud_reads.append(data_id)
            if data_id in state.cloud_errors:
                raise state.cloud_errors[data_id]
            if state.after_body:
                state.after_body()
            body = state.cloud_bodies.get(data_id, state.pdf)
        elif path == '/api/doc/detail/basicInfo':
            index = int(params['docid'][0]) - 3000
            body = json.dumps({'status': 1, 'mainimagefile': str(2000 + index)}).encode()
        elif path == '/weaver/weaver.file.FileDownload':
            file_id = params['fileid'][0]
            if file_id in state.native_responses:
                return Response(*state.native_responses[file_id])
            return Response(b'<html>permission denied</html>', 'https://oa.example.test/notice/noright.jsp')
        else:
            return original_open(request, **kwargs)
        return Response(body, request.full_url)

    monkeypatch.setattr(remote.safe_http, 'urlopen', open_request)
    monkeypatch.setattr(original_source.urllib.request, 'build_opener', lambda *_a: SimpleNamespace(open=open_request))
    return state


@pytest.mark.parametrize('many_originals', [3], indirect=True)
def test_official_page_pdf_preserves_every_linked_row_and_original(many_originals, tmp_path):
    state = many_originals
    rows = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords']
    rows.append(deepcopy(rows[0]))
    for index, (data_id, detail) in enumerate(state.details.items()):
        if index < 2:
            detail['oa'] = {} if index else {'doc_id': None, 'img_id': None}
            detail['modify_info']['fileType'] = '2'
        with fitz.open() as document:
            document.new_page().insert_text((40, 40), f"Original invoice {detail['number']}")
            state.cloud_bodies[data_id] = document.tobytes()
    state.details['1000']['flist'][0]['id'] = '2002'
    state.details['1000']['modify_info'].update(pdf='2002', furl='2002')
    material = collect_original(state, tmp_path)
    by_id = {resource['resource_id']: resource for resource in material['resources']}
    invoices = material['invoice_evidence']['invoices']
    assert set(by_id) == {'invoice_cloud:9000:2002', 'invoice_cloud:9001:8001', '2002'}
    assert sorted(state.cloud_reads) == ['1000', '1001', '1002']
    for invoice in invoices:
        assert invoice['body_read_status'] == 'content_read'
        source = by_id[invoice['files'][0]['resource_id']]
        assert Path(source['local_readonly_path']).read_bytes() == state.cloud_bodies[invoice['data_id']]
    refs = by_id['invoice_cloud:9000:2002']['source_references']
    assert [(ref['owner_detail_id'], ref['source_field_path']) for ref in refs] == [
        ('detail[0].row[0]', 'detail[0].row[0].field[0]'),
        ('detail[0].row[3]', 'detail[0].row[3].field[0]'),
    ]
    assert by_id['invoice_cloud:9000:2002']['owner_detail_id'] is None


@pytest.mark.parametrize('many_originals', [2], indirect=True)
@pytest.mark.parametrize('change,download_ids', [
    ('none', ['1000']), ('ticket_conflict', []), ('before', []), ('after', ['1000']),
])
def test_collect_verifies_each_linked_id_for_a_shared_official_page_pdf(many_originals, tmp_path, change, download_ids):
    state = many_originals
    first, second = state.details['1000'], state.details['1001']
    first['oa'] = {}
    first['modify_info']['fileType'] = '2'
    state.details['1001'] = deepcopy(first)
    rows = state.workflow['workflowDetailTableInfos'][0]['workflowRequestTableRecords']
    field = rows[1]['workflowRequestTableFields'][0]
    if change == 'ticket_conflict':
        state.details['1001']['number'] = second['number']
    else:
        field['fieldShowValue'] = first['number']

    def move_second_reference():
        fields = rows[1]['workflowRequestTableFields']
        fields.insert(0, {'fieldName': 'unrelated', 'fieldShowValue': 'detail'})

    if change == 'before':
        original_context = state.client.request_context

        def change_at_verification(request_id):
            if state.detail_reads:
                move_second_reference()
            return original_context(request_id)

        state.client.request_context = change_at_verification
    elif change == 'after':
        state.after_body = move_second_reference

    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    app = Approval(tmp_path / 'runtime', api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        run_id = app.pending()['run_id']
        if change == 'none':
            app.collect(run_id, expected_task_id=1)
        else:
            with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
                app.collect(run_id, expected_task_id=1)
        result = app.inspect(1)
    finally:
        app.store.connection.close()

    assert state.cloud_reads == download_ids and not result['submissions']
    assert state.detail_reads.count('1000') == state.detail_reads.count('1001')
    if change != 'none':
        assert result['task']['status'] == 'failed' and not result['task']['material_file']
        assert not list((tmp_path / 'runtime').rglob('prepared'))
        return

    assert result['task']['status'] == 'prepared' and state.detail_reads.count('1000') == 3
    material = json.loads(Path(result['task']['material_file']).read_text())
    resource, = material['resources']
    assert resource['resource_id'] == 'invoice_cloud:9000:8000'
    assert Path(resource['local_readonly_path']).read_bytes() == state.pdf
    invoices = material['invoice_evidence']['invoices']
    assert [invoice['data_id'] for invoice in invoices] == ['1000', '1001']
    for index, (invoice, reference) in enumerate(zip(invoices, resource['source_references'], strict=True)):
        owner = f'detail[0].row[{index}]'
        assert reference['owner_detail_id'] == owner
        assert reference['oa_data_id'] == invoice['data_id']
        assert reference['source_field_path'] == f'{owner}.field[0]'
        file, = invoice['files']
        assert file['original_source']['source_field_paths'] == [reference['source_field_path']]
        assert file['resource_id'] == resource['resource_id']
        assert file['source_content_sha256'] == sha256(state.pdf).hexdigest()
        assert invoice['body_read_status'] == file['body_read_status'] == 'content_read'
    assert len(material['prepared']['images']) == 1


@pytest.mark.parametrize('many_originals', [5], indirect=True)
def test_collection_explains_each_official_original_gap_and_keeps_read_material(many_originals, tmp_path):
    state = many_originals
    state.details['1001']['flist'] = []
    del state.details['1001']['oa'], state.details['1001']['modify_info']
    del state.details['1002']['flist']
    state.details['1003']['modify_info']['furl'] = 'private-reference'
    state.details['1004']['flist'] = []
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    app = Approval(tmp_path / 'runtime', api=state.client, configs=[CONFIG], source_policy=POLICY)
    with pytest.raises(RuntimeError, match='^invoice_original_coverage_incomplete$'):
        app.collect(app.pending()['run_id'], expected_task_id=1)
    result = app.inspect(1)
    app.store.connection.close()
    assert result['task']['status'] == 'failed' and not result['submissions']
    material = json.loads(Path(result['task']['material_file']).read_text())
    invoices = material['invoice_evidence']['invoices']
    assert invoices[0]['body_read_status'] == 'content_read'
    assert [invoice['body_read_status'] for invoice in invoices[1:]] == ['not_read'] * 4
    assert state.cloud_reads == ['1000']
    diagnostics = result['collection_failure']['diagnostics']
    binding = [row for row in diagnostics if row['stage'] == 'invoice_original_binding']
    assert [(row['source_path'], row['reason']) for row in binding] == [
        ('invoice_evidence.invoices[1]', 'invoice_original_not_provided'),
        ('invoice_evidence.invoices[2]', 'invoice_original_inventory_missing'),
        ('invoice_evidence.invoices[3]', 'invoice_original_file_mapping_mismatch'),
        ('invoice_evidence.invoices[4]', 'invoice_original_inventory_conflict'),
    ]
    assert all(row['elapsed_ms'] >= 0 for row in binding)
    assert 'private-reference' not in json.dumps(diagnostics)


@pytest.mark.parametrize('many_originals', [3], indirect=True)
@pytest.mark.parametrize('stage,broken_body', [
    ('invoice_original_download', b'private invoice payload'),
    ('invoice_original_preparation', b'%PDF-1.7\nprivate invoice payload'),
])
def test_collection_keeps_binding_and_body_failures_for_the_actual_invoices(
        many_originals, tmp_path, stage, broken_body):
    state = many_originals
    state.details['1000']['modify_info']['furl'] = 'private-mapping-reference'
    state.cloud_bodies['1002'] = broken_body
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    app = Approval(tmp_path / 'runtime', api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        pending = app.pending()
        task_id = pending['tasks'][0]['id']
        with pytest.raises(RuntimeError):
            app.collect(pending['run_id'], expected_task_id=task_id)
        inspection = app.inspect(task_id)
        assert inspection['task']['status'] == 'failed' and not inspection['task']['material_file']
        assert set(state.cloud_reads) == {'1001', '1002'}
        diagnostics = inspection['collection_failure']['diagnostics']
        binding, downstream = diagnostics
        assert binding['source_path'] == 'invoice_evidence.invoices[0]'
        assert binding['stage'] == 'invoice_original_binding'
        assert binding['reason'] == 'invoice_original_file_mapping_mismatch'
        assert binding['source'] == 'invoice_cloud' and binding['elapsed_ms'] >= 0
        assert downstream['source_path'] == 'invoice_evidence.invoices[2]'
        assert downstream['stage'] == stage
        assert downstream['source'] == ('invoice_cloud' if stage == 'invoice_original_download' else 'invoice_original')
        assert downstream['elapsed_ms'] >= 0
        assert downstream['reason'] == (
            'cloud_signature_mismatch' if stage == 'invoice_original_download' else 'preparation_exception'
        )
        receipt = json.dumps(diagnostics)
        for private_value in ('private', '2002', '8002', '9002', 'synthetic-token'):
            assert private_value not in receipt
        assert not inspection['submissions']
    finally:
        app.store.connection.close()


@pytest.mark.parametrize('many_originals', [3], indirect=True)
@pytest.mark.parametrize('fault,reason,facts', [
    ('timeout', 'attachment_download_failed', {'exception_type': 'TimeoutError'}),
    ('http', 'attachment_access_denied', {'http_status': 403}),
])
def test_collection_keeps_known_original_failures_after_the_first_fatal_result(
        many_originals, tmp_path, fault, reason, facts):
    from urllib.error import HTTPError

    state = many_originals
    state.native_responses.update({
        '2000': (b'<html>expired</html>', 'https://oa.example.test/login.jsp'),
        '2002': (b'', 'https://oa.example.test/weaver/weaver.file.FileDownload'),
    })
    state.cloud_errors['1001'] = (
        TimeoutError('private upstream timeout') if fault == 'timeout'
        else HTTPError('https://example.invalid/private', 403, 'private upstream error', {}, None)
    )
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    app = Approval(tmp_path / 'runtime', api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        pending = app.pending()
        task_id = pending['tasks'][0]['id']
        with pytest.raises(RuntimeError, match='^oa_session_expired$'):
            app.collect(pending['run_id'], expected_task_id=task_id)
        inspection = app.inspect(task_id)
        assert inspection['task']['status'] == 'failed' and not inspection['task']['material_file']
        assert not inspection['submissions'] and state.cloud_reads == ['1001']
        assert not list((tmp_path / 'runtime' / 'materials').rglob('prepared'))
        diagnostics = inspection['collection_failure']['diagnostics']
        assert [(row['source_path'], row['reason'], row['source']) for row in diagnostics] == [
            ('invoice_evidence.invoices[0]', 'oa_session_expired', 'invoice_original'),
            ('invoice_evidence.invoices[1]', reason, 'invoice_cloud'),
        ]
        assert {key: diagnostics[1][key] for key in facts} == facts
        assert all(row['stage'] == 'invoice_original_download' and row['elapsed_ms'] >= 0 for row in diagnostics)
        receipt = json.dumps(diagnostics)
        assert 'private' not in receipt and '2001' not in receipt
    finally:
        app.store.connection.close()


def test_many_originals_keep_full_body_coverage_with_bounded_context_reads(many_originals, tmp_path):
    material = collect_original(many_originals, tmp_path)
    assert len(material['resources']) == len(material['prepared']['images']) == 27
    assert all(entry['body_read_status'] == 'content_read'
               for entry in material['invoice_evidence']['invoices'])
    assert len(many_originals.cloud_reads) == 27
    assert len(many_originals.detail_reads) <= 27 * 3

def test_many_originals_reject_binding_change_before_preparing_any_body(many_originals, tmp_path):
    many_originals.after_body = lambda: many_originals.details['1000']['oa'].update(doc_id='999')
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(many_originals, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))
    many_originals.after_body = None
    many_originals.details['1000']['oa']['doc_id'] = '3000'
    material = collect_original(many_originals, tmp_path)
    assert len(material['prepared']['images']) == 27
    assert len(many_originals.cloud_reads) == 54

def test_original_batch_stop_keeps_downloaded_files_unprepared(many_originals, monkeypatch, tmp_path):
    stopped = []
    monkeypatch.setattr(attachments.runtime_control, 'stop_requested', lambda: bool(stopped))
    many_originals.after_body = lambda: stopped.append(True)
    with pytest.raises(RuntimeError, match='^oa_run_stopped$'):
        collect_original(many_originals, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))

@pytest.mark.parametrize('change', ['binding', 'body'])
def test_original_cache_reuse_requires_current_binding_and_bytes(original_transport, tmp_path, change):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = state.pdf
    material = collect_original(state, tmp_path)
    if change == 'binding':
        state.detail['flist'][0]['id'] = '8002'
        state.detail['modify_info'] = {'pdf': '8002', 'furl': '8002'}
        with fitz.open(stream=state.pdf, filetype='pdf') as document:
            document.new_page().insert_text((40, 40), 'Replacement original')
            state.cloud_pdf = document.tobytes()
    else:
        from pathlib import Path
        Path(material['resources'][0]['local_readonly_path']).write_bytes(b'%PDF changed')
    material = collect_original(state, tmp_path)
    assert sum(r[0] == '/invoiceApi/file/download' for r in state.requests) == 2
    assert len(material['prepared']['images']) == (2 if change == 'binding' else 1)
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'

@pytest.mark.parametrize('failure_point', [2, 3])
def test_original_context_transport_failure_preserves_download_error_contract(
    original_transport, tmp_path, failure_point,
):
    state = original_transport
    context = state.client.request_context
    calls = []

    def failing_context(request_id):
        calls.append(request_id)
        if len(calls) == failure_point:
            raise RuntimeError('synthetic_transport_failed')
        return context(request_id)

    state.client.request_context = failing_context
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))

def test_original_stop_during_final_context_read_prevents_preparation(original_transport, tmp_path, monkeypatch):
    state = original_transport
    context = state.client.request_context
    calls = []
    stopped = []
    monkeypatch.setattr(attachments.runtime_control, 'stop_requested', lambda: bool(stopped))

    def stopping_context(request_id):
        calls.append(request_id)
        if len(calls) == 3:
            stopped.append(True)
        return context(request_id)

    state.client.request_context = stopping_context
    with pytest.raises(RuntimeError, match='^oa_run_stopped$'):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))

def test_new_collection_redownloads_unchanged_bound_body(original_transport, tmp_path):
    state = original_transport
    state.still_denied = True
    state.cloud_pdf = state.pdf
    collect_original(state, tmp_path)
    material = collect_original(state, tmp_path)
    assert sum(r[0] == '/invoiceApi/file/download' for r in state.requests) == 2
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'content_read'

def test_original_legacy_cache_waits_for_final_binding_check(original_transport, tmp_path, monkeypatch):
    state = original_transport
    collect_original(state, tmp_path)
    entry = attachments.attachment_cache.latest_attachment_file('101', CONFIG['flow_key'], '202')
    writes = []
    monkeypatch.setattr(attachments, '_load_manifest', lambda _root: {'resources': {'202': entry}})
    monkeypatch.setattr(attachments.attachment_cache, 'latest_attachment_file', lambda *_a: None)
    monkeypatch.setattr(attachments.attachment_cache, 'record_attachment_file', lambda **kwargs: writes.append(kwargs))
    context = state.client.request_context
    calls = []

    def changing_context(request_id):
        calls.append(request_id)
        if len(calls) == 3:
            state.detail['oa']['doc_id'] = '404'
        return context(request_id)

    state.client.request_context = changing_context
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert not writes



@pytest.mark.parametrize('cached_state', ['unchanged', 'bytes_changed', 'document_changed'])
def test_explicit_original_cache_reuse_checks_current_document_and_bytes(
    original_transport, tmp_path, cached_state,
):
    from pathlib import Path

    state = original_transport
    material = collect_original(state, tmp_path)
    source = material['invoice_evidence']['invoices'][0]['files'][0]['original_source']
    path = Path(material['resources'][0]['local_readonly_path'])
    if cached_state == 'bytes_changed':
        path.write_bytes(b'%PDF changed')
    elif cached_state == 'document_changed':
        state.main_file = '999'
    targets = [{
        'id': '202', 'name': 'invoice-original-202.pdf',
        'downloadUrl': '/weaver/weaver.file.FileDownload?fileid=202',
        '_invoice_original': source,
    }]
    before = sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)
    download_result = attachments.download_resources(
        targets, dest_dir=tmp_path / 'attachments' / CONFIG['flow_key'] / '101',
        timeout_sec=1, allow_browser_download=True,
        request_id='101', flow_key=CONFIG['flow_key'], reuse_cache=True,
     sources=attachments.build_download_sources(POLICY))
    files = list(download_result.items)
    errors = [error.to_record() for error in download_result.errors]
    after = sum(r[0] == '/weaver/weaver.file.FileDownload' for r in state.requests)
    if cached_state == 'document_changed':
        assert files == [] and errors[0]['code'] == 'resource_ownership_untrusted'
        assert after == before
    else:
        assert errors == []
        assert files[0]['reused'] is (cached_state == 'unchanged')
        assert after - before == (0 if cached_state == 'unchanged' else 1)
        assert Path(files[0]['path']).read_bytes() == state.pdf


@pytest.mark.parametrize('failure', ['binding_changed', 'stopped'])
def test_failed_mixed_original_batch_never_publishes_cache(
    original_transport, tmp_path, monkeypatch, failure,
):
    state = original_transport
    source = {'cloud_record_id': '9001', 'cloud_file_id': '8001',
              'document_id': '303', 'native_file_id': '202'}
    targets = [
        {'id': '202', 'name': 'invoice-original-202.pdf', '_invoice_original': source,
         'downloadUrl': 'https://oa.example.test/weaver/weaver.file.FileDownload?fileid=202'},
        {'id': 'ordinary', 'name': 'ordinary.pdf', 'allowExtraDownloadHost': True,
         'downloadUrl': 'https://files.example.test/ordinary.pdf'},
    ]
    original_open = remote.safe_http.urlopen

    class Response(BytesIO):
        def __init__(self, url):
            super().__init__(state.pdf)
            self.url = url

        def geturl(self):
            return self.url

    def open_request(request, **kwargs):
        if request.full_url == 'https://files.example.test/ordinary.pdf':
            return Response(request.full_url)
        return original_open(request, **kwargs)

    monkeypatch.setattr(remote.safe_http, 'urlopen', open_request)
    context = state.client.request_context
    reads = []
    stopped = []

    def changing_context(request_id):
        reads.append(request_id)
        if len(reads) == 2:
            if failure == 'binding_changed':
                state.detail['oa']['doc_id'] = '404'
            else:
                stopped.append(True)
        return context(request_id)

    monkeypatch.setattr(attachments.runtime_control, 'stop_requested', lambda: bool(stopped))
    state.client.request_context = changing_context
    destination = tmp_path / 'mixed'
    download_result = attachments.download_resources(
        targets, dest_dir=destination, timeout_sec=1, allow_browser_download=True,
        request_id='101', flow_key=CONFIG['flow_key'],
     sources=attachments.build_download_sources(POLICY))
    files = list(download_result.items)
    errors = [error.to_record() for error in download_result.errors]
    expected = 'resource_ownership_untrusted' if failure == 'binding_changed' else 'oa_run_stopped'
    assert files == [] and errors[0]['code'] == expected
    assert list(destination.rglob('*.pdf'))
    state.detail['oa']['doc_id'] = '303'
    stopped.clear()
    state.client.request_context = context
    download_result = attachments.download_resources(
        targets, dest_dir=destination, timeout_sec=1, allow_browser_download=True,
        request_id='101', flow_key=CONFIG['flow_key'], reuse_cache=True,
     sources=attachments.build_download_sources(POLICY))
    files = list(download_result.items)
    errors = [error.to_record() for error in download_result.errors]
    assert errors == []
    assert [item['resource_id'] for item in files] == ['202', 'ordinary']
    assert all(item['reused'] is False for item in files)
    assert files[0]['path'] != files[1]['path']
    assert all(Path(item['path']).read_bytes() == state.pdf for item in files)
    assert b'session=fixed' not in b''.join(path.read_bytes() for path in destination.rglob('*') if path.is_file())

@pytest.mark.parametrize('transport', ['original_transport', 'page_original'])
@pytest.mark.parametrize('body,shape', [
    (b'', 'empty'),
    (b' \r\n {"message":"private-body-value"}', 'json_like'),
    (b'\xef\xbb\xbf<!DOCTYPE HTML><title>private-body-value</title>', 'markup_like'),
    (b'\x1f\x8bprivate-body-value', 'gzip_marker'),
    (b'PK\x03\x04private-body-value', 'zip_marker'),
    (b'\xff\xd8\xffprivate-body-value', 'jpeg_marker'),
    (b'\x89PNG\r\n\x1a\nprivate-body-value', 'png_marker'),
    (b'bad preamble %PDF-1.7 private-body-value', 'pdf_marker'),
    (b'private-body-value', 'unknown'),
])
@pytest.mark.parametrize('run_uuid', [
    pytest.param(UUID('90018001-aaaa-4aaa-aaaa-aaaaaaaaaaaa'), id='collision'),
    pytest.param(UUID('bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb'), id='no-collision'),
])
def test_failed_cloud_original_records_only_safe_body_shape(
        request, tmp_path, monkeypatch, transport, body, shape, run_uuid):
    monkeypatch.setattr('apps.oa.approvals.store.uuid4', lambda: run_uuid)
    material_uuid = UUID('cccccccc-cccc-4ccc-8ccc-cccccccccccc')
    monkeypatch.setattr('apps.oa.approvals.operations.uuid4', lambda: material_uuid)
    state = request.getfixturevalue(transport)
    state.still_denied = True
    state.cloud_pdf = body
    state.cloud_headers['Content-Type'] = 'application/pdf; private-header-value'
    state.client.pending_rows = lambda: [{
        'request_id': '101', 'workflow_key': CONFIG['flow_key'],
        'received_at': '2026-01-01 09:00:00', 'operator_id': 'tester',
    }]
    root = tmp_path / 'runtime'
    app = Approval(root, api=state.client, configs=[CONFIG], source_policy=POLICY)
    try:
        pending = app.pending()
        task_id = pending['tasks'][0]['id']
        with pytest.raises(RuntimeError, match='^attachment_content_incomplete$'):
            app.collect(pending['run_id'], expected_task_id=task_id)

        inspection = app.inspect(task_id)
        assert inspection['task']['status'] == 'failed' and not inspection['task']['material_file']
        assert not inspection['submissions']
        report = root / 'collection-errors' / pending['run_id'] / f'{task_id}.json'
        receipt = json.loads(report.read_text())
        assert receipt.pop('run_id') == pending['run_id'] == run_uuid.hex
        assert receipt.pop('material_directory') == str(root / 'materials' / str(task_id) / material_uuid.hex)
        payload = json.dumps(receipt)
        for private_value in ('private-body-value', 'private-header-value', 'synthetic-token', '9001', '8001'):
            assert private_value not in payload
        diagnostic, = receipt['diagnostics']
        assert diagnostic == inspection['collection_failure']['diagnostics'][0]
        assert diagnostic.pop('elapsed_ms') >= 0
        assert diagnostic == {
            'stage': 'invoice_original_download', 'reason': 'cloud_signature_mismatch',
            'source': 'invoice_cloud', 'source_path': 'invoice_evidence.invoices[0]',
            'http_status': 200, 'invoice_body_shape': shape,
        }
        assert sum(route == '/invoiceApi/file/download' for route, _, _ in state.requests) == 1
    finally:
        app.store.connection.close()


@pytest.mark.parametrize('failure,reason', [
    ('json', 'cloud_signature_mismatch'),
    ('truncated', 'cloud_length_mismatch'),
    ('oversized', 'cloud_content_too_large'),
    ('invalid_length', 'cloud_content_length_invalid'),
])
def test_cloud_incomplete_original_preserves_safe_failure_diagnostics(
        original_transport, tmp_path, monkeypatch, failure, reason):
    from apps.oa.approvals.collection.case import CollectionFailure

    state = original_transport
    state.still_denied = True
    state.cloud_pdf = b'{}' if failure == 'json' else state.pdf
    if failure == 'truncated':
        state.cloud_headers['Content-Length'] = str(len(state.pdf) + 1)
    elif failure == 'oversized':
        monkeypatch.setattr(original_source, '_MAX_ORIGINAL_BYTES', 16)
    elif failure == 'invalid_length':
        state.cloud_headers['Content-Length'] = 'invalid'
    with pytest.raises(CollectionFailure, match='^attachment_content_incomplete$') as caught:
        collect_original(state, tmp_path)
    diagnostic, = caught.value.diagnostics
    elapsed_ms = diagnostic.pop('elapsed_ms')
    assert elapsed_ms >= 0
    assert diagnostic == {
        'stage': 'invoice_original_download', 'reason': reason, 'source': 'invoice_cloud',
        'source_path': 'invoice_evidence.invoices[0]',
        **({'http_status': 200, 'invoice_body_shape': 'json_like'} if failure == 'json' else {}),
    }
    assert 'synthetic-token' not in json.dumps(caught.value.diagnostics)
    assert not list((tmp_path / 'prepared').rglob('*.png'))


def test_ofd_invoice_reads_its_explicit_official_pdf(original_transport, tmp_path, monkeypatch):
    state = original_transport
    state.detail['flist'].insert(0, {'id': '8000', 'type': 'ofd', 'del': 0})
    state.detail['modify_info'].update(furl='8000', pdf='8001', fileType='4')
    state.cloud_pdf = state.pdf
    monkeypatch.setattr(remote.DownloadTransfer, 'native',
                        lambda *a, **kw: pytest.fail('native OFD must not be treated as PDF'))
    material = collect_original(state, tmp_path)
    invoice = material['invoice_evidence']['invoices'][0]
    pdf, = [file for file in invoice['files'] if file['media_type'] == 'pdf']
    ofd, = [file for file in invoice['files'] if file['media_type'] == 'ofd']
    assert pdf['body_read_status'] == 'content_read'
    assert ofd['body_read_status'] == 'not_read'
    assert pdf['original_source']['original_cloud_file_id'] == '8000'
    assert material['prepared']['manifest'][0]['page_count'] == 1
    assert sum(row[0] == '/invoiceApi/file/download' for row in state.requests) == 1


@pytest.mark.parametrize('change', ['missing_ofd', 'wrong_pdf', 'multiple_ofd'])
def test_ofd_pdf_mapping_requires_a_unique_explicit_pair(original_transport, tmp_path, change):
    state = original_transport
    state.detail['flist'].insert(0, {'id': '8000', 'type': 'ofd', 'del': 0})
    state.detail['modify_info'].update(furl='8000', pdf='8001', fileType='4')
    if change == 'missing_ofd':
        state.detail['modify_info']['furl'] = '7999'
    elif change == 'wrong_pdf':
        state.detail['modify_info']['pdf'] = '8999'
    else:
        state.detail['flist'].append({'id': '8002', 'type': 'ofd', 'del': 0})
    material = collect_original(state, tmp_path)
    assert material['invoice_evidence']['invoices'][0]['body_read_status'] == 'not_read'
    assert not material['resources']


@pytest.mark.parametrize('change,reason', [('pdf', 'resource_ownership_untrusted'),
                                            ('ofd', 'resource_ownership_untrusted'),
                                            ('actor', 'rpa_session_invalid')])
def test_official_pdf_rechecks_ofd_pair_and_actor_after_download(original_transport, tmp_path, change, reason):
    state = original_transport
    state.detail['flist'].insert(0, {'id': '8000', 'type': 'ofd', 'del': 0})
    state.detail['modify_info'].update(furl='8000', pdf='8001', fileType='4')
    state.cloud_pdf = state.pdf
    if change == 'actor':
        state.after_cloud_download = lambda: setattr(state, 'actor', '78')
    else:
        state.after_cloud_download = lambda: state.detail['modify_info'].update(
            **{'pdf' if change == 'pdf' else 'furl': '8999'})
    with pytest.raises(RuntimeError, match=reason):
        collect_original(state, tmp_path)
    assert not list((tmp_path / 'prepared').rglob('*.png'))


@pytest.fixture
def ofd_document_attachment(original_transport, monkeypatch):
    from apps.oa.approvals.sources import sql_templates

    state = original_transport
    state.detail['flist'].insert(0, {'id': '8000', 'type': 'ofd', 'del': 0})
    state.detail['modify_info'].update(furl='8000', pdf='8001', fileType='4')
    state.main_file = ''
    state.doc_main = ''
    state.cloud_pdf = state.pdf
    state.document_rows = [{'docid': 303, 'imagefileid': 202, 'imagefilename': 'original.ofd',
                            'doctype': 1, 'isextfile': '1', 'docfiletype': '2'}]
    state.sql_calls = []

    def query(name, params, *, require_connection=False):
        assert name == 'document_ofd_attachment'
        assert params == {'document_id': 303} and require_connection
        rendered = sql_templates.render_query(name, params)
        assert rendered.max_rows == 2 and rendered.timeout_sec == 5
        state.sql_calls.append(name)
        return state.document_rows

    monkeypatch.setattr(official_sql, '_query_rows', query)
    return state


def test_official_pdf_can_verify_the_documents_sole_ofd_attachment(ofd_document_attachment, tmp_path):
    state = ofd_document_attachment
    material = collect_original(state, tmp_path)
    pdf, = [file for file in material['invoice_evidence']['invoices'][0]['files']
            if file['media_type'] == 'pdf']
    assert pdf['body_read_status'] == 'content_read'
    assert len(state.sql_calls) >= 3
    assert sum(row[0] == '/invoiceApi/file/download' for row in state.requests) == 1


@pytest.mark.parametrize('change', ['missing', 'multiple', 'document', 'file', 'role',
                                     'doctype', 'filetype', 'extension', 'doc_body', 'main', 'sql'])
def test_ofd_attachment_requires_a_unique_current_binding(ofd_document_attachment, tmp_path, monkeypatch, change):
    state = ofd_document_attachment
    if change == 'missing':
        state.document_rows = []
    elif change == 'multiple':
        state.document_rows *= 2
    elif change == 'doc_body':
        state.doc_main = 'Unexpected document body'
    elif change == 'main':
        state.main_file = '999'
    elif change == 'sql':
        def unavailable(*_args, **_kwargs):
            raise RuntimeError('official_sql_unavailable')
        monkeypatch.setattr(official_sql, '_query_rows', unavailable)
    else:
        field, value = {'document': ('docid', 999), 'file': ('imagefileid', 999),
                        'role': ('isextfile', '0'), 'doctype': ('doctype', 2),
                        'filetype': ('docfiletype', '1'), 'extension': ('imagefilename', 'other.pdf')}[change]
        state.document_rows[0][field] = value
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert not any(row[0] == '/invoiceApi/file/download' for row in state.requests)
    assert not list((tmp_path / 'prepared').rglob('*.png'))


def test_ofd_attachment_binding_is_rechecked_after_cloud_download(ofd_document_attachment, tmp_path):
    state = ofd_document_attachment
    state.after_cloud_download = lambda: state.document_rows[0].update(imagefileid=999)
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert sum(row[0] == '/invoiceApi/file/download' for row in state.requests) == 1
    assert not list((tmp_path / 'prepared').rglob('*.png'))


def test_regular_pdf_still_requires_its_native_main_file(ofd_document_attachment, tmp_path):
    state = ofd_document_attachment
    state.detail['flist'] = [state.detail['flist'][1]]
    state.detail['modify_info'].update(furl='8001', fileType='1')
    with pytest.raises(RuntimeError, match='^resource_ownership_untrusted$'):
        collect_original(state, tmp_path)
    assert state.sql_calls == []
