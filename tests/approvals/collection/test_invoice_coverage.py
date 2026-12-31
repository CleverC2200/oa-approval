from __future__ import annotations

from apps.oa.approvals.sources import travel_browser
from tests.approvals.travel_fakes import recorded_observations

from tests.approvals.source_fakes import POLICY

import json

import pytest

from apps.oa.approvals.sources import invoices as invoice_buyers
from apps.oa.approvals.collection.case import collect_case
from tests.approvals.invoice_fakes import CONFIG, NUMBER, InvoiceApi, linked_field


GENERAL_EXPENSE = {'flow_key': 'general_expense', 'workflow_id': '195021', 'workflow_name': '通用费用报销申请流程'}


@pytest.fixture
def cloud_http(monkeypatch):
    payloads = {'101': {
        'number': NUMBER,
        'comm_info': {
            'pro': {'cname': '电子发票（铁路电子客票）', 'type': 47, 'date': '2026-09-01'},
            'price': {'total': '43.00'},
            'buyer': {'company': '示例食品有限公司'},
            'payer': {},
        },
        'flist': [{'id': 'file-101', 'type': 'pdf', 'size': 1024, 'del': 0,
                   'name': 'private-name.pdf', 'url': 'https://private.invalid/file'}],
        'user': {'name': 'private-person'},
        'modify_info': {'pdf': 'https://private.invalid/token'},
    }}

    class Response:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self):
            return json.dumps({'actionMsg': {'code': '0'}, 'data': self.data}).encode()

    def urlopen(request, **_kwargs):
        data_id = json.loads(request.data)['dataId']
        return Response(payloads[data_id])

    monkeypatch.setattr(invoice_buyers.safe_http, 'urlopen', urlopen)
    return payloads


def collect(api=None):
    api = api or InvoiceApi()
    return collect_case('synthetic-request', oa_api=api, configs=[api.config],
                        allow_browser_download=False, source_policy=POLICY)


def test_linked_rail_ticket_retains_authoritative_fields_without_duplicate_upload(cloud_http):
    material = collect()
    entry = material['invoice_evidence']['invoices'][0]
    assert entry['invoice_no'] == NUMBER
    assert entry['data_id'] == '101'
    assert entry['source_field_paths'] == ['detail[0].row[0].field[0]']
    assert entry['fields']['invoice_type'] == {
        'value': '电子发票（铁路电子客票）', 'read_status': 'present',
    }
    assert entry['fields']['total'] == {'value': '43.00', 'read_status': 'present'}
    assert entry['fields']['seller'] == {'value': '', 'read_status': 'not_provided'}
    assert entry['files'] == [{
        'file_id': 'file-101', 'media_type': 'pdf', 'size_bytes': 1024,
        'read_status': 'record_present', 'body_read_status': 'not_read',
    }]
    assert material['resources'] == []
    assert material['prepared']['images'] == []
    assert entry['body_read_status'] == 'not_read'
    assert not any(fact['name'] == '发票销售方' for fact in material['authority_facts'])
    assert not any(sentinel in json.dumps(material) for sentinel in (
        'private-name', 'private-person', 'private.invalid', 'synthetic-token',
    ))


def test_cloud_invoice_number_conflict_never_reaches_trusted_material(cloud_http):
    cloud_http['101']['number'] = '00000000000000000999'
    with pytest.raises(RuntimeError, match='^invoice_buyer_read_failed$'):
        collect()


def test_each_invoice_preserves_exact_multiple_row_binding_and_partial_fields(cloud_http):
    cloud_http['101']['ext'] = json.dumps({'products': [
        {'name': '示例商品'}, {'name': None}, {'name': '示例服务'},
    ]})
    cloud_http['202'] = {'number': '00000000000000000202', 'comm_info': {
        'pro': {'cname': '增值税普通发票'},
        'price': {'total': '74.00'},
    }, 'ext': json.dumps({'content': '示例商品', 'products': []})}
    material = collect(InvoiceApi(rows=[
        [linked_field()], [linked_field()],
        [linked_field('202', '00000000000000000202')],
    ]))
    entries = material['invoice_evidence']['invoices']
    assert [entry['invoice_no'] for entry in entries] == [NUMBER, '00000000000000000202']
    assert entries[0]['source_field_paths'] == [
        'detail[0].row[0].field[0]', 'detail[0].row[1].field[0]',
    ]
    assert entries[1]['source_field_paths'] == ['detail[0].row[2].field[0]']
    assert entries[1]['fields']['issue_date']['read_status'] == 'not_provided'
    assert entries[1]['fields']['buyer']['read_status'] == 'not_provided'
    assert entries[1]['file_records_status'] == 'not_provided'
    assert entries[1]['body_read_status'] == 'not_read'
    assert entries[0]['consumption'] == {'read_status': 'partial_read', 'summary': '', 'items': [
        {'source_row': 1, 'name': '示例商品'}, {'source_row': 3, 'name': '示例服务'},
    ]}
    assert entries[1]['consumption'] == {'read_status': 'partial_read', 'summary': '示例商品', 'items': []}
    facts = {(fact['name'], fact['subject_ref']): fact['value'] for fact in material['authority_facts']}
    assert facts[('发票价税合计', NUMBER)] == '43.00'
    assert facts[('发票价税合计', '00000000000000000202')] == '74.00'
    assert facts[('发票类型', NUMBER)] == '电子发票（铁路电子客票）'
    assert facts[('发票开票日期', NUMBER)] == '2026-09-01'


@pytest.mark.parametrize('config', [
    {'flow_key': 'travel_expense', 'workflow_id': '138023', 'workflow_name': '差旅费报销流程'},
    {'flow_key': 'business_entertainment', 'workflow_id': '138024', 'workflow_name': '业务招待费报销申请流程'},
    {'flow_key': 'business_support_fee', 'workflow_id': '138025', 'workflow_name': '业务支持费报销流程'},
    {'flow_key': 'small_marketing_fee', 'workflow_id': '138026', 'workflow_name': '小额市场费用报销申请流程'},
    CONFIG,
    GENERAL_EXPENSE,
])
def test_six_finance_collectors_preserve_same_invoice_coverage(config, monkeypatch, cloud_http):
    from apps.oa.approvals.sources import travel as travel_orders

    cloud_http['101']['ext'] = json.dumps({
        'content': '示例商品',
        'products': [{'name': ' 示例商品 ', 'amount': '45'}, {'name': '示例商品', 'amount': '-2'}],
        'issuer': 'private-invoice-payload',
    })
    api = InvoiceApi(config=config)
    if config['flow_key'] == 'travel_expense':
        travel_context(api, monkeypatch)
    material = collect_case('synthetic-request', oa_api=api, configs=[config],
                            allow_browser_download=config['flow_key'] == 'travel_expense', source_policy=POLICY)
    invoice = material['invoice_evidence']['invoices'][0]
    assert invoice['fields']['total']['value'] == '43.00'
    assert invoice['fields']['seller']['read_status'] == 'not_provided'
    assert invoice['consumption'] == {'read_status': 'content_read', 'summary': '示例商品', 'items': [
        {'source_row': 1, 'name': '示例商品'}, {'source_row': 2, 'name': '示例商品'},
    ]}
    assert 'private-invoice-payload' not in json.dumps(material)
    assert any(fact['name'] == '发票价税合计' and fact['value'] == '43.00'
               for fact in material['authority_facts'])


def test_general_expense_links_rent_and_utilities_to_their_own_residence_rows(cloud_http):
    rows = []
    charges = [('房屋租赁费',), ('电费',), ('水费',), ('暖气费',), ('房租', '电费')]
    for index, names in enumerate(charges, start=1):
        record = str(200 + index)
        number = record.zfill(20)
        cloud_http[record] = {'number': number, 'ext': {'products': [{'name': name} for name in names]}}
        rows.append([{'fieldName': 'subject', 'fieldShowName': '预算科目', 'fieldShowValue': '办公费-驻地费'},
                     linked_field(record, number)])

    material = collect(InvoiceApi(rows=rows, config=GENERAL_EXPENSE))
    subjects = {field['path']: field['value'] for field in material['declared_fields'] if field['name'] == '预算科目'}
    items_by_link = {path: tuple(item['name'] for item in invoice['consumption']['items'])
                     for invoice in material['invoice_evidence']['invoices'] for path in invoice['source_field_paths']}
    for index, names in enumerate(charges):
        assert subjects[f'detail[0].row[{index}].field[0]'] == '办公费-驻地费'
        assert items_by_link[f'detail[0].row[{index}].field[1]'] == names


def test_deleted_and_malformed_cloud_files_do_not_become_readable_evidence(cloud_http):
    cloud_http['101']['flist'] = [
        {'id': 'deleted-file', 'type': 'pdf', 'del': '1', 'size': 10},
        {'id': {'token': 'private-file-token'}, 'type': 'pdf', 'del': 0},
        {'id': 'valid-file', 'type': 'jpg', 'del': 0, 'size': True},
        {'type': 'pdf'},
        'not-a-file-record',
    ]
    entry = collect()['invoice_evidence']['invoices'][0]
    assert entry['files'] == [{
        'file_id': 'valid-file', 'media_type': 'jpg',
        'read_status': 'record_present', 'body_read_status': 'not_read',
    }]
    assert 'private-file-token' not in json.dumps(entry)


def test_cloud_number_missing_does_not_replace_oa_link_with_inferred_fact(cloud_http):
    del cloud_http['101']['number']
    entry = collect()['invoice_evidence']['invoices'][0]
    assert entry['invoice_no'] == NUMBER
    assert entry['fields']['invoice_number'] == {'value': '', 'read_status': 'not_provided'}
    assert entry['fields']['total'] == {'value': '43.00', 'read_status': 'present'}


@pytest.mark.parametrize(('extension', 'status'), [(None, 'not_provided'), ('{invalid', 'unresolved')])
def test_missing_or_malformed_consumption_keeps_invoice_identity(extension, status, cloud_http):
    cloud_http['101']['ext'] = extension
    invoice = collect()['invoice_evidence']['invoices'][0]
    assert invoice['invoice_no'] == NUMBER
    assert invoice['consumption'] == {'read_status': status, 'summary': '', 'items': []}


def travel_context(api, monkeypatch, *dates):
    original = api.request_context

    def request_context(request_id):
        workflow, resources = original(request_id)
        workflow['workflowMainTableInfo'] = {'requestRecords': [{
            'workflowRequestTableFields': [{
                'fieldName': 'lcbh', 'fieldShowName': '流程编号',
                'fieldShowValue': 'SYNTHETIC-TRAVEL',
            }, {'fieldName': 'fjsl', 'fieldShowName': '附件数量', 'fieldShowValue': '0'}, *dates],
        }]}
        return workflow, resources

    api.request_context = request_context
    monkeypatch.setattr(travel_browser.BrowserAdapter, 'ensure_available', staticmethod(lambda: True))
    recorded_observations(monkeypatch, lambda *_a, **_k: [{
        'text': 'SYNTHETIC-TRAVEL', 'resources': [], 'attachment_scan_status': 'empty',
    }])


@pytest.mark.parametrize('start,end,issued,years,covered', [
    ('2025-12-01', '2025-12-31', '2025-01-01', [2025], True),
    ('2025-12-01', '2025-12-31', '2026-01-01', [2025], False),
    ('2025-12-21', '2026-01-20', '2025-01-01', [2025, 2026], True),
    ('2025-12-21', '2026-01-20', '2026-12-31', [2025, 2026], True),
    ('2025-12-21', '2026-01-20', '2024-12-31', [2025, 2026], False),
    ('2025-12-21', '2026-01-20', '2027-01-01', [2025, 2026], False),
    ('2025-12-21', '2026-01-20', '', [2025, 2026], None),
    ('2025-12-21', '2026-01-20', '2026-02-29', [2025, 2026], None),
    ('2025-12-21', '', '2025-01-01', [], None),
    ('2026-01-20', '2025-12-21', '2025-01-01', [], None),
    ('2024-12-21', '2026-01-20', '2025-01-01', [], None),
])
def test_fuel_invoice_years_follow_main_period_and_own_expense(monkeypatch, cloud_http, start, end, issued, years, covered):
    config = {'flow_key': 'travel_expense', 'workflow_id': '138023', 'workflow_name': '差旅费报销流程'}

    def field(name, value):
        return {'fieldName': name, 'fieldShowValue': value}

    def line(kind, data_id, number):
        return [field('fylx', kind), {'fieldName': 'fphm', 'fieldShowName': '发票号码',
                                    'fieldValue': data_id, 'fieldShowValue': number}]

    cloud_http['101']['comm_info']['pro'] = {'cname': '电子发票', 'date': issued}
    other = '00000000000000000202'
    cloud_http['202'] = {'number': other, 'comm_info': {'pro': {'date': '2024-01-01'}}}
    api = InvoiceApi(config=config, rows=[line('带车出差油补', '101', NUMBER), line('交通费', '202', other)])
    travel_context(api, monkeypatch, field('bxrq', '2026-01-30'), field('bxksrq', start), field('bxjsrq', end))
    material = collect_case('synthetic-request', oa_api=api, configs=[config],
                            allow_browser_download=True, source_policy=POLICY)
    fuel, transport = material['invoice_evidence']['invoices']
    assert fuel['fuel_invoice_period']['years'] == years
    assert fuel['fuel_invoice_period']['covers_issue_year'] is covered
    assert 'fuel_invoice_period' not in transport


def test_same_fuel_line_compares_each_invoice_separately(monkeypatch, cloud_http):
    other = '00000000000000000202'
    cloud_http['101']['id'] = 'cloud-101'
    cloud_http['202'] = {'id': 'cloud-202', 'number': other, 'comm_info': {'pro': {'date': '20241231'}}}
    config = {'flow_key': 'travel_expense', 'workflow_id': '138023', 'workflow_name': '差旅费报销流程'}
    api = InvoiceApi(config=config, rows=[[
        {'fieldName': 'fylx', 'fieldShowValue': '带车出差油补'},
        {'fieldName': 'fphm', 'fieldShowName': '发票号码', 'fieldValue': '101,202',
         'fieldShowValue': f'{NUMBER},{other}'},
    ]])
    travel_context(api, monkeypatch,
                   {'fieldName': 'bxksrq', 'fieldShowValue': '2025-12-01'},
                   {'fieldName': 'bxjsrq', 'fieldShowValue': '2026-01-31'})
    material = collect_case('synthetic-request', oa_api=api, configs=[config],
                            allow_browser_download=True, source_policy=POLICY)
    invoices = material['invoice_evidence']['invoices']
    assert {x['invoice_no']: x['fuel_invoice_period']['covers_issue_year'] for x in invoices} == {
        NUMBER: True, other: False}
    for invoice in invoices:
        assert invoice['fuel_invoice_period']['source_field_paths'] == ['detail[0].row[0].field[1]']
