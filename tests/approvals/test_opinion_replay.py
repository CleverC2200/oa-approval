from decimal import Decimal
import json
import os
from pathlib import Path
import re

import pytest

from apps.oa.approvals import finance_precheck
from tests.approvals.review_fixtures import collect_for_review, deliver_and_submit
from tests.approvals.test_rules import rule_case


RECORDED = {
    'finance': '✅ 近6个月三方融资 0元。',
    'equal': '✅ 最后发货2026-07-16，7月已签对账单与账面一致（9240.50元）。',
    'less': '❗ 最后发货2026-07-16，7月已签对账单9240.50元，8月5日账面9130.25元，少110.25元。',
    'more': '❗ 最后发货2026-07-16，7月已签对账单9240.50元，8月5日账面9240.51元，多0.01元。',
    'invalid': '✅ 最后发货2026-07-16，7月已签对账单与账面一致（9240.50元）。\n❗ 附件2为无效对账单。',
}


@pytest.mark.parametrize('sample', RECORDED)
def test_opinion_preview(sample, rule_case, monkeypatch):
    source = os.environ.get('OA_OPINION_REPLAY')
    opinions = json.loads(Path(source).read_text()) if source else RECORDED
    assert opinions.keys() == RECORDED.keys()
    monkeypatch.setattr(finance_precheck, 'load_policy', lambda: None)
    flow = 'dealer_balance_adjustment' if sample == 'finance' else 'dealer_closure'
    app, run, guards = rule_case(flow)
    try:
        task = collect_for_review(app, run, **guards)
        preview = deliver_and_submit(app, task['task_id'], opinion=opinions[sample], confirm_write=False)
        assert preview['status'] == 'preview' and not app.inspect(task['task_id'])['submissions']
        text = preview['opinion']
        assert text == opinions[sample]
        if sample == 'finance':
            assert re.fullmatch(r'✅\s*近\s*6\s*个月三方融资\s*0(?:\.00)?元。?', text)
            return
        comparison, *other = text.splitlines()
        assert '最后发货' in comparison and '2026-07-16' in comparison
        assert '7月已签对账单' in comparison and '账面' in comparison
        if sample == 'invalid':
            assert len(other) == 1 and all(x in other[0] for x in ('❗', '附件2', '无效对账单'))
        else:
            assert not other
        amounts = [Decimal(value.replace(',', '')) for value in re.findall(r'([\d,.]+)元', comparison)]
        signed = Decimal('9240.50')
        balance = {'less': Decimal('9130.25'), 'more': Decimal('9240.51')}.get(sample, signed)
        if signed == balance:
            assert comparison.startswith('✅') and '一致' in comparison and '不一致' not in comparison
            assert amounts == [signed]
        else:
            assert comparison.startswith('❗') and '8月5日' in comparison
            assert amounts == [signed, balance, abs(balance - signed)]
            assert ('少' if balance < signed else '多') in comparison
    finally:
        app.store.connection.close()
