import json

from tests.approvals.test_hourly import invoke


def test_archive_plan_includes_eligible_successes_and_retains_latest_three_abnormal_rounds(tmp_path):
    def round_at(hour, task, **changes):
        return {'thread_id': task, 'triggered_at': f'2026-11-23T{hour:02}:00:00+08:00',
                'abnormal': True, 'archived': False, 'finished': True,
                'evidence_saved': True, 'needs_user': False} | changes

    rounds = [
        round_at(9, 'current'),
        round_at(13, 'manual', archived=True),
        round_at(11, 'old-finished'),
        round_at(14, 'newest'),
        round_at(12, 'third'),
        round_at(10, 'pending-user', needs_user=True),
        round_at(16, 'healthy-skip', abnormal=False),
        round_at(17, 'successful', abnormal=False, archive_eligible=True),
        round_at(18, 'successful-unfinished', abnormal=False, archive_eligible=True, finished=False),
        round_at(19, 'successful-needs-user', abnormal=False, archive_eligible=True, needs_user=True),
        round_at(20, 'successful-unverified', abnormal=False, archive_eligible=True, evidence_saved=False),
        round_at(21, 'successful-archived', abnormal=False, archive_eligible=True, archived=True),
        round_at(8, 'still-running', finished=False),
        round_at(7, 'missing-evidence', evidence_saved=False),
        round_at(6, 'already-archived', archived=True),
    ]
    file = tmp_path / 'history.json'
    file.write_text(json.dumps({'complete': True, 'rounds': rounds}))
    args = ('chat-archive-plan', '--history-file', str(file), '--current-thread-id', 'current')
    result = invoke(tmp_path, *args)
    assert result['status'] == 'ready'
    assert result['retained_thread_ids'] == ['newest', 'third']
    assert set(result['archive_thread_ids']) == {'old-finished', 'successful'}
    assert set(result['protected_thread_ids']) == {
        'pending-user', 'current', 'still-running', 'missing-evidence',
        'successful-unfinished', 'successful-needs-user', 'successful-unverified',
    }
    assert invoke(tmp_path, 'anomaly-archive-plan', *args[1:]) == result
    success_as_current = invoke(tmp_path, *args[:-1], 'successful')
    assert 'successful' not in success_as_current['archive_thread_ids']
    assert 'successful' in success_as_current['protected_thread_ids']
    assert not (tmp_path / 'approval.sqlite3').exists()
    assert invoke(tmp_path, *args[:-1], ' old-finished ', exit_code=1)['error'] == 'chat_history_invalid'
    file.write_text(json.dumps({'complete': False, 'rounds': rounds}))
    assert invoke(tmp_path, *args, exit_code=1)['error'] == 'chat_history_incomplete'
    file.write_text(json.dumps({'complete': True, 'rounds': [*rounds, rounds[0]]}))
    assert invoke(tmp_path, *args, exit_code=1)['error'] == 'chat_history_invalid'
