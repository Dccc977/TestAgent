# TestAgent AI 操作说明

适用于新电脑或新目录里的 TestAgent。开始前读取本文件和 [AI 配置说明](AI_CONFIGURATION.md)。按照用户要用的工作流完成启动、配置和验证，拿到实际结果再报告完成。

## 1. 找到项目和运行环境

1. 用户已有项目时，进入同时包含 `Start-TestAgent.bat`、`config.py` 和 `.env.example` 的目录。新电脑使用有访问权限的 GitHub 账号克隆目标仓库。
2. Windows 检查 `git --version` 和 `py -3.12 --version`。使用 `python.exe` 时先确认它对应 Python 3.12。查看 `.env` 是否已存在，保留已有配置。
3. 确定要启用的流程。只启动工作台可以直接执行下一节。涉及 Magpie、飞书、用例平台或测试设备时，按配置说明收集对应输入。根据已有配置操作，缺少授权或凭据时只向用户索取缺失部分。

## 2. 启动工作台并验证本地登录

Windows 在项目根目录执行。

```powershell
.\Start-TestAgent.bat -NoBrowser
$workbench = 'http://127.0.0.1:8766'
$schema = Invoke-RestMethod "$workbench/openapi.json" -TimeoutSec 10
if ($schema.info.title -ne 'AI QA Manager' -or -not $schema.paths.'/v1/health') {
    throw 'TestAgent service check failed'
}
```

脚本会在首次运行时建立虚拟环境、安装依赖、创建本机 `.env` 和管理令牌。已有同目录服务时复用。默认端口为 `8766`，端口冲突时使用 `-Port 8767` 并同步修改后续检查地址。首次安装耗时以当前进程状态为准。macOS 或 Linux 使用 [手动启动步骤](使用说明.md#手动启动)。

使用企业飞书登录时，从页面完成登录，再查看工作台配置状态。使用本机令牌时，页面读取 `.env` 中的 `MANAGER_API_TOKEN` 登录。AI 可以直接执行下面的 API 健康检查，令牌只保存在当前命令变量中。

```powershell
$managerToken = & .\.venv\Scripts\python.exe -c "from config import get_settings; print(get_settings().MANAGER_API_TOKEN)"
if (-not $managerToken) { throw 'Local manager token is missing' }
try {
    $headers = @{ Authorization = "Bearer $managerToken" }
    $health = Invoke-RestMethod "$workbench/v1/health" -Headers $headers -TimeoutSec 10
    $health | Select-Object database, runtime_config_ready, feishu_config_ready, tms_token_configured, review_model_ready
} finally {
    Remove-Variable managerToken, headers -ErrorAction SilentlyContinue
}
```

`database=ready` 表示工作台可用。其他就绪字段只反映配置状态，实际接入以第 3 步的探测结果为准。

## 3. 按工作流验证依赖

1. **模型**。在「配置 · 模型密钥」保存 Magpie 网关地址和 Key。在「流程模型」点「刷新 Magpie 模型」，逐项选择模型并点「保存模型设置」。重新读取页面确认选择已保存。直接调用 API 时，可用 `GET /v1/config/magpie/models` 读取候选项，再通过 `GET /v1/config/workflow-models` 核对保存结果。模型列表可读后，再用一条合成需求验证生成能力。
2. **飞书与用例平台**。在页面选择实际产品线和用例迭代，填入飞书迭代需求文档。先验证飞书读取及用例平台迭代、需求和用例列表。看到 401 或 403 时，检查相应令牌、应用权限和目标资源访问范围。只有任务明确要求写入时才点生成或同步按钮。
3. **代码仓库**。在「配置」选择产品线、迭代和代码仓库。在 Review 点「验证读取」，再点「核对需求与提交」。记录匹配到的需求和提交 SHA。未匹配时检查迭代日期、分支和提交关联信息。
4. **执行端**。Web 先确认 Ego 已可用，打开配置中的 TEST 页面并完成登录。App 先在 `adb devices` 中确认模拟器设备为 `device`，Appium 可通过本机 `http://127.0.0.1:4723/status` 检查，且目标 TEST App 已安装并登录。

## 4. 执行用户指定的任务

- **批量生成**。选择用例平台迭代和飞书迭代需求文档，点「批量生成用例并写入用例平台」。跟踪任务列表直到结束。把未匹配需求、失败原因和真正写入的范围报给用户。HTTP 201 表示接收任务，最终写入要看任务结果。
- **检查需求更新**。使用「检查需求更新并同步用例」，记录同步结果和产品待确认点。首次检查建立基线，下一次以基线识别变化。
- **代码 Review**。完成「核对需求与提交」并选择需求，点「运行 Review」。记录审查 SHA、问题和证据。在仓库配置启用负责人通知时，实际 Review 流程可能发出飞书消息，执行前确认用户允许通知。
- **拓展性测试**。在 Review 选择已匹配的需求，展开「拓展性测试」，选择 Web 或 App，点「分析影响并执行测试」。App 复用「模拟器执行」里的设备 ID 和包名。AI 依据需求、提交和改动文件识别周边影响，合并重复、逐条执行可观察的场景，条数无固定上限。执行使用 TEST 环境中的现有数据，支持查询、筛选及查看等操作。报告的 SHA 是分析所用的 Git 版本，TEST 部署版本需从部署记录核对。查看每条用例的实际结果及截图。计划和结果见 `results/exploratory/<run-id>/`。
- **执行用例平台现有用例**。在「模拟器执行」或「Ego 执行」选择迭代、需求和用例后运行。核对实际结果和截图后，按用户要求回写用例平台、提缺陷或发送通知。

### 固定需求验证

1. 从当前会话、需求链接或工作台已匹配需求确认产品线和 `story_id`。唯一匹配时直接执行。范围有歧义时询问缺失信息。
2. 在工作台 Review 区选择需求，点击「一键执行：Review → 机器人 → Web/App → Bug」。也可用已授权会话请求 `POST /v1/business-lines/{line_key}/qa-workflow`，请求体至少包含 `story_id`。启动前核对 TEST 的真实部署提交、测试权限和用户允许的通知、用例平台回写及提单范围。固定入口可能触发这些操作，当前没有逐次关闭的参数。若用户限制其中某项，先报告固定流程受限；能用已获授权的单项执行入口继续时，明确记录实际执行范围。
3. 跟进同一轮流程，先跑 `TEST_SMOKE`，再跑其余 `TEST`。尽量为每条用例取得实际业务结果，符合预期判通过，实际与预期不符判失败。前置条件可补齐时，在授权范围内补齐数据、配置或登录态并复测。单条阻塞时继续执行其他可运行用例。
4. 对照测试计划、逐条实测证据和用例平台回执判断完成情况。还有阻塞或未执行项时，报告各计划进度、剩余用例 ID 和名称、阻塞步骤、具体原因及恢复条件。用用例平台的测试计划核对清单，逐条结果可从固定接口响应或服务端 `results/qa_pipeline/<story_id>/<fingerprint>/result.json` 读取。计划暂不可读时注明清单待核对。续跑前核对已有回执。同一运行指纹可复用已有结果，部署映射或配置变更可能产生新运行，需核对已执行项和已提交回执。

## 5. 用 API 操作或排查

用当前服务的 `/openapi.json` 核对接口、请求体和返回值。本机令牌使用 `Authorization: Bearer <MANAGER_API_TOKEN>`。企业登录沿用工作台已授权会话，写操作需要工作台同源的 `Origin` 以及 `X-Workbench-Request: 1`，工作台按钮会自动带上所需信息。凭据和真实业务内容留在本机配置与目标服务。

| 操作 | 接口 |
| --- | --- |
| 工作台健康检查 | `GET /v1/health` |
| 读取产品线和仓库 | `GET /v1/business-lines` |
| 查询用例平台迭代 | `GET /v1/requirement-sync/iterations` |
| 生成并写入用例平台 | `POST /v1/case-generation/iteration` |
| 查询生成任务 | `GET /v1/tasks/{task_id}` |
| 发起需求更新检查 | `POST /v1/requirement-sync/jobs` |
| 查询同步任务 | `GET /v1/requirement-sync/jobs/{job_id}` |
| 固定需求验证 | `POST /v1/business-lines/{line_key}/qa-workflow` |
| 拓展性测试 | `POST /v1/business-lines/{line_key}/exploratory-tests` |
| 执行现有平台用例 | `POST /v1/manual-execution/{target}` |

拓展性测试使用需求标题、仓库名、迭代及执行端。执行端为 `ego` 或 `app`。App 另填 `udid` 和 `package`。接口返回后核对每条用例的状态和截图。发生超时或连接中断时，先查本地计划、结果及日志，再决定是否重跑。

工作台启动异常查 `results/workbench-<port>-error.log`。Magpie 启动异常查 `results/magpie-error.log`。飞书复审监听异常查 `results/feishu-rereview-error.log`。问题报告写明达到的步骤、收到的状态、结果位置和仍缺的具体输入，省略令牌和密钥。
