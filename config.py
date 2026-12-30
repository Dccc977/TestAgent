"""项目配置加载与缓存。"""

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ModelProvider = Literal["openai", "deepseek", "qoder_proxy", "magpie"]


class Settings(BaseSettings):
    """从环境变量和 .env 文件加载项目配置。"""

    AGENT_RUNTIME: Literal["openai", "deepseek", "qoder_proxy", "magpie"] = "openai"
    MODEL_ID: str = Field(
        default="",
        validation_alias=AliasChoices("MODEL_ID", "LLM_MODEL"),
    )
    MODEL_REASONING_EFFORT: str = ""
    MODEL_CONTEXT_WINDOW: int | None = None
    MODEL_FALLBACK_ENABLED: bool = False

    OPENAI_API_KEY: str = Field(default="", repr=False)
    QODER_PROXY_API_BASE: str = "http://127.0.0.1:3000/v1"
    QODER_PROXY_API_KEY: str = Field(default="", repr=False)
    QODER_PROXY_MODEL_ID: str = "qoder-cn"
    QODER_PROXY_TIMEOUT_SECONDS: int = Field(default=600, gt=0)
    MAGPIE_API_BASE: str = "http://127.0.0.1:3425/v1"
    MAGPIE_API_KEY: str = Field(default="", repr=False)
    MAGPIE_MODEL_ID: str = ""
    QA_MODEL_PROVIDER: ModelProvider = "openai"
    QA_TEST_DATA_COMMAND: list[str] = Field(default_factory=list)
    TEST_WEB_URL: str = ""
    TEST_WEB_LOGIN_ORIGIN: str = ""
    DEEPSEEK_API_KEY: str = Field(default="", repr=False)
    DEEPSEEK_API_BASE: str = "https://api.deepseek.com"
    REVIEW_EXTERNAL_ALLOWED: bool = False
    OPENAI_REVIEW_MODEL_ID: str = "gpt-6-astra"
    DEEPSEEK_REVIEW_MODEL_ID: str = "deepseek-flash"
    FEISHU_APP_ID: str = ""
    FEISHU_APP_SECRET: str = Field(default="", repr=False)
    FEISHU_API_BASE: str = "https://open.feishu.cn/open-apis"
    FEISHU_RICH_CONTENT: bool = True
    FEISHU_ASSET_MAX_BYTES: int = Field(default=20_000_000, gt=0)
    FEISHU_ASSET_MAX_COUNT: int = Field(default=50, gt=0, le=200)
    FEISHU_BLOCK_MAX_PAGES: int = Field(default=50, gt=0, le=200)
    PLATFORM_BACKEND: Literal["custom", "yunxiao", "tms"] = "custom"
    PLATFORM_API_BASE: str = ""
    PLATFORM_TOKEN: str = Field(default="", repr=False)
    PLATFORM_QUERY_PATH: str = "/testcases"
    PLATFORM_WRITE_PATH: str = "/testcases/batch"
    PLATFORM_PAGE_TOKEN_PARAM: str = "page_token"
    PLATFORM_MAX_PAGES: int = Field(default=100, gt=0, le=1000)
    YUNXIAO_API_BASE: str = "https://openapi-rdc.aliyuncs.com"
    YUNXIAO_EDITION: Literal["center", "region"] = "center"
    YUNXIAO_ORGANIZATION_ID: str = ""
    YUNXIAO_TOKEN: str = Field(default="", repr=False)
    YUNXIAO_DIRECTORY_ID: str = ""
    YUNXIAO_ASSIGNED_TO: str = ""
    YUNXIAO_PAGE_SIZE: int = Field(default=100, ge=1, le=200)
    # 字段 ID 和选项值由各用例库配置决定，不能跨组织硬编码。
    YUNXIAO_FIELD_MAP: dict[str, str] = Field(default_factory=dict)
    YUNXIAO_OPTION_MAP: dict[str, dict[str, Any]] = Field(default_factory=dict)
    TMS_API_BASE: str = ""
    TMS_TOKEN: str = Field(default="", repr=False)
    HTTP_TIMEOUT_SECONDS: float = Field(default=30, gt=0)
    HTTP_TRUST_ENV: bool = False
    HTTP_READ_RETRIES: int = Field(default=2, ge=0, le=5)
    AGENT_MAX_TURNS: int = Field(default=25, gt=0, le=100)
    MAX_TOOL_CHARS: int = Field(default=50000, gt=0)
    CODE_ROOT: str = "."
    ENABLE_AUTO_WRITE: bool = False
    MANAGER_DATABASE_URL: str = Field(default="", repr=False)
    MANAGER_API_TOKEN: str = Field(default="", repr=False)
    MANAGER_ALLOW_LOCAL_TOKEN: bool = True
    MANAGER_FEISHU_REDIRECT_URI: str = ""
    MANAGER_FEISHU_TENANT_KEY: str = ""
    MANAGER_FEISHU_ADMIN_OPEN_IDS: list[str] = Field(default_factory=list)
    MANAGER_WORKER_TIMEOUT_SECONDS: int = Field(default=3600, gt=0)
    MANAGER_APPROVAL_TTL_HOURS: int = Field(default=24, gt=0, le=168)
    FEISHU_WATCH_INTERVAL_SECONDS: int = Field(default=300, ge=30)
    PROJECT_SCHEDULE_BOT_OPEN_IDS: list[str] = Field(default_factory=list)
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    def default_model_id(self, runtime: str | None = None) -> str:
        """返回指定 Runtime 的默认模型 ID。"""

        selected_runtime = runtime or self.AGENT_RUNTIME
        if selected_runtime == "magpie":
            return self.MAGPIE_MODEL_ID or self.MODEL_ID
        if selected_runtime == "qoder_proxy":
            return self.QODER_PROXY_MODEL_ID
        if self.MODEL_ID:
            return self.MODEL_ID
        if selected_runtime == "deepseek":
            return "deepseek-flash"
        return "gpt-6-astra"


@lru_cache
def get_settings() -> Settings:
    """获取并缓存项目配置单例。"""

    return Settings()
