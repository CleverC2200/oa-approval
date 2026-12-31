import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from apps.oa.approvals.owner import require_production_main
from apps.oa.runtime.paths import PROJECT_ROOT


REPO = 'CleverC2200/oa-approval'
HOME = Path.home() / '.local/state/oa-feedback'


def run(*args):
    result = subprocess.run(args, cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed ({result.returncode})')
    return result.stdout.strip()


def github(path):
    return json.loads(run('gh', 'api', f'repos/{REPO}/{path}'))


def pages(path):
    data = run('gh', 'api', f'repos/{REPO}/{path}', '--paginate', '--slurp')
    return [row for page in json.loads(data) for row in page]


def index_feedback(items, comments, pulls, group):
    issues = {}
    for item in items:
        if 'pull_request' in item or 'oa-feedback-intake:v1' not in (item['body'] or ''):
            continue
        issues[item['number']] = dict(state=item['state'], updated=item['updated_at'],
                                     labels=[label['name'] for label in item['labels']],
                                     sources=[], open_prs=[], merged_prs=[])
    parents = {}
    for entry in [*items, *comments]:
        number = entry.get('number') or int(entry['issue_url'].split('/')[-1])
        if number not in issues:
            continue
        body = entry['body'] or ''
        for source in re.findall(r'oa-feedback-source:lark:' + re.escape(group) + r':(om_\w+)', body):
            if source not in issues[number]['sources']:
                issues[number]['sources'].append(source)
        for parent in re.findall(r'oa-feedback-source:github:' + re.escape(REPO) + r'/issues/(\d+):', body):
            parents[number] = int(parent)
    for child, parent in parents.items():
        issues[child]['parent'] = parent
        issues[child]['direct_sources'] = issues[child]['sources'].copy()
        issues[child]['internal'] = not issues[child]['sources']
        issues[child]['sources'] = sorted(set(issues[child]['sources'] + issues[parent]['sources']))
    for pr in pulls:
        if not pr['merged_at'] and pr['state'] != 'open':
            continue
        text = ' '.join((pr['title'], pr['body'] or '', pr['head']['ref']))
        for number in {int(n) for n in re.findall(r'(?:#|issues/|issue-|oa-)(\d+)\b', text)} & issues.keys():
            issues[number]['merged_prs' if pr['merged_at'] else 'open_prs'].append(pr['number'])
    by_source = {}
    for number, ticket in issues.items():
        for source in task_sources(ticket):
            by_source.setdefault(source, set()).add(number)
    for number, ticket in issues.items():
        ticket['related'] = sorted({other for source in task_sources(ticket) for other in by_source[source]} - {number})
    return issues


def task_sources(ticket):
    return ticket.get('direct_sources') or ticket['sources']


def ledger(directory):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    db = sqlite3.connect(directory / 'feedback.sqlite3', timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS claims(
            issue INTEGER PRIMARY KEY, session TEXT NOT NULL, branch TEXT NOT NULL,
            claimed TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS sessions(
            issue INTEGER, session TEXT, branch TEXT, PRIMARY KEY(issue, session, branch));
        CREATE TABLE IF NOT EXISTS followups(
            source TEXT PRIMARY KEY, topic TEXT, need TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS deliveries(
            source TEXT, issue INTEGER, pr INTEGER, version TEXT, result TEXT NOT NULL,
            sent TEXT DEFAULT CURRENT_TIMESTAMP, handoff TEXT, reply TEXT, accepted TEXT,
            PRIMARY KEY(source,issue,pr));
    """)
    return db


def require_later_reply(db, route, source, issue, prs, message_id):
    records = db.execute('SELECT pr,reply FROM deliveries WHERE source=? AND issue=?', (source, issue))
    replies = {row['pr']: row['reply'] for row in records if row['reply']}
    if not prs or not set(prs).issubset(replies):
        raise ValueError('prior_delivery_unverified')
    _, answers = thread(route, source)
    human = thread(route, source, human=message_id)
    earlier = {m['message_id'] for m in answers
               if int(m['thread_message_position']) < int(human['thread_message_position'])}
    if any(replies[pr] not in earlier for pr in prs):
        raise ValueError('later_human_reply_required')


def claim(db, number, ticket, session, branch, *, issues=None, route=None, followup=None):
    if ticket['state'] != 'open' or ticket['open_prs'] or (ticket['merged_prs'] and not followup):
        raise ValueError('existing_or_closed_work')
    for other in ticket.get('related', ()):
        if issues and issues[other]['open_prs']:
            raise ValueError(f'same_source_pull_request:{other}')
    if not session.strip() or not branch.startswith('codex/'):
        raise ValueError('isolated_session_required')
    if followup:
        source, message = followup
        if source not in task_sources(ticket):
            raise ValueError('prior_delivery_unverified')
        require_later_reply(db, route, source, number, ticket['merged_prs'], message)
    with db:
        db.execute('BEGIN IMMEDIATE')
        for active in db.execute('SELECT issue,session,branch FROM claims'):
            if active['issue'] in ticket.get('related', ()) and (active['session'], active['branch']) != (session, branch):
                raise ValueError(f"same_source_in_progress:{active['issue']}")
        db.execute('INSERT OR IGNORE INTO claims(issue,session,branch) VALUES(?,?,?)', (number, session, branch))
        row = db.execute('SELECT * FROM claims WHERE issue=?', (number,)).fetchone()
        if (row['session'], row['branch']) != (session, branch):
            raise ValueError('already_claimed')
        db.execute('INSERT OR IGNORE INTO sessions VALUES(?,?,?)', (number, session, branch))
        return dict(row)


def release_proof(pr):
    require_production_main()
    merged = github(f'pulls/{pr}')
    if not merged['merged'] or merged['base']['ref'] != 'main':
        raise ValueError('not_merged_to_main')
    run('git', 'merge-base', '--is-ancestor', merged['merge_commit_sha'], 'HEAD')
    sha = run('git', 'rev-parse', 'HEAD')
    runs = github(f'actions/runs?branch=main&event=push&head_sha={sha}')['workflow_runs']
    if not any(r['head_sha'] == sha and r['name'] == 'quality' and r['conclusion'] == 'success' for r in runs):
        raise ValueError('main_ci_unverified')
    if run('git', 'rev-parse', 'HEAD') != sha:
        raise ValueError('production_changed')
    return sha


def lark(route, role, command, *args):
    payload = json.loads(run('lark-cli', '--profile', route['profile'], 'im', command, '--as', role, *args))
    if not payload['ok'] or payload['identity'] != role or payload['data'].get('has_more'):
        raise ValueError('unverified_lark_response')
    return payload['data']


def thread(route, source, *, human=None):
    original, = lark(route, 'bot', '+messages-mget', '--message-ids', source, '--no-reactions')['messages']
    if (original['chat_id'] != route['group'] or original['deleted'] or original['message_id'] != source
            or original.get('thread_message_position') != '-1' or original['sender'].get('is_agent')):
        raise ValueError('invalid_original')
    messages = lark(route, 'bot', '+threads-messages-list', '--thread', original['thread_id'],
                    '--page-all', '--no-reactions')['messages']
    def member(message):
        sender = message['sender']
        return (not message['deleted'] and message['chat_id'] == route['group']
                and message['thread_id'] == original['thread_id'] and sender.get('is_agent') is False
                and sender.get('sender_type') == 'user' and sender['id'] != route['agent'])

    if not any(m['message_id'] == source and member(m) for m in messages):
        raise ValueError('human_thread_root_missing')
    if human:
        response, = [m for m in messages if m['message_id'] == human and member(m)]
        return response
    return original['thread_id'], [m for m in messages if not m['deleted'] and m['chat_id'] == route['group']
                                   and m['thread_id'] == original['thread_id'] and m['sender']['id'] == route['agent']
                                   and m['sender'].get('is_agent') and m['message_id'] != source]


def delegate(route, source, topic, result, version, key):
    identity = json.loads(run('lark-cli', '--profile', route['profile'], 'auth', 'status', '--verify', '--json'))
    if not identity['verified'] or identity['identities']['user']['openId'] != route['operator']:
        raise ValueError('unexpected_delegate_operator')
    messages = lark(route, 'user', '+messages-mget', '--message-ids', route['identity_receipt'],
                    '--no-reactions')['messages']
    if not any(m['chat_id'] == route['private'] and m['sender']['id'] == route['agent']
               and not m['deleted'] and m['message_id'] == route['identity_receipt'] for m in messages):
        raise ValueError('private_recipient_unverified')
    proof = f'生产已同步 {version}，主线检查与门禁通过' if version else '只读核查已确认结论'
    text = (f'请豆八哥按现有 OA 反馈规则处理一次交付。{proof}。群 {route["group"]}，原话题 {topic}，首帖 {source}。'
            '先核对上下文与代发回执，已有同一结果不重复发。仅以豆八哥身份在原话题回复以下正文一次，'
            '发送后读回并私下返回消息 ID。结果未知只回查。不要派修或执行审批。\n' + result)
    sent = lark(route, 'user', '+messages-send', '--chat-id', route['private'], '--text', text,
                '--idempotency-key', key)
    if sent['chat_id'] != route['private']:
        raise ValueError('unexpected_private_chat')
    return sent['message_id']


def deliver(db, route, source, issue, pr, result, *, send=False, receipt=None):
    if not result or not result.strip() or not re.fullmatch(r'om_\w+', source):
        raise ValueError('invalid_delivery')
    key = (source, issue, pr)
    where = 'WHERE source=? AND issue=? AND pr=?'
    row = db.execute(f'SELECT * FROM deliveries {where}', key).fetchone()
    if row and row['result'] != result:
        raise ValueError('different_result_review_existing_delivery')
    topic, replies = thread(route, source)
    matches = [m['message_id'] for m in replies if m['content'].strip() == result]
    if len(matches) > 1 or (receipt and matches != [receipt]) or (row and row['reply'] and matches != [row['reply']]):
        raise ValueError('receipt_mismatch')
    if not matches:
        if row:
            return {'status': 'awaiting_receipt', 'topic': topic}
        if not pr and re.search('上线|生效|发布|部署', result):
            raise ValueError('production_proof_required')
        if len(result) > 80 or re.search(r'@|https?://|#\d+|[\r\n]', result, re.I):
            raise ValueError('business_text_required')
        if not send:
            return {'status': 'preview', 'topic': topic}
    version = row['version'] if row else release_proof(pr) if pr else None
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not matches and db.execute(
                'SELECT 1 FROM deliveries WHERE source=? AND (result=? OR (pr=? AND pr>0))',
                (source, result, pr)).fetchone():
            return {'status': 'awaiting_receipt'}
        inserted = db.execute('INSERT OR IGNORE INTO deliveries(source,issue,pr,version,result) VALUES(?,?,?,?,?)',
                              (*key, version, result)).rowcount
        if matches:
            changed = db.execute(f'UPDATE deliveries SET reply=? {where} AND result=?',
                                 (matches[0], *key, result)).rowcount
            if not changed:
                raise ValueError('concurrent_delivery_conflict')
            return {'status': 'confirmed', 'reply': matches[0]}
    if not inserted:
        return {'status': 'awaiting_receipt'}
    request = hashlib.sha256(repr(key).encode()).hexdigest()[:40]
    handoff = delegate(route, source, topic, result, version, request)
    with db:
        db.execute(f'UPDATE deliveries SET handoff=? {where}', (handoff, *key))
    return {'status': 'awaiting_receipt', 'handoff': handoff}


def audit(db, route, issues):
    for row in db.execute('SELECT * FROM deliveries WHERE reply IS NULL').fetchall():
        deliver(db, route, row['source'], row['issue'], row['pr'], row['result'])
    receipts = [dict(row) for row in db.execute(
        'SELECT source,issue,pr,version,sent,handoff,reply,accepted FROM deliveries')]
    alerts = []
    by_source = {}
    for record in receipts:
        by_source.setdefault(record['source'], []).append(record)
    topics = {}
    now = datetime.now(timezone.utc)
    for number, ticket in issues.items():
        if len(ticket['open_prs']) > 1 or (ticket['open_prs'] and ticket['merged_prs']):
            alerts.append(['check_duplicate', number])
        if ticket['state'] == 'open' and (now - datetime.fromisoformat(ticket['updated'])).days >= 1:
            alerts.append(['pending_over_24h', number])
        for source in task_sources(ticket):
            topic = topics.setdefault(source, dict(issues={}, receipts=by_source.get(source, []), compare=[]))
            topic['issues'][number] = {k: ticket[k] for k in ('state', 'open_prs', 'merged_prs', 'parent', 'internal')
                                       if k in ticket}
            if ticket.get('internal'):
                continue
            for pr in ticket['merged_prs']:
                if any(r['issue'] == number and r['pr'] == pr for r in topic['receipts']):
                    continue
                candidates = [r for r in topic['receipts'] if r['reply'] and r['pr'] and r['version']
                              and (r['issue'] == number or r['pr'] == pr
                                   or issues.get(r['issue'], {}).get('parent') == number
                                   or ticket.get('parent') == r['issue'])]
                if candidates:
                    topic['compare'].append(dict(issue=number, pr=pr, replies=sorted({r['reply'] for r in candidates})))
                else:
                    alerts.append(['check_release_and_reply', number, pr, source])
    claims = [dict(row) for row in db.execute('SELECT * FROM claims')]
    sessions = [dict(row) for row in db.execute('SELECT * FROM sessions')]
    for records, rows in [('claims', claims), ('sessions', sessions)]:
        for row in rows:
            for source in task_sources(issues.get(row['issue'], {'sources': []})):
                topics[source]['issues'][row['issue']].setdefault(records, []).append(row['session'])
    for source, topic in topics.items():
        if topic['compare']:
            alerts.append(['compare_existing_receipt', source])
    for row in receipts:
        if not row['reply']:
            alerts.append(['verify_only_no_resend', row['issue'], row['source']])
    for row in claims:
        if db.execute("SELECT datetime(?, '+1 day') <= CURRENT_TIMESTAMP", (row['claimed'],)).fetchone()[0]:
            alerts.append(['check_session', row['issue']])
    followups = [dict(row) for row in db.execute('SELECT * FROM followups')]
    return dict(topics=topics, issues=issues, claims=claims, sessions=sessions, deliveries=receipts, followups=followups, alerts=alerts)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('audit').add_argument('--topics', action='store_true')
    follow = commands.add_parser('follow')
    follow.add_argument('--source', required=True)
    follow.add_argument('--need', required=True)
    for name in ('claim', 'release'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--issue', required=True, type=int)
        cmd.add_argument('--session', required=True)
        if name == 'claim':
            cmd.add_argument('--followup', nargs=2, metavar=('SOURCE', 'MESSAGE'))
    for name in ('deliver', 'accept'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--issue', type=int, required=True)
        cmd.add_argument('--source', required=True)
        kind = cmd.add_mutually_exclusive_group(required=True)
        kind.add_argument('--pr', type=int)
        kind.add_argument('--finding', action='store_true')
        if name == 'deliver':
            cmd.add_argument('--text', required=True)
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument('--send', action='store_true')
            mode.add_argument('--receipt')
        else:
            cmd.add_argument('--message', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    config = HOME / 'route.json'
    if config.is_symlink() or config.stat().st_mode & 0o077:
        raise ValueError('private_route_required')
    route = json.loads(config.read_text())
    issues = index_feedback(pages('issues?state=all&per_page=100'), pages('issues/comments?per_page=100'),
                            pages('pulls?state=all&per_page=100'), route['group'])
    with closing(ledger(HOME)) as db:
        if args.action == 'audit':
            result = audit(db, route, issues)
            if args.topics:
                return dict(topics=result['topics'], alerts=result['alerts'])
            del result['topics']
            return result
        if args.action == 'follow':
            topic, _ = thread(route, args.source)
            with db:
                if args.need == 'done':
                    return {'removed': db.execute('DELETE FROM followups WHERE source=?', (args.source,)).rowcount}
                db.execute('INSERT OR REPLACE INTO followups(source,topic,need) VALUES(?,?,?)',
                           (args.source, topic, args.need))
                return {'tracked': topic}
        if args.action == 'claim':
            return claim(db, args.issue, issues[args.issue], args.session, run('git', 'branch', '--show-current'),
                         issues=issues, route=route, followup=args.followup)
        if args.action == 'release':
            with db:
                return {'released': db.execute('DELETE FROM claims WHERE issue=? AND session=?',
                                                (args.issue, args.session)).rowcount}
        if args.pr is not None and args.pr <= 0:
            raise ValueError('invalid_pr')
        if args.issue or args.pr:
            ticket = issues[args.issue]
            if args.source not in task_sources(ticket) or (args.pr is not None and args.pr not in ticket['merged_prs']):
                raise ValueError('unlinked_source_or_pr')
        if args.action == 'deliver':
            return deliver(db, route, args.source, args.issue, args.pr or 0, args.text.strip(),
                           send=args.send, receipt=args.receipt)
        key = (args.source, args.issue, args.pr or 0)
        require_later_reply(db, route, args.source, args.issue, [args.pr or 0], args.message)
        with db:
            return {'accepted': db.execute(
                'UPDATE deliveries SET accepted=? WHERE source=? AND issue=? AND pr=? AND accepted IS NULL',
                (args.message, *key)).rowcount}


if __name__ == '__main__':
    print(json.dumps(main(), ensure_ascii=False, indent=2))
