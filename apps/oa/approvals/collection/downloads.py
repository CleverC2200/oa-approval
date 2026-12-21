from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from functools import partial
import json
import hashlib
import os
from pathlib import Path
from tempfile import mkdtemp
import time
from typing import Any, Dict, List, Literal, Protocol, Tuple
from urllib.parse import urlsplit
from zipfile import BadZipFile

from apps.oa.approvals.collection import cache as attachment_cache
from apps.oa.approvals.sources import downloads as remote
from apps.oa.approvals.sources import browser_session as rpa_session
from apps.oa.approvals.sources.download_errors import (
    ATTACHMENT_QUERY_FAILED_CODE,
    Downloaded,
    DownloadError,
    Failed,
    Unavailable,
    TransferOutcome,
    attachment_source_reply_error,
)
from apps.oa.approvals.sources.originals import OriginalContext, valid_original_file
from apps.oa.materials import archives, rar_volumes
from apps.oa.materials.resources import (
    attachment_resources,
    resource_name,
    resource_key,
)
from apps.oa.runtime import control as runtime_control


MANIFEST_NAME = "manifest.json"
ATTACHMENT_IDENTITY_CONFLICT_CODE = "attachment_resource_identity_conflict"
DEFAULT_DOWNLOAD_CONCURRENCY = 4
MAX_DOWNLOAD_CONCURRENCY = 8
_FATAL_DOWNLOAD_ERROR_CODES = {
    remote.OA_SESSION_EXPIRED_CODE,
    remote.CHROME_LAUNCH_TIMEOUT_CODE,
    remote.DOWNLOAD_TIMEOUT_CODE,
    runtime_control.STOP_CODE,
    *rpa_session.FATAL_SESSION_CODES,
}


def _unique_attachment_resources(
    resources: List[Dict[str, Any]],
    *,
    transfer,
) -> tuple[list[dict], tuple[DownloadError, ...]]:
    unique: List[Dict[str, Any]] = []
    identities: Dict[str, str] = {}
    for resource in attachment_resources(resources):
        key = resource_key(resource)
        raw_url = str(
            resource.get("downloadUrl") or resource.get("download_url") or ""
        ).strip()
        try:
            identity = transfer.normalize_download_url(
                raw_url,
                allow_extra_hosts=bool(resource.get("allowExtraDownloadHost")),
            )
        except ValueError:
            identity = raw_url
        previous = identities.get(key)
        if previous is None:
            identities[key] = identity
            unique.append(resource)
            continue
        if previous != identity:
            return [], (
                DownloadError(
                    ATTACHMENT_IDENTITY_CONFLICT_CODE,
                    f"资源 {key} 对应多个下载地址，无法确认附件身份",
                ),
            )
    return unique, ()


def _download_worker_count(pending_count: int, raw_concurrency: str) -> int:
    if pending_count < 1:
        return 0
    try:
        configured = int(str(raw_concurrency or DEFAULT_DOWNLOAD_CONCURRENCY))
    except Exception:
        configured = DEFAULT_DOWNLOAD_CONCURRENCY
    return min(max(1, configured), MAX_DOWNLOAD_CONCURRENCY, pending_count)


def _manifest_path(dest_dir: Path) -> Path:
    return dest_dir / MANIFEST_NAME


def _load_manifest(dest_dir: Path) -> Dict[str, Any]:
    path = _manifest_path(dest_dir)
    if not path.exists():
        return {"version": 1, "resources": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "resources": {}}
    if not isinstance(payload, dict):
        return {"version": 1, "resources": {}}
    payload.setdefault("version", 1)
    if not isinstance(payload.get("resources"), dict):
        payload["resources"] = {}
    return payload


def _remove_legacy_manifest(dest_dir: Path) -> None:
    if not attachment_cache.is_enabled():
        return
    path = _manifest_path(dest_dir)
    if not path.exists():
        return
    try:
        path.unlink()
    except Exception:
        pass


def _stored_path(dest_dir: Path, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(dest_dir.resolve()))
    except Exception:
        return str(path)


def _resolve_stored_path(dest_dir: Path, raw_path: Any) -> Path:
    text = str(raw_path or "").strip()
    path = Path(text)
    return path if path.is_absolute() else dest_dir / path


def _attachment_payload_error(path: Path, name: str) -> str:
    suffix = Path(name or path.name).suffix.lower()
    if suffix not in {".json", ".txt", ".csv", ".tsv"}:
        try:
            with path.open("rb") as source:
                head = source.read(4097)
        except OSError:
            return "attachment_download_unreadable"
        if reason := attachment_source_reply_error(head):
            return reason
    if suffix == ".ofd":
        from apps.oa.materials.formats import ofd_invoice_fact

        try:
            ofd_invoice_fact(path)
        except (BadZipFile, OSError):
            return "ofd_invalid_container"
        except ValueError as error:
            return str(error) if str(error) in {
                "ofd_invalid_container", "ofd_text_not_found", "ofd_xml_count_exceeded", "ofd_xml_bytes_exceeded",
                "ofd_xml_member_unreadable",
            } else "ofd_invalid_container"
    return ""


def _manifest_entry_to_item(
    dest_dir: Path, resource: Dict[str, Any], entry: Dict[str, Any]
) -> Dict[str, Any] | None:
    path = _resolve_stored_path(dest_dir, entry.get("path"))
    name = resource_name(resource) or str(entry.get("name") or path.name)
    if not remote.valid_attachment_file(path) or _attachment_payload_error(path, name):
        return None
    extracted_files = []
    for child in (
        entry.get("extracted_files")
        if isinstance(entry.get("extracted_files"), list)
        else []
    ):
        if not isinstance(child, dict):
            continue
        child_path = _resolve_stored_path(dest_dir, child.get("path"))
        if not remote.valid_attachment_file(child_path) or _attachment_payload_error(
                child_path, str(child.get("name") or child_path.name)):
            return None
        next_child = dict(child)
        next_child["path"] = str(child_path)
        extracted_files.append(next_child)
    item = {
        "resource_id": str(resource.get("id") or entry.get("resource_id") or ""),
        "name": name,
        "path": str(path),
        "reused": True,
    }
    if entry.get("archive_status"):
        item["archive_status"] = entry.get("archive_status")
        item["archive_extracted_count"] = int(
            entry.get("archive_extracted_count") or len(extracted_files)
        )
        item["extracted_files"] = extracted_files
    return item


def _item_to_manifest_entry(dest_dir: Path, item: Dict[str, Any]) -> Dict[str, Any]:
    entry = {
        "resource_id": str(item.get("resource_id") or ""),
        "name": str(item.get("name") or ""),
        "path": _stored_path(dest_dir, Path(str(item.get("path") or ""))),
        "updated_at": int(time.time()),
    }
    if item.get("archive_status"):
        children = []
        for child in (
            item.get("extracted_files")
            if isinstance(item.get("extracted_files"), list)
            else []
        ):
            next_child = dict(child)
            next_child["path"] = _stored_path(
                dest_dir, Path(str(child.get("path") or ""))
            )
            children.append(next_child)
        entry["archive_status"] = item.get("archive_status")
        entry["archive_extracted_count"] = int(
            item.get("archive_extracted_count") or len(children)
        )
        entry["extracted_files"] = children
    return entry


def _cache_scope(
    dest_dir: Path, *, request_id: str = "", flow_key: str = ""
) -> Tuple[str, str]:
    resolved_request_id = str(request_id or dest_dir.name or "").strip()
    resolved_flow_key = str(flow_key or dest_dir.parent.name or "").strip()
    return resolved_request_id, resolved_flow_key


def _cached_attachment_entry(
    resource: Dict[str, Any],
    *,
    request_id: str,
    flow_key: str,
    legacy_resources: Dict[str, Any],
) -> Dict[str, Any] | None:
    key = resource_key(resource)
    cached_entry = attachment_cache.latest_attachment_file(request_id, flow_key, key)
    legacy_entry = (
        legacy_resources.get(key)
        if isinstance(legacy_resources.get(key), dict)
        else None
    )
    return cached_entry or legacy_entry


def _attachment_content_sha256(path: Path) -> str:
    try:
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except OSError:
        return ""


def _record_attachment_entry(
    dest_dir: Path,
    resource: Dict[str, Any],
    item: Dict[str, Any],
    *,
    request_id: str,
    flow_key: str,
    metadata: Dict[str, Any] | None = None,
) -> None:
    entry = _item_to_manifest_entry(dest_dir, item)
    if metadata is not None:
        entry.update(metadata)
    attachment_cache.record_attachment_file(
        request_id=request_id,
        flow_key=flow_key,
        resource_key=resource_key(resource),
        entry_json=entry,
    )


@dataclass(frozen=True, slots=True)
class DownloadSources:
    transfer: ResourceTransfer
    originals: OriginalSource | None


class ResourceTransfer(Protocol):
    def normalize_download_url(
        self, raw_url: str, *, allow_extra_hosts: bool = False
    ) -> str: ...

    def direct(
        self, resource: dict, *, dest_dir: Path, timeout_sec: int
    ) -> TransferOutcome: ...

    def browser(
        self, resource: dict, *, dest_dir: Path, timeout_sec: int
    ) -> TransferOutcome: ...


class OriginalSource(Protocol):
    def snapshot(self, request_id: str) -> OriginalContext: ...

    def verify(
        self, context: OriginalContext, resource: dict, *, timeout_sec: int
    ) -> bool: ...

    def read(
        self,
        context: OriginalContext,
        resource: dict,
        *,
        dest_dir: Path,
        timeout_sec: int,
    ) -> TransferOutcome: ...


@dataclass(frozen=True, slots=True)
class DownloadResult:
    items: tuple[dict, ...]
    errors: tuple[DownloadError, ...]
    disposition: Literal["complete", "partial", "blocked"]


@dataclass(frozen=True, slots=True)
class _Cached:
    item: dict


def build_download_sources(source_policy) -> DownloadSources:
    from apps.oa.approvals.collection.invoice_originals import (
        read_original_context,
        initialize_workflow_document,
    )
    from apps.oa.approvals.sources.originals import OriginalSources

    transfer = remote.DownloadTransfer(
        source_policy,
        initialize_context=partial(
            initialize_workflow_document, source_policy=source_policy
        ),
    )
    return DownloadSources(
        transfer,
        OriginalSources(
            source_policy,
            transfer,
            read_context=partial(read_original_context, source_policy=source_policy),
        ),
    )


def _stop_error() -> DownloadError:
    return DownloadError(
        runtime_control.STOP_CODE, "已请求停止财务预审，停止本单附件下载"
    )


def _original_failure(error: DownloadError, started: float, *, resource: dict | None = None,
                      stage: str = "invoice_original_download") -> DownloadError:
    diagnostics = error.diagnostics or ({"stage": stage, "reason": error.code},)
    identity = {"file_ref": str(resource["id"])} if resource is not None else {}
    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    session = {"session_failure": error.session_failure.value} if error.session_failure else {}
    return replace(error, diagnostics=tuple({
        "source": "invoice_original", "elapsed_ms": elapsed_ms, **item, **identity, **session,
    } for item in diagnostics))


def _original_session_verification_failure(
    error: rpa_session.RpaSessionError, started: float, *, resource: dict | None = None,
) -> DownloadError:
    failure = DownloadError(error.code, "发票原件会话核验失败", session_failure=error.session_failure)
    return _original_failure(failure, started, resource=resource, stage="invoice_original_verification")


class _DownloadBatch:
    def __init__(
        self,
        targets,
        *,
        sources,
        dest_dir,
        timeout_sec,
        request_id,
        flow_key,
        reuse_cache,
        volume_sources,
    ):
        self.targets = targets
        self.sources = sources
        self.dest_dir = dest_dir
        self.timeout_sec = timeout_sec
        self.request_id = request_id
        self.cache_request_id, self.cache_flow_key = _cache_scope(
            dest_dir, request_id=request_id, flow_key=flow_key
        )
        self.reuse_cache = reuse_cache
        self.volume_sources = volume_sources
        self.legacy_resources = _load_manifest(dest_dir).setdefault("resources", {})
        self.original_context = None
        self.outcomes = [Unavailable() for _ in targets]
        self.errors = {}
        self.cache_entries = []

    def run(self) -> DownloadResult:
        if runtime_control.stop_requested():
            return DownloadResult((), (_stop_error(),), "blocked")
        if any(resource.get("_invoice_original") for resource in self.targets):
            errors = self._check_originals()
            if errors:
                return DownloadResult((), errors, "blocked")
        self._obtain()
        self._materialize()
        self._expand_archives()
        errors = [self.errors[key] for resource in self.targets if (key := resource_key(resource)) in self.errors]
        errors.sort(key=lambda error: error.code not in _FATAL_DOWNLOAD_ERROR_CODES)
        if self.original_context is not None:
            terminal_errors = self._check_terminal_sources()
            if terminal_errors:
                return DownloadResult((), terminal_errors + tuple(errors), "blocked")
        self._publish_cache()
        _remove_legacy_manifest(self.dest_dir)
        return DownloadResult(
            tuple(item for _, item in self.cache_entries),
            tuple(errors),
            "partial" if errors else "complete",
        )

    def _check_originals(self) -> tuple[DownloadError, ...]:
        started = time.monotonic()
        try:
            self.original_context = self.sources.originals.snapshot(self.request_id)
        except rpa_session.RpaSessionError as error:
            return (_original_session_verification_failure(error, started),)
        except Exception:
            return (_original_failure(
                DownloadError("resource_ownership_untrusted", "发票原件归属核验失败"),
                started, stage="invoice_original_verification"),)
        return self._verify_originals(
            self.original_context, (resource for resource in self.targets if resource.get("_invoice_original")))

    def _verify_originals(self, context, resources) -> tuple[DownloadError, ...]:
        for resource in resources:
            started = time.monotonic()
            try:
                valid = self.sources.originals.verify(context, resource, timeout_sec=self.timeout_sec)
            except rpa_session.RpaSessionError as error:
                return (_original_session_verification_failure(error, started, resource=resource),)
            except ValueError:
                valid = False
            if not valid:
                return (_original_failure(
                    DownloadError("resource_ownership_untrusted", "发票原件归属核验失败"),
                    started, resource=resource, stage="invoice_original_verification"),)
        return ()

    def _check_terminal_sources(self) -> tuple[DownloadError, ...]:
        if runtime_control.stop_requested():
            return (_stop_error(),)
        started = time.monotonic()
        try:
            current = self.sources.originals.snapshot(self.request_id)
            valid = bool(self.original_context.sources) and current.sources == self.original_context.sources
        except rpa_session.RpaSessionError as error:
            return (_original_session_verification_failure(error, started),)
        except Exception:
            valid = False
        if runtime_control.stop_requested():
            return (_stop_error(),)
        if valid:
            return self._verify_originals(
                current, (resource for resource in self.targets
                          if resource.get("_invoice_original", {}).get("oa_display_record_id")))
        return (_original_failure(
            DownloadError("resource_ownership_untrusted", "发票原件批量下载归属已变化"),
            started, stage="invoice_original_verification"),)

    def _cached(self, resource) -> dict | None:
        if not self.reuse_cache or rar_volumes.PART_NAME.fullmatch(resource_name(resource)):
            return None
        entry = _cached_attachment_entry(
            resource,
            request_id=self.cache_request_id,
            flow_key=self.cache_flow_key,
            legacy_resources=self.legacy_resources,
        )
        if entry and resource.get("_invoice_original"):
            path = _resolve_stored_path(self.dest_dir, entry.get("path"))
            if (
                entry.get("invoice_original_source") != resource["_invoice_original"]
                or not entry.get("content_sha256")
                or entry["content_sha256"] != _attachment_content_sha256(path)
            ):
                return None
        return (
            _manifest_entry_to_item(self.dest_dir, resource, entry) if entry else None
        )

    def _direct(self, resource) -> TransferOutcome:
        original = bool(resource.get("_invoice_original") and self.original_context is not None)
        started = time.monotonic()
        try:
            dest_dir = self._original_destination()
            if original:
                outcome = self.sources.originals.read(
                    self.original_context,
                    resource,
                    dest_dir=dest_dir,
                    timeout_sec=self.timeout_sec,
                )
            else:
                outcome = self.sources.transfer.direct(
                    resource, dest_dir=dest_dir, timeout_sec=self.timeout_sec
                )
        except Exception as error:
            outcome = Failed(DownloadError(
                "attachment_download_failed",
                f"{resource_name(resource) or 'attachment.bin'}: 附件下载失败: {type(error).__name__}",
            ))
        if original and isinstance(outcome, Failed):
            return Failed(_original_failure(outcome.error, started, resource=resource))
        return outcome

    def _original_destination(self) -> Path:
        return Path(mkdtemp(prefix='original-', dir=self.dest_dir))

    def _obtain(self):
        pending = []
        for index, resource in enumerate(self.targets):
            cached = self._cached(resource)
            if cached:
                self.outcomes[index] = _Cached(cached)
            else:
                pending.append((index, resource))
        raw_concurrency = str(
            os.environ.get("OA_ATTACHMENT_DOWNLOAD_CONCURRENCY") or ""
        ).strip()
        if not pending:
            return
        with ThreadPoolExecutor(
            max_workers=_download_worker_count(len(pending), raw_concurrency)
        ) as executor:
            futures = [
                (index, executor.submit(copy_context().run, self._direct, resource))
                for index, resource in pending
            ]
            for index, future in futures:
                self.outcomes[index] = future.result()

    def _volume_source(self, resource):
        if not rar_volumes.PART_NAME.fullmatch(resource_name(resource)):
            return None
        scope = self.volume_sources.get(str(resource.get('id') or ''))
        if scope is None:
            return None
        raw_url = str(resource.get('downloadUrl') or resource.get('download_url') or '')
        try:
            origin = urlsplit(self.sources.transfer.normalize_download_url(
                raw_url, allow_extra_hosts=bool(resource.get('allowExtraDownloadHost')),
            ))
            port = origin.port or 443
        except ValueError:
            return None
        if origin.scheme != 'https' or not origin.hostname or origin.username or origin.password:
            return None
        return (origin.scheme, origin.hostname, str(port), *scope)

    def _check_download(self, resource, outcome):
        if not isinstance(outcome, Downloaded):
            return outcome
        path = outcome.path
        if not remote.valid_attachment_file(path):
            code = remote._file_download_fail_code(path) or "attachment_download_failed"
            return Failed(DownloadError(code, f"{resource_name(resource) or path.name}: 下载文件无效"))
        if reason := _attachment_payload_error(path, resource_name(resource)):
            code = "attachment_content_incomplete" if reason.startswith("ofd_") else reason
            stage = "invoice_original_body_validation" if resource.get("_invoice_original") else "attachment_download"
            return Failed(DownloadError(code, "附件下载返回无效正文", (
                {"stage": stage, "file_ref": resource_key(resource), "reason": reason, "attempt": 1},)))
        return outcome

    def _browser(self, resource):
        return self.sources.transfer.browser(resource, dest_dir=self._original_destination(), timeout_sec=self.timeout_sec)

    def _download_failure(self, resource, error, *, attempt):
        diagnostics = error.diagnostics or ({"reason": error.code},)
        return tuple({"stage": "attachment_download", "file_ref": resource_key(resource),
                      **entry, "attempt": attempt} for entry in diagnostics)

    def _materialize_one(self, resource, outcome):
        started = time.monotonic()
        if isinstance(outcome, _Cached):
            item = outcome.item
            path = Path(item['path'])
        else:
            browser = isinstance(outcome, Unavailable)
            outcome = self._check_download(resource, self._browser(resource) if browser else outcome)
            previous = ()
            if isinstance(outcome, Failed) and outcome.error.code == ATTACHMENT_QUERY_FAILED_CODE:
                previous = self._download_failure(resource, outcome.error, attempt=1)
                if runtime_control.stop_requested():
                    return Failed(replace(_stop_error(), diagnostics=previous))
                outcome = self._check_download(resource, self._browser(resource) if browser else self._direct(resource))
                if isinstance(outcome, Unavailable):
                    outcome = Failed(DownloadError("attachment_download_failed", "原下载通道重读不可用"))
            if isinstance(outcome, Failed):
                failure = (self._download_failure(resource, outcome.error, attempt=2)
                           if previous else outcome.error.diagnostics)
                error = replace(outcome.error, diagnostics=previous + failure)
                if resource.get("_invoice_original"):
                    stage = "invoice_original_download" if browser else "invoice_original_body_validation"
                    error = _original_failure(error, started, resource=resource, stage=stage)
                return Failed(error)
            if not isinstance(outcome, Downloaded):
                return outcome
            path = outcome.path
            item = {
                "resource_id": str(resource.get("id") or resource_key(resource)),
                "name": resource_name(resource) or path.name,
                "path": str(path),
                "reused": False,
                **({"download_diagnostics": list(previous)} if previous else {}),
            }
        started = time.monotonic()
        if not valid_original_file(resource, path):
            return Failed(_original_failure(
                DownloadError('attachment_content_incomplete', 'attachment_content_incomplete'),
                started, resource=resource, stage="invoice_original_body_validation"))
        return item

    def _materialize(self):
        pending = zip(self.targets, self.outcomes)
        for resource, outcome in pending:
            item = self._materialize_one(resource, outcome)
            if isinstance(item, Failed):
                self.errors[resource_key(resource)] = item.error
                if item.error.code in _FATAL_DOWNLOAD_ERROR_CODES:
                    for target, later in pending:
                        if target.get("_invoice_original") and isinstance(later, Failed):
                            self.errors[resource_key(target)] = later.error
                    break
            elif isinstance(item, dict):
                self.cache_entries.append((resource, item))

    def _expand_archives(self):
        failures = archives.expand_attachment_archives([
            archives.ArchiveAttachment(resource, item, self.dest_dir, self._volume_source(resource))
            for resource, item in self.cache_entries
        ])
        failed_ids = {failure.resource_id for failure in failures}
        attachments = {item['resource_id']: (resource, item) for resource, item in self.cache_entries}
        for failure in failures:
            resource, item = attachments[failure.resource_id]
            code = 'attachment_download_failed' if item['reused'] else 'attachment_archive_failed'
            self.errors[resource_key(resource)] = DownloadError(code, failure.message, (failure.diagnostic(),))
        for resource, item in self.cache_entries:
            if item['resource_id'] in failed_ids:
                continue
            errors = tuple({"stage": "attachment_archive_child", "reason": reason,
                            "file_ref": resource_key(resource), "attachment_ref": str(child.get("resource_id") or "")}
                           for child in item.get("extracted_files", [])
                           if (reason := _attachment_payload_error(Path(child["path"]), str(child.get("name") or ""))))
            if errors:
                self.errors[resource_key(resource)] = DownloadError(
                    "attachment_content_incomplete", "压缩包子件正文无效", errors)
                failed_ids.add(item["resource_id"])
        self.cache_entries = [(resource, item) for resource, item in self.cache_entries
                              if item['resource_id'] not in failed_ids]

    def _publish_cache(self):
        for resource, item in self.cache_entries:
            if item.get('archive_volume_set'):
                continue
            metadata = {}
            if resource.get("_invoice_original"):
                digest = _attachment_content_sha256(Path(item["path"]))
                if not digest:
                    continue
                metadata = {
                    "invoice_original_source": dict(resource["_invoice_original"]),
                    "content_sha256": digest,
                }
            _record_attachment_entry(
                self.dest_dir,
                resource,
                item,
                request_id=self.cache_request_id,
                flow_key=self.cache_flow_key,
                metadata=metadata,
            )


def download_resources(
    resources: List[Dict[str, Any]],
    *,
    sources: DownloadSources,
    dest_dir: Path,
    timeout_sec: int,
    allow_browser_download: bool,
    request_id: str = "",
    flow_key: str = "",
    reuse_cache: bool = False,
    volume_sources: dict[str, tuple[str, ...]] | None = None,
) -> DownloadResult:
    targets, errors = _unique_attachment_resources(resources, transfer=sources.transfer)
    if errors:
        return DownloadResult((), errors, "blocked")
    targets = [
        dict(resource, _workflow_request_id=str(request_id).strip(),
             _tpm_zero_byte_exception=flow_key == "tpm_small_marketing_fee" and not resource.get("_invoice_original"))
        for resource in targets
    ]
    if not targets:
        return DownloadResult((), (), "complete")
    if not allow_browser_download and not remote.is_enabled(
        os.environ.get("OA_ALLOW_BROWSER_DOWNLOAD")
    ):
        return DownloadResult(
            (),
            (
                DownloadError(
                    "attachment_download_disabled",
                    "附件下载未授权，需传 --allow-browser-download",
                ),
            ),
            "blocked",
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    return _DownloadBatch(
        targets,
        sources=sources,
        dest_dir=dest_dir,
        timeout_sec=timeout_sec,
        request_id=str(request_id).strip(),
        flow_key=flow_key,
        reuse_cache=reuse_cache,
        volume_sources=volume_sources or {},
    ).run()
