from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from shutil import copyfile
import stat
from tempfile import TemporaryDirectory

from apps.oa.approvals import receipts, retention
from apps.oa.approvals.review import file_digest


DIRECTORY = 'material-copies'


def _directory(path):
    return path.is_dir() and path.resolve() == path


def _regular_file(path):
    return path.is_file() and path.resolve() == path and not path.is_symlink()


def _owned_files(frozen, material):
    if not material:
        return {}
    directory = Path(material).parent
    return {str(path.relative_to(directory)): digest for name, digest in frozen.items()
            if (path := Path(name)).is_relative_to(directory)}


def copy(store, run_id, task_id, material_sha256):
    if type(task_id) is not int or task_id <= 0:
        raise ValueError('task_id_invalid')
    root = store.path.parent.resolve()
    parent = root / DIRECTORY / run_id
    target = parent / str(task_id)
    db = store.connection
    with db:
        db.execute('BEGIN IMMEDIATE')
        store.require_dispatchable(run_id)
        task = store.get_task(task_id)
        if task['last_run_id'] != run_id or task['material_sha256'] != material_sha256:
            raise ValueError('copy_material_binding_changed')
        if task['status'] not in {'prepared', 'reviewing', 'reviewed', 'preview'} or not task['material_file']:
            raise ValueError('copy_material_not_available')
        source = Path(task['material_file']).parent
        if not source.is_relative_to(root / 'materials' / str(task_id)) or not _directory(source):
            raise ValueError('copy_source_unowned')
        files = _owned_files(json.loads(task['frozen_json']), task['material_file'])
        if files.get('material.json') != material_sha256:
            raise ValueError('copy_material_binding_changed')
        for directory in (parent.parent, parent):
            if directory.resolve() != directory or directory.is_symlink():
                raise ValueError('copy_destination_unowned')
            directory.mkdir(exist_ok=True, mode=0o700)
        existing = db.execute('SELECT material_sha256,files_json FROM material_copies WHERE run_id=? AND task_id=?',
                              (run_id, task_id)).fetchone()
        if existing is not None:
            if (existing['material_sha256'] != material_sha256 or json.loads(existing['files_json']) != files
                    or not _directory(target) or any(not _regular_file(target / name)
                    or file_digest(target / name) != digest for name, digest in files.items())):
                raise ValueError('registered_copy_changed')
        else:
            if target.exists() or target.is_symlink():
                raise ValueError('copy_destination_unregistered')
            with TemporaryDirectory(dir=parent, prefix='.copy-') as staging:
                destination = Path(staging)
                for name, digest in sorted(files.items()):
                    original = source / name
                    if not _regular_file(original):
                        raise ValueError('frozen_material_changed')
                    duplicate = destination / name
                    duplicate.parent.mkdir(parents=True, exist_ok=True)
                    copyfile(original, duplicate)
                    if file_digest(duplicate) != digest:
                        raise ValueError('frozen_material_changed')
                db.execute('INSERT INTO material_copies VALUES (?,?,?,?)',
                           (run_id, task_id, material_sha256, json.dumps(files)))
                destination.rename(target)
    return {'status': 'copied', 'run_id': run_id, 'task_id': task_id,
            'material_sha256': material_sha256, 'directory': str(target), 'files': len(files)}


def verified_submissions(store):
    rows = store.connection.execute("""SELECT s.*,t.request_id,t.workflow_key,r.material_sha256,r.material_file,r.frozen_json
        FROM tasks t JOIN submissions s ON s.id=(SELECT MAX(id) FROM submissions WHERE task_id=t.id)
        JOIN reviews r ON r.id=s.review_id AND r.task_id=t.id AND r.run_id=s.run_id
        JOIN runs ON runs.id=s.run_id AND runs.status='closed' AND runs.ended_at IS NOT NULL
        WHERE t.status='submitted' AND COALESCE(t.error,'')='' AND t.last_run_id=s.run_id
        AND t.material_sha256=r.material_sha256 AND trim(r.opinion)!=''""")
    return {row['task_id']: row for row in rows if receipts.assess_submission(row, workflow_key=row['workflow_key']).verified}


def protected_paths(store):
    db = store.connection
    protected = set()
    for task in db.execute('SELECT * FROM tasks'):
        protected.update(retention.task_paths(store, dict(task)))
    for row in db.execute('SELECT result_json FROM submissions'):
        protected.update(retention.referenced_paths(json.loads(row['result_json'])))
    for row in db.execute("SELECT summary_json FROM runs WHERE json_type(summary_json,'$.closed_batch')='object'"):
        summary = json.loads(row['summary_json'])
        protected.update(retention.referenced_paths(summary))
        for unfinished in summary['closed_batch'].get('unfinished', []):
            protected.update(Path(name) for name in unfinished.get('partial_directories', []))
        stop = (summary.get('execution') or {}).get('stop') or {}
        if stop.get('evidence_file'):
            protected.add(Path(stop['evidence_file']))
    return {path.resolve() for path in protected}


def report_unprocessed(root, result, path, reason):
    relative = str(path.relative_to(root))
    result['unprocessed_copies'].append({'path': relative, 'reason': reason})


def _prune(path):
    try:
        path.rmdir()
    except OSError:
        pass


def remove_files(root, copy, expected, protected, execute, result, *, retain_binding=False):
    if not _directory(copy):
        report_unprocessed(root, result, copy, 'copy_path_unowned')
        return []
    if any(copy.is_relative_to(path) for path in protected):
        report_unprocessed(root, result, copy, 'shared_material_in_use')
        return []
    candidates = []
    before = len(result['unprocessed_copies'])
    binding = copy / 'material.json'
    owned_directories = {parent for name in expected for parent in (copy / name).parents if parent.is_relative_to(copy)}
    directories = {copy}
    for child in sorted(copy.rglob('*')):
        try:
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode):
                if child in owned_directories:
                    directories.add(child)
                elif not any(child.iterdir()):
                    report_unprocessed(root, result, child, 'directory_not_bound_to_frozen_material')
                continue
            if any(child.is_relative_to(path) or path.is_relative_to(child) for path in protected):
                reason = 'shared_material_in_use'
            elif not stat.S_ISREG(info.st_mode) or child.resolve() != child:
                reason = 'copy_path_unowned'
            elif (name := str(child.relative_to(copy))) not in expected:
                reason = 'file_not_bound_to_frozen_material'
            elif file_digest(child) != expected[name]:
                reason = 'frozen_bytes_differ'
            else:
                candidates.append((child, info))
                continue
        except OSError:
            reason = 'copy_read_failed'
        report_unprocessed(root, result, child, reason)
    removed = []
    for child, info in sorted(candidates, key=lambda item: item[0] == binding):
        if retain_binding and child == binding and len(result['unprocessed_copies']) > before:
            continue
        try:
            if execute:
                current = child.lstat()
                if (child.resolve() != child or (current.st_dev, current.st_ino, current.st_ctime_ns)
                        != (info.st_dev, info.st_ino, info.st_ctime_ns)):
                    report_unprocessed(root, result, child, 'copy_changed_during_cleanup')
                    continue
                child.unlink()
        except OSError:
            report_unprocessed(root, result, child, 'copy_remove_failed')
            continue
        removed.append(str(child.relative_to(root)))
        result['files'] += 1
        if info.st_nlink == 1:
            result['allocated_bytes'] += info.st_blocks * 512
    if execute:
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            if directory not in protected:
                _prune(directory)
    return removed


def registered_entries(store, root, run_id):
    base = root / DIRECTORY
    if base.is_symlink() or base.exists() and not _directory(base):
        yield base, None
        return
    if store.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_copies'").fetchone():
        rows = store.connection.execute('SELECT * FROM material_copies WHERE (? IS NULL OR run_id=?)', (run_id, run_id))
        registered = {base / row['run_id'] / str(row['task_id']): row for row in rows}
    else:
        registered = {}
    directories = [base / run_id] if run_id is not None else sorted(base.iterdir()) if base.is_dir() else []
    on_disk = set()
    for directory in directories:
        if _directory(directory):
            on_disk.update(directory.iterdir())
        elif directory.exists() or directory.is_symlink():
            on_disk.add(directory)
    for path in sorted(registered.keys() | on_disk):
        yield path, registered.get(path)


def cleanup_registered(store, root, entries, submissions, protected, execute, result):
    for path, registration in entries:
        if registration is None:
            report_unprocessed(root, result, path, 'copy_not_registered')
            continue
        task_id, run_id = registration['task_id'], registration['run_id']
        submission = submissions.get(task_id)
        if submission is None:
            report_unprocessed(root, result, path, 'submission_not_verified')
            continue
        if submission['run_id'] != run_id or submission['material_sha256'] != registration['material_sha256']:
            report_unprocessed(root, result, path, 'submission_material_binding_changed')
            continue
        material = path / 'material.json'
        if material.exists() or material.is_symlink():
            try:
                bound = _regular_file(material) and file_digest(material) == registration['material_sha256']
            except OSError:
                bound = False
            if not bound:
                report_unprocessed(root, result, material, 'frozen_bytes_differ')
                continue
        if path.exists() or path.is_symlink():
            files = remove_files(root, path, json.loads(registration['files_json']), protected, execute, result)
            if files:
                result['batch_copies'].append({'batch': run_id, 'task_id': task_id,
                                              'path': str(path.relative_to(root)), 'files': files})
        if execute and not path.exists() and not path.is_symlink():
            store.connection.execute('DELETE FROM material_copies WHERE run_id=? AND task_id=?', (run_id, task_id))
            _prune(path.parent)


def legacy_candidates(batch, groups, task_pattern, onerror):
    for current, directories, files in os.walk(batch, onerror=onerror):
        path = Path(current)
        directories.sort()
        if path.parent == batch and path.name in groups:
            try:
                for child in sorted(path.iterdir()):
                    task_id = int(child.name) if child.name.isascii() and child.name.isdecimal() else None
                    yield child, task_id
            except OSError as error:
                onerror(error)
            directories.clear()
        elif path.parent == batch and (match := task_pattern.fullmatch(path.name)):
            yield path, int(match[1])
            directories.clear()
        elif 'material.json' in files or {'attachments', 'prepared', 'recognitions'}.intersection(directories):
            yield path, None
            directories.clear()
        else:
            for name in directories[:]:
                child = path / name
                if child.is_symlink() and path == batch and (name in groups or task_pattern.fullmatch(name)):
                    yield child, None
                    directories.remove(name)


def _embedded_files(root, task_id, material):
    prepared = material.get('prepared')
    prepared = prepared if isinstance(prepared, dict) else {}
    records = [
        (material.get('attachments', []), 'path', 'sha256'),
        (material.get('resources', []), 'local_readonly_path', 'content_sha256'),
        (prepared.get('manifest', []), 'source_path', 'source_content_sha256'),
        (prepared.get('images', []), 'path', 'content_sha256'),
    ]
    owned = root / 'materials' / str(task_id)
    generations = {}
    for items, path_field, digest_field in records:
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name, digest = item.get(path_field), item.get(digest_field)
            if not (isinstance(name, str) and isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest)):
                continue
            path = Path(name)
            if path == owned or not path.is_relative_to(owned):
                continue
            generation, *relative = path.relative_to(owned).parts
            if re.fullmatch(r'[a-f0-9]{32}', generation) and len(relative) >= 2 and '..' not in relative:
                by_path = generations.setdefault(generation, {})
                by_path.setdefault(str(Path(*relative)), set()).add(digest)
    if len(generations) != 1:
        return {}
    by_path = next(iter(generations.values()))
    return {path: next(iter(digests)) for path, digests in by_path.items() if len(digests) == 1}


def cleanup_legacy(root, batch, closed, submissions, protected, execute, result, candidates):
    for path, task_id in candidates:
        if closed is None:
            report_unprocessed(root, result, path, 'batch_close_unverified')
            continue
        material = path / 'material.json'
        if not _directory(path) or not _regular_file(material):
            report_unprocessed(root, result, path, 'material_identity_missing')
            continue
        try:
            raw = material.read_bytes()
            identity = json.loads(raw)
            digest = hashlib.sha256(raw).hexdigest()
        except (OSError, ValueError):
            report_unprocessed(root, result, path, 'material_identity_missing')
            continue
        run_id, scoped = closed
        matches = [row for row in submissions.values()
                   if isinstance(identity, dict) and (task_id is None or row['task_id'] == task_id)
                   and str(identity.get('request_id')) == row['request_id']
                   and identity.get('workflow_key') == row['workflow_key']]
        matching_run = [row for row in matches if row['run_id'] == run_id
                        and (scoped is None or row['task_id'] in scoped)]
        matching_bytes = [row for row in matching_run if row['material_sha256'] == digest]
        if len(matching_bytes) != 1:
            reason = ('submission_not_verified' if not matches else 'copy_run_mismatch' if not matching_run
                      else 'frozen_bytes_differ' if not matching_bytes else 'material_identity_ambiguous')
            report_unprocessed(root, result, path, reason)
            continue
        submission = matching_bytes[0]
        expected = _embedded_files(root, submission['task_id'], identity)
        expected.update(_owned_files(json.loads(submission['frozen_json']), submission['material_file']))
        expected['material.json'] = submission['material_sha256']
        files = remove_files(root, path, expected, protected, execute, result, retain_binding=True)
        if files:
            result['batch_copies'].append({'batch': batch.name, 'task_id': submission['task_id'],
                                          'path': str(path.relative_to(root)), 'files': files})
