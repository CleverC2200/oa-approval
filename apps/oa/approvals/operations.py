from __future__ import annotations

from apps.oa.approvals.rules import freeze_rules
from apps.oa.approvals.review import file_digest

from contextlib import contextmanager
from functools import partial
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from apps.oa.approvals.collection import cache as attachment_cache
from apps.oa.approvals import attachment_exception, auth_diagnostics, auth_recovery, batch_materials, finance_precheck, flows, receipts, retention

from apps.oa.approvals import overseas as business
from apps.oa.approvals.collection.overseas import snapshot as overseas_snapshot
from apps.oa.approvals.sources.writer import handled_since
from apps.oa.approvals.sources import dealer_finance_delivery

from apps.oa.approvals.store import REVIEW_SLOTS, REVIEW_SLOT_OPTIONS, Store
from apps.oa.approvals.store import encoded
from apps.oa.approvals.store import occurrence_key


def material_paths(value):
    paths = set()
    if isinstance(value, dict):
        for key,item in value.items():
            if key in {"path","local_readonly_path","source_path"} and isinstance(item,(str,Path)) and item:
                path = Path(item)
                if path.is_absolute():
                    if not path.is_file():
                        raise ValueError("material_file_missing")
                    paths.add(path)
            paths.update(material_paths(item))
    elif isinstance(value,list):
        for item in value:
            paths.update(material_paths(item))
    return paths


def expected_overseas_snapshot(material, plan):
    expected = deepcopy(material["snapshot"])
    for update in plan["updates"]:
        row = next(row for row in expected["rows"] if row["key"] == update["row_key"])
        row["values"].update(update["values"])
    return expected

def check_overseas_fields(api, request_id, material, plan, *, origins, confirm_pending_node=False):
    data,resources = api.request_context(request_id)
    after = overseas_snapshot(data,resources,request_id,writable=False,origins=origins)
    expected = expected_overseas_snapshot(material, plan)
    if 'lx' not in expected['main'] and after['main'].get('lx') == '':
        main_record = data['workflowMainTableInfo']['requestRecords'][0]
        field = business._fields(main_record)['lx']
        if field.get('fieldShowName') == '类型' and field.get('edit') is False and field.get('mand') is False:
            del after['main']['lx']
    if confirm_pending_node:
        business._require(after['node_id'] == material['snapshot']['node_id'] == business.RPA_NODE_ID
                          and data.get('canEdit') is True, 'confirmation_target_changed')
        business._require(after['main'] == expected['main'], 'confirmation_fields_unverified')
    return business.postcheck_fields_match(after, expected)

def submit_overseas(api, writer, request_id, material, plan, *, origins):
    data,resources = api.request_context(request_id)
    current = overseas_snapshot(data,resources,request_id,origins=origins)
    business._require(business.stable_snapshot(current) == business.stable_snapshot(material["snapshot"]),"invoice_target_changed")
    details = business.detail_data(data,current,plan)
    fields_by_row = {tuple(row['key'].rsplit(':', 1)): set(row['field_names'].values())
                     for row in current['rows'] if row.get('field_names')}
    business._require(callable(getattr(writer, "submit_invoice", None)), "invoice_write_adapter_required")
    started_at = datetime.now(timezone.utc).isoformat()
    response = writer.submit_invoice(request_id,plan["remark"],details,fields_by_row=fields_by_row)
    code = str(response.get("code") or "").upper()
    if code != "SUCCESS":
        return {**receipts.verification_result(False,False,submit_ok=False),
            'response_code': code if re.fullmatch(r'[A-Z0-9_-]{1,64}', code) else 'unavailable',
            "failure_code":receipts.SUBMIT_REJECTED if code == "ERROR" else "writer_result_unknown"}
    pending = any(str(row.get("request_id")) == request_id for row in api.pending_rows())
    done = handled_since(api.handled_rows(max_pages=None),request_id,started_at)
    fields_match = check_overseas_fields(api,request_id,material,plan,origins=origins)
    result = receipts.verification_result(done,pending,submit_ok=True,fields_match=fields_match)
    return {**result,"failure_code":None if result["postcheck_done_hit"] else receipts.POSTCHECK_TIMEOUT}


class Approval:
    def __init__(self, root, *, api=None, configs=None, collector=None, writer=None, predictor=None, source_policy=None):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.root / "approval.sqlite3")
        self.api, self.configs, self.collector, self.writer = api, configs, collector, writer
        self.predictor = predictor
        self.source_policy = source_policy

    def _api(self):
        if self.api is not None:
            return self.api
        from apps.oa.approvals.sources import oa as api
        from apps.oa.approvals import flows as flow
        self.configs = self.configs if self.configs is not None else flow.load_all_configs()
        return api.build_api(self.configs[0],source_policy=self.source_policy)

    @auth_diagnostics.observed
    def pending(self, workflows=None, batch_size=None, request_ids=None, continue_from=None, retry_failed=False, retry_reviewed=False,
                recovery_request_ids=None, review_slots=None, hourly=False, recover_auth_workflows=None):
        if recover_auth_workflows and (not hourly or not isinstance(recover_auth_workflows, list)):
            raise ValueError('hourly_auth_recovery_required')
        if review_slots is not None and (type(review_slots) is not int or review_slots not in REVIEW_SLOT_OPTIONS):
            raise ValueError('review_slots_invalid')
        if recovery_request_ids is not None and (not isinstance(recovery_request_ids, list)
                or not recovery_request_ids or any(not isinstance(value, str) or not value.strip() for value in recovery_request_ids)):
            raise ValueError('recovery_request_ids_invalid')
        continuation = self.store.continuation_options(continue_from)
        if continuation is not None:
            if retry_failed or retry_reviewed or any(value is not None for value in (workflows, batch_size, request_ids)):
                raise ValueError('continuation_selection_changed')
            workflows, batch_size, request_ids = (continuation[key] for key in ('workflows', 'batch_size', 'request_ids'))
            if review_slots is None:
                review_slots = continuation.get('review_slots')
        if retry_failed and not request_ids:
            raise ValueError("retry_failed_requires_request_ids")
        if retry_reviewed and not request_ids:
            raise ValueError("retry_reviewed_requires_request_ids")
        rows = []
        pending_rows = list(self._api().pending_rows())
        for raw in pending_rows:
            item = dict(raw)
            if request_ids is not None and str(item.get("request_id")) not in request_ids:
                continue
            key = item.get("workflow_key") or item.get("flow_key")
            if not key:
                from apps.oa.approvals import flows as flow
                configs = self.configs if self.configs is not None else flow.load_all_configs()
                matches = [config for config in configs if flow.workflow_matches(
                    {"workflowId":item.get("workflow_id"),"workflowName":item.get("workflow_name")},config)]
                from apps.oa.approvals.overseas import WORKFLOW_ID
                from apps.oa.approvals.overseas import WORKFLOW_NAME
                if str(item.get("workflow_id")) == WORKFLOW_ID or item.get("workflow_name") == WORKFLOW_NAME:
                    matches.append({"flow_key":"overseas_invoice"})
                if len(matches) != 1:
                    continue
                key = matches[0]["flow_key"]
            if workflows and key not in workflows:
                continue
            item["workflow_key"] = key
            rows.append(item)
        finished_runtime = batch_materials.cleanup(self.store, execute=True)
        run = self.store.start_run(rows,batch_size=batch_size, continue_from=continue_from, retry_failed=retry_failed,
                                  retry_reviewed=retry_reviewed,
                                  recovery_request_ids=recovery_request_ids,
                                  pending_count=len(pending_rows), hourly=hourly, recover_auth_workflows=recover_auth_workflows,
                                  selection={'workflows':workflows, 'batch_size':batch_size, 'request_ids':request_ids,
                                             'recovery_request_ids':recovery_request_ids,
                                             'review_slots': REVIEW_SLOTS if review_slots is None else review_slots})
        cleanup = retention.cleanup(self.store, execute=True)
        result = {"run_id":run,"tasks":self.store.tasks(run)}
        if cleanup["status"] != "completed":
            result["cleanup"] = cleanup
        if finished_runtime['unprocessed_copies']:
            result['copy_cleanup'] = finished_runtime
        if batch_size is not None:
            result["batch"] = json.loads(self.store.run(run)["summary_json"])["batch"]
        return result

    @auth_diagnostics.observed
    def collect(self, run_id, *, expected_task_id=None, travel_read_exception=None,
                attachment_read_exception=None, include_travel_order_invoices=False):
        from apps.oa.approvals import travel_exception
        from apps.oa.approvals.collection import invoice_originals
        from apps.oa.approvals.collection.case import CollectionFailure

        def authorize(task):
            if type(include_travel_order_invoices) is not bool:
                raise ValueError('travel_order_invoice_selection_invalid')
            if include_travel_order_invoices and task['workflow_key'] != 'travel_expense':
                raise ValueError('travel_order_invoices_require_travel_expense')
            return {
                'travel_read_exception': travel_exception.for_task(task, travel_read_exception),
                'attachment_read_exception': attachment_exception.validate(
                    attachment_read_exception, task['request_id'], task['workflow_key'])
                if attachment_read_exception is not None else None,
                'include_travel_order_invoices': True if include_travel_order_invoices else None,
            }

        decision = self.store.claim(run_id,expected_task_id=expected_task_id,
            authorize=authorize)
        if decision["status"] != "claimed":
            return decision
        task = decision["task"]
        exceptions = {name: value for name, value in decision['authorization'].items() if value is not None}
        directory = self.root / "materials" / str(task["id"]) / uuid4().hex
        directory.mkdir(parents=True)
        try:
            with attachment_cache.runtime_root(self.root, fresh=decision.get("fresh_collection", False)):
                if task["workflow_key"] == "overseas_invoice":
                    from apps.oa.approvals.collection import overseas
                    material = overseas.collect(self._api(),task["request_id"],directory,source_policy=self.source_policy)
                else:
                    collector = self.collector
                    if collector is None:
                        from apps.oa.approvals.collection.case import collect_case
                        from apps.oa.approvals.sources import invoice_titles

                        collector = partial(collect_case, source_policy=self.source_policy,
                            invoice_title_reader=invoice_titles.confirmed_snapshot if self.store.is_hourly(run_id) else None)
                    material = collector(task["request_id"],oa_api=self._api(),configs=self.configs or [],
                        allow_browser_download=True,attachment_root=directory / "attachments",prepared_root=directory / "prepared",
                        **exceptions)
                    if material.get("request_id") != task["request_id"] or material.get("workflow_key") != task["workflow_key"]:
                        raise ValueError("material_identity_changed")
                    if task["workflow_key"] == "tpm_small_marketing_fee":
                        from apps.oa.references import tpm
                        if tpm.applies(material):
                            material["tpm_price_reference"] = tpm.snapshot(tpm.catalog_path(self.root))
            rule = freeze_rules(task["workflow_key"],directory / "rules")
            material_file = directory / "material.json"
            material_file.write_text(encoded(material),encoding="utf-8")
            files = material_paths(material) | {material_file} | {path for path in (directory / "rules").rglob("*") if path.is_file()}
            frozen = {str(path):file_digest(path) for path in files}
            if task['auth_recovery_run_id'] == run_id:
                auth_recovery.verify_collection(self.store, task, material_file, frozen)
            missing = invoice_originals.readiness_diagnostics(material)
            incomplete = CollectionFailure('invoice_original_coverage_incomplete', diagnostics=missing) if missing else None
            if 'dealer_finance_evidence' in material:
                from apps.oa.approvals.sources import dealer_finance
                missing = dealer_finance.incomplete_reads(material['dealer_finance_evidence'])
                if missing:
                    incomplete = CollectionFailure('dealer_finance_source_read_failed', diagnostics=missing)
            if incomplete is not None:
                self._write_collection_diagnostics(task, directory, incomplete)
            frozen_task = self.store.freeze(
                run_id, task['id'], material, material_file, frozen[str(material_file)], frozen, rule,
                collection_error=str(incomplete) if incomplete is not None else None,
            )
        except Exception as error:
            code, report = self._write_collection_diagnostics(task, directory, error)
            if (report is not None and isinstance(error, CollectionFailure) and error.source_unavailable
                    and task['auth_recovery_run_id'] != run_id):
                pause = self.store.pause_invoice_title_source(run_id, task['id'], report)
                return {'run_id': run_id, 'task_id': task['id'], 'status': 'waiting',
                        'reason': 'source_unavailable', 'source_pause': pause}
            self.store.fail_collection(run_id,task["id"],type(error).__name__+":"+code)
            raise
        if incomplete is not None:
            raise incomplete
        return {"run_id":run_id,"task_id":task["id"],"workflow_key":task["workflow_key"],
            "request_id":task["request_id"],"material_file":str(material_file),"rule_file":str(rule),"rules_root":str(directory / "rules"),"status":frozen_task["status"],
            **({"reason":frozen_task["error"]} if frozen_task["status"] == "failed" else {})}

    def _write_collection_diagnostics(self, task, directory, error):
        from apps.oa.approvals.client import collection_diagnostics_file
        from apps.oa.approvals.collection.case import CollectionFailure
        from apps.oa.runtime import control

        code = str(error) if re.fullmatch(r'[a-z][a-z0-9_]*', str(error)) else 'collection_failed'
        safe = CollectionFailure(code, getattr(error, 'counts', {}), getattr(error, 'diagnostics', []))
        diagnostics = safe.diagnostics or [{'stage': 'collection', 'reason': code,
                                           'exception_type': type(error).__name__}]
        report = collection_diagnostics_file(self.root, task)
        if isinstance(error, CollectionFailure) and error.source_unavailable:
            report = report.with_suffix('') / f'{directory.name}.json'
        try:
            control.write_control_bytes_atomic(report, encoded({'run_id': task['last_run_id'], 'task_id': task['id'],
                'agent_id': task['agent_id'], 'material_directory': str(directory),
                'error': code, 'counts': safe.counts, 'diagnostics': diagnostics}).encode())
        except OSError:
            error.diagnostics_write_failed = True
            return code, None
        error.diagnostics_file = str(report)
        return code, report

    def fail(self, run_id, task_id, reason, *, review_assessment=None):
        if not isinstance(reason,str) or not reason.strip():
            raise ValueError("failure_reason_required")
        reason = reason.strip()
        task = self.store.fail(task_id,reason,run_id=run_id,review_assessment=review_assessment)
        return {"run_id":run_id,"task_id":task_id,"status":"failed",
            "reason":reason,"failure_count":task["failure_count"]}

    @contextmanager
    def _writer_lock(self, *, blocking=True):
        with (self.root / "submit.lock").open("a") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _frozen(self, task):
        from apps.oa.approvals.review import validate_frozen

        validate_frozen(task)

    def dispatch_review(self, run_id, *, expected_task_id, agent_id, agent_workflow_key, recognition=None):
        decision = self.store.dispatch_review(run_id, expected_task_id=expected_task_id,
            agent_id=agent_id, agent_workflow_key=agent_workflow_key, recognition=recognition)
        if decision['status'] != 'claimed':
            return decision
        task = decision['task']
        return {'run_id': run_id, 'task_id': task['id'], 'status': task['status'],
                'agent_id': task['agent_id'], 'workflow_key': task['workflow_key'],
                'material_file': task['material_file'], 'material_sha256': task['material_sha256'],
                'rule_file': task['rule_file'], 'rules_root': str(Path(task['material_file']).parent / 'rules')}

    def deliver(self, task_id, *, agent_id, material_file, material_sha256, opinion=None,
                recognition=None, observations=None, review_assessment=None):
        from apps.oa.approvals.review import record_failure, validate_assessment, validate_delivery_identity, validate_readiness

        task = self.store.get_task(task_id)
        self.store.require_dispatchable(task['last_run_id'])
        if recognition is None:
            recognition = json.loads(task['recognition_json'] or 'null')
        if task['status'] in {'reviewed', 'preview'}:
            if task['workflow_key'] == 'overseas_invoice':
                opinion = self.store.latest_review(task_id)['opinion']
            review = self.store.deliver(task_id, agent_id=agent_id, material_file=material_file,
                material_sha256=material_sha256, opinion=opinion, recognition=recognition,
                observations=observations, assessment=review_assessment)
            return {'task_id': task_id, 'status': 'reviewed', 'review_id': review['id'],
                    'evidence_files': json.loads(review['delivery_json'])['assessment']['evidence_files']}
        if observations is not None and (not isinstance(observations, list)
                or any(not isinstance(item, dict) for item in observations)):
            raise ValueError('attachment_observations_invalid')
        try:
            validate_delivery_identity(task, agent_id, material_file, material_sha256)
        except (OSError, ValueError) as error:
            if str(error) != 'frozen_material_changed':
                raise
            raise record_failure(self.store, task, 'frozen_material_changed', opinion=opinion,
                recognition=recognition, observations=observations,
                details={'exception_type': type(error).__name__, 'changed_file': getattr(error, 'changed_file', None)}) from error
        read_failed = (isinstance(recognition, dict) and recognition.get('kind') == 'deepseek_attachment_recognition'
                       and recognition.get('status') == 'failed')
        observations_failed = observations and any(item.get('status') == 'failed' for item in observations)
        read_incomplete = (isinstance(recognition, dict) and recognition.get('kind') == 'deepseek_attachment_recognition'
                           and recognition.get('status') not in {'complete', 'skipped'})
        observations_incomplete = observations and any(item.get('status') in {'failed', 'unread', 'unconfirmed'} for item in observations)
        if read_failed or observations_failed or read_incomplete or observations_incomplete:
            raise record_failure(self.store, task, 'recognition_not_complete',
                status='technical_failure' if read_failed or observations_failed else 'incomplete',
                recognition=recognition, observations=observations, opinion=opinion)
        material = json.loads(task['material_json'])
        assessment = validate_assessment(task, review_assessment)
        if material.get('travel_read_exception') and assessment['status'] == 'complete':
            raise ValueError('travel_exception_requires_business_pending')
        tpm_attachment_scope = material.get('attachment_read_exception') if task['workflow_key'] == 'tpm_small_marketing_fee' else None
        if tpm_attachment_scope and assessment['status'] == 'complete':
            raise ValueError('attachment_exception_requires_business_pending')
        if assessment['status'] not in {'complete', 'business_pending'}:
            self.store.assess_review(task, assessment)
            raise ValueError('review_not_complete')
        if any(item['assessment']['status'] in {'technical_failure', 'incomplete'}
                and item['run_id'] == task['last_run_id'] and item['material_sha256'] == material_sha256
                for item in self.store.review_assessments(task_id)):
            raise ValueError('review_failure_unresolved')
        validate_readiness(task, recognition)
        if task['workflow_key'] == 'overseas_invoice':
            opinion = business.build_plan(material, recognition)['remark']
        if not isinstance(opinion, str) or not opinion.strip():
            raise ValueError('opinion_required')
        if tpm_attachment_scope:
            disclosure = f"附件 {tpm_attachment_scope['resource_id']} 未读取"
            if not any('附件完整性' in line and disclosure in line for line in opinion.splitlines()):
                raise ValueError('attachment_exception_opinion_missing_resource')
        if task['workflow_key'] == 'travel_expense':
            from apps.oa.approvals.travel_mileage import validate_mileage_total, validate_uploader_opinion

            validate_uploader_opinion(material, recognition, observations, opinion)
            validate_mileage_total(material, assessment.get('mileage_km'), opinion)
        directory = Path(material_file).parent / 'deliveries' / uuid4().hex
        directory.mkdir(parents=True)
        files = []
        for index, name in enumerate(assessment['evidence_files']):
            target = directory / f'{index}.evidence'
            digest = hashlib.sha256()
            with Path(name).open('rb') as source, target.open('xb') as stream:
                for block in iter(lambda: source.read(1024 * 1024), b''):
                    stream.write(block)
                    digest.update(block)
                stream.flush()
                os.fsync(stream.fileno())
            if digest.hexdigest() != assessment['evidence_sha256'][name]:
                raise ValueError('review_evidence_changed')
            files.append(str(target))
        for parent in (directory, directory.parent, directory.parent.parent):
            descriptor = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        assessment = {key: value for key, value in assessment.items() if key != 'evidence_sha256'} | {'evidence_files': files}
        review = self.store.deliver(task_id, agent_id=agent_id, material_file=material_file,
            material_sha256=material_sha256, opinion=opinion, recognition=recognition,
            observations=observations, assessment=assessment)
        return {'task_id': task_id, 'status': 'reviewed', 'review_id': review['id'],
                'evidence_files': json.loads(review['delivery_json'])['assessment']['evidence_files']}

    def _submission_state(self, task):
        submissions = self.store.details(task['id'])['submissions']
        if task['workflow_key'] == 'dealer_temporary_refund':
            for attempt in submissions:
                receipt = json.loads(attempt['result_json'])
                if 'refund_observation' in receipt:
                    del receipt['refund_observation']
                    attempt['result_json'] = encoded(receipt)
        return {'task_id': task['id'], 'status': task['status'], 'submissions': submissions}

    def _finish_submission(self, task, submission_id, status, result, material=None):
        receipt = result | auth_diagnostics.receipt()
        if status == 'submitted' and task['workflow_key'] == 'dealer_temporary_refund':
            evidence = material['dealer_finance_evidence']
            receipt['refund_observation'] = {
                'observed_at': evidence.get('observed_at'),
                'company_code': evidence.get('company_code'),
                'customer_codes': sorted(evidence['customers']),
                'statement_month': evidence.get('statement_month'),
            }
        self.store.finish_submission(submission_id, status, receipt)
        if status == 'submitted':
            result['cleanup'] = retention.cleanup(self.store, execute=True, task_id=task['id'])
        return {'task_id': task['id'], 'status': status, **result}

    @auth_diagnostics.observed
    def submit(self, task_id, *, confirm_write=False, allow_overseas=False, run_id=None):
        with self._writer_lock(), auth_recovery.record_prewrite(self.store, task_id, confirm_write):
            task = self.store.get_task(task_id)
            if run_id is not None and task['last_run_id'] != run_id:
                raise ValueError('task_run_mismatch')
            if task['status'] in {'submitted', 'unknown', 'submitting'}:
                return self._submission_state(task)
            if task['status'] not in {'reviewed', 'preview'}:
                raise ValueError('task_not_reviewable')
            self.store.require_dispatchable(task['last_run_id'])
            from apps.oa.approvals.review import verify_saved_delivery

            self._frozen(task)
            review = self.store.latest_review(task_id)
            verify_saved_delivery(review)
            material = json.loads(task['material_json'])
            recognition = json.loads(review['recognition_json'])
            opinion = review['opinion']
            plan = None
            if task['workflow_key'] == 'overseas_invoice':
                plan = {**business.build_plan(material, recognition), 'remark': opinion}
                if confirm_write and not allow_overseas:
                    raise ValueError('overseas_authorization_required')
            delivery = None
            if task['workflow_key'] in finance_precheck.WORKFLOWS and finance_precheck.load_policy() is not None:
                predictor = self.predictor
                if predictor is None:
                    from apps.oa.approvals.sources.prediction import predict
                    predictor = partial(predict, oa_origin=self.source_policy.attachments.oa_origin)
                forecast = predictor(task['request_id'], refresh=True)
                delivery = forecast['delivery']
                if forecast['finance_precheck']['status'] == 'not_configured':
                    raise ValueError('finance_precheck_configuration_changed')
            if confirm_write and delivery is not None and delivery['action'] == 'blocked':
                raise ValueError(delivery['reason'])
            if not confirm_write:
                self.store.set_status(task_id,"preview")
                return {"task_id":task_id,"status":"preview","review_id":review["id"],"opinion":opinion,
                        **({'delivery': delivery} if delivery is not None else {}),
                        **({"field_plan":plan} if plan is not None else {})}
            current = self._api().pending_rows()
            matches = [row for row in current if occurrence_key(row) == task["occurrence"]]
            if len(matches) != 1:
                raise ValueError("submission_target_changed")
            if task['workflow_key'] == 'dealer_closure':
                from apps.oa.approvals.sources import dealer_closure
                dealer_closure.validate_submission(self._api(), material)
            dealer_finance_context = None
            if task['workflow_key'] in flows.DEALER_FINANCE_KEYS:
                dealer_finance_context = material['dealer_finance_evidence']['submission_context']
                dealer_finance_delivery.validate(self._api(), dealer_finance_context,
                    origins=self.source_policy.attachments)
            if material.get('attachment_read_exception'):
                attachment_exception.recheck(self._api(), material, origins=self.source_policy.attachments)
            writer = self.writer
            if plan is None and writer is None:
                from apps.oa.approvals.sources.writer import build_writer_api
                writer = build_writer_api(source_policy=self.source_policy)
            if delivery is not None and delivery['action'] == 'transfer':
                delivery = writer.prepare_transfer(task['request_id'], delivery)
            if task['auth_recovery_run_id'] == task['last_run_id']:
                auth_recovery.verify_target(self._api(), task, material, matches[0])
            if plan is not None:
                if self.api is None and self.writer is None:
                    from apps.oa.approvals.sources.overseas import build_api
                    read_api = write_api = build_api(source_policy=self.source_policy)
                else:
                    read_api = self._api()
                    write_api = self.writer if self.writer is not None else self.api
            submission = self.store.begin_submission(task_id,review["id"],
                result={'delivery': delivery} if delivery is not None else None)
            try:
                if plan is not None:
                    result = submit_overseas(read_api,write_api,task["request_id"],material,plan,origins=self.source_policy.attachments)
                elif delivery is not None and delivery['action'] == 'transfer':
                    result = writer.transfer_and_verify(task['request_id'], opinion, delivery)
                else:
                    options = {}
                    if (task['workflow_key'] == 'dealer_closure'
                            and material['dealer_closure_evidence']['submission_context']['delivery_kind'] == 'comment'):
                        options['dealer_material'] = material
                    if dealer_finance_context is not None:
                        options['dealer_finance_context'] = dealer_finance_context
                    result = writer.submit_and_verify(task["request_id"],opinion, **options)
            except Exception:
                result = {**receipts.verification_result(False,False,submit_ok=False),"failure_code":"writer_result_unknown"}
            if delivery is not None:
                result['delivery'] = delivery
            status = receipts.submission_status(result)
            return self._finish_submission(task, submission, status, result, material) | {'review_id': review['id']}

    @auth_diagnostics.observed
    def postcheck(self, task_id, *, confirmation_note=None, expected_submission_id=None):
        if confirmation_note is not None and (not isinstance(confirmation_note, str) or not confirmation_note.strip()):
            raise ValueError('confirmation_note_required')
        if (confirmation_note is None) != (expected_submission_id is None):
            raise ValueError('confirmation_submission_required')
        if expected_submission_id is not None and (type(expected_submission_id) is not int or expected_submission_id <= 0):
            raise ValueError('confirmation_submission_required')
        with self._writer_lock():
            task = self.store.get_task(task_id)
            if task["status"] == "submitted":
                return self._submission_state(task)
            if task["status"] not in {"unknown","submitting","submitted"}:
                raise ValueError("submission_not_started")
            from apps.oa.approvals.sources.writer import handled_since
            details = self.store.details(task_id)
            submission = details["submissions"][-1]
            previous_result = json.loads(submission['result_json'])
            delivery = previous_result.get('delivery')
            if delivery is not None and delivery['action'] == 'transfer':
                if confirmation_note is not None:
                    raise ValueError('transfer_confirmation_not_supported')
                from apps.oa.approvals.sources.transfer import verify
                sent_review = next(review for review in details['reviews'] if review['id'] == submission['review_id'])
                result = verify(self._api(), task['request_id'], sent_review['opinion'],
                    submission['started_at'], delivery)
                status = receipts.submission_status(result)
                return self._finish_submission(task, submission['id'], status, result)
            if confirmation_note is not None and submission['id'] != expected_submission_id:
                raise ValueError('confirmation_submission_changed')
            pending_rows = self._api().pending_rows()
            pending = any(str(row.get("request_id")) == task["request_id"] for row in pending_rows)
            handled = None
            material = None
            if task['workflow_key'] == 'dealer_closure':
                material = json.loads(task['material_json'])
                if material['dealer_closure_evidence']['submission_context']['delivery_kind'] == 'comment':
                    from apps.oa.approvals.sources import dealer_closure
                    handled = dealer_closure.feedback_verified(self._api(), material,
                        details['reviews'][-1]['opinion'], submission['started_at'])
            if task['workflow_key'] in flows.DEALER_FINANCE_KEYS:
                material = json.loads(task['material_json'])
                context = material['dealer_finance_evidence']['submission_context']
                pending = dealer_finance_delivery.pending_matches(pending_rows, context)
                if context['delivery_kind'] == 'comment':
                    sent_review = next(review for review in details['reviews'] if review['id'] == submission['review_id'])
                    handled = dealer_finance_delivery.feedback_verified(
                        context, sent_review['opinion'], submission['started_at'])
            if handled is None:
                handled = handled_since(self._api().handled_rows(max_pages=None),task['request_id'],submission['started_at'])
            fields_match = None
            overseas_invoice = task["workflow_key"] == "overseas_invoice"
            original_result = previous_result
            if overseas_invoice:
                original_result = previous_result.get('previous_result', previous_result)
                review = details["reviews"][-1]
                material = json.loads(task["material_json"])
                fields_match = check_overseas_fields(self._api(),task["request_id"],material,business.build_plan(material,json.loads(review["recognition_json"])),
                    origins=self.source_policy.attachments, confirm_pending_node=confirmation_note is not None and not handled)
            result = receipts.verification_result(handled,pending,fields_match=fields_match)
            if confirmation_note is not None and receipts.submission_status(result) != 'submitted':
                if handled or sum(occurrence_key(row) == task['occurrence'] for row in pending_rows) != 1:
                    raise ValueError('confirmation_target_changed')
                if overseas_invoice:
                    business._require(fields_match is True, 'confirmation_fields_unverified')
                    result.update(failure_code=receipts.USER_CONFIRMED_NODE_NOT_SUBMITTED,
                                  confirmation_scope='node_submission')
                else:
                    result['failure_code'] = receipts.USER_CONFIRMED_NOT_WRITTEN
                result.update(confirmation_note=confirmation_note.strip(), previous_result=original_result)
            status = receipts.submission_status(result)
            if overseas_invoice:
                result['previous_result'] = original_result
                if status == 'unknown':
                    result.update({key: original_result[key] for key in ('failure_code', 'response_code')
                                   if key in original_result})
            return self._finish_submission(task, submission['id'], status, result, material)

    def inspect(self, task_id):
        from apps.oa.approvals.client import collection_failure_info

        details = self.store.details(task_id)
        return {**details, **collection_failure_info(self.root, details['task'])}

    def close(self, run_id, *, handoff=False, stop=None):
        result = self.store.close(run_id, handoff=handoff, stop=stop)
        cleanup = retention.cleanup(self.store, execute=True, closed_run_id=run_id)
        return {**result, 'cleanup': self.cleanup_finished_materials(run_id, cleanup)}

    def cleanup_finished_materials(self, run_id, cleanup, *, only_copies=False):
        finished_runtime = batch_materials.cleanup(self.store, execute=True, run_id=run_id, only_copies=only_copies)
        if finished_runtime['collection_tasks'] or finished_runtime['blocked']:
            cleanup['collection_cleanup'] = finished_runtime
        if finished_runtime['batch_copies'] or finished_runtime['unprocessed_copies']:
            cleanup['copy_cleanup'] = finished_runtime
        if 'collection_cleanup' in cleanup or 'copy_cleanup' in cleanup:
            if cleanup['status'] == 'completed' and finished_runtime['status'] in {'partial', 'deferred'}:
                cleanup['status'] = finished_runtime['status']
            with self.store.connection:
                self.store.record_cleanup(run_id, cleanup)
        return cleanup
