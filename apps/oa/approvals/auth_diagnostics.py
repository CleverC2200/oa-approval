from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import json
from uuid import uuid4

from apps.oa.runtime import control


_current = ContextVar('oa_auth_diagnostics', default=None)


@contextmanager
def capture(root, operation):
    reports = []
    binding = _current.set((root, operation, reports))
    try:
        yield
    except Exception as error:
        if reports:
            error.auth_diagnostics = reports
        raise
    finally:
        _current.reset(binding)


def observed(method):
    @wraps(method)
    def run(approval, *args, **kwargs):
        operation = method.__name__
        if operation == 'submit' and not kwargs.get('confirm_write'):
            operation = 'preview'
        with capture(approval.root, operation):
            return method(approval, *args, **kwargs) | receipt()
    return run


def receipt():
    scope = _current.get()
    return {'auth_diagnostics': scope[2]} if scope and scope[2] else {}


def record(attempts, outcome):
    scope = _current.get()
    if scope is None:
        return
    root, operation, reports = scope
    trace_id = uuid4().hex
    summary = {'operation': operation, 'trace_id': trace_id, 'outcome': outcome,
               'recorded_at': datetime.now(timezone.utc).isoformat(),
               'reason': attempts[0]['reason'] if outcome == 'recovered' else attempts[-1]['reason'],
               'attempt_count': len(attempts)}
    path = root / 'auth-diagnostics' / f'{trace_id}.json'
    try:
        control.write_control_bytes_atomic(path, json.dumps({**summary, 'attempts': attempts}).encode())
        summary['diagnostics_file'] = str(path)
    except OSError:
        summary['diagnostics_write_failed'] = True
    reports.append(summary)
