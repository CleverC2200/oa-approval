from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
import fcntl
import json
import multiprocessing
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

from apps.oa.runtime import collection_budget, control

from apps.oa.runtime.paths import PROJECT_ROOT
from apps.oa.approvals.client import collection_diagnostics_file, emit, failure, socket_path
from apps.oa.approvals.source_policy import load_source_policy
from apps.oa.approvals.status import closeout_blockers, submission_acceptance


_STDIN_EOF = object()
COLLECTION_TIMEOUT_SECONDS = 900
COLLECTION_STOP_SECONDS = 2


@contextmanager
def termination_cleanup():
    stopping = threading.Event()

    def interrupt(signum, frame):
        stopping.set()

    previous = {signum: signal.signal(signum, interrupt) for signum in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield stopping
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def round_lock(root, *, shared_root=None):
    with ExitStack() as locks:
        for directory in dict.fromkeys(path.resolve() for path in (shared_root, root) if path is not None):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock = locks.enter_context((directory / 'approval.lock').open('a'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _require_owner_missing(root):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(0.5)
        try:
            client.connect(str(socket_path(root)))
        except (FileNotFoundError, ConnectionRefusedError):
            return
    raise ValueError('owner_still_reachable')


def postcheck_without_owner(root, task_id, *, confirmation_note=None, expected_submission_id=None):
    from apps.oa.approvals.operations import Approval

    if not (root / 'approval.sqlite3').is_file():
        raise ValueError('task_not_found')
    with round_lock(root, shared_root=PROJECT_ROOT / 'runtime'):
        _require_owner_missing(root)
        require_production_main()
        approval = Approval(root, source_policy=load_source_policy())
        try:
            result = approval.postcheck(task_id, confirmation_note=confirmation_note, expected_submission_id=expected_submission_id)
            if result['status'] == 'submitted':
                run_id = approval.store.get_task(task_id)['last_run_id']
                if (approval.store.run(run_id)['status'] == 'closed'
                        and approval.store.connection.execute('SELECT 1 FROM material_copies WHERE run_id=? LIMIT 1',
                                                              (run_id,)).fetchone()):
                    cleanup = result.get('cleanup', {'status': 'completed'})
                    result['cleanup'] = approval.cleanup_finished_materials(run_id, cleanup, only_copies=True)
            return result
        finally:
            approval.store.connection.close()


def fail_closed_review(root, run_id, task_id, review_id, reason):
    from apps.oa.approvals.store import Store

    if not (root / 'approval.sqlite3').is_file():
        raise ValueError('run_not_found')
    with round_lock(root, shared_root=PROJECT_ROOT / 'runtime'):
        _require_owner_missing(root)
        require_production_main()
        store = Store(root / 'approval.sqlite3')
        try:
            latest = store.latest_run()
            if latest is None or latest['id'] != run_id:
                raise ValueError('closed_run_mismatch')
            tasks = store.tasks(run_id)
            acceptance = submission_acceptance(store, run_id, tasks)
            if any(task['status'] == 'preparing' for task in tasks):
                raise ValueError('collection_unresolved')
            if (acceptance['unknown_attempt_count'] or acceptance['unfinished_attempt_count']
                    or acceptance['unverified_attempt_count']):
                raise ValueError('submission_unresolved')
            return store.fail_closed_review(run_id, task_id, review_id, reason)
        finally:
            store.connection.close()


def finish_orphaned(root, run_id, *, collection_stopped_note=None):
    from apps.oa.approvals.store import Store

    database = root / 'approval.sqlite3'
    if not database.is_file():
        raise ValueError('run_not_found')
    with round_lock(root, shared_root=PROJECT_ROOT / 'runtime'):
        server_path = socket_path(root)
        _require_owner_missing(root)
        store = Store(database)
        try:
            latest = store.latest_run()
            if latest is None or latest['id'] != run_id:
                raise ValueError('run_mismatch')
            if latest['status'] not in {'running', 'blocked'}:
                raise ValueError('run_not_active')
            tasks = store.tasks(run_id)
            if any(task['status'] == 'preparing' for task in tasks) and not (collection_stopped_note and collection_stopped_note.strip()):
                raise ValueError('collection_unresolved')
            acceptance = submission_acceptance(store, run_id, tasks)
            if any(task['status'] in {'submitting', 'unknown'} for task in tasks) or any(
                    not submission['resolved'] for task in acceptance['tasks'] for submission in task['submissions']):
                raise ValueError('submission_unresolved')
            result = store.close(run_id, collection_stopped_note=collection_stopped_note, closure={'kind': 'orphaned'})
            server_path.unlink(missing_ok=True)
            return {**result, 'reason': 'owner_missing'}
        finally:
            store.connection.close()


def dispatch(approval, run_id, request):
    operation = request['operation']
    if operation == 'collect':
        return approval.collect(run_id, expected_task_id=request.get('expected_task_id'),
                                **{name: request[name] for name in ('travel_read_exception', 'attachment_read_exception',
                                                                   'include_travel_order_invoices')
                                   if name in request})
    if operation == 'copy-materials':
        from apps.oa.approvals import material_copies

        if request.get('run_id') != run_id:
            raise ValueError('run_mismatch')
        return material_copies.copy(approval.store, run_id, request['task_id'], request.get('material_sha256'))
    if operation == 'status':
        return {'run_id': run_id, 'status': approval.store.run(run_id)['status']}
    if operation == 'dispatch-review':
        return approval.dispatch_review(run_id, expected_task_id=request.get('expected_task_id'),
            agent_id=request.get('agent_id'), agent_workflow_key=request.get('agent_workflow_key'),
            recognition=request.get('recognition'))
    if operation == 'deliver':
        return approval.deliver(request['task_id'], agent_id=request.get('agent_id'),
            material_file=request.get('material_file'), material_sha256=request.get('material_sha256'),
            opinion=request.get('opinion'), recognition=request.get('recognition'),
            observations=request.get('observations'), review_assessment=request.get('review_assessment'))
    if operation in {'submit', 'preview'}:
        if any(name in request for name in ('opinion', 'recognition', 'observations', 'review_assessment')):
            raise ValueError('delivery_required')
        return approval.submit(request['task_id'], run_id=run_id,
            confirm_write=operation == 'submit' and request.get('confirm_write', False),
            allow_overseas=request.get('allow_overseas', False))
    if operation == 'postcheck':
        return approval.postcheck(request['task_id'], confirmation_note=request.get('confirmation_note'),
                                  expected_submission_id=request.get('expected_submission_id'))
    if operation == 'fail':
        return approval.fail(run_id, request['task_id'], request['reason'], review_assessment=request.get('review_assessment'))
    raise ValueError('unknown_operation')

def collect_process(root, demo, run_id, request, output, source_policy, phase_file=None):
    from apps.oa.approvals.operations import Approval

    os.setsid()
    approval = None
    try:
        if demo:
            from apps.oa.approvals.demo import create_demo
            approval = create_demo(root)
        else:
            approval = Approval(root, source_policy=source_policy)
        with collection_budget.tracking(phase_file, run_id=run_id,
                task_id=request.get('expected_task_id'), agent_id=request.get('agent_id')):
            result = dispatch(approval, run_id, request)
    except Exception as error:
        result = failure(error)
    finally:
        if approval is not None:
            approval.store.connection.close()
    try:
        output.send(result)
    finally:
        output.close()


def writer_process(root, demo, run_id, request, output, source_policy):
    from apps.oa.approvals.operations import Approval

    approval = None
    try:
        if demo:
            from apps.oa.approvals.demo import create_demo
            approval = create_demo(root)
        else:
            approval = Approval(root, source_policy=source_policy)
        result = dispatch(approval, run_id, request)
    except Exception as error:
        result = failure(error)
    finally:
        if approval is not None:
            approval.store.connection.close()
    try:
        output.send(result)
    finally:
        output.close()


def preserve_unfinished_writer(store, run_id, reason):
    result = None
    for submission in store.submissions(run_id):
        if submission['status'] == 'started':
            receipt = json.loads(submission['result_json']) | {'failure_code': reason}
            store.finish_submission(submission['id'], 'unknown', receipt)
            result = {'task_id': submission['task_id'], 'status': 'unknown', **receipt}
    return result


class _Writer:
    def __init__(self, process, incoming, respond, store, run_id, request):
        self.process = process
        self.incoming = incoming
        self._respond = respond
        self._store = store
        self._run_id = run_id
        self._request = request
        self.started = time.monotonic()

    @classmethod
    def start(cls, root, demo, run_id, request, respond, store, source_policy):
        context = multiprocessing.get_context('spawn')
        receiver, output = context.Pipe(duplex=False)
        process = context.Process(target=writer_process, args=(root, demo, run_id, request, output, source_policy))
        try:
            process.start()
        except Exception:
            receiver.close()
            output.close()
            process.close()
            raise
        output.close()
        return cls(process, receiver, respond, store, run_id, request)

    def status(self):
        return {'pid': self.process.pid, 'operation': self._request['operation'],
                'task_id': self._request['task_id'],
                'elapsed_seconds': round(time.monotonic() - self.started, 1)}

    def complete(self):
        try:
            try:
                result = self.incoming.recv()
            except (EOFError, OSError):
                result = {'status': 'failed', 'error': 'writer_process_failed'}
            self.process.join()
            unresolved = preserve_unfinished_writer(self._store, self._run_id, 'writer_process_failed')
            if unresolved is not None:
                result = unresolved
        finally:
            self.incoming.close()
            self.process.close()
        self._respond(result)


def reply(client, result):
    try:
        client.sendall((json.dumps(result, ensure_ascii=False, default=str) + '\n').encode())
    except OSError:
        pass
    finally:
        client.close()

class _Collection:
    def __init__(self, process, incoming, respond, store, run_id, phase_file=None):
        self.process = process
        self.incoming = incoming
        self._respond = respond
        self._store = store
        self._run_id = run_id
        self.started = time.monotonic()
        self.timed_out = False
        self.phase_file = phase_file

    def phase(self):
        raw = control.read_control_bytes(self.phase_file) if self.phase_file is not None else None
        return json.loads(raw) if raw is not None else None

    def status(self):
        elapsed = time.monotonic() - self.started
        state = self.phase()
        if state is not None:
            state = {**state, "remaining_seconds": round(max(0, state["deadline"] - time.monotonic()), 1)}
        return {"pid": self.process.pid, "elapsed_seconds": round(elapsed, 1),
                "timeout_seconds": COLLECTION_TIMEOUT_SECONDS,
                "deadline_exceeded": self.expired(), "phase": state}

    def stop(self):
        stopped = set()
        pending = {self.process.pid}
        try:
            while pending:
                for pid in pending:
                    try:
                        os.kill(pid, signal.SIGSTOP)
                    except ProcessLookupError:
                        pass
                stopped.update(pending)
                snapshot = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid='], capture_output=True,
                                          text=True, check=True, timeout=2)
                parents = [tuple(map(int, row.split())) for row in snapshot.stdout.splitlines()]
                pending = {pid for pid, parent, group in parents
                           if (parent in stopped or group == self.process.pid) and pid not in stopped}
        finally:
            try:
                if os.getpgid(self.process.pid) == self.process.pid:
                    os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            for pid in reversed(sorted(stopped)):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.process.join(COLLECTION_STOP_SECONDS)

    def expired(self):
        state = self.phase()
        deadline = self.started + COLLECTION_TIMEOUT_SECONDS
        if state is not None:
            deadline = min(deadline, state["deadline"])
        return time.monotonic() >= deadline

    @classmethod
    def start(cls, root, demo, run_id, request, respond, store, source_policy):
        context = multiprocessing.get_context('spawn')
        receiver, output = context.Pipe(duplex=False)
        directory = root / 'collection-states'
        task_id = request.get('expected_task_id')
        if type(task_id) is int and task_id > 0:
            directory /= str(task_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        phase_file = directory / f'{uuid4().hex}.json'
        process = context.Process(target=collect_process, args=(root, demo, run_id, request, output, source_policy, phase_file))
        try:
            process.start()
        except Exception:
            receiver.close()
            output.close()
            process.close()
            raise
        output.close()
        return cls(process, receiver, respond, store, run_id, phase_file)

    def complete(self):
        received = []

        def receive():
            try:
                received.append(self.incoming.recv())
            except (EOFError, OSError):
                pass

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        try:
            while reader.is_alive() and not self.expired():
                reader.join(0.1)
            if reader.is_alive():
                self.timed_out = True
                self.stop()
                reader.join(COLLECTION_STOP_SECONDS)
            if not received:
                stage = self.phase()
                reason = "collection_deadline" if self.timed_out else "collection_process_failed"
                if self.timed_out and stage is not None:
                    reason += ":" + stage["phase"]
                result = {'status': 'failed', 'error': 'collection_deadline' if self.timed_out else 'collection_process_failed'}
                for task in self._store.tasks(self._run_id):
                    if task['status'] == 'preparing':
                        details = {'run_id': self._run_id, 'task_id': task['id'], 'agent_id': task['agent_id'],
                                   'stage': stage['phase'] if stage else 'unknown',
                                   'error': result['error'],
                                   'elapsed_seconds': round(time.monotonic() - self.started, 1)}
                        if stage is not None:
                            details['phase_started_at'] = stage['started_at']
                        if self.phase_file is not None:
                            details['phase_file'] = str(self.phase_file)
                            read_file = self.phase_file.with_suffix('.read.json')
                            if read_file.is_file():
                                details['read_results_file'] = str(read_file)
                        report = collection_diagnostics_file(self._store.path.parent, task)
                        result.update({key: details[key] for key in ('run_id', 'task_id', 'agent_id', 'stage')})
                        try:
                            control.write_control_bytes_atomic(report, json.dumps(details).encode())
                            result['diagnostics_file'] = str(report)
                        except OSError:
                            result['diagnostics_write_failed'] = True
                        self._store.fail_collection(self._run_id, task['id'], reason)
            else:
                result = received[0]
        finally:
            self.process.join(COLLECTION_STOP_SECONDS)
            self.stop()
            self.incoming.close()
            self.process.close()
        self._respond(result)


class _RoundSession:
    def __init__(self, approval, run_id, *, root, demo, close_transport):
        self._approval = approval
        self._run_id = run_id
        self._root = root
        self._demo = demo
        self._close_transport = close_transport
        self._collection = None
        self._writer = None
        self._finishing = False
        self._finish_responders = []
        self._closed_result = None
        self._close_attempted = False
        self._close_error = None
        self._handoff = False
        self._stop = None

    @property
    def collection_pipe(self):
        return self._collection.incoming if self._collection is not None else None

    @property
    def writer_pipe(self):
        return self._writer.incoming if self._writer is not None else None

    @property
    def closed(self):
        return self._closed_result is not None

    def handle(self, receive_request, *, source, respond):
        if source == 'stdin':
            self._drain_collection()
            self._drain_writer()
            self._close_if_drained()
        elif self._writer is not None and not self._writer.process.is_alive():
            self.writer_ready()
        if self._writer is None:
            preserve_unfinished_writer(self._approval.store, self._run_id, 'writer_interrupted')
        if self.closed:
            return
        try:
            request = receive_request()
            if request is _STDIN_EOF:
                self._finishing = True
            elif request.get('operation') == 'finish':
                if source == 'socket' and request.get('run_id') != self._run_id:
                    raise ValueError('run_mismatch')
                from apps.oa.approvals.execution import validate_stop

                stop = validate_stop(self._approval.store, self._run_id, request.get('stop'), handoff=request.get('handoff', False))
                if request.get('require_drained') or (stop and stop['kind'] == 'authorized_handoff'):
                    store = self._approval.store
                    blockers = closeout_blockers(
                        submission_acceptance(store, self._run_id, store.tasks(self._run_id)),
                        collection_active=self._collection is not None, writer_active=self._writer is not None)
                    if store.unresolved_writes() and 'submission_unresolved' not in blockers:
                        blockers.append('submission_unresolved')
                    if blockers:
                        respond({'run_id': self._run_id, 'status': 'refused',
                                 'reason': 'run_not_drained', 'blockers': blockers})
                        return
                self._finishing = True
                if self._stop is None or self._stop['kind'] != 'user_stop':
                    self._handoff = request.get('handoff', False)
                    self._stop = stop
                if source == 'socket':
                    self._finish_responders.append(respond)
            elif request.get('operation') == 'status':
                respond({**dispatch(self._approval, self._run_id, request),
                         'phase': 'finishing' if self._finishing else 'running',
                         'collection': self._collection.status() if self._collection is not None else None,
                         'writer': self._writer.status() if self._writer is not None else None})
            elif source == 'socket' and request.get('operation') == 'collect':
                self._collect(request, respond)
            elif source == 'socket' and request.get('operation') in {'submit', 'preview', 'postcheck'}:
                self._write(request, respond)
            elif self._finishing and request.get('operation') in {'copy-materials', 'dispatch-review'}:
                respond({'run_id': self._run_id, 'status': 'blocked', 'reason': 'run_finishing'})
            else:
                respond(dispatch(self._approval, self._run_id, request))
        except Exception as error:
            respond(failure(error))
        self._close_if_drained()

    def _collect(self, request, respond):
        if self._finishing:
            respond({'run_id': self._run_id, 'status': 'blocked', 'reason': 'run_finishing'})
        elif self._collection is not None:
            blocked = self._approval.store.run(self._run_id)['status'] != 'running'
            respond({'run_id': self._run_id, 'status': 'blocked' if blocked else 'waiting',
                     'reason': 'run_blocked' if blocked else 'collection_in_progress'})
        else:
            self._collection = _Collection.start(self._root, self._demo, self._run_id, request,
                                                 respond, self._approval.store, self._approval.source_policy)

    def _write(self, request, respond):
        if self._finishing and request['operation'] != 'postcheck':
            respond({'run_id': self._run_id, 'status': 'blocked', 'reason': 'run_finishing'})
        elif self._writer is not None:
            respond({'run_id': self._run_id, 'status': 'waiting', 'reason': 'writer_in_progress'})
        else:
            self._writer = _Writer.start(self._root, self._demo, self._run_id, request,
                                         respond, self._approval.store, self._approval.source_policy)

    def _drain_writer(self):
        if self._writer is not None:
            writer, self._writer = self._writer, None
            writer.complete()

    def writer_ready(self):
        self._drain_writer()
        self._close_if_drained()

    def _drain_collection(self):
        if self._collection is not None:
            collection, self._collection = self._collection, None
            collection.complete()

    def _close_if_drained(self):
        if self._finishing and self._collection is None and self._writer is None:
            self.shutdown()

    def check_deadline(self):
        if self._collection is not None and self._collection.expired():
            self._collection.timed_out = True
            self._collection.stop()
            self.collection_ready()

    def collection_ready(self):
        self._drain_collection()
        self._close_if_drained()

    def shutdown(self):
        if self._close_attempted:
            if self._close_error is not None:
                raise self._close_error
            return self._closed_result
        self._finishing = True
        try:
            try:
                self._drain_collection()
            finally:
                self._drain_writer()
                preserve_unfinished_writer(self._approval.store, self._run_id, 'writer_interrupted')
        finally:
            self._close_attempted = True
            try:
                self._close_transport()
                self._closed_result = self._approval.close(self._run_id, handoff=self._handoff, stop=self._stop)
            except Exception as error:
                self._close_error = error
                raise
            responders, self._finish_responders = self._finish_responders, []
            for respond in responders:
                respond(self._closed_result)
        return self._closed_result


def _read_stdin():
    line = sys.stdin.readline()
    return json.loads(line) if line else _STDIN_EOF


def _read_socket(client):
    with client.makefile('r', encoding='utf-8') as incoming:
        return json.loads(incoming.readline())


def require_production_main(project=None):
    project = project or PROJECT_ROOT
    environment = dict(os.environ)
    for name in subprocess.check_output(['git', 'rev-parse', '--local-env-vars'], text=True).splitlines():
        environment.pop(name, None)
    environment['GIT_TERMINAL_PROMPT'] = '0'
    def git(*args):
        try:
            result = subprocess.run(['git', '-C', str(project), *args], text=True, capture_output=True, env=environment, timeout=30)
        except subprocess.TimeoutExpired:
            raise ValueError('production_main_unpublished') from None
        if result.returncode:
            raise ValueError('production_main_unpublished')
        return result.stdout.strip()
    if git('branch', '--show-current') != 'main':
        raise ValueError('production_main_required')
    if git('status', '--porcelain=v1'):
        raise ValueError('production_checkout_dirty')
    git('fetch', '--quiet', 'origin', 'refs/heads/main:refs/remotes/origin/main')
    if git('rev-parse', 'HEAD') != git('rev-parse', 'origin/main'):
        raise ValueError('production_main_not_synced')

def serve(root, *, demo=False, workflows=None, limit=20, full=False, batch_size=None, request_ids=None,
          continue_from=None, retry_failed=False, retry_reviewed=False, recovery_request_ids=None,
          review_slots=None, hourly=False, stopped_run_file=None, recover_auth_workflows=None):
    from apps.oa.approvals.operations import Approval

    if hourly:
        hourly_root = (PROJECT_ROOT / 'runtime' / 'hourly-preaudit').resolve()
        if demo and root == hourly_root:
            raise ValueError('hourly_demo_requires_scratch')
        if not demo and root != hourly_root:
            raise ValueError('hourly_runtime_required')
        if not demo and continue_from is None and not workflows:
            raise ValueError('hourly_workflows_required')
    server_path = socket_path(root)
    with termination_cleanup() as stopping, round_lock(root, shared_root=None if demo else PROJECT_ROOT / 'runtime'):
        source_policy = None
        if not demo:
            require_production_main()
            source_policy = load_source_policy()
        if demo:
            from apps.oa.approvals.demo import create_demo
            approval = create_demo(root)
        else:
            approval = Approval(root, source_policy=source_policy)
        try:
            with ExitStack() as start_locks:
                recovered = None
                reconciliation = None
                if hourly:
                    from apps.oa.approvals.hourly import prepare_start

                    _require_owner_missing(root)
                    start_locks.enter_context(approval._writer_lock(blocking=False))
                    if stopping.is_set():
                        raise ValueError('user_stop')
                    recovered = prepare_start(approval.store, continue_from, stopped_run_file)
                    if not demo and not stopping.is_set() and not control.stop_requested():
                        from apps.oa.approvals.sources import travel_reconciliation

                        reconciliation = travel_reconciliation.refresh()
                    if stopping.is_set() or control.stop_requested():
                        raise ValueError('user_stop')
                started = approval.pending(workflows=workflows, batch_size=batch_size, request_ids=request_ids,
                                           continue_from=continue_from, retry_failed=retry_failed, retry_reviewed=retry_reviewed,
                                           recovery_request_ids=recovery_request_ids, review_slots=review_slots,
                                           hourly=hourly, recover_auth_workflows=recover_auth_workflows)
                if reconciliation is not None:
                    receipt = travel_reconciliation.save(root, started['run_id'], reconciliation)
                    approval.store.record_travel_reconciliation(started['run_id'], receipt)
                    started['travel_reconciliation'] = receipt
                if recovered is not None:
                    started['recovered_run'] = recovered
        except Exception:
            approval.store.connection.close()
            raise
        run_id = started['run_id']
        server_path.unlink(missing_ok=True)
        server = None

        def close_transport():
            if server is not None:
                server.close()
            server_path.unlink(missing_ok=True)

        session = _RoundSession(approval, run_id, root=root, demo=demo, close_transport=close_transport)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(server_path))
                server_path.chmod(0o600)
                server.listen()
                tasks = started['tasks']
                if full:
                    shown = tasks
                else:
                    titles = {request['request_id']: request['title'] for request in approval.store.requests()}
                    shown = [
                        {**{key: task[key] for key in ('id', 'request_id', 'received_at', 'workflow_key', 'status')},
                         'title': titles[task['request_id']]}
                        for task in tasks[:limit]
                    ]
                emit({**started, 'status': 'ready', 'tasks': shown, 'total': len(tasks),
                      'by_workflow': dict(Counter(task['workflow_key'] for task in tasks)),
                      'shown': len(shown), 'truncated': len(shown) < len(tasks),
                      'demo': demo, 'socket': str(server_path)})
                if sys.stdin.seekable():
                    while not session.closed:
                        if stopping.is_set():
                            return 130
                        session.handle(_read_stdin, source='stdin', respond=emit)
                    return 0
                with selectors.DefaultSelector() as selector:
                    selector.register(server, selectors.EVENT_READ, 'socket')
                    selector.register(sys.stdin, selectors.EVENT_READ, 'stdin')
                    watched_pipes = {}
                    while not session.closed:
                        if stopping.is_set():
                            return 130
                        session.check_deadline()
                        if session.closed:
                            return 0
                        for kind, incoming in (('collection', session.collection_pipe), ('writer', session.writer_pipe)):
                            watched = watched_pipes.get(kind)
                            if incoming is not (watched.fileobj if watched is not None else None):
                                if watched is not None:
                                    selector.unregister(watched.fd)
                                watched_pipes[kind] = (selector.register(incoming, selectors.EVENT_READ, (kind, incoming))
                                                       if incoming is not None else None)
                        for selected, _events in selector.select(timeout=0.5):
                            if stopping.is_set():
                                return 130
                            if selected.data == 'stdin':
                                session.handle(_read_stdin, source='stdin', respond=emit)
                            elif isinstance(selected.data, tuple):
                                kind, incoming = selected.data
                                current = session.collection_pipe if kind == 'collection' else session.writer_pipe
                                if incoming is not current:
                                    continue
                                selector.unregister(selected.fd)
                                watched_pipes[kind] = None
                                if kind == 'collection':
                                    session.collection_ready()
                                else:
                                    session.writer_ready()
                            else:
                                client = server.accept()[0]
                                session.handle(lambda: _read_socket(client), source='socket',
                                               respond=lambda result, client=client: reply(client, result))
                            if session.closed:
                                return 0

        finally:
            session.shutdown()
