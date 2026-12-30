# 固定 QA 执行流程

工作台 Review 区选择已匹配需求后，点击“一键执行：Review → 机器人 → Web/App → Bug”。
入口为 `POST /v1/business-lines/{line_key}/qa-workflow`，请求至少包含 `story_id`。

流程固定在代码中：

1. 读取当前需求、用例与固定提交，执行 Review；机器人按仓库配置发送结果。
2. 合并 TEST_SMOKE 与 TEST，用例 ID 去重；先执行所有端的冒烟，再执行其余 TEST。
3. 优先准备独立 TEST 数据；Web 用 Ego，App 默认 ADB 直连 `emulator-5554`，测试包名按实际环境配置。
4. 逐条执行、保留截图，一条阻塞后继续其余用例。造数适配器执行 lookup / apply / restore，还原成功后才采用重试结论。
5. 自动回写实测结果；业务失败自动提 Bug，附前置条件、步骤、预期、实际与截图。数据、环境和权限阻塞单独保留。
6. 再次点击时复用同版本 Review 和已完成用例，重试阻塞项与待回写项。每条失败用例使用独立缺陷账本。

`results/qa_pipeline_config.json` 保存环境与人员设置：

- `browser.deployed_commits` / `app.deployed_commits`：已核对的环境提交，须与本次 Review 提交一致。
- `defects.assignee_id`：用例平台指派人 ID；也可配置 `defects.assignee_name`，仅精确匹配到唯一人员时使用。
- `app.driver`：默认 `adb`，可改为 `appium`。ADB 原生输入仅支持基础英文字符，中文输入用例使用 Appium。
- `QA_TEST_DATA_COMMAND`：已有造数适配器。无适配器或无匹配配方时，执行器优先在 TEST 页面按用例范围造数；无法满足的前置条件返回明确阻塞。
- `app.enabled`、`app.case_ids`、`tms_results.enabled` 不再控制此固定流程的步骤。

接口可用 `deployed_commits`、`app_deployed_commits` 与 `assignee_id` 覆盖本次环境设置。
没有环境版本信息时仍会完成 Review 和通知，页面实测保留为待继续。

## 后台运行的重试边界

工作台后台任务在执行资源或业务线被占用时保留原运行 ID，按 15、60、300 秒间隔最多重试三次。等待时间保存在任务数据库中，工作台重启后继续调度。超过次数转为等待手动恢复。用户已确认中断用例的请求不自动重放。

Review 和用例决策遇到临时限流或 502、503、504 时，仅重试当前模型请求，分别等待 2 秒、5 秒。额度不足直接返回。页面操作、机器人通知、回写、提单均不在该重试范围内。

空计划不能判为完成。数据准备后缺少用例回执或恢复未确认时，先核对业务操作及清理情况，再确认该用例是否可重试。其他独立用例继续执行。
