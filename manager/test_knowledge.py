"""Local test knowledge and defect regression evidence."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone


def terms(text):
    words = re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]+", text.lower())
    return Counter(token for word in words for token in (
        [word[i:i + 2] for i in range(len(word) - 1)] if re.match(r"[\u3400-\u9fff]", word) else [word]))


class TestKnowledge:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS knowledge (
                    id INTEGER PRIMARY KEY, kind TEXT, title TEXT, content TEXT, source TEXT,
                    UNIQUE(kind,title,source)
                );
                CREATE TABLE IF NOT EXISTS defect_links (
                    knowledge_id INTEGER PRIMARY KEY, source TEXT UNIQUE, story_id INTEGER,
                    case_id INTEGER, executor TEXT, snapshot TEXT
                );
                CREATE TABLE IF NOT EXISTS regression (
                    run_id TEXT PRIMARY KEY, defect_id INTEGER, actor TEXT, target TEXT,
                    story_id INTEGER, case_id INTEGER, status TEXT, checked_at TEXT
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def add(self, kind, title, content, source):
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO knowledge(kind,title,content,source) VALUES (?,?,?,?)
                        ON CONFLICT(kind,title,source) DO UPDATE SET content=excluded.content""",
                       (kind, title, content, source))

    def remember_defect(self, run, receipt):
        """Link a confirmed external bug to its original test without duplicate entries."""
        source = receipt['bug_url']
        snapshot = run.get('case_snapshot') or {}
        title = receipt.get('bug_name') or snapshot.get('case_name') or str(receipt['bug_id'])
        content = json.dumps({'story_id': run['story_id'], 'case_id': run['case_id'],
                              'case': snapshot, 'receipt': receipt}, ensure_ascii=False)
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT knowledge_id FROM defect_links WHERE source=?', (source,)).fetchone()
            if row:
                return row['knowledge_id']
            db.execute("INSERT INTO knowledge(kind,title,content,source) VALUES ('defect',?,?,?) "
                       "ON CONFLICT(kind,title,source) DO UPDATE SET content=excluded.content",
                       (title, content, source))
            entry = db.execute("SELECT id FROM knowledge WHERE kind='defect' AND title=? AND source=?",
                               (title, source)).fetchone()['id']
            db.execute('INSERT INTO defect_links VALUES (?,?,?,?,?,?)',
                       (entry, source, run['story_id'], run['case_id'], run.get('executor', ''),
                        json.dumps(snapshot, ensure_ascii=False)))
            return entry

    def get_defect(self, defect_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT k.*, l.story_id, l.case_id, l.executor, l.snapshot FROM knowledge k "
                             "LEFT JOIN defect_links l ON l.knowledge_id=k.id WHERE k.id=? AND k.kind='defect'", (defect_id,)).fetchone()
            return dict(row) if row else None

    def recent(self, kind=None, limit=30):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT k.*, l.story_id, l.case_id, l.executor FROM knowledge k "
                              "LEFT JOIN defect_links l ON l.knowledge_id=k.id WHERE ? IS NULL OR k.kind=? ORDER BY k.id DESC LIMIT ?",
                              (kind, kind, limit)).fetchall()
            return [dict(row) for row in rows]

    def page(self, kind, page, size=30):
        with closing(self.connect()) as db:
            condition = " WHERE kind=?" if kind else ""
            params = (kind,) if kind else ()
            total = db.execute(f"SELECT count(*) FROM knowledge{condition}", params).fetchone()[0]
            rows = db.execute(f"SELECT * FROM knowledge{condition} ORDER BY id DESC LIMIT ? OFFSET ?",
                              (*params, size, (page - 1) * size)).fetchall()
        return {"entries": [dict(row) for row in rows], "total": total, "page": page, "page_size": size}

    def search(self, query, limit=5):
        query_terms = terms(query[:12000])
        if not query_terms:
            return []
        candidates = []
        for item in self.recent(limit=2000):
            title_hits = query_terms.keys() & terms(item["title"]).keys()
            body_hits = query_terms.keys() & terms(item["content"]).keys()
            score = len(title_hits) * 3 + len(body_hits)
            if score >= 2 or title_hits:
                candidates.append((score, item["id"], item))
        candidates.sort(reverse=True)
        return [{**item, "content": item["content"][:1200]} for _, _, item in candidates[:limit]]

    def record(self, defect_id, actor, target, story_id, case_id, run_id, status):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO regression VALUES (?,?,?,?,?,?,?,?)", (
                run_id, defect_id, actor, target, story_id, case_id, status,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ))

    def regression_history(self, defect_id):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM regression WHERE defect_id=? ORDER BY checked_at DESC LIMIT 30", (defect_id,))]

    def remember_cases(self, output, source):
        data = json.loads(output.read_text(encoding="utf-8-sig"))
        for item in data.get("cases", []):
            title = item.get("title")
            if title:
                self.add("case", title, json.dumps(item, ensure_ascii=False)[:4000], source)
