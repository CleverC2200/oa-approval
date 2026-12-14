from tests.approvals.review_fixtures import collect_for_review, deliver_and_submit
from tests.approvals.review_fixtures import completed_review
import json

import pytest

from apps.oa.approvals import finance_precheck
from apps.oa.approvals.sources import prediction, transfer
from tests.approvals.test_operations import service


@pytest.fixture
def finance_case(tmp_path, monkeypatch):
    value = {'action': 'transfer', 'recipient_id': '8', 'source_node_id': '20'}
    monkeypatch.setattr(finance_precheck, 'load_policy', lambda: {'leader': {'id': '100'}})
    def predict(request_id, *, refresh):
        assert request_id == '101' and refresh is True
        return {'finance_precheck': {'status': 'required'}, 'delivery': dict(value)}
    app, api = service(tmp_path, predictor=predict)
    return app, api, value


def task(app, workflow_key='general_expense'):
    app.api.rows[0]['workflow_key'] = workflow_key
    collector = app.collector
    def collect(*args, **kwargs):
        material = collector(*args, **kwargs)
        return {**material, 'workflow_key': workflow_key}
    app.collector = collect
    return collect_for_review(app, app.pending()['run_id'], agent_id='synthetic-reviewer',
        expected_task_id=1, agent_workflow_key=workflow_key)['task_id']


@pytest.mark.parametrize('workflow_key', ['business_support_fee', 'general_expense', 'small_marketing_fee'])
def test_matching_case_previews_then_transfers_with_persisted_target_and_never_submits(tmp_path, monkeypatch, finance_case, workflow_key):
    app, api, delivery = finance_case
    task_id = task(app, workflow_key)
    calls = []
    def prepare(request_id, plan):
        calls.append('prepare')
        return {**plan, 'operator_id': '7'}
    def send(request_id, opinion, context):
        recorded = json.loads(app.inspect(task_id)['submissions'][-1]['result_json'])
        assert recorded['delivery'] == context
        assert app.inspect(task_id)['task']['status'] == 'submitting'
        assert opinion == '合成审核意见'
        calls.append('transfer')
        return {'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True}
    monkeypatch.setattr(api, 'prepare_transfer', prepare, raising=False)
    monkeypatch.setattr(api, 'transfer_and_verify', send, raising=False)
    preview = deliver_and_submit(app, task_id, opinion='合成审核意见')
    assert preview['delivery']['action'] == 'transfer'
    assert calls == []
    result = deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    assert result['status'] == 'submitted'
    assert result['delivery']['recipient_id'] == '8'
    assert calls == ['prepare', 'transfer']
    assert api.posts == []
    monkeypatch.setattr(app, 'predictor', lambda *_a, **_k: pytest.fail('submitted task must not predict again'))
    assert deliver_and_submit(app, task_id, opinion='禁止重复', confirm_write=True, review_assessment=completed_review(app, task_id))['status'] == 'submitted'
    assert calls == ['prepare', 'transfer']
    from apps.oa.approvals.client import query
    from apps.oa.approvals.owner import _RoundSession

    run_id = app.store.get_task(task_id)['last_run_id']
    session = _RoundSession(app, run_id, root=tmp_path, demo=True, close_transport=lambda: None)
    responses = []
    session.handle(lambda: {'operation': 'finish', 'run_id': run_id, 'require_drained': True},
                   source='socket', respond=responses.append)
    assert responses[0]['status'] == 'closed'
    assert query(tmp_path, 'status', view='batch')['closeout']['complete'] is True
    assert calls == ['prepare', 'transfer']


def test_blocked_or_changed_delivery_never_starts_a_write(tmp_path, monkeypatch, finance_case):
    app, api, delivery = finance_case
    task_id = task(app)
    delivery.update(action='blocked', reason='finance_recipient_ambiguous')
    assert deliver_and_submit(app, task_id, opinion='合成审核意见')['delivery']['action'] == 'blocked'
    with pytest.raises(ValueError, match='finance_recipient_ambiguous'):
        deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    delivery['action'] = 'transfer'
    def prepare(*args):
        raise ValueError('transfer_target_changed')
    monkeypatch.setattr(api, 'prepare_transfer', prepare, raising=False)
    with pytest.raises(ValueError, match='transfer_target_changed'):
        deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    assert app.inspect(task_id)['submissions'] == []
    assert api.posts == []


@pytest.mark.parametrize('workflow_key', ['travel_expense', 'business_entertainment'])
def test_excluded_workflow_recovers_prior_unknown_transfer_without_resending(monkeypatch, finance_case, workflow_key):
    app, api, _ = finance_case
    task_id = task(app, workflow_key)
    monkeypatch.setattr(api, 'prepare_transfer', lambda req, plan: {**plan, 'operator_id': '7'}, raising=False)
    transfer_attempts = []
    def send(request_id, *_args):
        transfer_attempts.append(request_id)
        raise TimeoutError()
    monkeypatch.setattr(api, 'transfer_and_verify', send, raising=False)
    with monkeypatch.context() as before_exclusion:
        before_exclusion.setattr(finance_precheck, 'WORKFLOWS', finance_precheck.WORKFLOWS | {workflow_key})
        deliver_and_submit(app, task_id, opinion='合成审核意见')
        deliver_and_submit(app, task_id, opinion='另一份未发送意见')
        result = deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    assert result['status'] == 'unknown'
    monkeypatch.setattr(app, 'predictor', lambda *_a, **_k: pytest.fail('unknown task must not predict again'))
    assert deliver_and_submit(app, task_id, opinion='禁止重发', confirm_write=True, review_assessment=completed_review(app, task_id))['status'] == 'unknown'
    calls = []
    def verify(client, request_id, opinion, started_at, context):
        assert context['operator_id'] == '7' and context['recipient_id'] == '8'
        assert opinion == '合成审核意见'
        calls.append('readonly')
        return {'delivery': context, 'submit_ok': True, 'done_hit': True, 'postcheck_done_hit': True}
    monkeypatch.setattr(transfer, 'verify', verify)
    recovered = app.postcheck(task_id)
    assert recovered['status'] == 'submitted'
    assert calls == ['readonly']
    assert transfer_attempts == ['101']
    assert api.posts == []


def test_negative_match_retains_normal_submit(tmp_path, finance_case):
    app, api, delivery = finance_case
    task_id = task(app)
    delivery['action'] = 'submit'
    assert deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))['status'] == 'submitted'
    assert api.posts == [('101', '合成审核意见')]


@pytest.mark.parametrize('workflow_key', ['travel_expense', 'business_entertainment', 'tpm_small_marketing_fee'])
def test_excluded_workflow_previews_and_submits_without_finance_precheck(monkeypatch, finance_case, workflow_key):
    app, api, _ = finance_case
    task_id = task(app, workflow_key)
    def unexpected(*args, **kwargs):
        pytest.fail('excluded workflow must not load finance policy, predict, or transfer')
    monkeypatch.setattr(finance_precheck, 'load_policy', unexpected)
    app.predictor = unexpected
    monkeypatch.setattr(prediction, 'predict', unexpected)
    monkeypatch.setattr(api, 'prepare_transfer', unexpected, raising=False)
    monkeypatch.setattr(api, 'transfer_and_verify', unexpected, raising=False)
    preview = deliver_and_submit(app, task_id, opinion='合成审核意见')
    assert preview['status'] == 'preview' and 'delivery' not in preview
    assert api.posts == []
    result = deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    assert result['status'] == 'submitted' and 'delivery' not in result
    assert api.posts == [('101', '合成审核意见')]


def test_prediction_block_keeps_saved_delivery_and_review_slot_released(tmp_path, finance_case):
    app, api, delivery = finance_case
    task_id = task(app)
    material = app.inspect(task_id)['task']['material_file']
    delivery.update(action='blocked', reason='finance_prediction_incomplete')
    with pytest.raises(ValueError, match='finance_prediction_incomplete'):
        deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    assert app.inspect(task_id)['task']['status'] == 'reviewed'
    assert app.inspect(task_id)['submissions'] == []
    assert api.posts == []
    run_id = app.store.get_task(task_id)['last_run_id']
    assert app.store.pipeline_capacity(app.store.run(run_id), app.store.tasks(run_id))['reviewing'] == 0
    with pytest.raises(ValueError, match='task_not_failable'):
        app.fail(run_id, task_id, 'finance_prediction_incomplete')
    assert app.inspect(task_id)['task']['material_file'] == material


def test_prediction_failure_preserves_review_and_never_starts_a_write(tmp_path, finance_case):
    app, api, _ = finance_case
    task_id = task(app)
    before = app.inspect(task_id)
    def failed(*args, **kwargs):
        raise TimeoutError('prediction_timeout')
    app.predictor = failed
    with pytest.raises(TimeoutError, match='prediction_timeout'):
        deliver_and_submit(app, task_id, opinion='合成审核意见', confirm_write=True, review_assessment=completed_review(app, task_id))
    after = app.inspect(task_id)
    assert before['reviews'] == []
    assert len(after['reviews']) == len(after['review_assessments']) == 1
    assert after['task']['status'] == 'reviewed'
    assert after['submissions'] == []
    assert api.posts == []


def test_unconfigured_finance_policy_does_not_invoke_predictor(tmp_path, monkeypatch, finance_case):
    app, api, _ = finance_case
    task_id = task(app)
    monkeypatch.setattr(finance_precheck, 'load_policy', lambda: None)
    app.predictor = lambda *_a, **_k: pytest.fail('unconfigured policy must not predict')
    preview = deliver_and_submit(app, task_id, opinion='合成审核意见')
    assert preview['status'] == 'preview' and 'delivery' not in preview
    assert api.posts == [] and app.inspect(task_id)['submissions'] == []
