import subprocess

import pytest
from types import SimpleNamespace

from tools.common import ToolFailure
from tools.git_tools import get_git_diff_value, resolve_git_ref_value
from tools.code import list_code_files_value, read_code_file_value
from models.schemas import AnalysisReport
from runtimes.base import RuntimeExecution, RuntimeSelection


def git(root, *args):
    return subprocess.run(
        ['git', '-c', 'user.name=Agent Tests', '-c', 'user.email=tests@example.test', '-c', 'commit.gpgsign=false', *args],
        cwd=root, check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.strip()


def test_git_tool_returns_actual_diff_and_unicode_paths(context):
    from pathlib import Path
    root = Path(context.config.CODE_ROOT)
    git(root, 'init')
    source = root / '登录.py'
    source.write_text('limit = 3\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'before')
    source.write_text('limit = 5\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'after')
    diff = get_git_diff_value(context=context)
    assert '-limit = 3' in diff
    assert '+limit = 5' in diff
    assert context.git_ranges[('HEAD~1', 'HEAD')]['files'] == ['登录.py']
    assert context.git_ranges[('HEAD~1', 'HEAD')]['readable_files'] == ['登录.py']


@pytest.mark.parametrize('ref', ['--output=bad', '', '-R'])
def test_git_rejects_option_injection(ref, context):
    with pytest.raises(ToolFailure, match='Git 引用为空或以 - 开头'):
        get_git_diff_value(ref=ref, context=context)


def test_git_subdirectory_paths_credentials_and_target_revision(context):
    from pathlib import Path
    root = Path(context.config.CODE_ROOT)
    git(root, 'init', '--template=')
    source_dir = root / 'src'
    source_dir.mkdir()
    source = source_dir / 'Service.kt'
    source.write_text('val limit = 3\n', encoding='utf-8')
    (source_dir / '.ENV').write_text('SECRET=initial-secret\n', encoding='utf-8')
    credentials = source_dir / '.SSH'
    credentials.mkdir()
    (credentials / 'id_rsa').write_text('private-key-before\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'before')
    before = git(root, 'rev-parse', 'HEAD')
    source.write_text('val limit = 5\n', encoding='utf-8')
    (source_dir / '.ENV').write_text('SECRET=new-private-secret\n', encoding='utf-8')
    (credentials / 'id_rsa').write_text('private-key-after\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'after')
    after = git(root, 'rev-parse', 'HEAD')
    source.write_text('val limit = 99\n', encoding='utf-8')
    context.config = context.config.model_copy(update={'CODE_ROOT': str(source_dir)})
    context.code_revision = after
    diff = get_git_diff_value(after, before, context=context)
    assert 'new-private-secret' not in diff
    assert 'initial-secret' not in diff
    assert 'private-key-after' not in diff
    assert context.git_ranges[(before, after)]['readable_files'] == ['Service.kt']
    assert '.ENV' in context.git_ranges[(before, after)]['files']
    assert 'Service.kt' in list_code_files_value('.', context=context)
    assert '.ENV' not in list_code_files_value('.', context=context)
    assert read_code_file_value('Service.kt', context=context) == 'val limit = 5'
    assert context.read_file_revisions['Service.kt'] == after


def test_pinned_commit_ignores_later_branch_and_worktree_changes(context):
    from pathlib import Path
    root = Path(context.config.CODE_ROOT)
    git(root, 'init', '--template=')
    source = root / 'stable.py'
    source.write_text('version = 1\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'first')
    pinned = resolve_git_ref_value('HEAD', context=context)
    source.unlink()
    (root / 'new.py').write_text('version = 2\n', encoding='utf-8')
    git(root, 'add', '-A')
    git(root, 'commit', '-m', 'second')
    context.code_revision = pinned
    tree = list_code_files_value('.', context=context)
    assert 'stable.py' in tree
    assert 'new.py' not in tree
    assert read_code_file_value('stable.py', context=context) == 'version = 1'
    assert context.read_file_revisions['stable.py'] == pinned


def test_analyze_cli_pins_symbolic_refs_before_runtime(context, monkeypatch):
    import main
    from pathlib import Path
    root = Path(context.config.CODE_ROOT)
    git(root, 'init', '--template=')
    (root / 'a.py').write_text('x = 1\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'first')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'a.py').write_text('x = 2\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'second')
    head = git(root, 'rev-parse', 'HEAD')
    seen = []
    runtime = SimpleNamespace(analyze=lambda request, run_context: (
        seen.append(request) or RuntimeExecution(output=AnalysisReport(
            summary='测试', changed_files=[], coverage_gaps=[], risks=[],
        ))
    ))
    monkeypatch.setattr(main, '_create_selected_runtime', lambda args: (
        context.config, RuntimeSelection(runtime='openai', model_id='test-model'), runtime,
    ))
    args = main.build_parser().parse_args(['analyze', '--doc', 'doc', '--project', 'p1', '--base', 'HEAD~1', '--ref', 'HEAD', '--mock'])
    main.run_analyze(args)
    assert seen[0].base == base
    assert seen[0].ref == head


def test_diff_cannot_switch_away_from_pinned_commit(context):
    from pathlib import Path
    from tools.common import ToolFailure
    root = Path(context.config.CODE_ROOT)
    git(root, 'init', '--template=')
    (root / 'a.py').write_text('x = 1\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'first')
    pinned = git(root, 'rev-parse', 'HEAD')
    (root / 'a.py').write_text('x = 2\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'second')
    context.code_revision = pinned
    with pytest.raises(ToolFailure, match='锁定的版本不一致'):
        get_git_diff_value('HEAD', 'HEAD~1', context=context)
    assert context.code_revision == pinned
