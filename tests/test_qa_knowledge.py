from manager import result_notification
from manager.test_knowledge import TestKnowledge as KnowledgeLibrary


def test_related_knowledge_is_retrieved_and_defect_regression_is_linked(tmp_path):
    path = tmp_path / "knowledge.sqlite3"
    library = KnowledgeLibrary(path)
    library.add("rule", "入职职位过滤", "缺少监控权限时不显示含监控权限的职位", "PRD")
    library.add("defect", "入职职位误显示", "入职列表暴露了无监控权限的职位", "Bug 123")
    library.add("case", "排课审批", "督导审批和课时核对", "用例平台")
    matches = library.search("入职职位按监控权限过滤")
    assert [item["kind"] for item in matches] == ["rule", "defect"]
    defect_id = matches[1]["id"]
    library.record(defect_id, "feishu:tester", "app", 100, 101, "run-1", "running")
    library.record(defect_id, "feishu:tester", "app", 100, 101, "run-1", "passed")
    runs = KnowledgeLibrary(path).regression_history(defect_id)
    assert len(runs) == 1 and runs[0]["status"] == "passed" and runs[0]["case_id"] == 101


def test_progress_notification_only_targets_current_qa_owners():
    result = result_notification.testing_recipients({"dev_owners": [{"email": "dev@example.test"}], "qa_owners": [
        {"name": "QA", "email": "qa@example.test"},
        {"name": "Former QA", "email": "former@example.test", "resign": True},
    ]})
    assert result == [{"name": "QA", "email": "qa@example.test"}]
