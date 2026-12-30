"""Persistent workbench handles for fixed QA runs."""

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager, ExitStack
from threading import Thread
from uuid import uuid4

from manager.pipeline_lock import PipelineBusy, pipeline_lock


ACTIVE = {'queued', 'running'}
RETRY_DELAYS = (15, 60, 300)
BUSY_REASONS = {'pipeline_worker_active', 'execution_resource_busy'}


class WorkflowJobs:
    def __init__(self, database):
        self.database = database

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute('''create table if not exists workflow_jobs (
                    id text primary key, actor text, line text, story_id integer, request text,
                    state text, stage text, result text, artifact_run_id text)''')
                connection.execute('''create table if not exists evidence_access (
                    actor text, story_id integer, run_id text, primary key(actor, story_id, run_id))''')
                yield connection
        finally:
            connection.close()

    def _lock(self, actor, line, story_id):
        key = hashlib.sha256(json.dumps([actor, line, story_id]).encode()).hexdigest()
        return pipeline_lock(self.database.parent / 'workflow-locks' / f'{key}.lock')

    def _get(self, actor, line, *, story_id=None, job_id=None):
        with self.db() as db:
            if job_id:
                row = db.execute('select * from workflow_jobs where actor=? and line=? and id=?',
                                 (actor, line, job_id)).fetchone()
            else:
                row = db.execute('''select * from workflow_jobs where actor=? and line=? and story_id=?
                                  order by rowid desc limit 1''', (actor, line, story_id)).fetchone()
        if row is None:
            return None
        job = dict(row)
        for key in ('result', 'request'):
            job[key] = json.loads(job[key])
        return job

    def _mark_interrupted(self, job):
        if job and job['state'] in ACTIVE:
            result = job['result']
            if job['stage'] == 'execution' and result.get('active_case'):
                for row in result.get('case_details', []):
                    if row['id'] == result['active_case']:
                        row.update(status='blocked', reason='execution_interrupted_check_required')
            result.update(reason='workflow_worker_interrupted', status='interrupted', active_case=None)
            self.update(job, 'interrupted', 'interrupted', result)
            return self._get(job['actor'], job['line'], job_id=job['id'])
        return job

    def get(self, actor, line, *, story_id=None, job_id=None):
        job = self._get(actor, line, story_id=story_id, job_id=job_id)
        if job and job['state'] in ACTIVE:
            try:
                with self._lock(actor, line, job['story_id']):
                    job = self._mark_interrupted(self._get(actor, line, job_id=job['id']))
            except PipelineBusy:
                pass
        return job

    def update(self, job, state, stage, result):
        artifact = result.get('run_id')
        with self.db() as db:
            db.execute('begin immediate')
            saved = db.execute('select result from workflow_jobs where id=?', (job['id'],)).fetchone()
            previous = json.loads(saved['result'])
            if 'case_details' not in result:
                result = {**{key: previous[key] for key in ('case_details', 'tms_results', 'run_id') if key in previous}, **result}
            elif not artifact and previous.get('run_id'):
                observed = {case['id']: case for case in previous.get('case_details', [])
                            if case['status'] in {'passed', 'failed'}}
                details = {case['id']: case for case in result['case_details']}
                details.update(observed)
                result = {**result, 'run_id': previous['run_id'], 'case_details': list(details.values()),
                          'tms_results': previous.get('tms_results', [])}
            db.execute('''update workflow_jobs set state=?,stage=?,result=?,artifact_run_id=coalesce(?,artifact_run_id)
                          where id=?''', (state, stage, json.dumps(result, ensure_ascii=False), artifact, job['id']))
            if artifact:
                db.execute('insert or ignore into evidence_access values (?, ?, ?)',
                           (job['actor'], job['story_id'], artifact))

    def finish(self, job, result, *, automatic=False, confirmed=False):
        # Only resource contention before the pipeline starts is safe to replay.
        completed = result.get('status') in {'completed', 'already_processed'}
        state = 'completed' if completed else 'waiting'
        retries = job['result'].get('retry_count', 0) if automatic else 0
        if not confirmed and result.get('reason') in BUSY_REASONS and retries < len(RETRY_DELAYS):
            state = 'retrying'
            result = {**result, 'retry_at': time.time() + RETRY_DELAYS[retries],
                      'retry_count': retries + 1}
        self.update(job, state, state, result)

    def retry_due(self, worker):
        with self.db() as db:
            rows = db.execute("""select id, actor, line, story_id, result from workflow_jobs
                                 where state='retrying' order by rowid""").fetchall()
        for row in rows:
            if json.loads(row['result'])['retry_at'] <= time.time():
                self.submit(row['actor'], row['line'], row['story_id'], {}, worker,
                            job_id=row['id'], automatic=True)

    def submit(self, actor, line, story_id, request, worker, *, job_id=None, automatic=False):
        lock = ExitStack()
        try:
            lock.enter_context(self._lock(actor, line, story_id))
        except PipelineBusy:
            return self._get(actor, line, story_id=story_id, job_id=job_id)
        try:
            if job_id:
                job = self._mark_interrupted(self._get(actor, line, job_id=job_id))
                if automatic:
                    # Recheck under the same cross-process lock used by manual submissions.
                    if not job or job['state'] != 'retrying' or job['result']['retry_at'] > time.time():
                        return job
                elif not job or job['state'] not in {'waiting', 'interrupted'}:
                    return job
                self.update(job, 'queued', 'queued', {})
            else:
                current = self._mark_interrupted(self._get(actor, line, story_id=story_id))
                if (current and current['state'] in {'waiting', 'interrupted', 'retrying'}
                        and current['result'].get('reason') != 'workflow_inputs_changed'):
                    return current
                job_id = uuid4().hex
                with self.db() as db:
                    db.execute('insert into workflow_jobs values (?,?,?,?,?,?,?,?,?)',
                               (job_id, actor, line, story_id, json.dumps(request), 'queued', 'queued', '{}', None))
                job = self._get(actor, line, job_id=job_id)
            worker_lock = lock.pop_all()

            def run():
                with worker_lock:
                    try:
                        worker(job, request)
                    except Exception:
                        self.update(job, 'interrupted', 'interrupted', {'reason': 'workflow_worker_interrupted'})

            try:
                Thread(target=run, name=f'qa-workflow-{job_id[:8]}', daemon=True).start()
            except Exception:
                worker_lock.close()
                self._mark_interrupted(self._get(actor, line, job_id=job_id))
                raise
            return self._get(actor, line, job_id=job_id)
        finally:
            lock.close()
