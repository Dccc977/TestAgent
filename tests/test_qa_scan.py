from datetime import date, datetime

from manager.qa_scan import QAScan, SHANGHAI


def test_scheduled_and_manual_scans_share_iteration_state(tmp_path, monkeypatch):
    calls = []

    def stories(_, iteration_id):
        calls.append(iteration_id)
        return [
            {"story_id": 1, "story_name": "QA", "state_name": "QA 测试中"},
            {"story_id": 2, "story_name": "Release", "state_name": "待上线"},
            {"story_id": 3, "story_name": "Unknown"},
        ]

    monkeypatch.setattr("manager.qa_scan.iteration_stories", stories)
    path = tmp_path / "scan.db"
    matched = []

    def match_commits(rows, scope):
        matched.append(([row["id"] for row in rows], scope))
        return {"repositories": [{"repository": "api"}, {"repository": "web"}]}

    scope = {"line_key": "demo", "iteration": "20991209"}
    scanner = QAScan(path, None, match_commits)
    scanner.schedule(123, date(2099, 12, 9), scope)
    start = datetime(2099, 12, 9, tzinfo=SHANGHAI).timestamp()
    scanner.run_due(start - 1)
    assert not calls
    manual = scanner.scan(123, review_scope=scope)
    assert manual["source"] == "manual" and manual["unknown"] == 1
    assert [row["id"] for row in manual["stories"]] == [1]

    restarted = QAScan(path, None, match_commits)
    restarted.run_due(start)
    restarted.run_due(start + 30)
    assert calls == [123, 123]
    status = restarted.status(123)
    assert status["last_result"]["source"] == "scheduled"
    assert matched == [([1], scope), ([1], scope)]
    assert len(status["last_result"]["commits"]["repositories"]) == 2
    assert status["next_scan"] == "2099-12-09T00:05:00+08:00"
    restarted.schedule(123, None)
    restarted.run_due(start + 600)
    assert calls == [123, 123]
    assert restarted.status(123)["next_scan"] is None
