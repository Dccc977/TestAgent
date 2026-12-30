"""Feishu review notification links and durable private reply jobs."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


REVIEW_THREADS_DB = Path(__file__).resolve().parents[1] / 'results' / 'feishu_review_threads.sqlite3'


class ReviewThreads:
    def __init__(self, path=REVIEW_THREADS_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS review_messages (
                    app_id TEXT, message_id TEXT, chat_id TEXT NOT NULL, context TEXT NOT NULL,
                    PRIMARY KEY(app_id, message_id));
                CREATE TABLE IF NOT EXISTS review_jobs (
                    app_id TEXT, message_id TEXT, chat_id TEXT NOT NULL, context TEXT NOT NULL,
                    result TEXT, sent INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(app_id, message_id));
                CREATE TABLE IF NOT EXISTS review_cache (
                    cache_key TEXT PRIMARY KEY, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS review_ignored (
                    app_id TEXT, original_id TEXT, issue INTEGER,
                    PRIMARY KEY(app_id, original_id, issue));
            ''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(review_jobs)')}
            if 'command' not in columns:
                db.execute("ALTER TABLE review_jobs ADD COLUMN command TEXT NOT NULL DEFAULT ''")
            if 'original_id' not in columns:
                db.execute("ALTER TABLE review_jobs ADD COLUMN original_id TEXT NOT NULL DEFAULT ''")
            if 'sender_id' not in columns:
                db.execute("ALTER TABLE review_jobs ADD COLUMN sender_id TEXT NOT NULL DEFAULT ''")
            if 'received_at' not in columns:
                db.execute("ALTER TABLE review_jobs ADD COLUMN received_at REAL NOT NULL DEFAULT 0")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def remember(self, app_id, message_id, chat_id, context):
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO review_messages VALUES(?,?,?,?)',
                       (app_id, message_id, chat_id, json.dumps(context, ensure_ascii=False)))

    def enqueue(self, app_id, message_id, chat_id, original_ids, sender_id='', command=''):
        identities = (chat_id, f'sender:{sender_id}')
        with self.db() as db:
            row = None
            if original_ids:
                for original in original_ids:
                    row = db.execute('SELECT message_id,context FROM review_messages WHERE app_id=? AND message_id=? AND chat_id IN (?,?)',
                                     (app_id, original, *identities)).fetchone()
                    if row is not None:
                        break
            else:
                candidates = {}
                for candidate in db.execute('SELECT message_id,context FROM review_messages WHERE app_id=? AND chat_id IN (?,?) ORDER BY rowid DESC',
                                            (app_id, *identities)):
                    context = json.loads(candidate['context'])
                    scope = tuple(context[key] for key in ('line', 'repository', 'story_id', 'branch'))
                    candidates.setdefault(scope, candidate)
                    if len(candidates) > 1:
                        return False
                row = next(iter(candidates.values()), None)
            if row is None:
                return False
            original_id = json.loads(row['context']).get('original_id', row['message_id'])
            return bool(db.execute('''INSERT OR IGNORE INTO review_jobs
                (app_id,message_id,chat_id,context,command,original_id,sender_id,received_at)
                VALUES(?,?,?,?,?,?,?,?)''',
                (app_id, message_id, chat_id, row['context'], command, original_id, sender_id, time.time())).rowcount)

    def ignore_issues(self, job, issues=()):
        identity = (job['app_id'], job['original_id'])
        with self.db() as db:
            if job['original_id']:
                db.executemany('INSERT OR IGNORE INTO review_ignored VALUES(?,?,?)',
                               ((*identity, issue) for issue in issues))
            return {row['issue'] for row in db.execute('SELECT issue FROM review_ignored WHERE app_id=? AND original_id=?', identity)}

    def enqueue_command(self, app_id, message_id, chat_id, context, command):
        """Queue an already-authorized command without changing Review reply scopes."""
        with self.db() as db:
            return bool(db.execute('''INSERT OR IGNORE INTO review_jobs
                (app_id,message_id,chat_id,context,command,original_id) VALUES(?,?,?,?,?,?)''',
                (app_id,message_id,chat_id,json.dumps(context,ensure_ascii=False),command,message_id)).rowcount)

    def current_context(self, job):
        with self.db() as db:
            row = db.execute('SELECT context FROM review_messages WHERE app_id=? AND message_id=?',
                             (job['app_id'], job['original_id'])).fetchone()
        return json.loads(row['context'] if row else job['context'])

    def status(self, app_id, original_id):
        """Keep a developer decision separate from a verified code fix, within one notification."""
        with self.db() as db:
            message = db.execute('SELECT context FROM review_messages WHERE app_id=? AND message_id=?',
                                 (app_id, original_id)).fetchone()
            if not message:
                return None
            context = json.loads(message['context'])
            ignored = {row['issue'] for row in db.execute(
                'SELECT issue FROM review_ignored WHERE app_id=? AND original_id=?', (app_id, original_id))}
            jobs = [dict(row) for row in db.execute('''SELECT message_id,command,result,sent,sender_id,received_at
                FROM review_jobs WHERE app_id=? AND original_id=? ORDER BY rowid''', (app_id, original_id))]
        checks = {row['index']: row for row in context.get('code_checks', [])}
        issues = []
        for index, finding in enumerate(context.get('findings', []), 1):
            check = checks.get(index)
            if check and (check.get('title') != finding['title'] or
                          check.get('path') != (finding.get('path') or finding.get('code_path'))):
                check = None
            status = '无需修改' if index in ignored else (check['status'] if check else '待核实')
            issues.append({'index': index, 'title': finding['title'], 'status': status,
                           'code_check': check})
        return {'story_id': context.get('story_id'), 'repository': context.get('repository'),
                'branch': context.get('branch'), 'title': context.get('title'), 'original_id': original_id,
                'issues': issues, 'replies': jobs}

    def statuses(self, app_id, story_id, repository=None):
        """Return each original discussion separately; never merge different recipients or branches."""
        with self.db() as db:
            contexts = db.execute('SELECT message_id,context FROM review_messages WHERE app_id=? ORDER BY rowid DESC',
                                  (app_id,)).fetchall()
        ids = []
        for row in contexts:
            context = json.loads(row['context'])
            if (context.get('story_id') == story_id and context.get('kind') != 'project_schedule'
                    and (repository is None or context.get('repository') == repository)):
                original = context.get('original_id', row['message_id'])
                if original not in ids:
                    ids.append(original)
        return [status for original in ids if (status := self.status(app_id, original)) is not None]

    def next_job(self, app_id):
        with self.db() as db:
            now = time.time()
            row = db.execute('''UPDATE review_jobs SET next_attempt=? WHERE rowid=(
                                SELECT rowid FROM review_jobs WHERE app_id=? AND sent=0 AND next_attempt<=?
                                ORDER BY rowid LIMIT 1) RETURNING *''', (now + 1800, app_id, now)).fetchone()
        return dict(row) if row else None

    def save_result(self, job, result, context):
        payload = json.dumps(context, ensure_ascii=False)
        with self.db() as db:
            db.execute('UPDATE review_jobs SET result=?, context=? WHERE app_id=? AND message_id=?',
                       (result, payload, job['app_id'], job['message_id']))
            db.execute('UPDATE review_messages SET context=? WHERE app_id=? AND message_id=?',
                       (payload, job['app_id'], job['original_id']))

    def delivery(self, job, sent):
        with self.db() as db:
            db.execute('UPDATE review_jobs SET sent=?, next_attempt=? WHERE app_id=? AND message_id=?',
                       (int(sent), time.time() + 60, job['app_id'], job['message_id']))

    def cached(self, key):
        with self.db() as db:
            row = db.execute('SELECT result FROM review_cache WHERE cache_key=?', (key,)).fetchone()
        return json.loads(row['result']) if row else None

    def cache(self, key, result):
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO review_cache VALUES(?,?)', (key, json.dumps(result, ensure_ascii=False)))
