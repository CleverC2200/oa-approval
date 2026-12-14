from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import html
import json
import re
import time
from typing import Any, Dict, List
import urllib.request
from urllib.error import HTTPError, URLError

from apps.oa.approvals import forms as evidence_packet
from apps.oa.approvals.sources import http as safe_http
from apps.oa.approvals.sources.oa import OaApi


TOKEN_PATH = "/api/fna/fnaEmbileMicroReport/getInvoiceCloudToken"
MAPPING_PATH = "/api/fna/invoiceLedger/getFidOrEcid"
MAX_WORKERS = 4
DETAIL_URL = "https://api.mypiaojia.com/invoiceApi/invoice/get"
DETAIL_TIMEOUT_SEC = 15
OFFICIAL_PAGE_PDF = "official_page_pdf"


class InvoiceCloudClient:
    def get_invoice(self, *, token: str, data_id: str, fid: str) -> Dict[str, Any]:
        body = {
            "id": fid,
            "dataId": data_id,
            "userFlag": 0,
            "req_base": {"trace": str(int(time.time() * 1000)), "dev": 0},
        }
        request = urllib.request.Request(
            DETAIL_URL,
            data=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
            headers={
                "content-type": "application/json;charset=UTF-8",
                "token": token,
                "i18n": "zh-CN",
                "referer": "https://inc.mypiaojia.com/",
            },
            method="POST",
        )
        with safe_http.urlopen(request, timeout=DETAIL_TIMEOUT_SEC) as response:
            payload = json.loads(response.read().decode("utf-8", errors="ignore"))
        action = payload.get("actionMsg") if isinstance(payload, dict) else {}
        if not isinstance(action, dict) or str(action.get("code")) != "0":
            raise RuntimeError("invoice_detail_failed")
        return payload


def _display_text(value: Any) -> str:
    return html.unescape(str(value or "")).strip()


def _invoice_refs(
    fields: List[Dict[str, Any]],
    *,
    linked_detail_only: bool = False,
    exempt_detail_paths: frozenset[str] = frozenset(),
) -> tuple[List[Dict[str, Any]], List[str], bool]:
    refs: List[Dict[str, Any]] = []
    invalid_invoice_numbers: List[str] = []
    has_misaligned_refs = False
    seen: dict[str, dict] = {}
    def exempt(field):
        return field["path"].rsplit(".field[", 1)[0] in exempt_detail_paths

    for field in sorted(fields, key=exempt) if exempt_detail_paths else fields:
        optional = bool(exempt_detail_paths) and exempt(field)
        name = str(field.get("name") or "").strip()
        linked = (name == "关联发票"
                  and str(field.get("field_name") or "").strip() == "glfp"
                  and re.fullmatch(r"detail_\d+", str(field.get("table") or "")) is not None)
        if linked_detail_only and (not linked or field["table"] != "detail_0"):
            continue
        if not linked_detail_only and name != "发票号码" and not linked:
            continue
        raw_value = str(field.get("raw_value") or "").strip()
        if name == "关联发票" and any(
            value and not re.fullmatch(r"[0-9]+(?:\s*[,，;；]\s*[0-9]+)*", value)
            for value in (raw_value, str(field.get("value") or "").strip())
        ):
            has_misaligned_refs |= not optional
            continue
        data_ids = re.findall(r"\d+", raw_value)
        invoice_numbers = re.findall(r"\d+", str(field.get("value") or ""))
        if (data_ids or invoice_numbers) and len(data_ids) != len(invoice_numbers):
            if not optional:
                has_misaligned_refs = True
                invalid_invoice_numbers.extend(invoice_numbers)
            continue
        group = (tuple(data_ids), tuple(invoice_numbers))
        for data_id in data_ids:
            path = str(field.get("path") or "")
            if optional:
                if data_id in seen and path:
                    seen[data_id].setdefault("_optional_refs", []).append((path, linked, group))
                continue
            if data_id in seen:
                if path and path not in seen[data_id]["source_field_paths"]:
                    seen[data_id]["source_field_paths"].append(path)
                if linked and path and path not in seen[data_id]["_linked_field_paths"]:
                    seen[data_id]["_linked_field_paths"].append(path)
                if group not in seen[data_id]["_number_groups"]:
                    seen[data_id]["_number_groups"].append(group)
                continue
            ref = {"data_id": data_id, "_number_groups": [group],
                   "source_field_paths": [path], "_linked_field_paths": [path] if linked and path else []}
            seen[data_id] = ref
            refs.append(ref)
    return refs, invalid_invoice_numbers, has_misaligned_refs


def _oa_response(oa_api, path, params=None):
    response = oa_api.get(path, params, retry=False)
    status = response.get('http_status')
    if isinstance(status, int) and status >= 400:
        raise HTTPError(path, status, '', None, None)
    return response


def _invoice_token(oa_api):
    response = _oa_response(oa_api, TOKEN_PATH)
    token = str(response.get('token') or '')
    if str(response.get('status') or '') != '1' or not token:
        raise RuntimeError('invoice_cloud_token_failed')
    return token


def _map_invoice_id(oa_api: OaApi, data_id: str) -> str:
    response = _oa_response(oa_api,
        MAPPING_PATH,
        {
            "method": "cloudId",
            "ids": data_id,
            "__random__": str(int(time.time() * 1000)),
        },
    )
    if (
        str(response.get("status") or "") != "1"
        or not str(response.get("targetIds") or "").strip()
    ):
        raise RuntimeError("invoice_id_mapping_failed")
    return str(response["targetIds"])


def _failed_result(refs: List[Dict[str, Any]], diagnostics=()) -> Dict[str, Any]:
    invoice_numbers = list(dict.fromkeys(
        number
        for ref in refs
        for number in (
            [ref["invoice_no"]] if "invoice_no" in ref else
            [number for _, numbers in ref["_number_groups"] for number in numbers]
        )
    ))
    return {
        "read_status": "failed",
        "invoices": [
            {"invoice_no": invoice_no, "buyer": ""} for invoice_no in invoice_numbers
        ],
        "fail_code": "invoice_buyer_read_failed",
        **({'diagnostics': list(diagnostics)} if diagnostics else {}),
    }


def _bind_invoice_numbers(refs: List[dict], fids: List[str], details: List[dict]) -> List[dict]:
    numbers_by_id = {}
    record_display_ids = set()
    for ref, fid, detail in zip(refs, fids, details):
        data = detail.get("data") if isinstance(detail, dict) else None
        if not isinstance(data, dict):
            raise ValueError("invoice_record_unreadable")
        grouped = any(len(set(ids)) > 1 for ids, _ in ref["_number_groups"])
        raw_id = data.get("id")
        if raw_id is not None and type(raw_id) not in (str, int):
            raise ValueError("invoice_record_identity_invalid")
        record_id = _display_text(raw_id) if type(raw_id) in (str, int) else ""
        if (grouped and not record_id) or (record_id and record_id != fid):
            raise ValueError("invoice_record_identity_mismatch")
        raw_number = data.get("number")
        if raw_number is not None and type(raw_number) not in (str, int):
            raise ValueError("invoice_number_invalid")
        number = _display_text(raw_number) if type(raw_number) in (str, int) else ""
        if not number:
            declared = {number for _, values in ref["_number_groups"] for number in values}
            if grouped or len(declared) != 1:
                raise ValueError("invoice_number_missing")
            number = declared.pop()
            if raw_number == '' and _positive_id(raw_id) == fid == number:
                record_display_ids.add(ref['data_id'])
        numbers_by_id[ref["data_id"]] = number
    groups = {group for ref in refs for group in ref["_number_groups"]}
    for ids, numbers in groups:
        if Counter(numbers_by_id[data_id] for data_id in ids) != Counter(numbers):
            raise ValueError("invoice_number_group_mismatch")
    for ref in refs:
        for path, linked, (ids, numbers) in ref.get("_optional_refs", ()):
            if Counter(numbers_by_id.get(data_id) for data_id in ids) == Counter(numbers):
                if path not in ref["source_field_paths"]:
                    ref["source_field_paths"].append(path)
                if linked and path not in ref["_linked_field_paths"]:
                    ref["_linked_field_paths"].append(path)
    return [
        {"data_id": ref["data_id"], "source_field_paths": ref["source_field_paths"],
         "_linked_field_paths": ref["_linked_field_paths"],
         **({"invoice_no": "", "oa_display_record_id": numbers_by_id[ref["data_id"]]}
            if ref["data_id"] in record_display_ids else {"invoice_no": numbers_by_id[ref["data_id"]]})}
        for ref in refs
    ]


def _invoice_consumption(ext: object) -> dict:
    if ext in (None, ""):
        ext = {}
    elif isinstance(ext, str):
        try:
            ext = json.loads(ext)
        except (ValueError, RecursionError):
            ext = None
    if not isinstance(ext, dict):
        return {"read_status": "unresolved", "summary": "", "items": []}

    raw_summary = ext.get("content")
    summary = _display_text(raw_summary) if isinstance(raw_summary, str) else ""
    if summary in {"-", "—"}:
        summary = ""
    products = ext.get("products")
    items = []
    if isinstance(products, list):
        for row, product in enumerate(products, 1):
            raw_name = product.get("name") if isinstance(product, dict) else None
            name = _display_text(raw_name) if isinstance(raw_name, str) else ""
            if name and name not in {"-", "—"}:
                items.append({"source_row": row, "name": name})
    if items and len(items) == len(products):
        status = "content_read"
    elif items or summary:
        status = "partial_read"
    elif products not in (None, []) or (raw_summary is not None and not isinstance(raw_summary, str)):
        status = "unresolved"
    else:
        status = "not_provided"
    return {"read_status": status, "summary": summary, "items": items}


def _invoice_evidence(ref: dict, detail: dict) -> dict:
    data = detail.get("data") or {}
    comm = data.get("comm_info") or {}
    pro = comm.get("pro") or {}
    price = comm.get("price") or {}
    values = {
        "invoice_number": data.get("number"),
        "invoice_type": pro.get("cname"),
        "invoice_type_code": pro.get("type"),
        "issue_date": pro.get("date"),
        "total": price.get("total"),
        "buyer": (comm.get("buyer") or {}).get("company"),
        "seller": (comm.get("seller") or comm.get("payer") or {}).get("company"),
    }
    fields = {}
    for name, value in values.items():
        text = html.unescape(str(value)).strip() if isinstance(value, (str, int, float)) else ""
        fields[name] = {"value": text, "read_status": "present" if text else "not_provided"}
    files = []
    file_inventory = data.get("flist")
    for item in file_inventory if isinstance(file_inventory, list) else ():
        if not isinstance(item, dict) or item.get("del", 0) not in (0, "0"):
            continue
        raw_id = item.get("id")
        file_id = _display_text(raw_id) if type(raw_id) in (str, int) else ""
        if not file_id:
            continue
        media_type = str(item.get("type") or "").strip().lower()
        record = {
            "file_id": file_id,
            "media_type": media_type if media_type in {"pdf", "png", "jpg", "jpeg", "ofd"} else "unknown",
            "read_status": "record_present", "body_read_status": "not_read",
        }
        size = item.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            record["size_bytes"] = size
        files.append(record)
    started = time.monotonic()
    binding = _bind_original(data, ref)
    diagnostics = {}
    if isinstance(binding, dict):
        for record in files:
            if record["file_id"] == binding["cloud_file_id"]:
                record["original_source"] = binding
    else:
        diagnostics = {"original_binding_diagnostic": {
            "stage": "invoice_original_binding", "reason": binding,
            "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        }}
    return {
        **{key: value for key, value in ref.items() if key != "_linked_field_paths"},
        "read_status": "content_read", "fields": fields, "files": files,
        "consumption": _invoice_consumption(data.get("ext")),
        "file_records_status": "present" if files else "not_provided",
        "body_read_status": "not_read", **diagnostics,
    }


def read_invoice_buyers(
    oa_api: OaApi,
    data: Dict[str, Any],
    *,
    invoice_client: Any | None = None,
    linked_detail_only: bool = False,
    include_evidence: bool = False,
    exempt_detail_paths: frozenset[str] = frozenset(),
) -> Dict[str, Any]:
    fields = evidence_packet.extract_fields(data)
    refs, invalid_invoice_numbers, has_misaligned_refs = _invoice_refs(
        fields,
        linked_detail_only=linked_detail_only,
        exempt_detail_paths=exempt_detail_paths,
    )
    if has_misaligned_refs:
        return _failed_result(
            [
                {"data_id": "", "invoice_no": invoice_no}
                for invoice_no in invalid_invoice_numbers
            ],
            diagnostics=[{'stage': 'invoice_reference', 'reason': 'invoice_reference_misaligned'}],
        )
    if not refs:
        return {
            "read_status": "not_applicable",
            "invoices": [],
            "fail_code": "",
        }

    client = invoice_client or InvoiceCloudClient()
    diagnostics = []

    def read(stage, operation, index=None):
        for attempt in range(1, 4):
            started = time.monotonic()
            try:
                return operation()
            except Exception as error:
                reason = 'invalid_response'
                if isinstance(error, HTTPError):
                    reason = 'http_error'
                elif isinstance(error, (TimeoutError, ConnectionError, URLError)):
                    reason = 'network_error'
                elif isinstance(error, json.JSONDecodeError):
                    reason = 'invalid_json'
                elif isinstance(error, (RuntimeError, ValueError)) and str(error) in {
                    'invoice_cloud_token_failed', 'invoice_id_mapping_failed', 'invoice_detail_failed',
                    'invoice_record_unreadable', 'invoice_record_identity_invalid', 'invoice_record_identity_mismatch',
                    'invoice_number_invalid', 'invoice_number_missing', 'invoice_number_group_mismatch',
                }:
                    reason = str(error)
                item = {'stage': stage, 'attempt': attempt, 'reason': reason,
                        'exception_type': type(error).__name__,
                        'elapsed_ms': max(0, int((time.monotonic() - started) * 1000)),
                        'source_path': f'invoice_evidence.invoices[{index}]' if index is not None else 'invoice_evidence'}
                if isinstance(error, HTTPError):
                    item['http_status'] = error.code
                    error.close()
                if isinstance(error, URLError) and isinstance(error.reason, BaseException):
                    item['cause_type'] = type(error.reason).__name__
                diagnostics.append(item)
                if not safe_http.retryable_read_error(error) or attempt == 3:
                    raise
                time.sleep(0.25 * 2 ** (attempt - 1))

    try:
        token = read('invoice_token', lambda: _invoice_token(oa_api))
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(refs))) as executor:
            fids = list(executor.map(
                lambda pair: read('invoice_mapping', lambda: _map_invoice_id(oa_api, pair[1]['data_id']), pair[0]),
                enumerate(refs)))
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(refs))) as executor:
            details = list(executor.map(
                lambda item: read('invoice_detail', lambda: client.get_invoice(
                    token=token, data_id=item[1]['data_id'], fid=item[2]), item[0]),
                ((index, ref, fid) for index, (ref, fid) in enumerate(zip(refs, fids)))))
        refs = read('invoice_binding', lambda: _bind_invoice_numbers(refs, fids, details))
    except Exception:
        return _failed_result(refs, diagnostics)

    invoices: List[Dict[str, str]] = []
    for ref, detail in zip(refs, details):
        comm_info = (detail.get("data") or {}).get("comm_info") or {}
        buyer = _display_text(
            (comm_info.get("buyer") or {}).get("company")
        )
        seller = _display_text(
            (
                comm_info.get("seller")
                or comm_info.get("payer")
                or {}
            ).get("company")
        )
        invoice = {"invoice_no": ref["invoice_no"], "buyer": buyer}
        if "oa_display_record_id" in ref:
            invoice["oa_display_record_id"] = ref["oa_display_record_id"]
        if seller:
            invoice["seller"] = seller
        invoices.append(invoice)

    result = {
        "read_status": "content_read", "invoices": invoices, "fail_code": "",
        **({'diagnostics': diagnostics} if diagnostics else {}),
    }
    if include_evidence:
        result["invoice_evidence"] = {
            "schema_version": 1, "source": "invoice_cloud", "read_status": "content_read",
            "invoices": [_invoice_evidence(ref, detail) for ref, detail in zip(refs, details)],
            **({'diagnostics': diagnostics} if diagnostics else {}),
        }
    return result


def _positive_id(value: object) -> str:
    text = str(value) if type(value) in (str, int) else ''
    return text if re.fullmatch(r'[1-9][0-9]*', text) else ''


def original_resource_id(source: dict) -> str:
    if source.get('representation') == OFFICIAL_PAGE_PDF:
        return f"invoice_cloud:{source['cloud_record_id']}:{source['cloud_file_id']}"
    return source['native_file_id']


def _bind_original(data: dict, ref: dict) -> dict | str:
    record_id = _positive_id(data.get('id'))
    record_display_id = ref.get('oa_display_record_id')
    if not record_id or str(data.get('number')) != ref['invoice_no']:
        return 'invoice_original_record_identity_unverified'
    if data.get('fid') is not None and str(data['fid']) != record_id:
        return 'invoice_original_record_identity_mismatch'
    inventory = data.get('flist')
    if inventory is None:
        return 'invoice_original_inventory_missing'
    if not isinstance(inventory, list):
        return 'invoice_original_inventory_invalid'
    modified, native = data.get('modify_info'), data.get('oa')
    if not inventory:
        if any(isinstance(metadata, dict) and any(metadata.get(key) not in (None, '') for key in keys)
               for metadata, keys in ((modified, ('pdf', 'furl')), (native, ('doc_id', 'img_id')))):
            return 'invoice_original_inventory_conflict'
        return 'invoice_original_not_provided'
    files = [item for item in inventory if isinstance(item, dict)
             and item.get('del', 0) in (0, '0')]
    if record_display_id and (record_display_id != record_id or str(data.get('fid')) != record_id
                              or not isinstance(native, dict)
                              or not native.get('doc_id') or not native.get('img_id')
                              or len(files) != 1 or files[0].get('type') != 'pdf'
                              or not isinstance(modified, dict) or str(modified.get('fileType')) != '2'):
        return 'invoice_original_record_reference_unverified'
    if isinstance(native, dict) and native.get('doc_id') is None and native.get('img_id') is None:
        return _bind_official_page_pdf(inventory, files, modified, record_id, ref)
    active = [item for item in files if item.get('type') == 'pdf']
    if len(active) > 1 and isinstance(modified, dict) and str(modified.get('fileType')) == '2':
        reference = _positive_id(modified.get('pdf'))
        if reference and str(modified.get('furl')) == reference:
            active = [item for item in active if _positive_id(item.get('id')) == reference]
    if not active:
        active = [item for item in files if item.get('type') in ('jpg', 'jpeg', 'png')]
    if not active:
        return 'invoice_original_candidate_missing'
    if len(active) != 1:
        return 'invoice_original_candidate_ambiguous'
    cloud_file = _positive_id(active[0].get('id'))
    if not cloud_file:
        return 'invoice_original_cloud_file_identity_invalid'
    if not isinstance(modified, dict):
        return 'invoice_original_file_mapping_missing'
    if not isinstance(native, dict):
        return 'invoice_original_native_identity_missing'
    doc_id = _positive_id(native.get('doc_id'))
    file_id = _positive_id(native.get('img_id'))
    file_type = 'jpg' if active[0]['type'] == 'jpeg' else active[0]['type']
    pdf_reference = modified.get('pdf')
    if not doc_id or not file_id:
        return 'invoice_original_native_identity_invalid'
    original_file = str(modified.get('furl'))
    converted_ofd = file_type == 'pdf' and original_file != cloud_file
    if converted_ofd:
        ofd_files = [item for item in files if item.get('type') == 'ofd']
        if (str(modified.get('fileType')) != '4' or len(ofd_files) != 1
                or _positive_id(ofd_files[0].get('id')) != original_file):
            return 'invoice_original_file_mapping_mismatch'
    elif original_file != cloud_file:
        return 'invoice_original_file_mapping_mismatch'
    if file_type == 'pdf' and str(pdf_reference) != cloud_file:
        return 'invoice_original_file_mapping_mismatch'
    if file_type in {'jpg', 'png'} and pdf_reference not in (None, ''):
        return 'invoice_original_file_mapping_mismatch'
    source = {'cloud_record_id': record_id, 'cloud_file_id': cloud_file,
              'document_id': doc_id, 'native_file_id': file_id}
    if record_display_id:
        source['oa_display_record_id'] = record_display_id
    if converted_ofd:
        source.update(original_cloud_file_id=original_file, representation='official_pdf')
    if file_type != 'pdf':
        source['file_type'] = file_type
    return source


def _bind_official_page_pdf(inventory, files, modified, record_id, ref) -> dict | str:
    if not _positive_id(ref['data_id']) or not ref['_linked_field_paths']:
        return 'invoice_original_native_identity_invalid'
    if any(not isinstance(item, dict) or type(item.get('del', 0)) not in (int, str)
           or str(item.get('del', 0)) not in {'0', '1'} for item in inventory):
        return 'invoice_original_inventory_invalid'
    if len(files) > 1:
        return 'invoice_original_candidate_ambiguous'
    if not files or files[0].get('type') != 'pdf':
        return 'invoice_original_candidate_missing'
    cloud_file = _positive_id(files[0].get('id'))
    if not cloud_file:
        return 'invoice_original_cloud_file_identity_invalid'
    if not isinstance(modified, dict):
        return 'invoice_original_file_mapping_missing'
    if (_positive_id(modified.get('fileType')) != '2'
            or _positive_id(modified.get('pdf')) != cloud_file
            or _positive_id(modified.get('furl')) != cloud_file):
        return 'invoice_original_file_mapping_mismatch'
    return {'cloud_record_id': record_id, 'cloud_file_id': cloud_file,
            'representation': OFFICIAL_PAGE_PDF, 'oa_data_id': ref['data_id'],
            'invoice_no': ref['invoice_no'], 'source_field_paths': ref['_linked_field_paths']}
