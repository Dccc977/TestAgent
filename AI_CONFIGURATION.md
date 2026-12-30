# TestAgent AI 配置说明

[AI 操作说明](AI_RUNBOOK.md) 使用本页的输入完成各工作流。字段和默认值以 [`.env.example`](.env.example) 与 [`config.py`](config.py) 为准。首次启动会创建本机 `.env`。更换电脑时，用该电脑的授权重新填写配置。

## 1. 工作台登录

| 配置 | 填写内容 | 验证 |
| --- | --- | --- |
| 本机单用户 | 保留启动脚本生成的 `MANAGER_API_TOKEN`，保留 `MANAGER_ALLOW_LOCAL_TOKEN=true` | 页面登录成功或 `GET /v1/health` 返回 200 |
| 团队飞书登录 | 配置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`MANAGER_FEISHU_REDIRECT_URI`、`MANAGER_FEISHU_TENANT_KEY` 与管理员 `MANAGER_FEISHU_ADMIN_OPEN_IDS` JSON 数组。回调地址以 `/auth/feishu/callback` 结束，并登记到应用 | 先确认管理员本人能登录，再根据团队需要设置 `MANAGER_ALLOW_LOCAL_TOKEN=false` |
| 任务数据库 | 单机保留本地 SQLite。团队按实际部署填写 `MANAGER_DATABASE_URL` | 健康检查返回 `database=ready` |

AI 使用当前可访问的工作台会话，或者本机令牌。使用团队角色时，配置信息由管理员保存，测试操作需 QA 权限。

## 2. Magpie 网关和流程模型

1. 使用本机网关时，准备 `magpie.exe`、网关 Key 和已授权的上游模型。启动器从 PATH、`%LOCALAPPDATA%\Programs\Magpie\magpie.exe` 或 `TESTAGENT_MAGPIE_EXE` 查找 CLI。默认本机地址为 `http://127.0.0.1:3425/v1`。使用远程网关时，由部署方提供无内嵌凭据的 HTTPS 地址和 Key。
2. 在「配置 · 模型密钥」填地址和 Key。启动前需要为本机网关指定地址时，在 `.env` 填 `MAGPIE_API_BASE` 和 `MAGPIE_API_KEY`。Codex、Qoder 等上游授权保存在 Magpie。
3. 在「流程模型」刷新模型列表，为用例生成、Review、Ego、App 各选择实际存在的模型并保存。API 使用 `magpie_models.generate`、`magpie_models.review`、`magpie_models.ego` 和 `magpie_models.app` 保存对应模型 ID，四个流程的 provider 值填 `magpie`。只测试模型连通时先读模型列表。
4. Review 和拓展性测试会将需求和代码交给已配置模型。根据用户对当前模型和材料的授权设置 `REVIEW_EXTERNAL_ALLOWED=true`。改动 `.env` 后重启使用这些字段的进程。

## 3. 业务与执行配置

| 所需能力 | 收集和填写 | 可验证结果 |
| --- | --- | --- |
| 读取飞书需求 | `.env` 填 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`，应用开通对应 Wiki 或文档读取权限，加入目标文档的可访问范围。页面填飞书迭代需求链接 | 能读取目标文档，能够识别迭代中的需求 |
| 读取或写入用例平台 | `.env` 填 `TMS_API_BASE`，页面「用例平台令牌」保存账号的个人访问令牌，也可填本机 `TMS_TOKEN`。通用任务默认走用例平台时填写 `PLATFORM_BACKEND=tms`。按任务范围给令牌读取或写入权限 | 用例平台迭代和需求列表可见。实际写入再核对任务和用例平台结果 |
| 代码 Review 或拓展性测试 | 配置产品线名称、飞书迭代目录、仓库名称和本地路径或 HTTPS Git 地址。远端私有仓库用本机 Git 凭据授权。按页面选择迭代日期和仓库 | Review 能匹配需求与提交，返回 SHA |
| Web · Ego | 本机安装 Ego 和 `ego-browser` CLI。将 `TEST_WEB_URL` 配为获授权的 HTTPS 测试地址。独立登录域名用 `TEST_WEB_LOGIN_ORIGIN`。打开测试站并按需登录 | Ego 能访问测试站并观察页面，实际通过或失败需有截图 |
| App · MuMu / Android | 启动 Appium 和 Android 模拟器，装好 TEST App。用 `appium driver list --installed` 核对 UiAutomator2 驱动，缺少时执行 `appium driver install uiautomator2`。在「模拟器执行」填写 `adb devices` 显示的设备 ID 和 App 包名 | Appium 状态正常，能够操作目标 App 并截图 |
| 飞书通知与复审 | 仓库设置填写通知归属和负责人邮箱。应用申请机器人发消息权限，复审用长连接订阅接收事件。参照 [飞书复审设置](使用说明.md#用例review-与飞书复审) 启动监听 | 在获授权通知时核对实际投递结果 |

需要测试数据配置时，在页面按需求、用例和端添加自定义数据项。有现成适配器时，用 `QA_TEST_DATA_COMMAND` 注册本机命令参数数组，并核对它支持的操作码。普通用例平台执行可使用这些配置，拓展性测试使用当前 TEST 环境已有数据。

## 4. 保存、重启和换机

1. 工作台保存用例平台令牌、Magpie 地址和 Key 后，可直接刷新状态。编辑 `.env` 的其他配置后，重启负责读取它的进程。启动器会复用已运行服务，重启时按 `results/workbench-<port>.process.json` 核对进程 ID、启动时间和端口，结束该目录的工作台进程后再运行启动脚本。涉及飞书 App 配置变更时，同样核对并重启 `results/feishu-rereview.process.json` 记录的监听进程。
2. 产品线、模型选择、任务与报告保存在本机。换机时用 Git 获取代码和模板，重新选择上游模型、产品线和仓库，再运行健康检查。多台电脑可分别使用各自的测试权限和设备。
3. 在提交前运行 `git status --short` 和 `git diff --cached --name-only`，确认提交范围。版本库使用空值和合成示例。本机 `.env`、`results/`、截图、日志和私有源码副本均留在本地。
