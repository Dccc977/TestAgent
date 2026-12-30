"""无外部服务依赖的公共样本。"""

import pytest

from config import Settings
from models.schemas import TestCase as Case
from utils.context import AgentContext


@pytest.fixture
def case_data():
    return {
        'case_id': 'TC-LOGIN-001', 'module': '登录', 'title': '正确密码登录',
        'precondition': '账号已注册', 'steps': ['输入正确密码', '提交登录'],
        'expected': '返回访问令牌', 'priority': 'P0', 'smoke': True, 'type': '功能',
        'related_req': '2.2 密码登录', 'related_code': ['login.py'],
    }


@pytest.fixture
def case(case_data):
    return Case.model_validate(case_data)


@pytest.fixture
def context(tmp_path):
    settings = Settings(
        CODE_ROOT=str(tmp_path), OPENAI_API_KEY='test-key',
        FEISHU_APP_ID='', FEISHU_APP_SECRET='', PLATFORM_API_BASE='', PLATFORM_TOKEN='',
        ENABLE_AUTO_WRITE=False, _env_file=None,
    )
    return AgentContext(config=settings, enable_mock=True)
