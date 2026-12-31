from __future__ import annotations

import mimetypes
import json
from pathlib import Path
import re
from typing import Any, Sequence
import unicodedata
import urllib.parse

from apps.oa.materials import formats as attachment_extractors
from apps.oa.approvals.collection import downloads as attachments
from apps.oa.materials import resources
from apps.oa.approvals import forms as evidence_packet
from apps.oa.approvals import flows as flow
from apps.oa.approvals.sources import invoices as invoice_buyers
from apps.oa.approvals.sources import invoice_titles
from apps.oa.approvals.collection import invoice_originals
from apps.oa.approvals.sources import official_sql, originals
from apps.oa.approvals.sources.browser_session import SessionFailure
from apps.oa.runtime import control as runtime_control
from apps.oa.approvals.sources import travel as travel_orders
from apps.oa.approvals.sources import travel_invoices
from apps.oa.approvals.sources.travel_evidence import TravelEvidence


_FIELD_RESOURCE_RE = re.compile(r"^field_(detail_\d+)_(\d+)_\d+$")
_MAIN_FIELD_RESOURCE_RE = re.compile(r"^field_main_\d+_\d+$")
_OWNER_DETAIL_RE = re.compile(r"^detail\[\d+\]\.row\[\d+\]$")
_TRIP_FILE_RE = re.compile(r"/opera/(?:getFile|share/open)/(\d+)/", re.IGNORECASE)
_PACKAGING_FLOW = "packaging_layout_approval"
_PACKAGING_IMAGE_FIELD = "宣传附件（此处请上传卖点证明材料）"
_PACKAGING_REFERENCE_FIELD = "产品信息表"
_SPREADSHEET_SUFFIXES = {".csv", ".xls", ".xlsm", ".xlsx"}
_SAFE_COLLECTION_COUNT_KEYS = {
    "declared_attachment_count",
    "discovered_resource_count",
    "form_resource_count",
    "travel_resource_count",
    "trusted_source_sighting_count",
    "native_attachment_record_count",
    "empty_placeholder_count",
    "unique_source_resource_count",
    "invoice_original_resource_count",
}


class CollectionFailure(RuntimeError):

    def __init__(self, code: str, counts: object = None, diagnostics: object = None, *,
                 source_unavailable: bool = False) -> None:
        super().__init__(code)
        self.source_unavailable = source_unavailable
        self.counts = {
            key: value
            for key, value in (counts.items() if isinstance(counts, dict) else [])
            if key in _SAFE_COLLECTION_COUNT_KEYS
            and isinstance(value, int)
            and 0 <= value <= 100_000
        }
        self.diagnostics = []
        for item in diagnostics[:2000] if isinstance(diagnostics, list) else []:
            if not isinstance(item, dict):
                continue
            kept = {}
            for key, value in item.items():
                if key in {"stage", "reason", "browser", "exception_type", "result_type", "cause_type"}:
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value):
                        kept[key] = value
                elif key == "query_name" and value in official_sql.TRAVEL_QUERIES:
                    kept[key] = value
                elif key == "source" and value in ("invoice_cloud", "invoice_original"):
                    kept[key] = value
                elif key == "read_status" and value in ("read", "failed"):
                    kept[key] = value
                elif key == "request_id":
                    if isinstance(value, str) and re.fullmatch(r"r[0-9]{1,12}", value):
                        kept[key] = value
                elif key in {"http_status", "api_code"}:
                    if isinstance(value, int) and not isinstance(value, bool):
                        kept[key] = value
                elif key == 'attempt' and type(value) is int and 1 <= value <= 3:
                    kept[key] = value
                elif key == 'source_check' and type(value) is int and value in {1, 2}:
                    kept[key] = value
                elif key == 'elapsed_ms' and type(value) is int and 0 <= value <= 900_000:
                    kept[key] = value
                elif key == 'response_shape' and isinstance(value, str) and value in invoice_titles.RESPONSE_SHAPES:
                    kept[key] = value
                elif key == 'invoice_body_shape' and isinstance(value, str) and value in originals.CLOUD_BODY_SHAPES:
                    kept[key] = value
                elif key == 'session_failure' and isinstance(value, str) and value in tuple(SessionFailure):
                    kept[key] = value
                elif key in {'response_bytes_read', 'widget_url_count', 'session_count'}:
                    if type(value) is int and 0 <= value <= invoice_titles.MAX_RESPONSE_BYTES + 1:
                        kept[key] = value
                elif key in {"api_success", "identity_present", "identity_matches"} and isinstance(value, bool):
                    kept[key] = value
                elif key in {"attachment_ref", "owner_ref", "file_ref"}:
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
                        kept[key] = value
                elif key == "source_path":
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\[\]]{1,256}", value):
                        kept[key] = value
            if kept:
                self.diagnostics.append(kept)


def _field_rows(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "path": str(item.get("path") or ""),
            "name": str(item.get("name") or ""),
            "code": str(item.get("field_name") or ""),
            "value": str(item.get("value") or ""),
            "value_source": item["value_source"],
            "read_status": item["read_status"],
            **({"raw_value": item["raw_value"], "attachment_html": item["attachment_html"]}
               if "附件" in item["name"] or item["field_name"] in {"glfp", "fpfj"}
               or item["name"] == "发票号码" else {}),
        }
        for item in evidence_packet.extract_fields(workflow)
    ]


def _declared_attachment_count(workflow: dict[str, Any]) -> int | None:
    for item in evidence_packet.extract_fields(workflow):
        if str(item.get("name") or "").strip() != "附件数量":
            continue
        match = re.search(r"\d+", str(item.get("value") or ""))
        return int(match.group()) if match is not None else None
    return None


def _authority_facts(
    *,
    oa_api: object,
    config: dict[str, Any],
    workflow: dict[str, Any],
    invoice_evidence: dict | None = None,
    invoice_exempt_details: frozenset[str] = frozenset(),
) -> list[dict[str, str]]:
    facts = []
    for item in (
        official_sql.travel_extra_fields(workflow)
        if str(config.get("flow_key") or "") == "travel_expense"
        else []
    ):
        if (
            not isinstance(item, dict)
            or not str(item.get("name") or "").strip()
            or not str(item.get("value") or "").strip()
        ):
            continue
        fact = {
            "source": "official_sql",
            "name": str(item.get("name") or ""),
            "value": str(item.get("value") or ""),
            "subject_ref": str(item.get("subject_ref") or item.get("name") or ""),
        }
        if str(item.get("observed_at") or "").strip():
            fact["observed_at"] = str(item["observed_at"])
        facts.append(fact)
    if str(config.get("flow_key") or "") in {_PACKAGING_FLOW, "dealer_closure", *flow.DEALER_FINANCE_KEYS}:
        return facts
    workflow_key = str(config.get("flow_key") or "")
    invoice_result = invoice_buyers.read_invoice_buyers(
        oa_api,
        workflow,
        linked_detail_only=(workflow_key == "tpm_small_marketing_fee"),
        include_evidence=invoice_evidence is not None,
        exempt_detail_paths=invoice_exempt_details,
    )
    if str(invoice_result.get("read_status") or "") == "failed":
        raise CollectionFailure(
            str(invoice_result.get("fail_code") or "invoice_buyer_read_failed"),
            diagnostics=invoice_result.get('diagnostics'),
        )
    if invoice_evidence is not None:
        invoice_evidence.update(invoice_result.get("invoice_evidence") or {
            "schema_version": 1, "source": "invoice_cloud",
            "read_status": "not_applicable" if invoice_result.get("read_status") == "not_applicable" else "not_recorded",
            "invoices": [],
        })
    facts.extend(
        {
            "source": "invoice_cloud",
            "name": "发票购买方",
            "value": str(item.get("buyer") or ""),
            "subject_ref": _invoice_subject_ref(item),
        }
        for item in invoice_result.get("invoices", [])
        if isinstance(item, dict)
        and _invoice_subject_ref(item)
        and str(item.get("buyer") or "").strip()
    )
    if workflow_key in {
        "travel_expense", "business_entertainment", "business_support_fee",
        "small_marketing_fee", "tpm_small_marketing_fee", "general_expense",
    }:
        facts.extend(
            {
                "source": "invoice_cloud",
                "name": "发票销售方",
                "value": str(item.get("seller") or ""),
                "subject_ref": _invoice_subject_ref(item),
            }
            for item in invoice_result.get("invoices", [])
            if isinstance(item, dict)
            and _invoice_subject_ref(item)
            and str(item.get("seller") or "").strip()
        )
    for entry in invoice_result.get("invoice_evidence", {}).get("invoices", []):
        for field_name, fact_name in (
            ("invoice_type", "发票类型"),
            ("issue_date", "发票开票日期"),
            ("total", "发票价税合计"),
        ):
            field = entry["fields"][field_name]
            if field["read_status"] == "present":
                facts.append({
                    "source": "invoice_cloud", "name": fact_name,
                    "value": field["value"], "subject_ref": _invoice_subject_ref(entry),
                })
    return facts


def _invoice_subject_ref(invoice):
    if record_id := invoice.get('oa_display_record_id'):
        return f'发票云记录 {record_id}'
    return str(invoice.get('invoice_no') or '').strip()


def _trip_content_id(resource: dict[str, Any]) -> str:
    raw_url = str(
        resource.get("downloadUrl") or resource.get("download_url") or ""
    ).strip()
    match = _TRIP_FILE_RE.search(urllib.parse.urlparse(raw_url).path)
    return str(match.group(1)) if match is not None else ""


def _resource_descriptor(
    resource: dict[str, Any],
    *,
    request_id: str,
) -> dict[str, Any]:
    raw_id = str(
        resource.get("id") or resource.get("resourceId") or resource.get("fileId") or ""
    ).strip()
    if not raw_id:
        raise RuntimeError("resource_ownership_untrusted")
    trusted_owner_detail_id = str(
        resource.get("_trusted_owner_detail_id") or ""
    ).strip()
    if trusted_owner_detail_id and not _OWNER_DETAIL_RE.fullmatch(
        trusted_owner_detail_id
    ):
        raise RuntimeError("resource_ownership_untrusted")
    owner_detail_id = trusted_owner_detail_id or None
    resource_id = raw_id
    field_match = _FIELD_RESOURCE_RE.fullmatch(raw_id)
    trip_content_id = _trip_content_id(resource)
    if raw_id.startswith("field_"):
        if not trip_content_id:
            raise RuntimeError("resource_ownership_untrusted")
        if field_match is not None:
            field_owner_detail_id = (
                f"detail[{field_match.group(1).split('_')[1]}]"
                f".row[{field_match.group(2)}]"
            )
            if owner_detail_id and owner_detail_id != field_owner_detail_id:
                raise RuntimeError("resource_ownership_untrusted")
            owner_detail_id = field_owner_detail_id
        elif _MAIN_FIELD_RESOURCE_RE.fullmatch(raw_id) is None:
            raise RuntimeError("resource_ownership_untrusted")
        elif owner_detail_id:
            raise RuntimeError("resource_ownership_untrusted")
        resource_id = f"trip_file:{trip_content_id}"

    source = str(resource.get("source") or "").strip()
    source_system = source or ("travel_platform" if trip_content_id else "weaver_e9")
    references = evidence_packet.source_references(resource)
    source_field_path = str(resource.get("_trusted_source_field_path") or "")
    source_field_name = str(resource.get("_trusted_source_field_name") or "")
    if not source_field_path and len(references) == 1:
        reference = references[0]
        if reference["source_field_path"].startswith("workflowRequestLogs["):
            source_field_path = reference["source_field_path"]
            source_field_name = reference["source_field_name"]
    return {
        "resource_id": resource_id,
        "source_resource_id": raw_id,
        "raw_resource_id": raw_id,
        "request_id": request_id,
        "owner_detail_id": owner_detail_id,
        "source_field_path": source_field_path,
        "source_field_name": source_field_name,
        "source_references": references,
        "review_role": str(resource.get("_trusted_review_role") or ""),
        "source_system": source_system,
        "source_request_id": str(
            resource.get("source_request_id")
            or (request_id if source_system == "travel_platform" else "")
        ),
        "discovery_ref": str(resource.get("discovery_ref") or ""),
        "name": resources.resource_name(resource),
        "media_type": "",
        "local_readonly_path": "",
    }


def _normalized_attachment_name(resource: dict[str, Any]) -> str:
    return unicodedata.normalize(
        "NFKC",
        resources.resource_name(resource).strip(),
    ).casefold()


def _packaging_review_role(resource: dict[str, Any]) -> str:
    suffix = Path(resources.resource_name(resource).strip()).suffix.casefold()
    if suffix in _SPREADSHEET_SUFFIXES:
        return "excel_reference"
    if suffix in attachment_extractors.PREPARABLE_IMAGE_EXTS or suffix in {".pdf", ".pptx"}:
        return "packaging_image"
    return "supporting_attachment"


def _prepare_packaging_resources(
    attachment_resources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:

    normalized = []
    for resource in attachment_resources:
        item = dict(resource)
        item["_trusted_review_role"] = _packaging_review_role(item)
        normalized.append(item)

    top_by_name: dict[str, dict[str, Any]] = {}
    for item in normalized:
        if (
            str(item.get("_trusted_source_field_name") or "").strip()
            != _PACKAGING_IMAGE_FIELD
        ):
            continue
        top_by_name.setdefault(_normalized_attachment_name(item), item)

    kept: list[dict[str, Any]] = []
    deduplicated: list[dict[str, str]] = []
    for item in normalized:
        field_name = str(item.get("_trusted_source_field_name") or "").strip()
        top = top_by_name.get(_normalized_attachment_name(item))
        if field_name == _PACKAGING_IMAGE_FIELD:
            kept.append(item)
            continue
        if field_name == _PACKAGING_REFERENCE_FIELD and top is not None:
            deduplicated.append(
                {
                    "reason": "cross_field_duplicate_filename",
                    "name": resources.resource_name(item).strip(),
                    "kept_source_resource_id": str(
                        top.get("id")
                        or top.get("resourceId")
                        or top.get("fileId")
                        or ""
                    ),
                    "dropped_source_resource_id": str(
                        item.get("id")
                        or item.get("resourceId")
                        or item.get("fileId")
                        or ""
                    ),
                }
            )
            continue
        kept.append(item)
    def review_order(item: dict[str, Any]) -> int:
        role = str(item.get("_trusted_review_role") or "")
        field_name = str(item.get("_trusted_source_field_name") or "").strip()
        if role == "packaging_image" and field_name == _PACKAGING_IMAGE_FIELD:
            return 0
        if role == "packaging_image":
            return 1
        if role == "excel_reference":
            return 2
        return 3

    return sorted(kept, key=review_order), deduplicated


def _travel_resources(
    *, config, workflow, request_id, allow_browser_download,
    attachment_timeout_sec, travel_source,
) -> TravelEvidence:
    if str(config.get("flow_key") or "") != "travel_expense":
        return TravelEvidence.empty()
    result = travel_source.collect_evidence(
        config, workflow, request_id, allow_browser_download=allow_browser_download,
        timeout_sec=attachment_timeout_sec,
    )
    if result.errors:
        error = result.errors[0]
        raise CollectionFailure(error.code or "travel_attachment_failed", error.counts, list(error.diagnostics))
    result.require_request_binding(request_id)
    return result


def _merge_resources(
    form_resources: list[dict[str, Any]],
    discovered_resources: list[dict[str, Any]], *, origins,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    identities: dict[str, tuple[str, str, dict[str, Any]]] = {}

    def add(resource: dict[str, Any], *, weaker_discovery: bool) -> None:
        raw_id = str(
            resource.get("id")
            or resource.get("resourceId")
            or resource.get("fileId")
            or ""
        ).strip()
        trip_id = _trip_content_id(resource)
        key = f"trip_file:{trip_id}" if trip_id else raw_id
        if not key:
            merged.append(resource)
            return
        raw_url = str(
            resource.get("downloadUrl") or resource.get("download_url") or ""
        ).strip()
        try:
            url_identity = origins.download_url(
                raw_url,
                allow_extra=bool(resource.get("allowExtraDownloadHost")),
            )
        except ValueError:
            url_identity = raw_url
        content_identity = f"trip_file:{trip_id}" if trip_id else url_identity
        owner = str(resource.get("_trusted_owner_detail_id") or "").strip()
        previous = identities.get(key)
        if previous is None:
            item = dict(resource)
            identities[key] = (content_identity, owner, item)
            merged.append(item)
            return
        previous_content, previous_owner, item = previous
        if previous_content != content_identity:
            raise RuntimeError(attachments.ATTACHMENT_IDENTITY_CONFLICT_CODE)
        if previous_owner != owner:
            if weaker_discovery and trip_id and not owner:
                return
            raise RuntimeError("resource_ownership_untrusted")
        evidence_packet.merge_source_references(item, resource)

    for resource in form_resources:
        add(resource, weaker_discovery=False)
    for resource in discovered_resources:
        add(resource, weaker_discovery=True)
    return merged


def _bind_downloaded_item(
    item: dict[str, Any],
    descriptor: dict[str, Any],
) -> dict[str, Any]:
    bound = dict(item)
    bound["resource_id"] = descriptor["resource_id"]
    extracted = item.get("extracted_files")
    if isinstance(extracted, list):
        bound["extracted_files"] = [
            _bind_downloaded_child(child, descriptor["resource_id"])
            for child in extracted
            if isinstance(child, dict)
        ]
    return bound


def _bind_downloaded_child(
    item: dict[str, Any],
    parent_resource_id: str,
) -> dict[str, Any]:
    bound = dict(item)
    bound["parent_resource_id"] = parent_resource_id
    extracted = item.get("extracted_files")
    if isinstance(extracted, list):
        bound["extracted_files"] = [
            _bind_downloaded_child(child, parent_resource_id)
            for child in extracted
            if isinstance(child, dict)
        ]
    return bound


def collect_case(
    request_id: str,
    *,
    oa_api: object,
    source_policy,
    configs: Sequence[dict[str, Any]],
    allow_browser_download: bool,
    attachment_root: Path | None = None,
    prepared_root: Path | None = None,
    attachment_timeout_sec: int = 180,
    travel_read_exception: dict | None = None,
    attachment_read_exception: dict | None = None,
    invoice_title_reader=None,
    include_travel_order_invoices: bool = False,
) -> dict[str, Any]:
    read_session = None
    if source_policy.travel_read.enabled:
        from apps.oa.approvals.sources.travel_read_session import TravelReadSession
        read_session = TravelReadSession(source_policy, include_travel_order_invoices=include_travel_order_invoices)
    try:
        return _collect_case(request_id, oa_api=oa_api, source_policy=source_policy,
            configs=configs, allow_browser_download=allow_browser_download,
            attachment_root=attachment_root, prepared_root=prepared_root,
            attachment_timeout_sec=attachment_timeout_sec, read_session=read_session,
            travel_read_exception=travel_read_exception, attachment_read_exception=attachment_read_exception,
            invoice_title_reader=invoice_title_reader, include_travel_order_invoices=include_travel_order_invoices)
    finally:
        if read_session is not None:
            read_session.close()


def _collect_case(
    request_id: str,
    *,
    oa_api: object,
    source_policy,
    configs: Sequence[dict[str, Any]],
    allow_browser_download: bool,
    attachment_root: Path | None = None,
    prepared_root: Path | None = None,
    attachment_timeout_sec: int = 180,
    read_session=None,
    travel_read_exception: dict | None = None,
    attachment_read_exception: dict | None = None,
    invoice_title_reader=None,
    include_travel_order_invoices: bool = False,
) -> dict[str, Any]:
    from apps.oa.approvals import attachment_exception, travel_exception

    if travel_read_exception is not None:
        travel_exception.validate(travel_read_exception, request_id)
    download_sources = attachments.build_download_sources(source_policy)
    transfer = download_sources.transfer
    if read_session is not None:
        transfer.travel_session = read_session
    travel_source = travel_orders.TravelSource(source_policy, transfer=transfer, read_session=read_session,
                                              include_travel_order_invoices=include_travel_order_invoices)
    workflow, raw_resources = oa_api.request_context(str(request_id))
    input_file = None
    if attachment_root is not None:
        from apps.oa.runtime import files
        input_file = Path(attachment_root).parent / 'collection-input.json'
        files.write_bytes(input_file,
            json.dumps({'request_id': str(request_id), 'workflow': workflow, 'resources': raw_resources},
                       ensure_ascii=False, default=str).encode(),
            source={'request_id': str(request_id), 'kind': 'collection_input'})
    try:
        config = flow.select_config_for_workflow(
            str(request_id),
            workflow,
            list(configs),
        )
        flow.ensure_workflow_matches(str(request_id), workflow, config)
    except (RuntimeError, SystemExit) as error:
        raise RuntimeError("workflow_ambiguous") from error
    identity = flow.workflow_identity(workflow)
    if attachment_read_exception is not None:
        attachment_exception.validate(attachment_read_exception, request_id, config['flow_key'])
        if str(workflow.get('requestId')) != str(request_id):
            raise ValueError('attachment_read_exception_target_changed')
    closure_evidence = None
    finance_evidence = None
    if config.get("flow_key") == "dealer_closure":
        from apps.oa.approvals.sources import dealer_closure
        closure_evidence = dealer_closure.read(oa_api, workflow, raw_resources)
    if config.get("flow_key") in flow.DEALER_FINANCE_KEYS:
        from apps.oa.approvals.sources import dealer_finance
        finance_evidence = dealer_finance.collect(oa_api, workflow, raw_resources, origins=source_policy.attachments)
    invoice_evidence: dict = {}
    form_resources = evidence_packet.logical_attachment_resources(
        workflow,
        raw_resources, origins=source_policy.attachments,
    )
    read_exception = None
    try:
        travel_evidence = _travel_resources(
            config=config,
            workflow=workflow,
            request_id=str(request_id),
            allow_browser_download=allow_browser_download,
            attachment_timeout_sec=attachment_timeout_sec,
            travel_source=travel_source,
        )
    except CollectionFailure as error:
        if (not travel_read_exception or config.get("flow_key") != "travel_expense"
                or str(error) != "travel_attachment_discovery_failed"
                or not error.diagnostics
                or any(item.get("reason") not in travel_read_exception.get(
                    'allowed_reasons', travel_exception.EXPLICIT_REASONS) for item in error.diagnostics)):
            raise
        read_exception = {**travel_read_exception,
                          "error": str(error), "diagnostics": error.diagnostics,
                          "declared_attachment_count": _declared_attachment_count(workflow),
                          "unread_scope": "商旅页面及附件发现未完成；表单中已知附件仍按正常流程读取。"}
        travel_evidence = TravelEvidence.empty()
    authority_facts = _authority_facts(
        oa_api=oa_api,
        config=config,
        workflow=workflow,
        invoice_evidence=invoice_evidence,
        invoice_exempt_details=travel_evidence.invoice_exempt_details,
    )
    discovered_resources = list(travel_evidence.download_targets)
    travel_scan = travel_evidence.attachment_scan_record() or {}
    authority_facts.extend(travel_evidence.facts)
    original_resources = invoice_originals.resources(
        str(request_id), workflow, str(config.get("flow_key") or ""), invoice_evidence,
        base_url=source_policy.attachments.oa_origin,
    )
    page_resource_ids = {item['id'] for item in original_resources if item.get('source') == 'invoice_cloud'}
    if any(resources.resource_key(item) in page_resource_ids for item in form_resources + discovered_resources):
        raise RuntimeError(attachments.ATTACHMENT_IDENTITY_CONFLICT_CODE)
    logical_resources = _merge_resources(form_resources, discovered_resources + original_resources, origins=source_policy.attachments)
    original_sources = {item["id"]: item["_invoice_original"] for item in original_resources}
    logical_resources = [
        {**item, "_invoice_original": original_sources[str(item["id"])]}
        if str(item.get("id") or "") in original_sources else item
        for item in logical_resources
    ]
    skipped_attachment = None
    attachment_scope = None
    if attachment_read_exception is not None:
        if config['flow_key'] == 'small_marketing_fee':
            skipped_ids = attachment_read_exception['resource_ids']
            skipped = {'attachments': attachment_exception.select_signoff(form_resources, skipped_ids)}
        else:
            resource_id = attachment_read_exception['resource_id']
            skipped_ids = [resource_id]
            skipped_attachment = attachment_exception.select(workflow, raw_resources, form_resources, resource_id)
            skipped = {'attachment': skipped_attachment}
        if any(resource_id in original_sources for resource_id in skipped_ids):
            raise ValueError('attachment_read_exception_target_changed')
        attachment_scope = attachment_exception.freeze(
            {**attachment_read_exception, **skipped}, workflow, raw_resources,
            origins=source_policy.attachments, input_file=input_file)
        logical_resources = [item for item in logical_resources if resources.resource_key(item) not in skipped_ids]
        if config['flow_key'] == 'small_marketing_fee' and not logical_resources:
            unbound = [field['path'] for field in evidence_packet.extract_fields(workflow)
                       if (field['field_name'] in {'fj', 'fpfj', 'glfp'} or '附件' in field['name'])
                       and field['name'] != '附件数量'
                       and (field['raw_value'].strip() or not official_sql._attachment_placeholder_html(
                           field['attachment_html'], field_code=field['field_name']))]
            if unbound or (_declared_attachment_count(workflow) or 0) > len(skipped_ids):
                raise CollectionFailure('attachment_download_incomplete', diagnostics=[
                    {'stage': 'attachment_download', 'reason': 'declared_attachment_unbound', 'source_path': path}
                    for path in unbound])
    attachment_deduplication: list[dict[str, str]] = []
    if str(config.get("flow_key") or "") == _PACKAGING_FLOW:
        logical_resources, attachment_deduplication = _prepare_packaging_resources(
            logical_resources
        )
    if str(config.get("flow_key") or "") == "travel_expense":
        declared_attachment_count = _declared_attachment_count(workflow)
        source_resources = _merge_resources(form_resources, [item for item in discovered_resources if not item.get("_travel_order_invoice")], origins=source_policy.attachments)
        coverage = travel_evidence.coverage(
            source_file_ids={_trip_content_id(item) for item in source_resources},
            source_resource_count=len(source_resources), declared_count=declared_attachment_count,
            include_travel_order_invoices=include_travel_order_invoices,
        )
        if not coverage.complete and read_exception is None:
            raise CollectionFailure(
                "travel_attachment_resources_incomplete",
                {**coverage.counts,
                    "discovered_resource_count": len(logical_resources),
                    "form_resource_count": len(form_resources),
                    "travel_resource_count": len(discovered_resources),
                    "invoice_original_resource_count": len(original_resources),
                },
                list(coverage.diagnostics),
            )
    descriptors = [
        _resource_descriptor(item, request_id=str(request_id))
        for item in logical_resources
    ]
    travel_invoices.bind_resources(authority_facts, {
        "travel_platform:" + _trip_content_id(resource): descriptor["resource_id"]
        for resource, descriptor in zip(logical_resources, descriptors)
        if _trip_content_id(resource)
    })
    prepared_result = attachment_extractors.PreparedMaterial({"images": [], "structured_contents": [], "manifest": []})
    bound_downloads = []
    if logical_resources:
        attachment_dir = Path(
            attachment_root or runtime_control.RUNTIME_ROOT / "finance_preaudit_attachments"
        ).expanduser().resolve()
        download_targets = []
        for resource, descriptor in zip(logical_resources, descriptors):
            target = dict(resource)
            target["id"] = descriptor["raw_resource_id"]
            download_targets.append(target)
        with invoice_originals.preserve_collection_diagnostics(invoice_evidence, "attachment_download"):
            download_result = attachments.download_resources(
                download_targets, sources=download_sources,
                dest_dir=attachment_dir
                / str(config.get("flow_key") or "unknown")
                / str(request_id),
                timeout_sec=attachment_timeout_sec,
                allow_browser_download=allow_browser_download,
                request_id=str(request_id),
                flow_key=str(config.get("flow_key") or ""),
                volume_sources={descriptor["raw_resource_id"]: (
                    descriptor["source_system"], descriptor["source_request_id"] or str(request_id),
                    descriptor["owner_detail_id"] or "", descriptor["source_field_path"],
                ) for descriptor in descriptors},
            )
        downloaded, download_errors = download_result.items, download_result.errors
        if (attachment_scope is None and config["flow_key"] == "tpm_small_marketing_fee"
                and len(download_errors) == 1 and len(downloaded) + 1 == len(download_targets)):
            empty_download = next((diagnostic for diagnostic in download_errors[0].diagnostics
                                   if diagnostic.get("reason") == "downloaded_zero_bytes"), None)
            if empty_download and empty_download["file_ref"] not in original_sources:
                attachment_scope = attachment_exception.select_zero_byte(
                    workflow, raw_resources, form_resources, request_id=str(request_id), diagnostic=empty_download)
                if attachment_scope:
                    skipped_attachment = attachment_scope["attachment"]
                    attachment_scope = attachment_exception.freeze(
                        attachment_scope, workflow, raw_resources, origins=source_policy.attachments, input_file=input_file)
                    download_errors = ()
                    descriptors = [item for item in descriptors if item["raw_resource_id"] != empty_download["file_ref"]]
        if download_errors or len(downloaded) != len(descriptors):
            code = (
                download_errors[0].code
                if download_errors
                else "attachment_download_incomplete"
            )
            failures = [
                diagnostic for error in download_errors
                for diagnostic in (error.diagnostics or ({"stage": "attachment_download", "reason": error.code},))
            ] or [{"stage": "attachment_download", "reason": code}]
            raise CollectionFailure(code, diagnostics=invoice_originals.collection_diagnostics(
                invoice_evidence, failures))
        descriptors_by_raw_id = {
            str(item["raw_resource_id"]): item for item in descriptors
        }
        for item in downloaded:
            descriptor = descriptors_by_raw_id.get(str(item.get("resource_id") or ""))
            if descriptor is None:
                raise RuntimeError("resource_ownership_untrusted")
            path = Path(str(item.get("path") or "")).expanduser().resolve()
            descriptor["local_readonly_path"] = str(path)
            descriptor["media_type"] = mimetypes.guess_type(path.name)[0] or (
                "application/octet-stream"
            )
            if diagnostics := item.get("download_diagnostics"):
                descriptor["download_diagnostics"] = diagnostics
            normalized_item = dict(item)
            if volume_set := item.get("archive_volume_set"):
                descriptor["archive_volume_set"] = {
                    **volume_set,
                    "volume_resource_ids": [descriptors_by_raw_id[raw_id]["resource_id"]
                                            for raw_id in volume_set["volume_resource_ids"]],
                }
                normalized_item["archive_volume_set"] = descriptor["archive_volume_set"]
            normalized_item["path"] = str(path)
            bound_item = _bind_downloaded_item(normalized_item, descriptor)
            if (
                config.get("flow_key") == _PACKAGING_FLOW
                and descriptor["review_role"] == "packaging_image"
                and path.suffix.casefold() in {".pdf", ".pptx"}
            ):
                bound_item["parent_resource_id"] = descriptor["resource_id"]
            bound_downloads.append(bound_item)
    if finance_evidence is not None and config['flow_key'] == 'dealer_balance_adjustment':
        source_root = Path(attachment_root or runtime_control.RUNTIME_ROOT / "finance_preaudit_attachments")
        for signed in dealer_finance.signed_adjustment_files(finance_evidence, source_root / str(request_id) / 'dms'):
            descriptor = _resource_descriptor(signed, request_id=str(request_id))
            if any(item['resource_id'] == descriptor['resource_id'] for item in descriptors):
                raise ValueError('dealer_finance_dms_attachment_duplicate')
            descriptor.update(local_readonly_path=signed['path'], media_type='application/pdf')
            descriptors.append(descriptor)
            bound_downloads.append(_bind_downloaded_item({
                'path': signed['path'], 'name': signed['name'],
            }, descriptor))
    if bound_downloads:
        with invoice_originals.preserve_collection_diagnostics(invoice_evidence, "preparation"):
            prepared_result = attachment_extractors.prepare_materials(
                bound_downloads,
                compact_pdf=config.get("flow_key") == "general_expense",
                compact_spreadsheet=config.get("flow_key") == "tpm_small_marketing_fee",
                out_dir=Path(
                    prepared_root or runtime_control.RUNTIME_ROOT / "finance_preaudit_prepared"
                ).expanduser().resolve()
                / str(request_id),
            )
    prepared = prepared_result.to_record()
    with invoice_originals.preserve_collection_diagnostics(invoice_evidence, "invoice_original_coverage"):
        invoice_originals.bind_prepared_bodies(invoice_evidence, descriptors, prepared_result)
    warnings = [
        {
            "code": "invoice_document_reference_unresolved",
            "source_field_path": field["path"],
            "message": "发票文档已关联，尚未解析可信文件对应关系、未读取正文；关联发票权威资料见已采集事实，正文未覆盖事项才保留读取缺口。",
        }
        for field in evidence_packet.extract_fields(workflow)
        if str(config.get("flow_key") or "") != _PACKAGING_FLOW
        and field["field_name"] == "fpfj"
        and field["path"].rsplit(".field[", 1)[0] not in travel_evidence.invoice_exempt_details
        and re.search(r"\btoDocument\s*\(", field["attachment_html"])
        and not invoice_originals.field_body_read(field, invoice_evidence)
        and not any(
            item["source_field_path"] == field["path"] for item in descriptors
        )
    ]

    declared_fields = _field_rows(workflow)
    if config['flow_key'] == 'travel_expense':
        travel_invoices.bind_fuel_invoice_period(declared_fields, invoice_evidence.get('invoices', []))
    warnings.extend({
        "code": "video_attachment_skipped",
        "resource_id": source.get("parent_resource_id") or source["resource_id"],
        "source_resource_id": source["resource_id"],
        "message": "视频附件已跳过，画面及音频未读取；不得据此确认视频中的事实，需要视频证明的事项保留具体缺口并交人工核对。",
    } for source in attachment_extractors.skipped_video_sources(prepared["manifest"]))
    if read_exception is not None:
        warnings.append({"code": "travel_read_user_exception",
                         "message": "本单按用户明确授权受限审核，商旅页面及未取得附件仍未读取，不代表核验通过。"})
    if skipped_attachment is not None:
        zero_byte = skipped_attachment['read_status'] == 'skipped_zero_byte'
        warnings.append({'code': 'attachment_skipped_zero_byte' if zero_byte else 'attachment_skipped_by_user',
                         'resource_id': skipped_attachment['resource_id'],
                         'source_field_path': skipped_attachment['source_field_path'],
                         'message': 'OA 文件记录与下载均为零字节，附件未读，须在预审意见中列明。'
                                    if zero_byte else '附件按本次用户授权跳过，内容未核实，须在预审意见中列明。'})
    warnings.extend({'code': 'signoff_attachment_unavailable_on_oa_page', 'resource_id': item['resource_id'],
                     'source_references': item['source_references'],
                     'message': 'OA 原页面无法打开此签核附件，请核对是否影响审批条件。'}
                    for item in (attachment_scope or {}).get('attachments', []))
    empty_fields = {}
    if (config.get("flow_key") in {"general_expense", "small_marketing_fee", "tpm_small_marketing_fee"} and not logical_resources
            and attachment_scope is None
            and not authority_facts and not invoice_evidence.get("invoices")):
        empty_fields = official_sql.confirmed_empty_attachment_fields(
            workflow, request_id=str(request_id), workflow_key=str(config["flow_key"]))
        for field in declared_fields:
            if field["path"] in empty_fields:
                field["read_status"] = "empty"
                field["empty_source"] = empty_fields[field["path"]]

    empty_evidence_refs = []
    travel_empty_placeholders = (
        travel_scan.get("status") == "empty"
        and all(
            field["raw_value"].strip() in {"", "[该字段暂不支持]", "[该字段仅支持显示]"}
            and official_sql._attachment_placeholder_html(
                field["attachment_html"], field_code=field["field_name"])
            and field["read_status"] in {"empty", "unresolved"}
            for field in evidence_packet.extract_fields(workflow)
            if (("附件" in field["name"] and field["name"] != "附件数量")
                or field["field_name"] in {"glfp", "fpfj"}
                or field["name"] == "发票号码")
            and not ((field["field_name"] in {"glfp", "fpfj"} or field["name"] == "发票号码")
                     and field["path"].rsplit(".field[", 1)[0] in travel_evidence.invoice_exempt_details)
        )
    )
    if (config.get('flow_key') != 'dealer_closure'
            and not logical_resources and not warnings and not invoice_evidence.get("invoices")
            and (_declared_attachment_count(workflow) in {None, 0}
                 or (travel_evidence.manual_attachment_scope_verified and not include_travel_order_invoices))
            and (travel_empty_placeholders if config.get("flow_key") == "travel_expense"
                 else all(field["read_status"] == "empty" for field in declared_fields
                    if ("附件" in field["name"] and field["name"] != "附件数量")
                    or field["code"] in {"glfp", "fpfj"}))):
        empty_evidence_refs = [f"material:declared_fields[{index}].empty_source"
                               for index, field in enumerate(declared_fields) if field["path"] in empty_fields]
        if not empty_evidence_refs and config.get("flow_key") != "small_marketing_fee":
            empty_evidence_refs = [f"material:declared_fields[{index}]"
                                   for index, field in enumerate(declared_fields)
                                   if field["name"] == "附件数量" and field["value"].strip() == "0"]
        if travel_empty_placeholders:
            empty_evidence_refs.append("material:attachment_scan")

    public_resources = [
        {key: value for key, value in descriptor.items() if key != "raw_resource_id"}
        for descriptor in descriptors
    ]

    closure_attachment_fields = [field for field in declared_fields if field['code'] in {'fjsc1', 'fjsc2', 'tksqs'}]
    if (closure_evidence is not None and not logical_resources
            and closure_evidence['resource_inventory']['resource_count'] == 0
            and {field['code'] for field in closure_attachment_fields} == {'fjsc1', 'fjsc2', 'tksqs'}
            and all(field['read_status'] == 'empty' for field in closure_attachment_fields)):
        empty_evidence_refs = ['material:dealer_closure_evidence.resource_inventory']
    if finance_evidence is not None and not descriptors:
        inventory = finance_evidence['resource_inventory']
        fixed_groups = finance_evidence['items'] and all(
            item.get('fixed_group') is True for item in finance_evidence['items'])
        exempt_references = fixed_groups and all(
            str(row.get('type')) == '2'
            and str(row.get('name') or '').strip() in {'对账单', '调账申请书', '经销商调账申请书'}
            and not (row.get('downloadUrl') or row.get('download_url'))
            for row in raw_resources)
        if not raw_resources or exempt_references:
            empty_evidence_refs = ['material:dealer_finance_evidence.resource_inventory']
            if raw_resources:
                inventory['fixed_group_document_references'] = [
                    {key: row[key] for key in ('id', 'name', 'type') if key in row} for row in raw_resources
                ]

    invoice_title_reference = None
    title_exempt = (travel_evidence.all_expenses_invoice_exempt
                    and not any(item["code"] == "invoice_document_reference_unresolved" for item in warnings)
                    and not invoice_evidence.get("invoices"))
    if config.get('flow_key') in invoice_titles.WORKFLOWS and not title_exempt:
        try:
            invoice_title_reference = (invoice_title_reader or invoice_titles.snapshot)()
        except invoice_titles.InvoiceTitleReadError as error:
            raise CollectionFailure(invoice_titles.READ_FAILED, diagnostics=error.diagnostics,
                                    source_unavailable=isinstance(error, invoice_titles.InvoiceTitleSourceUnavailable)) from None

    return {
        **({"travel_read_exception": read_exception} if read_exception is not None else {}),
        **({'attachment_read_exception': attachment_scope} if attachment_scope is not None else {}),
        "schema_version": 1,
        "kind": "preaudit_material",
        **({"current_node_id": str(workflow["currentNodeId"])} if workflow.get("currentNodeId") else {}),
        "request_id": str(request_id),
        "workflow_key": str(config.get("flow_key") or ""),
        "workflow_name": identity["workflow_name"],
        "declared_fields": declared_fields,
        "resources": public_resources,
        "attachment_deduplication": attachment_deduplication,
        "prepared": prepared,
        "authority_facts": authority_facts,
        **({'invoice_title_reference': invoice_title_reference} if invoice_title_reference is not None else {}),
        **({"dealer_closure_evidence": closure_evidence} if closure_evidence is not None else {}),
        **({"dealer_finance_evidence": finance_evidence} if finance_evidence is not None else {}),
        **({"attachment_scan": travel_scan} if travel_scan else {}),
        **({"invoice_evidence": invoice_evidence} if invoice_evidence else {}),
        "warnings": warnings,
        **({"attachment_presence": {
            "status": "confirmed_empty",
            "evidence_refs": empty_evidence_refs,
        }} if empty_evidence_refs else {}),
    }
