from manager.iteration_review import (match_requirements, requirement_sections,
                                      resolve_branch_iteration, select_iteration_branch)
from manager.review_flow import _review_patch, _section_text


def test_repeated_directory_heading_matches_once_and_review_uses_body():
    title = "【人事】提醒"
    document = f"{title}\n【数据】同步\n{title}\n向满足条件的员工发提醒。"
    assert [row["title"] for row in requirement_sections(document)].count(title) == 1
    assert _section_text(document, title) == (f"{title}\n向满足条件的员工发提醒。", 3)


def test_review_patch_reads_first_parent_and_reduces_only_context(monkeypatch):
    calls = []

    def git(path, *args):
        calls.append(args)
        assert "--diff-merges=first-parent" in args
        return "context\n" + "x" * 200000 if "--unified=5" in args else "-before\n+after"

    monkeypatch.setattr("manager.review_flow._git", git)
    assert _review_patch(None, [{"sha": "a" * 40}], ["app.ts"]).endswith("-before\n+after")
    assert len(calls) == 2 and "--unified=2" in calls[1]


def test_selects_canonical_iteration_branch_among_feature_branches():
    result = select_iteration_branch([
        "feat/20270116", "iter-demo-1-I20270116", "iter-demo-1-I20270112",
    ], "20270116")
    assert result["branch"] == "iter-demo-1-I20270116"
    assert result["status"] == "selected"


def test_missing_or_ambiguous_branch_never_falls_back_to_default():
    assert select_iteration_branch(["master", "iter-demo-1-I20270112"], "20270116")["status"] == "missing"
    assert select_iteration_branch(["feat/20270116"], "20270116")["status"] == "selected"
    assert select_iteration_branch(["iter-a-I20270116", "iter-b-I20270116"], "20270116")["status"] == "ambiguous"


def test_requirement_title_matches_commit_even_with_release_suffix():
    sections = requirement_sections("\n".join([
        "20270116", "【接口】组织查询接口增加外部编码字段（1112上线）",
        "【双签数】：00000000-0000-4000-8000-000000000001",
    ]))
    assert len(sections) == 1
    result = match_requirements(sections, [
        {"sha": "a" * 40, "subject": "feat(1112):【接口】组织查询接口增加外部编码字段", "body": ""},
        {"sha": "b" * 40, "subject": "fix: unrelated", "body": ""},
    ])
    assert result[0]["status"] == "matched"
    assert [row["sha"] for row in result[0]["commits"]] == ["a" * 40]


def test_branch_iteration_defaults_to_requested_document_iteration():
    assert resolve_branch_iteration({}, "20270116") == "20270116"
    assert resolve_branch_iteration({}, "20270116", "20270109") == "20270109"


def test_remote_only_repository_reads_iteration_commits(tmp_path, monkeypatch):
    import subprocess
    from manager import iteration_review
    from manager.catalog import BusinessCatalog

    remote = tmp_path / "upstream"
    remote.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(remote), *args], check=True,
                              capture_output=True, encoding="utf-8", errors="replace").stdout.strip()

    title = "【接口】测试远端分支"
    git("init", "-b", "iter-demo-I20270115")
    (remote / "sample.txt").write_text("stable test content", encoding="utf-8")
    git("add", "sample.txt")
    git("-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-m", title)

    url = "https://git.example.test/demo.git"
    # Substitute a fixture transport while exercising real Git initialization, fetch, and log.
    git_env = {**iteration_review.git_environment(), "GIT_CONFIG_COUNT": "2",
               "GIT_CONFIG_KEY_0": f"url.{remote.as_uri()}.insteadOf", "GIT_CONFIG_VALUE_0": url,
               "GIT_CONFIG_KEY_1": "protocol.file.allow", "GIT_CONFIG_VALUE_1": "always"}
    monkeypatch.setattr(iteration_review, "git_environment", lambda: git_env)
    catalog = BusinessCatalog(tmp_path / "workspace" / "lines.json")
    document = "https://example.feishu.cn/docx/test"
    catalog.upsert_line("demo", "DEMO", "https://example.feishu.cn/wiki/root")
    catalog.upsert_repository("demo", "api", url, "")
    monkeypatch.setattr(iteration_review, "discover_iteration",
                        lambda *args, **kwargs: {"iteration": "20270115", "requirement_url": document})

    def read_document(value, *, context):
        context.document_hashes[value] = "test-digest"
        return title

    monkeypatch.setattr(iteration_review, "read_feishu_doc_value", read_document)
    result = iteration_review.run_iteration_review("demo", "api", catalog=catalog)
    assert result["branch_selection"]["branch"] == "iter-demo-I20270115"
    assert result["branch_sha"] == git("rev-parse", "HEAD")
    assert result["requirements"][0]["commits"][0]["changed_files"] == ["sample.txt"]
    assert not list((catalog.path.parent / "git_cache").rglob("sample.txt"))



def test_qa_matches_configured_repositories_and_isolates_failed_repositories(tmp_path, monkeypatch):
    from manager import iteration_review
    from manager.catalog import BusinessCatalog

    catalog = BusinessCatalog(tmp_path / "lines.json")
    catalog.upsert_line("demo", "Demo", "https://example.feishu.cn/wiki/root")
    for name in ("api", "web", "app", "broken"):
        catalog.upsert_repository("demo", name, "https://git.example.test/" + name, "")
    title = "【功能】订单配送"
    monkeypatch.setattr(iteration_review, "discover_iteration", lambda *a, **kw: {
        "iteration": "20270115", "requirement_url": "https://example.feishu.cn/docx/test",
    })
    monkeypatch.setattr(iteration_review, "read_feishu_doc_value", lambda *a, **kw: title)
    monkeypatch.setattr(iteration_review, "repository_path", lambda repo, _: repo["name"])

    def branches(name):
        if name == "broken":
            raise OSError("repository unavailable")
        return [] if name == "app" else ["iter-demo-I20270115"]

    monkeypatch.setattr(iteration_review, "_remote_branches", branches)
    monkeypatch.setattr(iteration_review, "_commits", lambda *_: [
        {"subject": f"feat: {title}", "body": ""},
    ])
    result = iteration_review.match_qa_commits(
        [{"id": 1, "name": title}, {"id": 2, "name": "未匹配的需求"}],
        {"line_key": "demo", "iteration": "20270115"}, catalog=catalog,
        settings=iteration_review.Settings(_env_file=None),
    )
    repos = {repo["repository"]: repo for repo in result["repositories"]}
    assert {name: row["status"] for name, row in repos.items()} == {
        "api": "selected", "web": "selected", "app": "missing", "broken": "error",
    }
    assert repos["api"]["matches"] == repos["web"]["matches"] == [
        {"story_id": 1, "title": title, "commit_count": 1},
    ]
    assert result["unmapped_stories"] == [2]
