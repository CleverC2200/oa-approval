from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import stat

from apps.oa.approvals import material_copies, retention
from apps.oa.approvals.collection import cache as attachment_cache


LEGACY_COLLECTION_ERRORS = {
    'RuntimeError:workflow_request_failed',
    'CollectionFailure:invoice_title_reference_read_failed',
    'RuntimeError:attachment_content_incomplete',
    'invoice_original_coverage_incomplete',
    'dealer_finance_source_read_failed',
}
BATCH_DIR = re.compile(r'hourly-check-[A-Za-z0-9-]+')
TASK_COPY = re.compile(r'(?:preserve|preserved|preserved-task|frozen)-([1-9][0-9]*)')
RECOVERY_DIR = re.compile(r'recovery|repair|backlog|followup|resume', re.IGNORECASE)
COPY_GROUPS = ('frozen-evidence', 'preserved', 'preserved-final', 'preserved-before-submit', 'preserved-initial',
               'retained-frozen', 'retained-originals', 'retained-materials', 'preserved-materials')
RESERVED_DIRECTORIES = {'materials', 'collection-errors', 'collection-states', 'review-errors', material_copies.DIRECTORY}


def _file_record(path):
    if path.resolve() != path or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _collection_failure(root, task, history):
    if task.get('collection_restart') in {'purge', 'ready'}:
        return True
    if not history:
        return False
    report = _file_record(root / 'collection-errors' / task['last_run_id'] / f"{task['id']}.json")
    owned = (root / 'materials' / str(task['id'])).resolve()
    directory = report.get('material_directory')
    if (report.get('task_id') == task['id'] and report.get('run_id') == task['last_run_id']
            and isinstance(directory, str) and Path(directory).resolve().is_relative_to(owned)):
        return True
    error = task['error'] or ''
    return error in LEGACY_COLLECTION_ERRORS or error == 'attachment_api_http_500' or error.startswith('attachment_api_http_500: ')


def _closed_run(store, batch):
    finish = _file_record(batch / 'finish.json')
    final = _file_record(batch / 'status-final.json') or _file_record(batch / 'closed.json')
    owner = final.get('owner') or {}
    run = final.get('run') or {}
    identity = finish.get('run_id')
    if (not isinstance(identity, str) or not isinstance(run, dict) or not isinstance(owner, dict)
            or finish.get('status') != 'closed' or run.get('id') != identity or run.get('status') != 'closed'
            or owner.get('reachable') is not False):
        return None
    row = store.connection.execute(
        "SELECT summary_json FROM runs WHERE id=? AND status='closed' AND ended_at IS NOT NULL", (identity,)
    ).fetchone()
    if not row:
        return None
    summary = json.loads(row['summary_json'])
    batch_scope = summary.get('batch')
    return identity, set(batch_scope['task_ids']) if batch_scope else None


def _collection_plans(store, root, history):
    tasks = {row['id']: dict(row) for row in store.connection.execute('SELECT * FROM tasks')}
    failures = {}
    for row in store.connection.execute("""SELECT t.id FROM tasks t JOIN runs r ON r.id=t.last_run_id
            WHERE t.status='failed' AND r.status='closed' AND r.ended_at IS NOT NULL
            AND NOT EXISTS(SELECT 1 FROM submissions s WHERE s.task_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM reviews v WHERE v.task_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM review_assessments a WHERE a.task_id=t.id)"""):
        task = tasks[row['id']]
        if _collection_failure(root, task, history):
            failures[task['id']] = task
    eligible = {}
    for task_id, task in failures.items():
        candidates = (root / 'materials' / str(task_id), root / 'collection-states' / str(task_id))
        eligible[task_id] = [path for path in candidates if path.exists() or path.is_symlink()]
    protected = set()
    if any(eligible.values()):
        for task_id, task in tasks.items():
            if task_id not in failures:
                protected.update(path.resolve() for path in retention.task_paths(store, task))
    return failures, eligible, protected


def _remove(root, path, protected, execute):
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_dir():
        return None
    if any(p.is_relative_to(path) or path.is_relative_to(p) for p in protected):
        return None
    files = []
    directories = [path]
    for child in path.rglob('*'):
        info = child.lstat()
        if stat.S_ISDIR(info.st_mode):
            directories.append(child)
        elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            files.append((child, info))
        else:
            return None
    result = {'files': len(files), 'allocated_bytes': sum(s.st_blocks * 512 for _, s in files if s.st_nlink == 1)}
    if execute:
        for child, _ in files:
            child.unlink()
        for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            directory.rmdir()
    return result


def _reset_collection(store, root, task):
    db = store.connection
    task_id = task['id']
    scope = (task['request_id'], task['workflow_key'])
    other = db.execute("""SELECT 1 FROM tasks WHERE id!=? AND request_id=? AND workflow_key=?
        AND status NOT IN ('failed','submitted') LIMIT 1""", (task_id, *scope)).fetchone()
    with attachment_cache.runtime_root(root):
        cache_path = attachment_cache.db_path() if attachment_cache.is_enabled() else None
    cache_paths = {root / 'attachment-cache.sqlite3', cache_path} - {None, store.path}
    if not other:
        for path in cache_paths:
            if path.is_relative_to(root) and path.resolve() == path and path.is_file():
                with sqlite3.connect(path) as cache:
                    cache.execute('DELETE FROM attachment_files WHERE request_id=? AND flow_key=?', scope)
    db.execute('DELETE FROM attachment_contents WHERE attachment_id IN (SELECT id FROM attachments WHERE task_id=?)', (task_id,))
    db.execute('DELETE FROM attachments WHERE task_id=?', (task_id,))
    db.execute("""UPDATE tasks SET collection_restart='ready',agent_id=NULL,material_file=NULL,
        material_sha256=NULL,frozen_json=NULL,rule_file=NULL,material_json=NULL,recognition_json=NULL
        WHERE id=?""", (task_id,))


def _legacy_batches(root):
    return [path for path in sorted(root.iterdir()) if path.name not in RESERVED_DIRECTORIES
            and path.is_dir() and path.resolve() == path
            and (BATCH_DIR.fullmatch(path.name) or RECOVERY_DIR.search(path.name)
                 or (path / 'finish.json').is_file())]


def cleanup(store, *, execute=False, history=False, batch=None, run_id=None, only_copies=False):
    root = store.path.parent.resolve()
    db = store.connection
    result = {'status': 'completed' if execute else 'preview', 'collection_tasks': [], 'batch_copies': [],
              'blocked': [], 'unprocessed_copies': [], 'files': 0, 'allocated_bytes': 0}
    with db:
        db.execute('BEGIN IMMEDIATE' if execute else 'BEGIN')
        if (db.execute("SELECT 1 FROM runs WHERE ended_at IS NULL AND status IN ('running','blocked') LIMIT 1").fetchone()
                or store.unresolved_writes()):
            reason = 'approval_not_closed_or_write_unresolved'
            if run_id is not None:
                for path, _ in material_copies.registered_entries(store, root, run_id):
                    material_copies.report_unprocessed(root, result, path, reason)
            return {**result, 'status': 'deferred', 'reason': reason}
        batches = _legacy_batches(root) if history and batch is None else []
        if batch is not None:
            if (batch.parent != root or batch.resolve() != batch or not batch.is_dir()
                    or batch.name in RESERVED_DIRECTORIES):
                raise ValueError('invalid_batch_directory')
            batches = [batch]
        def scan_error(error):
            material_copies.report_unprocessed(root, result, Path(error.filename), 'copy_scan_failed')

        legacy = [(directory, _closed_run(store, directory), list(material_copies.legacy_candidates(
            directory, COPY_GROUPS, TASK_COPY, scan_error))) for directory in batches]
        if batch is not None:
            _, closed, candidates = legacy[0]
            if closed is None:
                for path, _ in candidates:
                    material_copies.report_unprocessed(root, result, path, 'batch_close_unverified')
                return {**result, 'status': 'deferred', 'reason': 'batch_close_unverified'}
        if batch is None and not only_copies:
            failures, eligible, protected = _collection_plans(store, root, history)
            for task_id, paths in eligible.items():
                if run_id is not None and failures[task_id]['last_run_id'] != run_id:
                    continue
                if not paths and failures[task_id].get('collection_restart') != 'purge':
                    continue
                complete = True
                for path in paths:
                    removed = _attempt(root, path, protected, execute, result)
                    complete = removed and complete
                if complete:
                    if execute:
                        _reset_collection(store, root, failures[task_id])
                    result['collection_tasks'].append(task_id)
        registered = list(material_copies.registered_entries(store, root, run_id)) if batch is None else []
        if registered or any(candidates for _, _, candidates in legacy):
            submissions = material_copies.verified_submissions(store)
            protected = material_copies.protected_paths(store)
            material_copies.cleanup_registered(store, root, registered, submissions, protected, execute, result)
            for directory, closed, candidates in legacy:
                material_copies.cleanup_legacy(root, directory, closed, submissions, protected, execute, result, candidates)
    if result['blocked'] or result['unprocessed_copies']:
        if execute:
            result['status'] = 'partial'
    elif not (result['collection_tasks'] or result['batch_copies']):
        result['status'] = 'no_candidates'
    return result


def _attempt(root, path, protected, execute, result):
    try:
        removed = _remove(root, path, protected, execute)
    except OSError:
        removed = None
    if removed is None:
        result['blocked'].append(str(path.relative_to(root)))
        return False
    for key, value in removed.items():
        result[key] += value
    return True
