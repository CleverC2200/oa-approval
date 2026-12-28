from unittest.mock import Mock

import pytest

from apps.oa.approvals.sources import dealer_finance as finance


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


def test_refund_keeps_missing_company_pending(refund):
    collect, worker, dms = refund
    evidence = collect(gsdm=' ', bxgsdm=' ')
    assert evidence['company_code'] is dms.call_args.args[1] is None
    worker.assert_called_once_with('sap_credit', {'customer_code': '123'}, {})
    assert evidence['customers']['123']['bi'] == {'status': 'company_pending'}


def test_refund_bi_failure_is_not_a_missing_balance(refund):
    collect, worker, _ = refund
    worker.side_effect = [{'credit_limit': 100}, RuntimeError('balance_unavailable')]
    evidence = collect(gsdm=' ', bxgsdm='P001')
    assert finance.incomplete_reads(evidence) == [
        {'stage': 'dealer_finance', 'source_path': 'bi', 'reason': 'balance_unavailable'}]
