"""Read QA nodes from the TmsClient mirror of Feishu requirements."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock

from tools.tms_case_api import TmsClient


QA_STATES = frozenset({"测试中", "QA测试", "QA测试中", "QA测试进行中"})


def is_qa_state(value, states=QA_STATES):
    return "".join(str(value or "").split()) in states


SHANGHAI = timezone(timedelta(hours=8))
SCAN_INTERVAL = 300


def iteration_stories(settings, iteration_id):
    tms = TmsClient(settings)
    try:
        stories = {}
        for page in range(1, 51):
            result = tms.request("POST", "/stories/search",
                                 body={"iteration": [iteration_id], "page": page, "page_size": 100})
            for row in result["stories"]:
                stories[row["story_id"]] = row
            if page >= result["total_pages"]:
                return list(stories.values())
        raise ValueError("用例平台需求超过加载上限")
    finally:
        tms.close()


class QAScan:
    def __init__(self, path, settings, match_commits=None):
        self.path = path
        self.settings = settings
        self.match_commits = match_commits
        self._lock = Lock()
        with closing(self._db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS qa_scan (
                       iteration_id INTEGER PRIMARY KEY, start_date TEXT, next_scan REAL,
                       last_result TEXT)""")
            columns = {column[1] for column in db.execute("PRAGMA table_info(qa_scan)")}
            if "review_scope" not in columns:
                db.execute("ALTER TABLE qa_scan ADD COLUMN review_scope TEXT")

    def _db(self):
        return sqlite3.connect(self.path, timeout=10)

    def status(self, iteration_id):
        with closing(self._db()) as db:
            row = db.execute("SELECT start_date, next_scan, last_result FROM qa_scan WHERE iteration_id=?",
                             (iteration_id,)).fetchone()
        start, due, result = row or (None, None, None)
        return {"start_date": start, "next_scan": datetime.fromtimestamp(due, SHANGHAI).isoformat() if due else None,
                "last_result": json.loads(result) if result else None}

    def schedule(self, iteration_id, start_date: date | None, review_scope=None):
        due = datetime.combine(start_date, time.min, SHANGHAI).timestamp() if start_date else None
        if due is not None:
            due = max(due, datetime.now(SHANGHAI).timestamp())
        with closing(self._db()) as db, db:
            db.execute("""INSERT INTO qa_scan(iteration_id, start_date, next_scan, review_scope) VALUES (?, ?, ?, ?)
                       ON CONFLICT(iteration_id) DO UPDATE SET start_date=excluded.start_date,
                       next_scan=excluded.next_scan,
                       review_scope=COALESCE(excluded.review_scope, qa_scan.review_scope)""",
                       (iteration_id, start_date.isoformat() if start_date else None, due,
                        json.dumps(review_scope) if review_scope else None))
        return self.status(iteration_id)

    def scan(self, iteration_id, source="manual", review_scope=None):
        with self._lock:
            return self._scan(iteration_id, source, review_scope)

    def _scan(self, iteration_id, source, review_scope=None):
        result = {"checked_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"), "source": source}
        try:
            stories = iteration_stories(self.settings, iteration_id)
            unknown = sum(not str(row.get("state_name") or "").strip() for row in stories)
            result.update(total=len(stories), unknown=unknown, stories=[
                {"id": row["story_id"], "name": row["story_name"], "state": row["state_name"]}
                for row in stories if is_qa_state(row.get("state_name"))
            ])
        except Exception:
            result["error"] = "扫描失败，请检查用例平台连接或令牌"
        if review_scope:
            result["review_scope"] = review_scope
            if result.get("stories") and self.match_commits:
                try:
                    result["commits"] = self.match_commits(result["stories"], review_scope)
                except Exception as exc:
                    logging.getLogger(__name__).warning("QA commit matching failed: %s", type(exc).__name__)
                    result["commits"] = {"error": "提交匹配失败，请检查飞书需求文档和代码迭代配置"}
        with closing(self._db()) as db, db:
            db.execute("""INSERT INTO qa_scan(iteration_id, last_result, review_scope) VALUES (?, ?, ?)
                       ON CONFLICT(iteration_id) DO UPDATE SET last_result=excluded.last_result,
                       review_scope=COALESCE(qa_scan.review_scope, excluded.review_scope)""",
                       (iteration_id, json.dumps(result, ensure_ascii=False),
                        json.dumps(review_scope) if review_scope else None))
        return result

    def run_due(self, now=None):
        now = datetime.now(SHANGHAI).timestamp() if now is None else now
        if not self._lock.acquire(blocking=False):
            return
        try:
            with closing(self._db()) as db, db:
                row = db.execute("SELECT iteration_id, review_scope FROM qa_scan WHERE next_scan <= ? ORDER BY next_scan LIMIT 1",
                                 (now,)).fetchone()
                if row is None:
                    return
                iteration_id, scope = row
                claimed = db.execute("UPDATE qa_scan SET next_scan=? WHERE iteration_id=? AND next_scan <= ?",
                                     (now + SCAN_INTERVAL, iteration_id, now)).rowcount
            if claimed:
                self._scan(iteration_id, "scheduled", json.loads(scope) if scope else None)
        finally:
            self._lock.release()
