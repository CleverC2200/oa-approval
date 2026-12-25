import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from apps.oa.approvals import forms
from apps.oa.approvals.collection import case
from apps.oa.approvals.sources import invoices, travel_hotel, travel_invoices
from apps.oa.approvals.sources.travel_evidence import CandidateObservation, TravelEvidence
from tests.approvals.invoice_fakes import InvoiceApi, linked_field
from tests.approvals.source_fakes import POLICY
from tests.approvals.sources.test_travel import browser_transport, collect_travel


def expense(**changes):
    return {'cpbh': '0600', 'ddlx': '06001', 'sjly': '2', 'ywdh': 'TR-SYNTHETIC',
            'id': 'expense-a', 'dbid': 'detail-a', 'ygid': 'person-a', 'bxdh': 'SYNTHETIC-TRAVEL', **changes}


def order():
    return {'status': '200', 'result': {'ddbh': 'TR-SYNTHETIC',
        'ckxxVOList': [{'id': 'passenger-a', 'cxrYgid': 'person-a', 'cxrXm': '示例乘客'}],
        'invoiceList': [{'id': 'invoice-a', 'mxid': 'passenger-a', 'cxrxm': '示例乘客',
                         'appStatus': '3', 'invoiceNo': '00000000000000000001',
                         'invoiceUrl': '123/invoice.ofd', 'fpje': '43.00',
                         'fptt': '示例公司', 'nsrsbh': 'SYNTHETIC-TAX'}]}}


def payment_row(payment, detail='detail-air', kind='国内机票'):
    return [
        {'fieldName': 'slvid', 'fieldValue': detail},
        {'fieldName': 'fylx', 'fieldShowName': '费用类型', 'fieldShowValue': kind},
        {'fieldName': 'zffs', 'fieldShowName': '支付方式', 'fieldShowValue': payment},
    ]


def online_evidence(rows, expenses):
    workflow, _ = InvoiceApi(rows=rows).request_context('12')
    observation = CandidateObservation(
        text='SYNTHETIC-TRAVEL 线上订单无需发票 公司月结', scan_status='empty',
        expense_rows=tuple(expenses), native_inventory_verified=True,
    )
    return TravelEvidence.assemble(
        [observation], fields=forms.extract_fields(workflow),
        request_id='12', flow_mark='SYNTHETIC-TRAVEL', expected_resource_count=0,
    )


@pytest.mark.parametrize('payments, exempt', [
    (['公司月结', '个人垫付'], [0]),
    (['个人垫付', '公司月结'], [1]),
    (['公司月结', '公司月结'], [0, 1]),
    (['公司月结', ''], [0]),
    (['混合支付'], []),
    (['个人垫付'], []),
])
def test_online_payment_scope_follows_oa_lines_sharing_one_order(payments, exempt):
    evidence = online_evidence([payment_row(p) for p in payments], [
        expense(cpbh='AIR', ddlx='AIR-ORDER', dbid='detail-air'),
    ])
    paths = [f'detail[0].row[{index}]' for index in exempt]
    assert evidence.invoice_exempt_details == frozenset(paths)
    assert evidence.all_expenses_invoice_exempt is (len(exempt) == len(payments))
    facts = [json.loads(item['value']) for item in evidence.facts if item['name'] == '胜意线上免票订单']
    assert [fact['OA明细位置'] for fact in facts] == ([paths] if paths else [])
    if paths:
        assert facts[0]['支付方式'] == '公司月结'
        assert facts[0]['订单类型'] == '国内机票'


def test_multiple_monthly_rows_cannot_cover_an_unmatched_expense_by_count():
    evidence = online_evidence([payment_row('公司月结'), payment_row('公司月结')], [
        expense(cpbh='AIR', dbid='detail-air'),
        expense(cpbh='OTHER', id='expense-b', dbid='unmatched', sjly='3'),
    ])
    assert len(evidence.invoice_exempt_details) == 2
    assert not evidence.all_expenses_invoice_exempt


@pytest.mark.parametrize('fault', ['offline', 'no_source', 'no_order', 'other_detail', 'duplicate_binding',
                                   'duplicate_payment', 'duplicate_link', 'missing_payment', 'conflicting_value'])
def test_monthly_payment_requires_a_confirmed_online_order_and_unambiguous_oa_line(fault):
    row = payment_row('公司月结')
    expenses = [expense(cpbh='AIR', dbid='detail-air')]
    if fault == 'duplicate_binding':
        expenses.append(expense(cpbh='AIR', id='expense-b', dbid='detail-air'))
    elif fault == 'duplicate_payment':
        row.append(payment_row('个人垫付')[-1])
    elif fault == 'duplicate_link':
        row.append(payment_row('', detail='other')[0])
    elif fault == 'missing_payment':
        row.pop()
    elif fault == 'conflicting_value':
        row[-1]['fieldValue'] = '个人垫付'
    else:
        expenses[0].update({'offline': {'sjly': '3'}, 'no_source': {'sjly': ''},
                            'no_order': {'ywdh': ''}, 'other_detail': {'dbid': 'other'}}[fault])
    evidence = online_evidence([row], expenses)
    assert not evidence.invoice_exempt_details
    assert not evidence.all_expenses_invoice_exempt
    assert not any(item['name'] == '胜意线上免票订单' for item in evidence.facts)


def test_monthly_payment_has_no_product_allowlist_and_existing_exemptions_do_not_require_it():
    evidence = online_evidence([
        payment_row('个人垫付', 'rail', '火车票'), payment_row('', 'hotel', '酒店'),
        payment_row('公司月结', 'other', '其他出行'),
    ], [expense(id=kind, cpbh=product, dbid=kind, ywdh=kind)
        for kind, product in [('rail', '0600'), ('hotel', '0300'), ('other', 'OTHER')]])
    assert evidence.all_expenses_invoice_exempt
    assert len(evidence.invoice_exempt_details) == 3


@pytest.mark.parametrize('mode', ['online', 'mixed', 'monthly', 'split', 'incomplete_manual_scope', 'missing_attachment_lists',
                                  'stale_attachment_list'])
def test_normal_collection_uses_order_data_and_retains_invoice_requirements_for_offline_rows(
    browser_transport, tmp_path, mode,
):
    config = {'flow_key': 'travel_expense', 'workflow_id': '138023', 'workflow_name': '差旅费报销流程'}
    expenses = [
        expense(fysm='示例火车', xcrqs='2026-11-06 10:00:00'),
        expense(cpbh='0300', ddlx='03001', ywdh='HOTEL-A', id='expense-b', dbid='detail-b', fysm='示例酒店'),
        expense(ddlx='06003', ywdh='TR-CHANGE', id='expense-change', dbid='detail-change', fysm='示例火车改签'),
    ]
    rows = [
        [{'fieldName': 'slvid', 'fieldValue': 'detail-a'}, linked_field('101', 'invalid-reference')],
        [{'fieldName': 'slvid', 'fieldValue': 'detail-b'}],
        [{'fieldName': 'slvid', 'fieldValue': 'detail-change'}],
    ]
    if mode == 'mixed':
        expenses.append(expense(id='expense-c', dbid='detail-c', sjly='3'))
        rows.append([{'fieldName': 'slvid', 'fieldValue': 'detail-c'}, linked_field('103')])
    if mode in {'monthly', 'split'}:
        expenses.append(expense(cpbh='AIR', ddlx='AIR-ORDER', id='expense-air', dbid='detail-air', ywdh='AIR-A'))
        rows.append([*payment_row('公司月结'), linked_field('104', 'invalid-reference')])
        if mode == 'split':
            rows.append([*payment_row('个人垫付'), linked_field('105')])
    api = InvoiceApi(config=config, rows=rows)
    workflow, _ = api.request_context('12')
    workflow['requestId'] = '12'
    workflow['workflowMainTableInfo'] = {'requestRecords': [{'workflowRequestTableFields': [
        {'fieldName': 'lcbh', 'fieldShowName': '流程编号', 'fieldShowValue': 'SYNTHETIC-TRAVEL'},
        {'fieldName': 'fjsl', 'fieldShowName': '附件数量', 'fieldShowValue': '2'},
    ]}]}
    api.request_context = lambda _: (workflow, [])
    invoice_reads = []

    def unavailable_invoice_source(path, *_args, **_kwargs):
        invoice_reads.append(path)
        raise RuntimeError('invoice_cloud_token_failed')

    def order_detail(url):
        if urlsplit(url).path == travel_hotel.HOTEL_ORDER_DETAIL_PATH:
            return {'success': True, 'result': {'ddbh': 'HOTEL-A'}}
        pytest.fail('normal collection must not request train invoice details')

    api.get = unavailable_invoice_source
    outcome = {'expense_rows': [{**row, 'bxpch': 'BATCH-A', 'fjList': []} for row in expenses],
               'hotel_response': order_detail}
    base_result = {'bxdzb': {'bxdh': 'SYNTHETIC-TRAVEL', 'bxpch': 'BATCH-A'}, 'fjList': []}
    if mode != 'incomplete_manual_scope':
        outcome['base_results'] = [base_result]
    if mode in {'missing_attachment_lists', 'stale_attachment_list'}:
        base_result.pop('fjList')
        for row in outcome['expense_rows']:
            row.pop('fjList')
    if mode == 'stale_attachment_list':
        outcome['base_results'].insert(0, {'bxdzb': {'bxdh': 'OLDER-REPORT', 'bxpch': 'BATCH-B'}, 'fjList': []})
    browser_transport.outcomes[True] = outcome
    kwargs = dict(oa_api=api, configs=[config], source_policy=POLICY, allow_browser_download=True,
                  attachment_timeout_sec=1, attachment_root=tmp_path/'attachments',
                  invoice_title_reader=lambda: pytest.fail('pure online expenses do not need the buyer title source'))

    if mode in {'mixed', 'split'}:
        with pytest.raises(case.CollectionFailure, match='invoice_buyer_read_failed'):
            case.collect_case('12', **kwargs)
        assert invoice_reads == [invoices.TOKEN_PATH]
    elif mode in {'incomplete_manual_scope', 'missing_attachment_lists', 'stale_attachment_list'}:
        with pytest.raises(case.CollectionFailure, match='travel_attachment_resources_incomplete'):
            case.collect_case('12', **kwargs)
        assert invoice_reads == []
    else:
        material = case.collect_case('12', **kwargs)
        assert invoice_reads == []
        assert material['resources'] == []
        assert material['attachment_presence']['status'] == 'confirmed_empty'
        assert material['attachment_scan']['native_manual_inventory_verified'] is True
        assert 'invoice_title_reference' not in material
        facts = {item['subject_ref']: json.loads(item['value']) for item in material['authority_facts']
                 if item['name'] == '胜意线上免票订单'}
        if mode == 'monthly':
            assert facts['travel_expense:expense-air']['OA明细位置'] == ['detail[0].row[3]']
        assert facts['travel_expense:expense-a']['OA明细位置'] == ['detail[0].row[0]']
        assert facts['travel_expense:expense-a']['行程开始时间'] == '2026-11-06 10:00:00'
        assert facts['travel_expense:expense-b']['订单类型'] == '酒店'
        assert facts['travel_expense:expense-change']['订单类型'] == '火车'
        assert any(item['name'] == '商旅住宿订单详情' for item in material['authority_facts'])
    assert [urlsplit(url).path for url, _ in browser_transport.requests] == [travel_hotel.HOTEL_ORDER_DETAIL_PATH]


def test_explicit_source_adds_order_originals_without_changing_manual_inventory(browser_transport):
    browser_transport.outcomes[True] = {'expense_rows': [expense(), expense(id='expense-b')], 'hotel_payload': order()}
    browser_transport.cookies = [{'domain': 'trip.example.test', 'name': 'session', 'value': 'private-cookie'}]
    evidence = collect_travel(count='0', include_travel_order_invoices=True)
    assert evidence.errors == ()
    target, = evidence.download_targets
    assert target['id'] == 'travel_platform:123'
    assert target['downloadUrl'] == 'https://trip.example.test/fcfile/fcc/opera/getFile/123/invoice.ofd'
    assert target['_ephemeral_cookie_header'] == 'session=private-cookie'
    assert evidence.attachment_scan_record()['status'] == 'empty'
    facts = [json.loads(item['value']) for item in evidence.facts if item['name'] == '商旅订单发票']
    assert [item['expense_id'] for item in facts] == ['expense-a', 'expense-b']
    assert all(item['invoices'][0]['resource_id'] == target['id'] for item in facts)
    assert 'private-cookie' not in json.dumps(evidence.facts)
    assert len(browser_transport.requests) == 1
    url, kwargs = browser_transport.requests[0]
    assert url.endswith(travel_invoices.TRAIN_DETAIL_PATH)
    assert json.loads(kwargs['data']) == {'ddbh': 'TR-SYNTHETIC', 'czlx': ''}
    assert kwargs['headers']['Content-Type'] == 'application/json'
    assert all(page.closed for browser in browser_transport.browsers for page in browser.pages)


@pytest.mark.parametrize('fault,code', [
    ('order', 'order_mismatch'), ('passenger', 'passenger_mismatch'),
    ('file', 'file_invalid'), ('missing_file', 'file_invalid'),
    ('malformed_number', 'file_invalid'), ('response', 'response_invalid'),
])
def test_untrusted_order_invoice_stops_collection(browser_transport, fault, code):
    payload = order()
    result = payload['result']
    if fault == 'order':
        result['ddbh'] = 'OTHER'
    elif fault == 'passenger':
        result['invoiceList'][0]['mxid'] = 'OTHER'
    elif fault == 'file':
        result['invoiceList'][0]['invoiceUrl'] = 'https://other.invalid/123/a.ofd?secret=value'
    elif fault == 'missing_file':
        result['invoiceList'][0]['invoiceUrl'] = ''
    elif fault == 'malformed_number':
        result['invoiceList'][0]['invoiceNo'] = False
    else:
        payload['status'] = '500'
    browser_transport.outcomes[True] = {'expense_rows': [expense()], 'hotel_payload': payload}
    evidence = collect_travel(count='0', include_travel_order_invoices=True)
    assert evidence.errors[0].code == 'travel_order_invoice_' + code
    assert evidence.download_targets == ()
    assert 'secret' not in str(evidence.errors)


def test_other_employee_invoices_are_not_collected(browser_transport):
    payload = order()
    payload['result']['ckxxVOList'].append({'id': 'passenger-b', 'cxrYgid': 'person-b', 'cxrXm': '其他乘客'})
    payload['result']['invoiceList'].append({**payload['result']['invoiceList'][0], 'mxid': 'passenger-b', 'cxrxm': '其他乘客', 'invoiceUrl': '456/other.ofd'})
    browser_transport.outcomes[True] = {'expense_rows': [expense()], 'hotel_payload': payload}
    evidence = collect_travel(count='0', include_travel_order_invoices=True)
    assert evidence.errors == ()
    assert [item['id'] for item in evidence.download_targets] == ['travel_platform:123']


def test_unissued_invoice_is_preserved_without_requesting_issue_or_download(browser_transport):
    payload = order()
    payload['result']['invoiceList'][0].update(appStatus='1', invoiceUrl='')
    browser_transport.outcomes[True] = {'expense_rows': [expense()], 'hotel_payload': payload}
    evidence = collect_travel(count='0', include_travel_order_invoices=True)
    assert evidence.errors == ()
    assert evidence.download_targets == ()
    fact, = [json.loads(item['value']) for item in evidence.facts if item['name'] == '商旅订单发票']
    assert fact['invoices'][0]['appStatus'] == '1'
    assert len(browser_transport.requests) == 1


def test_expense_binding_failure_does_not_read_another_report():
    request = SimpleNamespace(post=lambda *a, **kw: pytest.fail('must not read order'))
    records = travel_invoices.read_invoices(request, [expense(bxdh='OTHER')], marker='SYNTHETIC-TRAVEL', origin='https://trip.example.test', timeout_sec=1)
    assert records[0]['reason'] == 'travel_order_expense_binding_invalid'


def test_order_invoice_keeps_oa_detail_links_and_rejects_conflicting_file_identity():
    payload = order()
    request = SimpleNamespace(post=lambda *a, **kw: SimpleNamespace(status=200, json=lambda: payload))
    records = travel_invoices.read_invoices(request, [expense()], marker='SYNTHETIC-TRAVEL', origin='https://trip.example.test', timeout_sec=1)
    result = TravelEvidence.assemble([CandidateObservation(text='SYNTHETIC-TRAVEL', scan_status='empty', order_invoices=tuple(records))],
        fields=[{'field_name': 'slvid', 'raw_value': 'detail-a', 'path': 'detail[4].row[0].field[9]'}], request_id='12', flow_mark='SYNTHETIC-TRAVEL', expected_resource_count=0)
    fact = json.loads(next(item['value'] for item in result.facts if item['name'] == '商旅订单发票'))
    assert fact['oa_detail_refs'] == ['detail[4].row[0]']
    second = json.loads(json.dumps(records[0]))
    second['invoices'][0]['invoiceNo'] = None
    resources, facts = travel_invoices.project([second, *records, second], [])
    assert len(resources) == len(facts) == 3
    conflicting = json.loads(json.dumps(second))
    conflicting['invoices'][0]['invoiceNo'] = '00000000000000000002'
    with pytest.raises(ValueError, match='file_conflict'):
        travel_invoices.project([*records, second, conflicting], [])


@pytest.mark.parametrize('declared_count', ['0', '1', '2'])
@pytest.mark.parametrize('existing_attachment', [False, True])
def test_complete_collection_counts_order_invoices_without_counting_form_mirrors_twice(browser_transport, monkeypatch, tmp_path, declared_count, existing_attachment):
    from zipfile import ZipFile
    from apps.oa.approvals.collection import case, downloads
    from tests.approvals.source_fakes import POLICY
    from tests.approvals.invoice_fakes import InvoiceApi

    config = {'flow_key': 'travel_expense', 'workflow_id': '138023', 'workflow_name': '差旅费报销流程'}
    api = InvoiceApi(config=config, rows=[[{'fieldName': 'slvid', 'fieldValue': 'detail-a'}]])
    workflow, _ = api.request_context('12')
    workflow['requestId'] = '12'
    workflow['workflowMainTableInfo'] = {'requestRecords': [{'workflowRequestTableFields': [
        {'fieldName': 'lcbh', 'fieldShowName': '流程编号', 'fieldShowValue': 'SYNTHETIC-TRAVEL'},
        {'fieldName': 'fjsl', 'fieldShowName': '附件数量', 'fieldShowValue': declared_count},
    ]}]}
    if existing_attachment:
        workflow['workflowMainTableInfo']['requestRecords'][0]['workflowRequestTableFields'].append({
            'fieldName': 'fpfj', 'fieldShowName': '发票附件',
            'fieldValue': 'https://trip.example.test/fcfile/fcc/opera/getFile/123/invoice.ofd',
            'fieldShowValue': 'invoice.ofd',
        })
    api.request_context = lambda _: (workflow, [])
    payload = order()
    payload['result']['invoiceList'][0]['invoiceNo'] = ''
    browser_transport.outcomes[True] = {'expense_rows': [expense()], 'hotel_payload': payload}
    original = tmp_path / 'invoice.ofd'
    with ZipFile(original, 'w') as archive:
        archive.writestr('Doc_0/Pages/Page_0/Content.xml',
            '<Page><TextCode>电子发票（铁路电子客票）</TextCode>'
            '<TextCode>电子客票号:0000000000000000000000001</TextCode>'
            '<TextCode>发票号码:00000000000000000001</TextCode>'
            '<TextCode>示例公司</TextCode><TextCode>SYNTHETIC-TAX</TextCode><TextCode>43.00</TextCode></Page>')
    calls = []

    def download(targets, **kwargs):
        calls.extend(targets)
        return downloads.DownloadResult(tuple({'resource_id': item['id'], 'path': str(original), 'name': item['name']} for item in targets), (), 'complete')

    monkeypatch.setattr(downloads, 'download_resources', download)
    if declared_count == '2':
        with pytest.raises(case.CollectionFailure, match='travel_attachment_resources_incomplete'):
            case.collect_case('12', oa_api=api, configs=[config], source_policy=POLICY, allow_browser_download=True,
                              attachment_timeout_sec=1, include_travel_order_invoices=True)
        assert calls == []
        return
    material = case.collect_case('12', oa_api=api, configs=[config], source_policy=POLICY, allow_browser_download=True,
                                 attachment_timeout_sec=1, attachment_root=tmp_path/'attachments',
                                 prepared_root=tmp_path/'prepared', include_travel_order_invoices=True)
    assert len(calls) == 1
    resource, = material['resources']
    assert resource['resource_id'] == ('trip_file:123' if existing_attachment else 'travel_platform:123')
    prepared, = material['prepared']['structured_contents']
    assert prepared['source_resource_id'] == resource['resource_id']
    assert '发票号: 00000000000000000001' in prepared['key_text']
    assert '示例公司' in prepared['key_text']
    assert 'SYNTHETIC-TAX' in prepared['key_text']
    fact = json.loads(next(item['value'] for item in material['authority_facts'] if item['name'] == '商旅订单发票'))
    assert fact['oa_detail_refs'] == ['detail[0].row[0]']
    assert fact['invoices'][0]['invoiceNo'] == ''
    assert fact['invoices'][0]['resource_id'] == resource['resource_id']


@pytest.mark.parametrize('source_ids,declared_count,complete', [
    ({'201', '202'}, 4, True),
    ({'201', '202', '123'}, 4, True),
    ({'201'}, 4, False),
    ({'201', '202'}, 5, False),
])
def test_declared_count_includes_deduplicated_order_invoices_and_requires_manual_files(browser_transport, source_ids, declared_count, complete):
    payload = order()
    payload['result']['invoiceList'].append({
        **payload['result']['invoiceList'][0], 'id': 'invoice-b',
        'invoiceNo': '00000000000000000002', 'invoiceUrl': '124/invoice-b.ofd',
    })
    browser_transport.outcomes[True] = {
        'expense_rows': [expense(fjList=[
            {'id': 'attachment-a', 'fjdz': '201/manual-a.pdf', 'fjmc': 'manual-a.pdf'},
            {'id': 'attachment-b', 'fjdz': '202/manual-b.pdf', 'fjmc': 'manual-b.pdf'},
        ]), expense(id='expense-b')],
        'hotel_payload': payload,
    }
    evidence = collect_travel(count=str(declared_count), include_travel_order_invoices=True)
    assert evidence.errors == ()
    assert len(evidence.download_targets) == 4
    assert len(evidence.attachment_scan_record()['inventory']) == 2
    coverage = evidence.coverage(
        source_file_ids=source_ids,
        source_resource_count=len(source_ids),
        declared_count=declared_count,
    )
    assert coverage.complete is complete
    assert coverage.counts['trusted_source_sighting_count'] == 4


def test_missing_expense_source_is_not_treated_as_no_order_invoices(browser_transport):
    browser_transport.outcomes[True] = {'expense_rows': None}
    evidence = collect_travel(count='0', include_travel_order_invoices=True)
    assert evidence.errors[0].code == 'travel_order_expenses_unavailable'


@pytest.mark.parametrize('status', [302, 403, 500])
def test_failed_order_read_preserves_technical_failure(status):
    request = SimpleNamespace(post=lambda *a, **kw: SimpleNamespace(status=status))
    records = travel_invoices.read_invoices(request, [expense()], marker='SYNTHETIC-TRAVEL', origin='https://trip.example.test', timeout_sec=1)
    assert records[0]['reason'] == 'travel_order_invoice_http_failed'
    assert records[0]['invoices'] == []


@pytest.mark.parametrize('missing', [True, False])
def test_pending_invoice_without_list_remains_explicit_unissued_fact(missing):
    payload = order()
    result = payload['result']
    result['sfkp'] = '0'
    result['ckxxVOList'][0].update(kpzt='0', pkKpztmc='待提交')
    if missing:
        result.pop('invoiceList')
    else:
        result['invoiceList'] = None
    request = SimpleNamespace(post=lambda *a, **kw: SimpleNamespace(status=200, json=lambda: payload))
    records = travel_invoices.read_invoices(request, [expense()], marker='SYNTHETIC-TRAVEL', origin='https://trip.example.test', timeout_sec=1)
    assert records[0]['read_status'] == 'read'
    assert records[0]['invoice_status'] == 'not_submitted'
    resources, facts = travel_invoices.project(records, [])
    assert resources == []
    assert json.loads(facts[0]['value'])['invoice_status'] == 'not_submitted'


def test_missing_invoice_list_with_issued_status_still_fails():
    payload = order()
    payload['result'].pop('invoiceList')
    payload['result']['sfkp'] = '0'
    payload['result']['ckxxVOList'][0]['kpzt'] = '3'
    request = SimpleNamespace(post=lambda *a, **kw: SimpleNamespace(status=200, json=lambda: payload))
    records = travel_invoices.read_invoices(request, [expense()], marker='SYNTHETIC-TRAVEL', origin='https://trip.example.test', timeout_sec=1)
    assert records[0]['reason'] == 'travel_order_invoice_records_invalid'
