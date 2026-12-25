from unittest.mock import Mock, call

import pytest

from apps.oa.approvals.sources import dealer_finance


def _row(**values):
    return {'workflowRequestTableFields': [
        {'fieldName': name, 'fieldValue': value} for name, value in values.items()
    ]}


@pytest.fixture
def sources(monkeypatch):
    def snapshot(api, workflow, resources, *, origins):
        return {'workflow_id': workflow['workflowId'], 'request_id': '901', 'actual_node': {'currentnodetype': '1'}}

    dms = Mock(return_value={'101': []})
    worker = Mock(side_effect=[{'credit_limit': {}}, {'rows': [{'example': True}]}])
    monkeypatch.setattr(dealer_finance.dealer_finance_delivery, 'snapshot', snapshot)
    monkeypatch.setattr(dealer_finance, '_settings', lambda: {
        'refund_dms_connector': 'fake', 'adjustment_groups': [['101', '102']],
    })
    monkeypatch.setattr(dealer_finance.dealer_closure, 'settings', lambda: {})
    monkeypatch.setattr(dealer_finance.dealer_closure, '_worker', worker)
    monkeypatch.setattr(dealer_finance.dealer_closure, '_dms', Mock(side_effect=AssertionError))
    monkeypatch.setattr(dealer_finance.temporary_refund_dms, 'read', dms)
    return dms, worker


def _collect(main, workflow_id='195056'):
    detail = _row(jxskhbm='101', tkje='1') if workflow_id == '195056' else _row(dckhbm='101', drkhbm='102', je='1')
    workflow = {
        'workflowId': workflow_id,
        'workflowMainTableInfo': {'requestRecords': [_row(**main)]},
        'workflowDetailTableInfos': [{'workflowRequestTableRecords': [detail]}],
    }
    return dealer_finance.collect(None, workflow, [], origins=None)


@pytest.mark.parametrize(('main', 'company'), [
    ({'bxgsdm': ' B002 '}, 'B002'),
    ({'gsdm': None, 'bxgsdm': ' B002 '}, 'B002'),
    ({'gsdm': '', 'bxgsdm': ' B002 '}, 'B002'),
    ({'gsdm': '  ', 'bxgsdm': ' B002 '}, 'B002'),
    ({'gsdm': '\t\u3000', 'bxgsdm': ' B002 '}, 'B002'),
    ({'gsdm': ' A001 ', 'bxgsdm': 'B002'}, 'A001'),
    ({'gsdm': ' ', 'bxgsdm': '\t'}, None),
])
def test_refund_company_scope(sources, main, company):
    dms, worker = sources
    evidence = _collect(main)
    customer = evidence['customers']['101']
    assert evidence['company_code'] == customer['company'] == company
    assert dms.call_count == 1
    assert dms.call_args.args[1:] == (company, ['101'], evidence['statement_month'])
    calls = [call('sap_credit', {'customer_code': '101'}, {})]
    if company:
        calls.append(call('doris', {'company_code': company, 'customer_code': '101'}, {}))
        assert customer['bi'] == {'status': 'read', 'value': [{'example': True}]}
    else:
        assert customer['bi'] == {'status': 'company_pending'}
    assert worker.call_args_list == calls
    assert dealer_finance.incomplete_reads(evidence) == []


@pytest.mark.parametrize('main', [
    {'gsdm': 'invalid', 'bxgsdm': 'B002'},
    {'gsdm': ' ', 'bxgsdm': 'invalid'},
])
def test_refund_invalid_company_stops_before_queries(sources, main):
    dms, worker = sources
    with pytest.raises(ValueError, match='dealer_finance_company_invalid'):
        _collect(main)
    dms.assert_not_called()
    worker.assert_not_called()


@pytest.mark.parametrize(('response', 'bi', 'diagnostics'), [
    ({'rows': []}, {'status': 'read', 'value': []}, []),
    (RuntimeError('bi_unavailable'), {'status': 'failed', 'reason': 'bi_unavailable'},
     [{'stage': 'dealer_finance', 'source_path': 'bi', 'reason': 'bi_unavailable'}]),
])
def test_refund_fallback_preserves_bi_outcome(sources, response, bi, diagnostics):
    _, worker = sources
    worker.side_effect = [{'credit_limit': {}}, response]
    evidence = _collect({'gsdm': ' ', 'bxgsdm': 'B002'})
    worker.assert_called_with('doris', {'company_code': 'B002', 'customer_code': '101'}, {})
    assert evidence['customers']['101']['bi'] == bi
    assert dealer_finance.incomplete_reads(evidence) == diagnostics


def test_adjustment_ignores_payment_company(sources):
    dms, worker = sources
    evidence = _collect({'gsdm': ' ', 'bxgsdm': 'B002'}, workflow_id='194522')
    assert evidence['company_code'] is None
    assert evidence['customers']['101']['bi'] == {'status': 'company_pending'}
    dms.assert_not_called()
    worker.assert_called_once_with('sap_credit', {'customer_code': '101'}, {})
