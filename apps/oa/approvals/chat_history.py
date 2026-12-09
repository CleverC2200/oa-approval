from datetime import datetime


ANOMALOUS_ROUND_LIMIT = 3


def chat_archive_plan(history, current_thread_id):
    if not isinstance(history, dict) or history.get('complete') is not True:
        raise ValueError('chat_history_incomplete')
    rounds = history.get('rounds')
    if (not isinstance(rounds, list) or not isinstance(current_thread_id, str) or not current_thread_id
            or current_thread_id != current_thread_id.strip()):
        raise ValueError('chat_history_invalid')
    seen = set()
    anomalies = []
    retained, archive, protected = [], [], []
    for item in rounds:
        if not isinstance(item, dict):
            raise ValueError('chat_history_invalid')
        thread_id = item.get('thread_id')
        timestamp = item.get('triggered_at')
        archive_eligible = item.get('archive_eligible', False)
        if (not isinstance(thread_id, str) or not thread_id or thread_id != thread_id.strip()
                or thread_id in seen or not isinstance(timestamp, str)
                or type(archive_eligible) is not bool
                or any(type(item.get(key)) is not bool for key in
                       ('abnormal', 'archived', 'finished', 'evidence_saved', 'needs_user'))
                or (archive_eligible and item['abnormal'])):
            raise ValueError('chat_history_invalid')
        try:
            triggered_at = datetime.fromisoformat(timestamp)
        except ValueError:
            raise ValueError('chat_history_invalid') from None
        if triggered_at.utcoffset() is None:
            raise ValueError('chat_history_invalid')
        seen.add(thread_id)
        can_archive = (thread_id != current_thread_id and item['finished']
                       and item['evidence_saved'] and not item['needs_user'])
        if item['abnormal']:
            anomalies.append((triggered_at, thread_id, item['archived'], can_archive))
        elif archive_eligible and not item['archived']:
            (archive if can_archive else protected).append(thread_id)
    anomalies.sort(reverse=True)
    for index, (_, thread_id, archived, can_archive) in enumerate(anomalies):
        if archived:
            continue
        if index < ANOMALOUS_ROUND_LIMIT:
            retained.append(thread_id)
        elif can_archive:
            archive.append(thread_id)
        else:
            protected.append(thread_id)
    return {'status': 'ready', 'retained_thread_ids': retained,
            'archive_thread_ids': archive, 'protected_thread_ids': protected}
