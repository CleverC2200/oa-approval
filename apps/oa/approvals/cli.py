from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3

from apps.oa.approvals.client import emit, failure, send, socket_path, query
from apps.oa.approvals import receipts
from apps.oa.approvals.store import REVIEW_SLOTS, REVIEW_SLOT_OPTIONS
from apps.oa.runtime.paths import RUNTIME_ROOT


DEFAULT_ROOT = RUNTIME_ROOT


def main(argv=None):
    parser = argparse.ArgumentParser(description='单轮 SQLite 审批；默认预览，不写 OA。')
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    commands = parser.add_subparsers(dest='operation', required=True)
    prediction = commands.add_parser('predict', help='直接调用 OA API 查询完整节点和流转预测；JSON 保留原始响应，不提交或保存表单',
                                     description='通过 OA API 查询全部节点及办理人，保留完整原始响应，并按私有名单标记财务前置需求及原因。无需浏览器，会生成预测缓存，不提交审批或保存表单。')
    prediction.add_argument('--request-id', required=True)
    prediction.add_argument('--timeout', type=int, default=60, help='取得 API 令牌后，账号及发起人核验、预测轮询和办理人读取的总等待秒数，1–300，默认60')
    prediction.add_argument('--refresh', action='store_true', help='重新计算预测，更新 OA 预测缓存；默认读取或生成现有预测')
    prediction.add_argument('--format', choices=['text', 'json'], default='text')
    cleanup = commands.add_parser('cleanup', help='预览已核实提交的历史材料清理；--execute 执行')
    cleanup.add_argument('--execute', action='store_true')
    cleanup.add_argument('--finished-runtime', action='store_true', help='清理已关闭轮次的采集失败材料和批次副本')
    cleanup.add_argument('--batch-directory', type=Path, help='与 --finished-runtime 合用，限定本轮证据目录')
    history = commands.add_parser('chat-archive-plan', aliases=['anomaly-archive-plan'],
                                  help='用已核验的历史清单预览定时聊天归档')
    history.add_argument('--history-file', type=Path, required=True)
    history.add_argument('--current-thread-id', required=True)
    pending = commands.add_parser('start', aliases=['pending'], help='重新拉取待办并保持前台owner；EOF或finish安全结束')
    pending.add_argument('--workflow', action='append')
    pending.add_argument('--request-id', action='append', help='仅纳入重新拉取待办中匹配的申请，可重复指定')
    pending.add_argument('--limit', type=int, default=20, help='紧凑队列展示数，默认 20，0 只显示统计')
    pending.add_argument('--batch-size', type=int, help='冻结本轮可领取的全局 FIFO 排队前缀数量，独立于展示数')
    pending.add_argument('--review-slots', type=int, choices=REVIEW_SLOT_OPTIONS, help=f'审核并行上限，默认 {REVIEW_SLOTS}')
    pending.add_argument('--full', action='store_true', help='返回全部待办完整数据，忽略 --limit')
    pending.add_argument('--demo', action='store_true', help='仅使用合成 OA 与本地附件，不访问网络')
    pending.add_argument('--hourly', action='store_true', help='按小时调度保护检查启动，仅限固定小时账本或隔离 demo')
    pending.add_argument('--recover-auth-workflow', action='append', help='仅小时轮，按当前自动恢复及写入授权指定流程，可重复')
    pending.add_argument('--stopped-run-file', type=Path, help='精确旧轮及退出核对证据，仅与 --hourly 使用')
    pending.add_argument('--continue-from', help='仅消费指定已关闭轮次的接续，保留流程范围与链内已处理身份')
    pending.add_argument('--retry-failed', choices=['YES'], help='仅按本次明确授权重试 --request-id 指定的失败投递；小时任务默认排除历史失败')
    pending.add_argument('--retry-reviewed', choices=['YES'], help='仅按本次明确授权重新采集并审核 --request-id 指定的未提交预览或意见；保留旧意见')
    pending.add_argument('--recover-request-id', action='append', help='按本次明确授权将指定申请的历史失败纳入接受时间FIFO；可重复指定，接续链内每次投递只重试一次')
    status = commands.add_parser('status', help='只读已有轮次、队列和owner可达性，不刷新OA')
    status.add_argument('--run-id')
    status.add_argument('--full', action='store_true')
    status.add_argument('--view', choices=['batch'], help='紧凑批次范围、Agent 占用和账本验收事实')
    show = commands.add_parser('show', help='只读任务、材料、审核和提交事实，不调用OA')
    show.add_argument('--task-id', type=int, required=True)
    show.add_argument('--full', action='store_true')
    finish = commands.add_parser('finish', help='结束指定轮次；等待当前采集与Writer落盘，不代表业务全部完成')
    finish.add_argument('--run-id', required=True)
    finish.add_argument('--handoff', action='store_true', help='排空后关闭并预留下一轮；返回原生独立对话接续信息')
    finish.add_argument('--require-drained', action='store_true', help='正常收尾前拒绝未结束任务、活动采集/Writer或未核实提交，保留 owner')
    finish.add_argument('--stop-file', type=Path, help='提前结束的结构化原因及证据；业务待核不能冒充读取失败')
    finish.add_argument('--orphaned', action='store_true', help='显式核对后关闭失联轮次；仅写本地事实，不恢复审核或创建接续')
    finish.add_argument('--collection-stopped-note', help='仅与 --orphaned 使用，记录本次人工确认采集进程已停止的授权及核对依据')
    collect = commands.add_parser('collect', help='独立准备当前FIFO的一单，不占审核名额')
    collect.add_argument('--expected-task-id', type=int, required=True)
    collect.add_argument('--include-travel-order-invoices', action='store_true',
                         help='仅对本次明确指定的差旅任务额外采集胜意线上火车订单发票')
    collect.add_argument('--travel-read-exception-file', type=Path, help='本单独立授权的商旅受限读取记录')
    collect.add_argument('--attachment-read-exception-file', type=Path, help='本次授权跳过指定 TPM 附件或小额市场费签核附件的记录')
    copy_materials = commands.add_parser('copy-materials', help='把本轮冻结材料复制到随审批回收的私有目录')
    copy_materials.add_argument('--run-id', required=True)
    copy_materials.add_argument('--task-id', type=int, required=True)
    copy_materials.add_argument('--material-sha256', required=True)
    dispatch_review = commands.add_parser('dispatch-review', help='将完整待审材料派发给当前真实审核Agent')
    dispatch_review.add_argument('--expected-task-id', type=int, required=True)
    dispatch_review.add_argument('--agent-id', required=True)
    dispatch_review.add_argument('--agent-workflow-key', required=True)
    dispatch_review.add_argument('--recognition-file', type=Path)
    deliver = commands.add_parser('deliver', help='原子保存完整审核交付，成功后释放审核名额，不访问OA')
    deliver.add_argument('--task-id', type=int, required=True)
    deliver.add_argument('--agent-id', required=True)
    deliver.add_argument('--material-file', required=True)
    deliver.add_argument('--material-sha256', required=True)
    deliver.add_argument('--opinion-file', type=Path)
    deliver.add_argument('--recognition-file', type=Path)
    deliver.add_argument('--observations-file', type=Path)
    deliver.add_argument('--review-file', type=Path, required=True)
    submit = commands.add_parser('submit', help='消费已保存交付，显式确认时按计划提交或转办并回查')
    submit.add_argument('--task-id', type=int, required=True)
    submit.add_argument('--confirm-write', choices=['YES'])
    submit.add_argument('--allow-overseas', choices=['YES'])
    preview = commands.add_parser('preview', help='预览已保存交付及处理计划，不写OA')
    preview.add_argument('--task-id', type=int, required=True)
    check = commands.add_parser('postcheck', help='仅核对未知提交，不重发')
    check.add_argument('--task-id', type=int, required=True)
    check.add_argument('--confirm-not-written', choices=['YES'], help='记录本次用户明确确认未提交成功，不重发；海外仅确认节点，须核对回填字段一致')
    check.add_argument('--confirmation-note', help='保存本次人工确认的原文及依据；须与 --confirm-not-written YES 同时提供')
    check.add_argument('--expected-submission-id', type=int, help='本次人工确认针对的精确提交尝试ID')
    failed = commands.add_parser('fail', help='登记当前轮活动审核的技术失败，不访问 OA')
    failed.add_argument('--task-id', type=int, required=True)
    failed.add_argument('--reason', required=True)
    failed.add_argument('--review-file', type=Path, help='当前审核未完成或读取失败的绑定证据，不需要编写意见')
    failed.add_argument('--closed-run-id', help='显式核对已关闭最新轮次的写前失败，不恢复审核或访问OA')
    failed.add_argument('--expected-review-id', type=int, help='与--closed-run-id配套，精确核对无提交尝试的待提交意见')
    args = parser.parse_args(argv)
    if args.operation == 'postcheck' and (
            bool(args.confirm_not_written) != bool(args.confirmation_note and args.confirmation_note.strip())
            or bool(args.confirm_not_written) != (args.expected_submission_id is not None)
            or (args.expected_submission_id is not None and args.expected_submission_id <= 0)):
        parser.error('--confirm-not-written YES, a nonempty --confirmation-note and a positive --expected-submission-id must be supplied together')
    if args.operation == 'finish' and args.orphaned and (args.handoff or args.require_drained):
        parser.error('--orphaned cannot use --handoff or --require-drained')
    if args.operation == 'finish' and args.orphaned and args.stop_file:
        parser.error('--stop-file cannot use --orphaned')
    if args.operation == 'finish' and args.collection_stopped_note is not None and (
            not args.orphaned or not args.collection_stopped_note.strip()):
        parser.error('--collection-stopped-note requires --orphaned and a nonempty confirmation')
    if args.operation in {'pending', 'start'} and args.recover_auth_workflow and not args.hourly:
        parser.error('--recover-auth-workflow requires --hourly')
    if args.operation in {'pending', 'start'} and args.stopped_run_file and (not args.hourly or args.continue_from):
        parser.error('--stopped-run-file requires --hourly and cannot replace a continuation')
    if args.operation in {'pending', 'start'} and args.hourly and (args.retry_failed or args.retry_reviewed):
        parser.error('--hourly requires scoped recovery, use --recover-request-id or --recover-auth-workflow')
    if args.operation in {'pending', 'start'} and args.retry_failed and (not args.request_id or args.continue_from):
        parser.error('--retry-failed YES requires --request-id and cannot change a continuation')
    if args.operation in {'pending', 'start'} and args.retry_reviewed and (not args.request_id or args.continue_from):
        parser.error('--retry-reviewed YES requires --request-id and cannot change a continuation')
    if args.operation in {'pending', 'start'} and args.limit < 0:
        parser.error('--limit must be non-negative')
    if args.operation in {'pending', 'start'} and args.batch_size is not None and args.batch_size < 0:
        parser.error('--batch-size must be non-negative')
    if args.operation in {'pending', 'start'} and args.continue_from and (
            args.workflow is not None or args.request_id is not None or args.batch_size is not None):
        parser.error('--continue-from preserves the original selection; omit --workflow, --request-id and --batch-size')
    if args.operation == 'deliver' and not (args.opinion_file or args.recognition_file):
        parser.error('deliver requires --opinion-file or --recognition-file')
    if args.operation == 'fail' and (bool(args.closed_run_id) != (args.expected_review_id is not None)
            or (args.expected_review_id is not None and args.expected_review_id <= 0)):
        parser.error('--closed-run-id and positive --expected-review-id must be supplied together')
    if args.operation == 'fail' and args.closed_run_id and args.review_file:
        parser.error('--review-file cannot change a closed review')
    root = args.root.expanduser().resolve()
    try:
        if args.operation in {'chat-archive-plan', 'anomaly-archive-plan'}:
            from apps.oa.approvals.chat_history import chat_archive_plan

            emit(chat_archive_plan(json.loads(args.history_file.read_text()), args.current_thread_id))
            return 0
        if args.operation == 'predict':
            from apps.oa.approvals import auth_diagnostics
            from apps.oa.approvals.sources import auth
            from apps.oa.approvals.sources.prediction import predict, render_text

            with auth_diagnostics.capture(root, 'predict'):
                result = predict(args.request_id, oa_origin=auth.env('OA_BASE_URL'),
                                 timeout=args.timeout, refresh=args.refresh) | auth_diagnostics.receipt()
            if args.format == 'json':
                emit(result)
            else:
                print(render_text(result), flush=True)
            return 0 if result['complete'] else 1
        if args.operation == 'cleanup':
            from apps.oa.approvals import batch_materials, retention
            from apps.oa.approvals.owner import round_lock
            from apps.oa.approvals.store import Store
            from apps.oa.runtime.paths import PROJECT_ROOT

            if not (root / 'approval.sqlite3').is_file():
                emit({'status': 'not_initialized'})
                return 0
            from contextlib import nullcontext

            if args.batch_directory is not None and not args.finished_runtime:
                parser.error('--batch-directory requires --finished-runtime')
            shared = root.parent if args.finished_runtime and root.name == 'hourly-preaudit' else PROJECT_ROOT / 'runtime'
            lock = round_lock(root, shared_root=shared) if args.execute else nullcontext()
            with lock:
                store = Store(root / 'approval.sqlite3', read_only=not args.execute)
                try:
                    if args.finished_runtime:
                        result = batch_materials.cleanup(store, execute=args.execute, history=True, batch=args.batch_directory)
                    else:
                        result = retention.cleanup(store, execute=args.execute, history=True)
                    emit(result)
                finally:
                    store.connection.close()
            return 1 if result['status'] in {'failed', 'partial'} else 0
        if args.operation in {'pending', 'start'}:
            from apps.oa.approvals import owner

            try:
                return owner.serve(root, demo=args.demo, workflows=args.workflow, limit=args.limit, full=args.full,
                             batch_size=args.batch_size, request_ids=args.request_id, continue_from=args.continue_from,
                             retry_failed=args.retry_failed == 'YES', retry_reviewed=args.retry_reviewed == 'YES',
                             recovery_request_ids=args.recover_request_id, review_slots=args.review_slots,
                             hourly=args.hourly, stopped_run_file=args.stopped_run_file,
                             recover_auth_workflows=args.recover_auth_workflow)
            except BlockingIOError:
                emit({'status': 'already_running'})
                return 0
        if args.operation in {'status', 'show'}:
            result = query(root, args.operation, run_id=getattr(args, 'run_id', None),
                           task_id=getattr(args, 'task_id', None), full=args.full, view=getattr(args, 'view', None))
            emit(result)
            return 0
        if args.operation == 'finish' and args.orphaned:
            from apps.oa.approvals.owner import finish_orphaned

            emit(finish_orphaned(root, args.run_id, collection_stopped_note=args.collection_stopped_note))
            return 0
        if args.operation == 'fail' and args.closed_run_id:
            from apps.oa.approvals.owner import fail_closed_review

            emit(fail_closed_review(root, args.closed_run_id, args.task_id, args.expected_review_id, args.reason))
            return 0
        request = {'operation': args.operation}
        if args.operation == 'collect':
            request['expected_task_id'] = args.expected_task_id
            if args.include_travel_order_invoices:
                request['include_travel_order_invoices'] = True
            if args.travel_read_exception_file:
                request['travel_read_exception'] = json.loads(args.travel_read_exception_file.read_text())
            if args.attachment_read_exception_file:
                exception = json.loads(args.attachment_read_exception_file.read_text())
                if not isinstance(exception, dict):
                    raise ValueError('attachment_read_exception_invalid')
                request['attachment_read_exception'] = exception
        elif args.operation == 'dispatch-review':
            request.update(expected_task_id=args.expected_task_id, agent_id=args.agent_id,
                           agent_workflow_key=args.agent_workflow_key,
                           recognition=json.loads(args.recognition_file.read_text()) if args.recognition_file else None)
        elif args.operation == 'finish':
            request['run_id'] = args.run_id
            request['handoff'] = args.handoff
            request['require_drained'] = args.require_drained
            request['stop'] = json.loads(args.stop_file.read_text()) if args.stop_file else None
        else:
            request['task_id'] = args.task_id
        if args.operation == 'copy-materials':
            request.update(run_id=args.run_id, material_sha256=args.material_sha256)
        if args.operation == 'deliver':
            request.update(agent_id=args.agent_id, material_file=args.material_file, material_sha256=args.material_sha256,
                           opinion=args.opinion_file.read_text() if args.opinion_file else None,
                           recognition=json.loads(args.recognition_file.read_text()) if args.recognition_file else None,
                           observations=json.loads(args.observations_file.read_text()) if args.observations_file else None,
                           review_assessment=json.loads(args.review_file.read_text()))
        if args.operation in {'submit', 'preview'}:
            request.update(confirm_write=getattr(args, 'confirm_write', None) == 'YES',
                           allow_overseas=getattr(args, 'allow_overseas', None) == 'YES')
        if args.operation == 'fail':
            request['reason'] = args.reason
            request['review_assessment'] = json.loads(args.review_file.read_text()) if args.review_file else None
        if args.operation == 'postcheck':
            request['confirmation_note'] = args.confirmation_note if args.confirm_not_written == 'YES' else None
            request['expected_submission_id'] = args.expected_submission_id
        try:
            result = send(root, request)
        except (FileNotFoundError, ConnectionRefusedError):
            if args.operation != 'postcheck':
                raise
            from apps.oa.approvals.owner import postcheck_without_owner

            result = postcheck_without_owner(root, args.task_id, confirmation_note=request['confirmation_note'],
                                             expected_submission_id=request['expected_submission_id'])
        emit(result)
        if args.operation == 'postcheck' and args.confirm_not_written == 'YES' and result.get('failure_code') in {
                receipts.USER_CONFIRMED_NOT_WRITTEN, receipts.USER_CONFIRMED_NODE_NOT_SUBMITTED}:
            return 0
        return 1 if result.get('status') == 'refused' or (result.get('status') == 'failed' and (args.operation != 'fail' or 'error' in result)) else 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        emit(failure(error))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
