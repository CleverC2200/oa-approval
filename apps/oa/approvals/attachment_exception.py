from hashlib import sha256
import json
import re
from urllib.parse import parse_qsl, urlsplit

from apps.oa.approvals import forms
from apps.oa.approvals.flows import workflow_identity
from apps.oa.approvals.sources.official_sql import tpm_zero_byte_attachment
from apps.oa.materials.resources import attachment_resources, resource_key, resource_name


def validate(value, request_id, workflow_key):
    id_key = {'tpm_small_marketing_fee': 'resource_id', 'small_marketing_fee': 'resource_ids'}.get(workflow_key)
    if (not id_key or not isinstance(value, dict) or set(value) != {'request_id', id_key, 'authorization_note'}
            or value['request_id'] != str(request_id)
            or not isinstance(value['authorization_note'], str) or not value['authorization_note'].strip()):
        raise ValueError('attachment_read_exception_invalid')
    ids = value[id_key] if id_key == 'resource_ids' else [value[id_key]]
    if (not isinstance(ids, list) or not ids
            or not all(isinstance(item, str) and re.fullmatch(r'[1-9][0-9]*', item) for item in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('attachment_read_exception_invalid')
    return value


def select_signoff(resources, resource_ids):
    selected = []
    for resource_id in resource_ids:
        matches = [item for item in resources if resource_key(item) == resource_id]
        if len(matches) != 1:
            raise ValueError('attachment_read_exception_target_changed')
        item, = matches
        references = forms.source_references(item)
        if not resource_name(item) or not references or any(
                not re.fullmatch(r'workflowRequestLogs\[\d+\]\.annexDocHtmls', ref['source_field_path'])
                for ref in references):
            raise ValueError('attachment_read_exception_target_changed')
        selected.append({'resource_id': resource_id, 'name': resource_name(item),
                         'source_references': references, 'read_status': 'unavailable_on_oa_page'})
    return selected


def select(workflow, raw, resources, resource_id):
    matches = [item for item in resources if resource_key(item) == resource_id]
    if len(matches) != 1:
        raise ValueError('attachment_read_exception_target_changed')
    item = matches[0]
    field = next((field for field in forms.extract_fields(workflow)
                  if field['path'] == item.get('_trusted_source_field_path')), None)
    if (field is None or field['field_name'] in {'fpfj', 'glfp'} or '发票' in field['name']
            or not resource_name(item)):
        raise ValueError('attachment_read_exception_target_changed')
    logical_ids = {resource_key(resource) for resource in resources}
    if any(resource_name(resource) == resource_name(item) and resource_key(resource) not in logical_ids
           for resource in attachment_resources(raw)):
        raise ValueError('attachment_read_exception_ambiguous_source')
    return {
        'resource_id': resource_id,
        'name': resource_name(item),
        'source_field_path': field['path'],
        'source_field_name': field['name'],
        'owner_detail_id': item.get('_trusted_owner_detail_id'),
        'read_status': 'skipped_by_user',
    }


def context_digest(workflow, raw, *, origins):
    resources = []
    for item in raw:
        record = dict(item)
        for key in ('downloadUrl', 'download_url'):
            if not record.get(key):
                continue
            url = urlsplit(origins.download_url(record[key], allow_extra=bool(item.get('allowExtraDownloadHost'))))
            query = parse_qsl(url.query, keep_blank_values=True)
            if url.path == '/weaver/weaver.file.FileDownload' and any(name == 'ddcode' for name, _ in query):
                query = [(name, resource_key(item) if name == 'fileid' and not value.isdecimal() else value)
                         for name, value in query]
            record[key] = (url.scheme, url.netloc, url.path, query, url.fragment)
        resources.append(json.dumps(record, sort_keys=True, ensure_ascii=False, default=str))
    annexes = [log['annexDocHtmls'] for log in workflow.get('workflowRequestLogs') or []
               if isinstance(log, dict) and log.get('annexDocHtmls')]
    evidence = [str(workflow.get('requestId')), workflow_identity(workflow),
                forms.extract_fields(workflow), sorted(resources), annexes]
    return sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def freeze(scope, workflow, raw, *, origins, input_file):
    return {**scope, "form_snapshot_sha256": context_digest(workflow, raw, origins=origins),
            **({"source_path": str(input_file.resolve())} if input_file is not None else {})}


def select_zero_byte(workflow, raw, resources, *, request_id, diagnostic):
    if (str(workflow.get("requestId")) != request_id
            or (workflow.get("workflowMainTableInfo") or {}).get("tableDBName") != "formtable_main_912"):
        return {}
    resource_id, source = diagnostic["file_ref"], diagnostic["zero_byte_source"]
    field_paths = []
    for table_index, table in enumerate(workflow.get("workflowDetailTableInfos") or []):
        if table.get("tableDBName") != "formtable_main_912_dt1":
            continue
        for row_index, record in enumerate(table.get("workflowRequestTableRecords") or []):
            if str(record.get("recordOrder")) != source["detail_id"]:
                continue
            field_paths.extend(f"detail[{table_index}].row[{row_index}].field[{index}]"
                for index, field in enumerate(record.get("workflowRequestTableFields") or [])
                if field.get("fieldName") == "fj")
    if len(field_paths) != 1:
        return {}
    field_path, = field_paths
    if any(ref["source_field_path"] != field_path
           for item in resources if resource_key(item) == resource_id
           for ref in forms.source_references(item)):
        return {}
    bound = [
        {**item, "_trusted_source_field_path": field_path,
         "_trusted_owner_detail_id": field_path.rsplit(".field[", 1)[0]}
        if resource_key(item) == resource_id and item.get("_trusted_source_field_path") in (None, "", field_path)
        else item for item in resources
    ]
    try:
        attachment = select(workflow, raw, bound, resource_id)
    except ValueError:
        return {}
    if attachment["source_field_path"] != field_path:
        return {}
    return {"request_id": request_id, "resource_id": resource_id,
            "authorization_note": "TPM 传输的附件经 OA 确认且实际下载均为零字节时跳过该附件",
            "attachment": {**attachment, "read_status": "skipped_zero_byte"},
            "zero_byte_source": source, "downloaded_file": diagnostic["downloaded_file"]}


def recheck(oa_api, material, *, origins):
    scope = material['attachment_read_exception']
    workflow, raw = oa_api.request_context(material['request_id'])
    if context_digest(workflow, raw, origins=origins) != scope['form_snapshot_sha256']:
        raise ValueError('attachment_read_exception_target_changed')
    if material['workflow_key'] == 'small_marketing_fee':
        logical = forms.logical_attachment_resources(workflow, raw, origins=origins)
        if select_signoff(logical, scope['resource_ids']) != scope['attachments']:
            raise ValueError('attachment_read_exception_target_changed')
    if scope.get("zero_byte_source"):
        request_id, resource_id = scope["request_id"], scope["resource_id"]
        source = tpm_zero_byte_attachment(request_id, resource_id)
        if source != scope["zero_byte_source"]:
            raise ValueError('attachment_read_exception_target_changed')
        logical = forms.logical_attachment_resources(workflow, raw, origins=origins)
        actual = select_zero_byte(workflow, raw, logical, request_id=request_id, diagnostic={
            "file_ref": resource_id, "zero_byte_source": source, "downloaded_file": scope["downloaded_file"],
        })
        if actual.get("attachment") != scope["attachment"]:
            raise ValueError('attachment_read_exception_target_changed')
