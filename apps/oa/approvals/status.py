from __future__ import annotations

from collections import Counter
import json

from apps.oa.approvals import auth_recovery
from apps.oa.approvals.receipts import assess_submission
from apps.oa.approvals.store import REVIEW_STATUSES, UNFINISHED_STATUSES, automatic_recovery_exhausted


def batch_status(store, run, tasks, owner):
    from apps.oa.approvals.execution import close_execution, execution_headline
    from apps.oa.approvals.hourly import dispatch_plan
    from apps.oa.materials.read_progress import progress_summary

    stored = json.loads(run['summary_json'])
    frozen = stored.get('batch')
    scoped = tasks if frozen is None else [store.get_task(task_id) for task_id in frozen['task_ids']]
    task_ids = {task['id'] for task in scoped}
    outside = [task for task in tasks if task['id'] not in task_ids]
    queued = [task for task in scoped if task['status'] == 'queued']
    inflight = sum(task['status'] in UNFINISHED_STATUSES for task in scoped)
    candidates, source_pause = store.collection_queue(run, tasks)
    candidate = next(iter(candidates), None)
    agents = []
    for agent_id in sorted({task['agent_id'] for task in tasks if task['agent_id'] is not None}):
        claimed = [task for task in tasks if task['agent_id'] == agent_id]
        busy = [task['id'] for task in claimed if task['status'] in REVIEW_STATUSES]
        agents.append({'agent_id': agent_id, 'workflow_keys': sorted({task['workflow_key'] for task in claimed}),
                       'claimed_count': len(claimed), 'inflight_task_ids': busy, 'busy': bool(busy)})
    capacity = store.pipeline_capacity(run, tasks)
    acceptance = submission_acceptance(store, run['id'], scoped)
    all_acceptance = submission_acceptance(store, run['id'], tasks) if outside else acceptance
    unresolved = store.unresolved_writes()
    owner_matches = owner.get('reachable') is True and owner.get('run_id') == run['id']
    blockers = closeout_blockers(all_acceptance,
        collection_active=owner_matches and owner.get('collection') is not None,
        writer_active=owner_matches and owner.get('writer') is not None)
    if unresolved and 'submission_unresolved' not in blockers:
        blockers.append('submission_unresolved')
    if owner_state_unconfirmed(owner):
        blockers.append('owner_state_unconfirmed')
    owner_released = (owner.get('reachable') is False
                      or owner.get('reachable') is True and owner.get('run_id') is not None
                      and owner['run_id'] != run['id'])
    complete = run['status'] == 'closed' and owner_released
    execution = stored.get('execution')
    stop = execution.get('stop') if execution else None
    recovered = (complete and not blockers and not queued and acceptance['all_verified']
                 and execution is not None and execution.get('unknown_count', 0) > 0
                 and (stop is None or stop['kind'] == 'execution_incomplete'))
    if recovered:
        execution = {**close_execution(store, run, tasks, None),
                     'stop': stop, 'archive_eligible': False}
    alerts = status_alerts(run, owner, all_acceptance, blockers, dict(Counter(task['status'] for task in tasks)))
    if any(item['run_id'] != run['id'] or item['submission_run_id'] not in {None, run['id']} for item in unresolved):
        if not any(alert['code'] == 'submission_unresolved' for alert in alerts):
            alerts.append({'code': 'submission_unresolved', 'severity': 'blocked'})
    if stop and stop['kind'] in {'unexplained', 'execution_incomplete'}:
        alerts.append({'code': 'batch_stopped_early', 'severity': 'warning' if recovered else 'blocked'})
    if execution:
        execution = {**execution, 'archive_eligible': execution['archive_eligible'] and owner_released and not blockers}
        if unresolved:
            execution.update(status='blocked', archive_eligible=False)
        if (execution['status'] == 'success' and not execution.get('verified_count')
                and stored.get('pending') is None):
            execution.update(status='legacy_unverified', archive_eligible=False,
                             remaining_count=None, selected_remaining_count=None)
    else:
        execution = {'status': 'in_progress' if run['status'] != 'closed' else 'legacy_unverified',
                     'archive_eligible': False}
    execution['headline'] = (execution_headline(execution) if owner_released
                             else '收尾待验｜等待执行进程退出')
    return {
        'pending': stored.get('pending'),
        **({'source_pause': source_pause} if source_pause is not None else {}),
        **({'travel_reconciliation': stored['travel_reconciliation']} if 'travel_reconciliation' in stored else {}),
        'execution': execution,
        'closure': stored.get('closure'),
        'closed_batch': stored.get('closed_batch'),
        'cleanup': stored.get('cleanup'),
        'handoff': {key: stored['handoff'][key] for key in ('status', 'remaining', 'reason')
                    if key in stored['handoff']} if stored.get('handoff') else None,
        'hourly_dispatch': dispatch_plan(run, stored, owner, blockers, unresolved),
        'isolated_failures': isolated_failures(store, run, stored, tasks),
        'acceptance': acceptance,
        'runtime_unresolved': unresolved,
        'closeout': {'drained': not blockers, 'blockers': blockers,
                     'batch_complete': not blockers and not queued,
                     'complete': complete and not blockers and not queued},
        'alerts': alerts,
        'agents': agents,
        'review_progress': [{'task_id': task['id'], 'agent_id': task['agent_id'],
                             **progress_summary(task['material_file'], task['material_sha256'])}
                            for task in scoped if task['status'] == 'reviewing' and task['material_file']],
        'capacity': {'inflight': capacity['reviewing'], 'available': capacity['review_available'],
                     'limit': capacity['review_limit'], **capacity},
        'batch': {
            'mode': 'all_queue' if frozen is None else 'frozen',
            'size': None if frozen is None else frozen['size'],
            'task_ids': [task['id'] for task in scoped], 'total': len(scoped),
            'queued': len(queued), 'inflight': inflight, 'terminal': len(scoped) - len(queued) - inflight,
            'remaining': len(queued) + inflight, 'queue_exhausted': not queued and not inflight,
            'summary': dict(Counter(task['status'] for task in scoped)),
            'outside_count': len(outside), 'outside_summary': dict(Counter(task['status'] for task in outside)),
        },
        'next_candidate': {key: candidate[key] for key in
            ('id', 'request_id', 'workflow_key', 'received_at', 'status')} if candidate is not None else None,
        'auth_recovery': auth_recovery.report(stored, tasks, all_acceptance),
        'recovery_candidates': recovery_candidates(store, stored, tasks),
    }


def scope_excluded(task):
    return (task['error'] or '').startswith('scope_excluded_')


def isolated_failures(store, run, stored, tasks):
    from apps.oa.approvals.client import collection_failure_info

    pending = stored.get('pending') or {}
    failed = {task['id']: task for task in tasks if task['status'] == 'failed'}
    legacy_processed = {item['request_id'] for item in pending.get('excluded', [])
                        if item['reason'] == 'continuation_processed' and 'task_id' not in item}
    if legacy_processed:
        processed = set(stored.get('continuation', {}).get('processed_occurrences', []))
        for row in store.connection.execute("SELECT * FROM tasks WHERE status='failed'"):
            if row['occurrence'] in processed and row['request_id'] in legacy_processed:
                failed[row['id']] = dict(row)
    for item in pending.get('excluded', []):
        if item['reason'] in {'historical_failure', 'continuation_processed', 'collection_cleanup_pending'} and 'task_id' in item:
            row = store.connection.execute(
                "SELECT * FROM tasks WHERE id=? AND status='failed'", (item['task_id'],)).fetchone()
            if row is not None:
                failed[row['id']] = dict(row)

    items = []
    for task in sorted(failed.values(), key=lambda item: (item['received_at'], item['id'])):
        task_id, run_id = task['id'], task['last_run_id']
        try:
            collection = collection_failure_info(store.path.parent, task).get('collection_failure', {})
        except (OSError, ValueError, KeyError, TypeError):
            collection = {}
        attempt = store.connection.execute(
            'SELECT id, completed_at, result_json FROM submissions WHERE task_id=? AND run_id=? ORDER BY id DESC LIMIT 1',
            (task_id, run_id)).fetchone()
        review = next((entry for entry in reversed(store.review_assessments(task_id))
                       if entry['run_id'] == run_id and entry['assessment']['status'] in {
                           'technical_failure', 'incomplete'}), None)
        review_evidence = review['assessment'].get('evidence_files', []) if review else []
        if attempt:
            stage, action = 'submission', '核对原提交尝试和回执，按提交保护规则处理'
            evidence_file = json.loads(attempt['result_json']).get('diagnostics_file')
        elif collection:
            diagnostics = collection.get('diagnostics') or []
            stage = collection.get('stage') or next(
                (entry['stage'] for entry in diagnostics if entry.get('stage')), 'collection')
            action = '核对采集诊断，修复材料或读取来源后再申请恢复'
            evidence_file = collection['diagnostics_file']
        else:
            stage = 'review' if review else 'unrecorded'
            action = '核对原审核或失败记录，补齐证据或修复原因后再申请恢复'
            evidence_file = next(iter(review_evidence), None) or task['material_file']
        if not attempt and scope_excluded(task):
            action = '保留历史范围排除，按该单的明确授权处理'
        elif not attempt and task.get('collection_restart'):
            if stage == 'unrecorded':
                stage = 'collection'
            if automatic_recovery_exhausted(task):
                action = '自动恢复已用完，修复后按该单的新授权重新采集'
            else:
                action = ('等旧材料清理完成后重新采集' if task['collection_restart'] == 'purge'
                          else '下一轮按最新待办从头采集')
        items.append({
            'task_id': task_id, 'request_id': task['request_id'], 'workflow_key': task['workflow_key'],
            'run_id': run_id, 'stage': stage, 'reason': task['error'], 'suggested_action': action,
            'evidence_file': evidence_file, 'submission_id': attempt['id'] if attempt else None,
            'last_attempt_run_started_at': store.run(run_id)['started_at'],
            'failure_recorded_at': attempt['completed_at'] if attempt else review['created_at'] if review else None,
        })
    return {'pending_snapshot_at': pending.get('snapshot_at'),
            'new_count': sum(item['run_id'] == run['id'] for item in items), 'items': items}


def recovery_candidates(store, summary, tasks):
    known = {task['id'] for task in tasks}
    known.update(item['task_id'] for item in (summary.get('pending') or {}).get('excluded', [])
                 if item.get('reason') == 'historical_failure' and 'task_id' in item)
    processed = set(summary.get('continuation', {}).get('processed_occurrences', []))
    workflows = (summary.get('selection') or {}).get('workflows')
    candidates = []
    for row in store.connection.execute("""SELECT * FROM tasks WHERE status='failed'
            AND NOT EXISTS(SELECT 1 FROM submissions WHERE task_id=tasks.id)
            ORDER BY julianday(received_at),CAST(request_id AS INTEGER),request_id,id"""):
        task = dict(row)
        if task.get('auth_review_id') or task.get('collection_restart') or automatic_recovery_exhausted(task) or scope_excluded(task):
            continue
        if (task['id'] not in known and task['occurrence'] not in processed
                or workflows and task['workflow_key'] not in workflows):
            continue
        last_run = json.loads(store.run(task['last_run_id'])['summary_json'])
        if task['id'] in last_run.get('recovery', {}).get('task_ids', []):
            continue
        candidates.append({key: task[key] for key in ('id', 'request_id', 'workflow_key', 'received_at', 'failure_count', 'error')})
    return candidates


def closeout_blockers(acceptance, *, collection_active=False, writer_active=False):
    facts = acceptance['tasks']
    blockers = []
    if collection_active or writer_active or any(task['status'] in UNFINISHED_STATUSES for task in facts):
        blockers.append('tasks_inflight')
    if any(task['status'] == 'unknown' or any(not attempt['resolved'] for attempt in task['submissions'])
           for task in facts):
        blockers.append('submission_unresolved')
    if any(task['status'] == 'submitted' and not task['occurrence_verified']
           and all(attempt['resolved'] for attempt in task['submissions']) for task in facts):
        blockers.append('submission_unverified')
    return blockers


def owner_state_unconfirmed(owner):
    return (owner.get('reachable') is None
            or owner.get('reachable') is True and owner.get('run_id') is None)


def status_alerts(run, owner, acceptance, blockers, summary):
    codes = [code for code in blockers if code not in {
        'tasks_inflight', 'submission_unresolved', 'owner_state_unconfirmed'}]
    owner_running = run['status'] == 'running' and owner.get('reachable') is True and owner.get('run_id') == run['id']
    owner_busy = run['status'] == 'running' and owner_state_unconfirmed(owner)
    if any(task['status'] == 'unknown' or any(not attempt['resolved'] and not (
            (owner_running or owner_busy) and task['status'] == 'submitting' and attempt['status'] == 'started')
            for attempt in task['submissions']) for task in acceptance['tasks']):
        codes.append('submission_unresolved')
    if run['status'] in {'running', 'blocked'}:
        if owner.get('reachable') is False:
            codes.append('owner_unreachable')
        elif owner.get('reachable') is True and owner.get('run_id') is not None and owner['run_id'] != run['id']:
            codes.append('owner_mismatch')
        if run['status'] == 'blocked':
            codes.append('run_blocked')
    elif 'tasks_inflight' in blockers:
        codes.append('run_closed_with_inflight')
    alerts = [{'code': code, 'severity': 'blocked'} for code in codes]
    if owner_state_unconfirmed(owner):
        alerts.append({'code': 'owner_unresponsive', 'severity': 'warning'})
    if summary.get('failed'):
        alerts.append({'code': 'technical_failures', 'severity': 'warning', 'count': summary['failed']})
    if json.loads(run['summary_json']).get('handoff', {}).get('status') == 'ready':
        alerts.append({'code': 'continuation_pending', 'severity': 'warning'})
    return alerts


def submission_acceptance(store, run_id, tasks):
    submissions = store.submissions(run_id)
    facts = []
    for task in tasks:
        attempts = []
        for submission in submissions:
            if submission['task_id'] != task['id']:
                continue
            evidence = assess_submission(submission, workflow_key=task['workflow_key'])
            receipt = evidence.receipt
            attempts.append({key: submission[key] for key in
                ('id', 'review_id', 'status', 'started_at', 'completed_at')} | {
                key: receipt.get(key) for key in
                    ('submit_ok', 'done_hit', 'postcheck_done_hit', 'fields_match', 'failure_code')} | {
                    'verified': evidence.verified, 'resolved': evidence.resolved})
        verified = sum(item['verified'] for item in attempts)
        occurrence_verified = bool(verified)
        if not occurrence_verified and task['status'] == 'submitted':
            previous = store.connection.execute(
                "SELECT * FROM submissions WHERE task_id=? AND run_id!=? AND status='submitted'",
                (task['id'], run_id))
            occurrence_verified = any(assess_submission(row, workflow_key=task['workflow_key']).verified
                                      for row in previous)
        facts.append({
            'task_id': task['id'], 'request_id': task['request_id'], 'status': task['status'],
            'attempt_count': len(attempts), 'duplicate_attempt_count': max(0, len(attempts) - 1),
            'verified_attempt_count': verified,
            'occurrence_verified': occurrence_verified,
            'unknown_attempt_count': sum(item['status'] == 'unknown' for item in attempts),
            'unfinished_attempt_count': sum(item['status'] == 'started' or item['completed_at'] is None for item in attempts),
            'unverified_attempt_count': sum(not item['verified'] for item in attempts),
            'submissions': attempts,
        })
    verified_tasks = sum(item['verified_attempt_count'] > 0 for item in facts)
    totals = {key: sum(item[key] for item in facts) for key in (
        'attempt_count', 'duplicate_attempt_count', 'verified_attempt_count', 'unknown_attempt_count',
        'unfinished_attempt_count', 'unverified_attempt_count')}
    return {
        'task_count': len(facts), **totals,
        'tasks_with_verified_submission': verified_tasks,
        'tasks_without_verified_submission': len(facts) - verified_tasks,
        'all_verified': bool(facts) and verified_tasks == len(facts) and totals['unverified_attempt_count'] == 0,
        'tasks': facts,
    }
