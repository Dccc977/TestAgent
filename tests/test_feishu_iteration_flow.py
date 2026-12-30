"""产品迭代读取配置和用例平台审批发布边界。"""

from config import Settings
from manager.catalog import BusinessCatalog
from manager.feishu_watch import check_once
from manager.store import TaskStore
from models.schemas import TestCase as Case
from tools.tms import TmsPlatform
from tools import feishu_oauth


def test_business_line_and_repositories_are_editable(tmp_path):
    catalog = BusinessCatalog(tmp_path / "lines.json")
    root = "https://example.feishu.cn/wiki/DemoIterationRoot"
    line = {"key": "DEMO", "name": "示例产品线", "iteration_root_url": root}
    catalog.upsert_line(**line)
    repo = {"name": "demo", "git_url": "https://git.example.test/team/demo.git",
            "local_path": str(tmp_path / "demo")}
    catalog.upsert_repository("DEMO", **repo)
    listed = catalog.list()
    assert listed[0]["repositories"] == [repo]
    line["name"] = "DEMO 测试"
    catalog.upsert_line(**line)
    assert BusinessCatalog(tmp_path / "lines.json").list()[0]["name"] == "DEMO 测试"


def test_iteration_scan_reads_once_and_does_not_queue_tms_write(tmp_path, monkeypatch):
    settings = Settings(MANAGER_DATABASE_URL="sqlite:///" + (tmp_path / "tasks.db").as_posix())
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    root = "https://example.feishu.cn/wiki/DemoIterationRoot"
    store.create_iteration_watch({"project_id": "DEMO", "root_url": root, "iteration": "latest",
                                  "design_urls": [], "git_ref": "HEAD", "code_path": ".",
                                  "kind": "read", "platform_backend": "tms"})
    doc = "https://example.feishu.cn/wiki/Demo20270116"
    monkeypatch.setattr("manager.feishu_watch.discover_iteration",
                        lambda *args, **kwargs: {"iteration": "20270116", "requirement_url": doc})
    def read(url, *, context):
        assert url == doc
        context.document_hashes[url] = "a" * 64
        return "需求正文"
    monkeypatch.setattr("manager.feishu_watch.read_feishu_doc_value", read)
    assert check_once(store, settings) == {"checked": 1, "enqueued": 0, "failed": 0}
    assert check_once(store, settings) == {"checked": 1, "enqueued": 0, "failed": 0}
    watch = store.list_iteration_watches("DEMO")[0]
    assert watch["last_iteration"] == "20270116"
    assert watch["last_content_sha256"] == "a" * 64
    assert store.list("DEMO") == []


def test_tms_public_write_uses_checked_writer(tmp_path, monkeypatch):
    settings = Settings(TMS_API_BASE="https://tms.example.test", TMS_TOKEN="local-test", _env_file=None)
    platform = TmsPlatform(settings)
    calls = []
    monkeypatch.setattr(platform, "_create_cases_unchecked",
                        lambda cases, project_id: calls.append((cases, project_id)) or "written")
    case = Case(case_id="TC-DEMO-1", module="DEMO", title="发布验证", precondition="已登录",
                    steps=["读取"], expected="成功", priority="P0", smoke=True, type="功能")
    assert platform.create_cases([case], "123") == "written"
    assert calls == [([case], "123")]


def test_feishu_refresh_rotates_one_time_token(tmp_path, monkeypatch):
    monkeypatch.setattr(feishu_oauth, "TOKEN_PATH", tmp_path / "oauth.db")
    settings = Settings(FEISHU_APP_ID="cli_test", FEISHU_APP_SECRET="secret")
    with feishu_oauth._connect() as connection:
        connection.execute("INSERT INTO feishu_oauth "
                           "(id, access_token, refresh_token, access_expires_at, "
                           "refresh_expires_at, app_id) VALUES (1, 'old', 'refresh-old', 0, 99999999999, 'cli_test')")
    calls = []
    def exchange(_settings, values):
        calls.append(values)
        return {"access_token": "new", "refresh_token": "refresh-new",
                "expires_in": 7200, "refresh_token_expires_in": 604800}
    monkeypatch.setattr(feishu_oauth, "_request_token", exchange)
    assert feishu_oauth.user_token(settings) == "new"
    assert feishu_oauth.user_token(settings) == "new"
    assert calls == [{"grant_type": "refresh_token", "refresh_token": "refresh-old"}]
    with feishu_oauth._connect() as connection:
        assert connection.execute("SELECT refresh_token FROM feishu_oauth").fetchone()[0] == "refresh-new"
