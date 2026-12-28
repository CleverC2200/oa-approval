from contextlib import contextmanager
import json
import re
from pathlib import Path

from apps.oa.approvals.review import validate_frozen, verify_saved_delivery
from apps.oa.runtime import control


@contextmanager
def record_prewrite(store, task_id, confirm_write):
    from apps.oa.approvals.sources.auth import AuthFailure

    try:
        yield
    except Exception as error:
        if confirm_write:
            row = store.connection.execute("""SELECT r.id,r.run_id FROM reviews r JOIN tasks t ON t.id=r.task_id
                WHERE t.id=? AND t.status='reviewed' AND r.run_id=t.last_run_id ORDER BY r.id DESC LIMIT 1""",
                (task_id,)).fetchone()
            if row and store.is_hourly(row['run_id']):
                failed_auth = isinstance(error, AuthFailure) and str(error) == 'oa_auth_applytoken_failed'
                with store.connection:
                    if failed_auth:
                        store.connection.execute("""UPDATE runs SET summary_json=json_set(summary_json,
                            '$.auth_failure_review_id',?) WHERE id=? AND status='running'""", (row['id'], row['run_id']))
                    else:
                        store.connection.execute("""UPDATE runs SET summary_json=json_set(summary_json,?,1)
                            WHERE id=? AND status='running'""", (f'$.other_prewrite_errors."{row["id"]}"', row['run_id']))
        raise


def validate_stop(store, run_id, ids):
    summary = json.loads(store.run(run_id)['summary_json'])
    if (not summary.get('hourly') or not isinstance(ids, list) or not ids
            or any(type(i) is not int for i in ids) or len(set(ids)) != len(ids)
            or summary.get('auth_failure_review_id') not in ids or store.unresolved_writes()
            or any(str(i) in summary.get('other_prewrite_errors', {}) for i in ids)):
        raise ValueError('auth_stop_unverified')
    for review_id in ids:
        row = store.connection.execute("""SELECT t.id FROM tasks t JOIN reviews r ON t.id=r.task_id
            WHERE r.id=? AND r.run_id=? AND t.last_run_id=r.run_id AND t.status='reviewed'
            AND r.material_sha256=t.material_sha256 AND t.workflow_key!='overseas_invoice'
            AND NOT EXISTS(SELECT 1 FROM submissions WHERE task_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM reviews WHERE task_id=t.id AND id>r.id)""", (review_id, run_id)).fetchone()
        if not row or ('batch' in summary and row['id'] not in summary['batch']['task_ids']):
            raise ValueError('auth_review_unverified')


def bind_reviews(store, ids):
    for review_id in ids:
        store.connection.execute("""UPDATE tasks SET auth_review_id=?
            WHERE id=(SELECT task_id FROM reviews WHERE id=?) AND auth_review_id IS NULL""", (review_id, review_id))


def exclusion(store, task, workflow, received, authorized):
    if task['auth_recovery_run_id'] or task['failure_count']:
        return task['error'] or 'recovery_exhausted'
    if task['status'] not in {'reviewed', 'queued'} or not task['never_submitted']:
        return 'review_not_eligible'
    if not task['operator_id'] or task['workflow_key'] != workflow or task['received_at'] != received:
        return 'delivery_changed'
    if workflow not in authorized or control.stop_requested():
        return 'auth_recovery_not_authorized'
    review = store.latest_review(task['id'])
    if (review['id'] != task['auth_review_id'] or store.run(review['run_id'])['status'] != 'closed'
            or store.run(task['last_run_id'])['status'] != 'closed'):
        return 'auth_evidence_missing'
    return None


_CALENDAR_DAY = r'(?:[1-9]|[12][0-9]|3[01])'
_CALENDAR_WEEK = rf'{_CALENDAR_DAY}\n(?:[一-龥]{{2,4}}\t{_CALENDAR_DAY}\n){{6}}[一-龥]{{2,4}}(?=\n|$)'
_CALENDAR = re.compile(rf'(?m)^日\t一\t二\t三\t四\t五\t六(?:\n{_CALENDAR_WEEK}){{1,6}}')
_CALENDAR_LABEL = re.compile(r'(?m)^(?:今天|明天|后天|初[一二三四五六七八九十]|[十廿][一二三四五六七八九]|二十|三十)(?=\t|$)')


def stable_travel_fact(fact):
    if fact.get('source') != 'travel_platform':
        return
    if fact.get('name') == '商旅页面内容':
        fact['value'] = _CALENDAR.sub(lambda grid: _CALENDAR_LABEL.sub('日历标签', grid[0]), fact['value'])
    if fact.get('name') == '商旅住宿订单详情' and fact.get('table') == 'travel_order':
        from apps.oa.approvals.sources import travel_hotel

        for key in ('value', 'raw_value'):
            if key in fact:
                fact[key] = travel_hotel.stable_detail(json.loads(fact[key]))


def comparison(material, frozen):
    reference = material.get('invoice_title_reference', {})
    for key in ('completed_at', 'observed_at'):
        reference.pop(key, None)
    for fact in material.get('authority_facts', []):
        fact.pop('observed_at', None)
        if material.get('workflow_key') == 'travel_expense':
            stable_travel_fact(fact)
    if material.get('workflow_key') == 'travel_expense':
        for diagnostic in material.get('attachment_scan', {}).get('diagnostics', []):
            if diagnostic.get('stage') == 'hotel_detail':
                diagnostic.pop('elapsed_ms', None)

    def contents(value):
        if isinstance(value, list):
            return [contents(item) for item in value]
        if isinstance(value, dict):
            return {key: frozen[item] if key in {'path', 'source_path', 'local_readonly_path'}
                    and isinstance(item, str) and item in frozen else contents(item)
                    for key, item in value.items()}
        return value
    return contents(material)


def verify_collection(store, task, material_file, frozen):
    review = store.latest_review(task['id'])
    if review['id'] != task['auth_review_id']:
        raise ValueError('auth_evidence_missing')
    validate_frozen(review)
    verify_saved_delivery(review)
    original = json.loads(Path(review['material_file']).read_text())
    current = json.loads(material_file.read_text())
    if not original.get('current_node_id') or original['current_node_id'] != current.get('current_node_id'):
        raise ValueError('auth_recovery_node_changed')
    if comparison(original, json.loads(review['frozen_json'])) != comparison(current, frozen):
        raise ValueError('auth_recovery_material_changed')


def verify_target(api, task, material, pending):
    if str(pending.get('received_at') or '').strip() != task['received_at']:
        raise ValueError('submission_target_changed')
    workflow, _ = api.request_context(task['request_id'])
    if (str(workflow.get('requestId')) != task['request_id']
            or str(workflow.get('currentNodeId') or '') != material['current_node_id']):
        raise ValueError('auth_recovery_node_changed')
    if control.stop_requested():
        raise ValueError('user_stop')


def report(stored, tasks, acceptance):
    verified = {item['task_id'] for item in acceptance['tasks'] if item['occurrence_verified']}
    items = []
    for task in tasks:
        if not task.get('auth_review_id'):
            if stored.get('execution') and task['status'] == 'reviewed':
                items.append({'task_id': task['id'], 'request_id': task['request_id'], 'status': 'manual',
                              'reason': 'auth_evidence_missing', 'recovery_count': 0})
            continue
        count = int(bool(task['auth_recovery_run_id'] or task['failure_count']))
        status, reason = 'pending', 'awaiting_recollection'
        if task['id'] in verified:
            status, reason = 'verified', 'postcheck_verified'
        elif task['status'] in {'unknown', 'submitting'}:
            status, reason = 'postcheck', task['status']
        elif task['status'] == 'failed' or (count and stored.get('execution')):
            status, reason = 'manual', task['error'] or 'recovery_exhausted'
        elif count:
            status, reason = 'recovering', task['status']
        items.append({'task_id': task['id'], 'request_id': task['request_id'], 'status': status,
                      'reason': reason, 'recovery_count': count})
    for item in (stored.get('pending') or {}).get('excluded', []):
        if 'task_id' in item and (item['reason'] == 'unsubmitted_review' or 'auth_reason' in item):
            items.append({'task_id': item['task_id'], 'request_id': item['request_id'], 'status': 'manual',
                          'reason': item.get('auth_reason', 'auth_evidence_missing'),
                          'recovery_count': item.get('recovery_count', 0)})
    return items
