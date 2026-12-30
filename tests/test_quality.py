import json

import pytest
from pydantic import ValidationError

from models.schemas import AnalysisReport, TestCase as Case, TestCaseList as Cases
from prompts.system import TESTCASE_GENERATION_PROMPT
from runtimes.base import AnalysisRequest, GenerateRequest, RuntimeConfigurationError
from tools.code import list_code_files_value, read_code_file_value
from tools.common import invoke_tool
from tools.feishu import read_feishu_doc_value
from utils.json_utils import fix_json
from utils.artifacts import render_markdown
from utils.quality import validate_analysis, validate_generation


@pytest.mark.parametrize('field,value', [('title', ' '), ('expected', ''), ('steps', []), ('steps', [' ']), ('priority', 'P3'), ('smoke', 'maybe'), ('type', 'other')])
def test_reject_unexecutable_case(case_data, field, value):
    with pytest.raises(ValidationError):
        Case.model_validate({**case_data, field: value})


def test_reject_extra_output_fields(case_data):
    with pytest.raises(ValidationError):
        Case.model_validate({**case_data, 'invented_field': True})


@pytest.mark.parametrize(
    'priority,smoke', [('P0', False), ('P1', True), ('P2', True)]
)
def test_reject_priority_smoke_mismatch(case_data, priority, smoke):
    with pytest.raises(ValidationError, match='研发冒烟'):
        Case.model_validate({**case_data, 'priority': priority, 'smoke': smoke})


def test_performance_and_extreme_cases_use_l2_priority(case_data):
    with pytest.raises(ValidationError, match='平台 L2'):
        Case.model_validate({**case_data, 'type': '性能', 'priority': 'P1', 'smoke': False})
    case = Case.model_validate({**case_data, 'type': '性能', 'priority': 'P2', 'smoke': False})
    assert case.priority == 'P2'


def test_case_list_requires_development_smoke(case_data):
    with pytest.raises(ValidationError, match='研发冒烟'):
        Cases(cases=[{**case_data, 'priority': 'P1', 'smoke': False}])


def test_reject_duplicate_ids(case_data):
    with pytest.raises(ValidationError, match='重复 case_id'):
        Cases(cases=[case_data, case_data])


def test_reject_duplicate_scenarios_with_new_titles(case_data):
    with pytest.raises(ValidationError, match='重复测试场景'):
        Cases(cases=[case_data, {**case_data, 'case_id': 'TC-LOGIN-002', 'title': '另一个标题'}])


def test_generation_schema_and_report_preserve_unverified_rules(case):
    output = Cases(cases=[case], unverified_items=['或签拒绝后的节点终态待确认'])
    assert output.unverified_items == ['或签拒绝后的节点终态待确认']
    report = render_markdown(output)
    assert '## 待确认规则' in report
    assert '或签拒绝后的节点终态待确认' in report


def test_generation_prompt_requires_scenario_coverage_model():
    required = [
        '正常主流程', '业务分支', '角色与权限', '状态与流转',
        '数据与边界', '规则组合', '页面交互与校验', '数据来源与一致性', '异常、重试与幂等',
        '回归与兼容', '性能与极端场景', 'unverified_items', '未涉及且无合理关联风险的场景不强行增加',
    ]
    for phrase in required:
        assert phrase in TESTCASE_GENERATION_PROMPT


def test_json_repair_preserves_text_and_urls():
    payload = {'steps': ['// 这是步骤内容', '字符串中有 ,}', '# 这是测试输入', 'https://example.test/a'], 'quote': '\\"'}
    raw = json.dumps(payload, ensure_ascii=False)
    assert json.loads(fix_json(raw)) == payload
    assert json.loads(fix_json('```json\n// comment\n' + raw[:-1] + ',}\n```')) == payload
    assert json.loads(fix_json('{"cases": [], // trailing comma comment\n}')) == {'cases': []}


def test_generation_requires_actual_tool_evidence(case, context):
    with pytest.raises(RuntimeConfigurationError, match='未成功读取指定需求文档'):
        validate_generation(Cases(cases=[case]), GenerateRequest('doc-1'), context)


def test_generation_passes_after_reading_sources(case, context):
    root = context.config.CODE_ROOT
    from pathlib import Path
    Path(root, 'login.py').write_text('def login(): return "token"', encoding='utf-8')
    read_feishu_doc_value('doc-1', context=context)
    list_code_files_value('.', context=context)
    read_code_file_value('login.py', context=context)
    notices = validate_generation(Cases(cases=[case]), GenerateRequest('doc-1'), context)
    assert any('质量检查通过' in item for item in notices)
    assert any('覆盖待确认' in item for item in notices)


def test_generation_rejects_fabricated_code_path(case_data, context):
    context.documents.add('doc-1')
    context.listed_paths.add('.')
    context.read_files.add('real.py')
    cases = Cases(cases=[case_data])
    with pytest.raises(RuntimeConfigurationError, match='引用未读取文件'):
        validate_generation(cases, GenerateRequest('doc-1'), context)


def test_analysis_rejects_changed_files_invented_by_model(context):
    context.documents.add('doc-1')
    context.existing_cases['p1'] = []
    context.git_ranges[('HEAD~1', 'HEAD')] = {'files': ['real.py']}
    report = AnalysisReport(summary='变更', changed_files=['fake.py'], coverage_gaps=[], risks=[])
    with pytest.raises(RuntimeConfigurationError, match='真实 Git 变更不一致'):
        validate_analysis(report, AnalysisRequest('HEAD', 'HEAD~1', 'doc-1', 'p1'), context)


def test_analysis_rejects_existing_case_id(case, context):
    context.documents.add('doc-1')
    context.read_files.add('login.py')
    context.existing_cases['p1'] = [case.model_dump()]
    context.git_ranges[('before', 'after')] = {'files': []}
    report = AnalysisReport(summary='无变更', changed_files=[], coverage_gaps=[], risks=[], suggested_cases=[case])
    with pytest.raises(RuntimeConfigurationError, match='已有用例冲突'):
        validate_analysis(report, AnalysisRequest('after', 'before', 'doc-1', 'p1'), context)


def test_code_error_has_structured_result_and_no_evidence(context):
    result = invoke_tool(context, 'read_code_file', lambda: read_code_file_value('../outside.py', context=context))
    assert not result.ok
    assert result.data is None
    assert result.error.code == 'CODE_READ_FAILED'
    assert not context.read_files
    assert context.tool_events[-1]['ok'] is False


def test_code_range_reads_after_first_500_lines(context):
    from pathlib import Path
    Path(context.config.CODE_ROOT, 'long.py').write_text('\n'.join(str(i) for i in range(1, 801)), encoding='utf-8')
    result = read_code_file_value('long.py', 501, 502, context=context)
    assert result.startswith('501\n502')
    assert '当前显示 501-502' in result
    assert read_code_file_value('long.py', 1, 1001, context=context).startswith('错误：')


def test_code_refuses_credentials(context):
    from pathlib import Path
    Path(context.config.CODE_ROOT, '.env').write_text('SECRET=private', encoding='utf-8')
    assert '拒绝读取凭据文件' in read_code_file_value('.env', context=context)


def test_code_refuses_credential_alias(context):
    from pathlib import Path
    root = Path(context.config.CODE_ROOT)
    target = root / '.env'
    target.write_text('SECRET=private', encoding='utf-8')
    link = root / 'alias.py'
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip('此 Windows 会话没有创建符号链接权限')
    assert '拒绝读取凭据文件' in read_code_file_value('alias.py', context=context)


def test_code_refuses_uppercase_credentials(context):
    from pathlib import Path
    Path(context.config.CODE_ROOT, '.ENV').write_text('SECRET=private', encoding='utf-8')
    assert '拒绝读取凭据文件' in read_code_file_value('.ENV', context=context)
