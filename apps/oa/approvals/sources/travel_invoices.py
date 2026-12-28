from __future__ import annotations

import json
import re
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import date


TRAIN_DETAIL_PATH = "/train/fcc/train/normal/detail"


def _calendar_date(field):
    if field.get('read_status') != 'present':
        return None
    value = field.get('value', '')
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}', value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def bind_fuel_invoice_period(fields, invoices):
    oil_rows = {f['path'].rsplit('.field[', 1)[0] for f in fields
                if f['path'].startswith('detail[') and f['code'] == 'fylx'
                and f['read_status'] == 'present' and f['value'] == '带车出差油补'}
    paths = {f['path'] for f in fields if f['code'] == 'fphm' and f['path'].rsplit('.field[', 1)[0] in oil_rows}
    if not paths:
        return

    def boundary(code):
        candidates = [f for f in fields if f['code'] == code and f['path'].startswith('main[')]
        return _calendar_date(candidates[0]) if len(candidates) == 1 else None

    start, end = boundary('bxksrq'), boundary('bxjsrq')
    years = []
    if start and end and start <= end and end.year - start.year <= 1:
        years = list(range(start.year, end.year + 1))
    for invoice in invoices:
        linked = paths.intersection(invoice['source_field_paths'])
        if linked:
            issued = _calendar_date(invoice['fields']['issue_date'])
            invoice['fuel_invoice_period'] = {
                'source_field_paths': sorted(linked), 'years': years,
                'covers_issue_year': issued.year in years if issued and years else None,
            }


def _online_order_type(expense):
    if str(expense.get("sjly")) != "2":
        return None
    return {"0600": "火车", "0300": "酒店"}.get(str(expense.get("cpbh")), "线上订单")


def _oa_detail_refs(fields, expense_dbid):
    return sorted({
        str(field["path"]).rsplit(".field[", 1)[0]
        for field in fields
        if expense_dbid and field.get("field_name") == "slvid"
        and str(field.get("raw_value") or field.get("value") or "") == expense_dbid
        and ".field[" in str(field.get("path") or "")
    })


def _monthly_payment(fields):
    payments = [field for field in fields if field.get("field_name") == "zffs" or field.get("name") == "支付方式"]
    if len(payments) != 1:
        return False
    payment = payments[0]
    raw = str(payment.get("raw_value") or "").strip()
    return (payment.get("read_status") == "present" and payment.get("value") == "公司月结"
            and (raw in {"", "公司月结"} or raw.isdecimal()))


def exempt_orders(rows, fields):
    expense_ids = Counter(str(row.get("id") or "") for row in rows)
    detail_ids = Counter(str(row.get("dbid") or "") for row in rows)
    oa_expense_fields = [field for field in fields if field.get("field_name") == "slvid"
                         and str(field.get("table") or "").startswith("detail_")]
    oa_detail_ids = Counter(field["path"].rsplit(".field[", 1)[0] for field in oa_expense_fields)
    oa_expense_tables = {field["table"] for field in oa_expense_fields}
    oa_rows = defaultdict(list)
    for field in fields:
        if field.get("table") in oa_expense_tables:
            oa_rows[field["path"].rsplit(".field[", 1)[0]].append(field)
    facts, exempt_details = [], set()
    covered_expenses = 0
    for row in rows:
        order_type = _online_order_type(row)
        expense_id = str(row.get("id") or "")
        order_no = str(row.get("ywdh") or "")
        if not (order_type and expense_id and order_no and expense_ids[expense_id] == 1):
            continue
        detail_id = str(row.get("dbid") or "")
        refs = _oa_detail_refs(oa_expense_fields, detail_id) if detail_ids[detail_id] == 1 else []
        monthly_only = order_type == "线上订单"
        if monthly_only:
            refs = [ref for ref in refs if oa_detail_ids[ref] == 1 and _monthly_payment(oa_rows[ref])]
            if not refs:
                continue
            kinds = {field["value"] for ref in refs for field in oa_rows[ref]
                     if field.get("field_name") == "fylx" and field.get("value")}
            if len(kinds) == 1:
                order_type = kinds.pop()
        if monthly_only or (len(refs) == 1 and oa_detail_ids[refs[0]] == 1):
            exempt_details.update(refs)
            covered_expenses += 1
        facts.append({
            "name": "胜意线上免票订单",
            "subject_ref": "travel_expense:" + expense_id,
            "value": json.dumps({
                "订单类型": order_type, "订单编号": order_no, "OA明细位置": refs,
                **({"支付方式": "公司月结"} if monthly_only else {}),
                **{label: row[key] for key, label in (
                    ("fysm", "费用说明"), ("xcrqs", "行程开始时间"), ("xcrqz", "行程结束时间"),
                ) if row.get(key) not in (None, "")},
            }, ensure_ascii=False),
        })
    all_exempt = 0 < covered_expenses == len(rows) and exempt_details == oa_rows.keys()
    return facts, frozenset(exempt_details), all_exempt


def read_invoices(request, expenses, *, marker, origin, timeout_sec):
    if expenses is None:
        return [{"read_status": "failed", "reason": "travel_order_expenses_unavailable", "invoices": []}]
    records = []
    deadline = time.monotonic() + timeout_sec
    orders = {}
    for expense in expenses:
        if _online_order_type(expense) != "火车" or str(expense.get("ddlx")) != "06001":
            continue
        record = {
            "order_no": str(expense.get("ywdh") or ""),
            "expense_id": str(expense.get("id") or ""),
            "expense_dbid": str(expense.get("dbid") or ""),
            "employee_id": str(expense.get("ygid") or ""),
            "invoices": [],
        }
        records.append(record)
        try:
            if expense.get("bxdh") != marker or not all(record[key] for key in ("order_no", "expense_id", "expense_dbid", "employee_id")):
                raise ValueError("travel_order_expense_binding_invalid")
            order_no = record["order_no"]
            if order_no not in orders:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("travel_order_invoice_timeout")
                response = request.post(
                    origin + TRAIN_DETAIL_PATH,
                    data=json.dumps({"ddbh": order_no, "czlx": ""}),
                    headers={"Content-Type": "application/json", "x-requested-with": "XMLHttpRequest"},
                    timeout=max(1, min(int(remaining * 1000), 5000)),
                    max_redirects=0,
                )
                if response.status != 200:
                    raise ValueError("travel_order_invoice_http_failed")
                payload = response.json()
                if not isinstance(payload, dict) or str(payload.get("status")) != "200" or not isinstance(payload.get("result"), dict):
                    raise ValueError("travel_order_invoice_response_invalid")
                result = payload["result"]
                if result.get("ddbh") != order_no:
                    raise ValueError("travel_order_invoice_order_mismatch")
                orders[order_no] = result
            result = orders[order_no]
            passengers, invoices = result.get("ckxxVOList"), result.get("invoiceList")
            if (invoices is None and result.get("sfkp") == "0"
                    and isinstance(passengers, list) and passengers
                    and all(isinstance(item, dict) and item.get("kpzt") == "0" for item in passengers)):
                invoices = []
                record["invoice_status"] = "not_submitted"
            if not isinstance(passengers, list) or not isinstance(invoices, list) or any(not isinstance(item, dict) for item in passengers + invoices):
                record["diagnostics"] = [
                    {"stage": "travel_order_invoice", "source_path": key,
                     "reason": "invalid_records", "result_type": type(result.get(key)).__name__}
                    for key in ("ckxxVOList", "invoiceList")
                    if not isinstance(result.get(key), list)
                    or any(not isinstance(item, dict) for item in result[key])]
                raise ValueError("travel_order_invoice_records_invalid")
            own_passengers = [p for p in passengers if p.get("cxrYgid") == record["employee_id"]]
            if not own_passengers:
                raise ValueError("travel_order_invoice_passenger_missing")
            for invoice in invoices:
                matches = [p for p in passengers if p.get("id") and p["id"] == invoice.get("mxid")]
                if len(matches) != 1 or not matches[0].get("cxrYgid") or matches[0].get("cxrXm") != invoice.get("cxrxm"):
                    raise ValueError("travel_order_invoice_passenger_mismatch")
                if matches[0] not in own_passengers:
                    continue
                projected = {key: invoice.get(key) for key in (
                    "id", "mxid", "appStatus", "appStatusName", "invoiceTypeName", "invoiceNo", "fpje", "fptt", "nsrsbh", "cxrxm",
                )}
                if str(invoice.get("appStatus")) == "3":
                    path = str(invoice.get("invoiceUrl") or "")
                    invoice_number = invoice.get("invoiceNo")
                    if (
                        not re.fullmatch(r"[0-9]+/[^/\\?#%\s]+\.(?:ofd|pdf|png|jpe?g)", path, re.IGNORECASE)
                        or not invoice.get("id")
                        or (invoice_number is not None and not isinstance(invoice_number, str))
                    ):
                        raise ValueError("travel_order_invoice_file_invalid")
                    file_id, name = path.split("/", 1)
                    projected["resource"] = {
                        "id": file_id,
                        "name": name,
                        "downloadUrl": origin + "/fcfile/fcc/opera/getFile/" + urllib.parse.quote(path, safe="/"),
                        "_travel_order_invoice": True,
                    }
                record["invoices"].append(projected)
            record["read_status"] = "read"
        except Exception as error:
            record["read_status"] = "failed"
            record["reason"] = str(error) if isinstance(error, ValueError) and str(error).startswith("travel_order_") else "travel_order_invoice_read_failed"
            record["invoices"] = []
    return records


def project(records, fields):
    resources, facts, seen = [], [], {}
    for record in records:
        if record.get("read_status") != "read":
            raise ValueError(record.get("reason") or "travel_order_invoice_read_failed")
        owners = _oa_detail_refs(fields, record["expense_dbid"])
        invoices = []
        for invoice in record["invoices"]:
            item = dict(invoice)
            resource = item.pop("resource", None)
            if resource:
                url = resource["downloadUrl"]
                number = (item["invoiceNo"] or "").strip()
                previous_url, previous_number = seen.get(resource["id"], (url, ""))
                if previous_url != url or (previous_number and number and previous_number != number):
                    raise ValueError("travel_order_invoice_file_conflict")
                seen[resource["id"]] = (url, previous_number or number)
                item["resource_id"] = "travel_platform:" + resource["id"]
                resources.append(resource)
            invoices.append(item)
        value = json.dumps({**record, "invoices": invoices, "oa_detail_refs": owners}, ensure_ascii=False, sort_keys=True)
        facts.append({"name": "商旅订单发票", "value": value, "subject_ref": "travel_expense:" + record["expense_id"]})
    return resources, facts


def bind_resources(facts, bindings):
    for fact in facts:
        if fact.get("source") != "travel_platform" or fact.get("name") != "商旅订单发票":
            continue
        record = json.loads(fact["value"])
        for invoice in record["invoices"]:
            resource_id = invoice.get("resource_id")
            if resource_id:
                if resource_id not in bindings:
                    raise RuntimeError("resource_ownership_untrusted")
                invoice["resource_id"] = bindings[resource_id]
        fact["value"] = json.dumps(record, ensure_ascii=False, sort_keys=True)
