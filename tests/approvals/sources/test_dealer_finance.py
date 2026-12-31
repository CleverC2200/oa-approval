from unittest.mock import MagicMock, Mock

import pytest

from apps.oa.approvals.sources import dealer_closure_reader, dealer_finance as finance


@pytest.fixture
def refund(monkeypatch):
    context = {'workflow_id': '195056', 'actual_node': {'currentnodetype': '1'}}
    monkeypatch.setattr(finance.dealer_finance_delivery, 'snapshot', lambda *args, **kwargs: context)
    monkeypatch.setattr(finance, '_settings', lambda: {'refund_dms_connector': 'test'})
    monkeypatch.setattr(finance.dealer_closure, 'settings', lambda: {})
    worker = Mock(return_value={'credit_limit': 100, 'rows': []})
    dms = Mock(return_value={'123': {}})
    monkeypatch.setattr(finance.dealer_closure, '_worker', worker)
    monkeypatch.setattr(finance.temporary_refund_dms, 'read', dms)

    def collect(**fields):
        def record(values):
            return {'workflowRequestTableFields': [
                {'fieldName': name, 'fieldValue': value} for name, value in values.items()]}

        workflow = {'workflowMainTableInfo': {'requestRecords': [record(fields)]},
                    'workflowDetailTableInfos': [{'workflowRequestTableRecords': [
                        record({'jxskhbm': '000123', 'tkje': '50'})]}]}
        return finance.collect(None, workflow, [], origins=None)

    return collect, worker, dms


@pytest.mark.parametrize(('fields', 'expected'), [
    ({}, 'P001'), ({'gsdm': ''}, 'P001'), ({'gsdm': '  \t'}, 'P001'), ({'gsdm': ' A001 '}, 'A001'),
])
def test_refund_uses_one_normalized_company_for_dms_and_bi(refund, fields, expected):
    collect, worker, dms = refund
    evidence = collect(**fields, bxgsdm=' P001 ')
    customer = evidence['customers']['123']
    assert evidence['company_code'] == customer['company'] == dms.call_args.args[1] == expected
    assert [call.args[:2] for call in worker.call_args_list] == [
        ('sap_credit', {'customer_code': '123'}),
        ('doris', {'company_code': expected, 'customer_code': '123'}),
    ]
    assert customer['bi'] == {'status': 'read', 'value': []}


def test_refund_rejects_invalid_company_before_queries(refund):
    collect, worker, dms = refund
    with pytest.raises(ValueError, match='dealer_finance_company_invalid'):
        collect(gsdm='?', bxgsdm='P001')
    worker.assert_not_called()
    dms.assert_not_called()


@pytest.mark.parametrize('companies', [(), ('A001',), ('A001', 'B002', 'A001')])
def test_unassigned_refund_keeps_every_balance_by_company_without_selecting_one(refund, companies, monkeypatch):
    collect, worker, dms = refund
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    rows = [{'cust_code': '123', 'company_code': code, 'pre_end_balance': index,
             'gl_special_code': 'A', 'gl_special_balance': 0, 'freezers_qty': None,
             'three_financing_amt': 50 if code == 'B002' else 0} for index, code in enumerate(companies)]
    cursor.fetchall.return_value = rows
    monkeypatch.setattr(dealer_closure_reader, 'connect_read_source', lambda path: connection)

    def read(mode, payload, config):
        if mode == 'sap_credit':
            return {'credit_limit': 100}
        assert mode == 'refund_balances'
        return dealer_closure_reader.refund_balances({**payload, 'connection': {'doris_connector': 'test'}})

    worker.side_effect = read
    evidence = collect(gsdm=' ', bxgsdm=' ')
    customer = evidence['customers']['123']
    assert evidence['company_code'] is customer['company'] is dms.call_args.args[1] is None
    assert customer['bi_by_company'] == {'status': 'read', 'value': {
        code: [row for row in rows if row['company_code'] == code] for code in set(companies)}}
    assert 'bi' not in customer
    assert not finance.incomplete_reads(evidence)
    assert cursor.execute.call_args.args[1] == ['123']
    connection.close.assert_called_once()


@pytest.mark.parametrize('response', [
    {'rows': [{'cust_code': '456', 'company_code': 'A001'}]},
    {'rows': [{'cust_code': '123', 'company_code': 'A001'}, {'cust_code': '123', 'company_code': None}]},
    RuntimeError('balance_unavailable'),
])
def test_unassigned_refund_rejects_incomplete_or_foreign_bi_results(refund, response):
    collect, worker, _ = refund
    worker.side_effect = [{'credit_limit': 100}, response]
    evidence = collect()
    assert evidence['customers']['123']['bi_by_company']['status'] == 'failed'
    failure, = finance.incomplete_reads(evidence)
    assert failure['source_path'] == 'bi_by_company'


def test_refund_bi_failure_is_not_a_missing_balance(refund):
    collect, worker, _ = refund
    worker.side_effect = [{'credit_limit': 100}, RuntimeError('balance_unavailable')]
    evidence = collect(gsdm=' ', bxgsdm='P001')
    assert finance.incomplete_reads(evidence) == [
        {'stage': 'dealer_finance', 'source_path': 'bi', 'reason': 'balance_unavailable'}]


@pytest.fixture
def adjustment(monkeypatch):
    context = {'workflow_id': '194522', 'request_id': '901', 'actual_node': {'currentnodetype': '1'}}
    monkeypatch.setattr(finance.dealer_finance_delivery, 'snapshot', lambda *args, **kwargs: context)
    monkeypatch.setattr(finance.dealer_closure, 'settings', lambda: {})
    worker = Mock()
    dms = Mock(return_value={'response': {'result': []}})
    monkeypatch.setattr(finance.dealer_closure, '_worker', worker)
    monkeypatch.setattr(finance.dealer_closure, '_dms', dms)

    def collect(response, *, company='A001', configured=None, incoming='456'):
        settings = {'adjustment_groups': [['123', '456'], ['789', '890']],
                    'adjustment_company_by_request': {'901': {'123': configured}}}
        monkeypatch.setattr(finance, '_settings', lambda: settings)
        worker.side_effect = [{'credit_limit': 100}, response]
        workflow = {
            'workflowMainTableInfo': {'requestRecords': [{'workflowRequestTableFields': [
                {'fieldName': 'gsdm', 'fieldValue': company}, {'fieldName': 'bxgsdm', 'fieldValue': 'P001'}]}]},
            'workflowDetailTableInfos': [{'workflowRequestTableRecords': [{'workflowRequestTableFields': [
                {'fieldName': 'dcfjxsbm', 'fieldValue': '00123'}, {'fieldName': 'drfjxsbm', 'fieldValue': incoming},
                {'fieldName': 'je', 'fieldValue': '50'}]}]}],
        }
        return finance.collect(None, workflow, [], origins=None)

    return collect, worker, dms


def test_adjustment_without_company_does_not_expand_to_other_companies(adjustment):
    collect, worker, _ = adjustment
    evidence = collect(None, company=None)
    worker.assert_called_once_with('sap_credit', {'customer_code': '123'}, {})
    assert evidence['customers']['123']['bi'] == {'status': 'company_pending'}


@pytest.mark.parametrize(('incoming', 'configured', 'periods'), [
    ('456', None, ['202607', '202608', '202609', '202610', '202611', '202612']),
    ('789', 'B002', ['202610', '202611', '202612', '202701', '202702', '202703']),
    ('456', None, ['202612']),
    ('456', 'B002', ['202612', '202612']),
    ('789', None, ['202607', '202609', '202610', '202611', '202612', '202612']),
    ('456', None, []),
])
def test_adjustment_keeps_all_periods_and_accounts_for_outgoing_customer(adjustment, incoming, configured, periods):
    collect, worker, dms = adjustment
    scope = configured or 'A001'
    rows = [{'company_code': scope, 'cust_code': ' 000123 ', 'month_id': month,
             'ledger_account_control': index, 'three_financing_amt': '0.00'} for index, month in enumerate(periods)]
    evidence = collect({'rows': [row.copy() for row in rows]}, incoming=incoming, configured=configured)
    assert [call.args for call in worker.call_args_list] == [
        ('sap_credit', {'customer_code': '123'}, {}),
        ('doris', {'company_code': scope, 'customer_code': '123'}, {}),
    ]
    assert evidence['items'][0]['fixed_group'] == (incoming == '456')
    assert dms.call_count == (0 if incoming == '456' else 5)
    assert evidence['customers']['123']['bi'] == {'status': 'read', 'value': rows}
    assert not finance.incomplete_reads(evidence)


@pytest.mark.parametrize('other', [
    {'company_code': 'A001', 'cust_code': '123'},
    {'company_code': 'B002', 'cust_code': '456'},
    {'company_code': 'B002', 'cust_code': '789'},
    {'company_code': 'B002'},
    {'cust_code': '123'},
    {'company_code': 'B002', 'cust_code': ' '},
    {'company_code': None, 'cust_code': '123'},
    None,
])
def test_adjustment_rejects_entire_mixed_result_without_disclosing_foreign_data(adjustment, other):
    collect, _, _ = adjustment
    valid = {'company_code': 'B002', 'cust_code': '123', 'month_id': '202612', 'three_financing_amt': 0}
    evidence = collect({'rows': [valid, other]}, configured='B002')
    result = evidence['customers']['123']['bi']
    assert result['reason'] in {'adjustment_balance_identity_invalid', 'dealer_finance_customer_unverified'}
    assert result == {'status': 'failed', 'reason': result['reason']}
    assert finance.incomplete_reads(evidence) == [
        {'stage': 'dealer_finance', 'source_path': 'bi', 'reason': result['reason']}]


def test_adjustment_keeps_null_and_nonzero_values_for_review(adjustment):
    collect, _, _ = adjustment
    rows = [{'company_code': 'A001', 'cust_code': '123', 'month_id': '202612',
             'three_financing_amt': amount} for amount in (None, 10, -10)]
    evidence = collect({'rows': [row.copy() for row in rows]})
    assert evidence['customers']['123']['bi'] == {'status': 'read', 'value': rows}


@pytest.mark.parametrize(('response', 'reason'), [
    ({'rows': None}, 'adjustment_balance_rows_invalid'),
    (RuntimeError('lookup failed for customer 123'), 'cust_balance_read_failed'),
])
def test_adjustment_preserves_technical_failure_without_raw_data(adjustment, response, reason):
    collect, _, _ = adjustment
    evidence = collect(response)
    assert evidence['customers']['123']['bi'] == {'status': 'failed', 'reason': reason}
