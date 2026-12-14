from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from apps.oa.approvals import auth_diagnostics
from apps.oa.approvals.sources import http as safe_http
from apps.oa.runtime import control
from apps.oa.runtime.environment import REQUIRED_AUTH_ENV, env, load_local_env

TIMEOUT = 30
RETRY_DELAY = 0.25


class AuthFailure(RuntimeError):
    def __init__(self, code: str, diagnostic: dict, *following: dict) -> None:
        super().__init__(code)
        self.counts = {}
        self.diagnostics = [diagnostic, *following]


def configuration_status() -> dict[str, object]:
    load_local_env()
    configured = [name for name in REQUIRED_AUTH_ENV if str(os.environ.get(name) or "").strip()]
    sources = getattr(load_local_env, "_sources", {})
    active_sources = {sources.get(name, "process") for name in configured}
    source = next(iter(active_sources)) if len(active_sources) == 1 else "mixed" if active_sources else "none"
    return {
        "status": "ok" if len(configured) == len(REQUIRED_AUTH_ENV) else "missing",
        "configured": len(configured),
        "required": len(REQUIRED_AUTH_ENV),
        "source": source,
    }


def auth_pair() -> tuple[str, str]:
    app_id = env("OA_APP_ID")
    secret = env("OA_APP_SECRET")
    if not app_id or not secret:
        raise RuntimeError("缺少 OA_APP_ID/OA_APP_SECRET")
    return app_id, secret


def _http_post(url: str, headers: dict[str, str], timeout: float, diagnostic: dict) -> dict:
    req = urllib.request.Request(url=url, data=b"", headers=headers, method="POST")
    with safe_http.urlopen(req, timeout=timeout) as resp:
        diagnostic.update(phase='read', http_status=resp.getcode())
        raw = resp.read()
    diagnostic['phase'] = 'decode'
    return json.loads(raw.decode('utf-8-sig'))


def _openssl_encrypt(pub_pem_path: str, plaintext: str) -> str:
    proc = subprocess.run(
        [
            "openssl",
            "pkeyutl",
            "-encrypt",
            "-pubin",
            "-inkey",
            pub_pem_path,
            "-pkeyopt",
            "rsa_padding_mode:pkcs1",
        ],
        input=plaintext.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    return base64.b64encode(proc.stdout).decode("utf-8")


def _pem_file_from_b64(spk_b64: str, tmp_dir: str) -> str:
    path = os.path.join(tmp_dir, "server.pem")
    chunks = [spk_b64[i : i + 64] for i in range(0, len(spk_b64), 64)]
    Path(path).write_text(
        "-----BEGIN PUBLIC KEY-----\n" + "\n".join(chunks) + "\n-----END PUBLIC KEY-----\n",
        encoding="utf-8",
    )
    return path


def credentials(oa_uid: str = "", *, base_url: str) -> tuple[str, str]:
    try:
        if not base_url:
            raise RuntimeError("缺少 OA_BASE_URL")
        app_id, secret = auth_pair()
        user_id = str(oa_uid or env("OA_UID")).strip()
        spk = env("OA_APP_PUBLIC_KEY")
        public_key = base64.b64decode(spk, validate=True)
        if not public_key or not user_id:
            raise ValueError("registration_material_missing")
    except Exception:
        diagnostic = {"stage": "configuration", "reason": "registration_material_invalid"}
        auth_diagnostics.record([diagnostic], 'failed')
        raise AuthFailure("oa_auth_configuration_invalid", diagnostic) from None
    fingerprint = hashlib.sha256(public_key).hexdigest()
    stage = "secret_encrypt"
    try:
        with tempfile.TemporaryDirectory(prefix="oa_auth_") as tmp:
            key_file = _pem_file_from_b64(spk, tmp)
            encrypted_secret = _openssl_encrypt(key_file, secret)
            stage = "userid_encrypt"
            encrypted_user_id = _openssl_encrypt(key_file, user_id)
    except Exception:
        diagnostic = {"stage": stage, "reason": "encryption_failed", "key_fingerprint": fingerprint}
        auth_diagnostics.record([diagnostic], 'failed')
        raise AuthFailure("oa_auth_encryption_failed", diagnostic) from None
    token = _apply_token(base_url, {"appid": app_id, "secret": encrypted_secret}, fingerprint)
    return token, encrypted_user_id


def _request_error(error):
    if isinstance(error, urllib.error.HTTPError):
        error.close()
        status = error.code
        if status == 429:
            reason = 'rate_limited'
        elif 500 <= status < 600:
            reason = 'server_error'
        else:
            reason = 'http_rejected'
        return {'reason': reason, 'http_status': status, 'retry_after_present': bool(error.headers and 'Retry-After' in error.headers)}
    if isinstance(error, safe_http.HttpBoundaryError):
        return {'reason': 'redirect_refused' if str(error) == 'http_redirect_refused' else 'origin_invalid'}
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, ssl.SSLError):
        return {'reason': 'tls_failed'}
    if isinstance(error, socket.gaierror):
        return {'reason': 'dns_temporary' if error.errno == socket.EAI_AGAIN else 'dns_failed'}
    if isinstance(error, ConnectionRefusedError):
        return {'reason': 'connection_refused'}
    if isinstance(error, TimeoutError):
        return {'reason': 'timeout'}
    if isinstance(error, ConnectionError):
        return {'reason': 'connection_lost'}
    if isinstance(error, (UnicodeDecodeError, json.JSONDecodeError)):
        return {'reason': 'response_invalid'}
    return {'reason': 'transport_failed' if isinstance(error, OSError) else 'unknown_error'}


def _response_token(response, diagnostic):
    if not isinstance(response, dict):
        diagnostic['reason'] = 'response_invalid'
        return None
    code = response.get('code')
    if type(code) is int and -999999 <= code <= 999999:
        diagnostic['api_code'] = code
    status = response.get('status')
    rejected = (status is False or (isinstance(status, str) and status.strip().lower() == 'false')
                or (code is not None and (type(code) not in (int, str) or code not in (0, '0'))))
    data = response.get('data')
    token = response.get('token') or (data.get('token') if isinstance(data, dict) else None)
    if 'secret解密失败' in str(response.get('msg') or ''):
        diagnostic['reason'] = 'secret_decryption_failed'
    elif rejected:
        diagnostic['reason'] = 'token_rejected'
    elif not isinstance(token, str) or not token.strip():
        diagnostic['reason'] = 'token_missing'
    else:
        diagnostic['reason'] = 'token_received'
        return token
    return None


def _apply_token(base_url, headers, fingerprint):
    if control.stop_requested():
        raise AuthFailure('oa_auth_stopped', {'stage': 'applytoken', 'reason': 'user_stop'})
    start = time.monotonic()
    deadline = start + TIMEOUT
    attempts = []
    for number in (1, 2):
        diagnostic = {'stage': 'applytoken', 'phase': 'request', 'key_fingerprint': fingerprint, 'attempt': number,
                      'started_at': datetime.now(timezone.utc).isoformat(), 'retry': False}
        attempts.append(diagnostic)
        try:
            response = _http_post(f"{base_url}/api/ec/dev/auth/applytoken", headers, deadline - start, diagnostic)
        except Exception as error:
            diagnostic.update(_request_error(error))
            token = None
        else:
            diagnostic['phase'] = 'validate'
            token = _response_token(response, diagnostic)
        end = time.monotonic()
        diagnostic['elapsed_ms'] = round((end - start) * 1000)
        if control.stop_requested():
            diagnostic['stop_reason'] = 'user_stop'
        elif end >= deadline:
            diagnostic['stop_reason'] = 'deadline'
        elif token is not None:
            if number > 1:
                auth_diagnostics.record(attempts, 'recovered')
            return token
        elif diagnostic['phase'] != 'request' or diagnostic['reason'] not in {'dns_temporary', 'connection_refused'}:
            diagnostic['stop_reason'] = 'not_retryable'
        elif number == 2:
            diagnostic['stop_reason'] = 'attempt_limit'
        elif end + RETRY_DELAY >= deadline:
            diagnostic['stop_reason'] = 'deadline'
        else:
            time.sleep(RETRY_DELAY)
            start = time.monotonic()
            if control.stop_requested():
                diagnostic['stop_reason'] = 'user_stop'
            elif start >= deadline:
                diagnostic['stop_reason'] = 'deadline'
            else:
                diagnostic['retry'] = True
                continue
        break
    auth_diagnostics.record(attempts, 'failed')
    if attempts[-1]['stop_reason'] == 'user_stop':
        raise AuthFailure('oa_auth_stopped', *attempts) from None
    raise AuthFailure('oa_auth_applytoken_failed', *attempts) from None
