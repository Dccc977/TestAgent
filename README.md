# TestAgent

面向测试团队的自托管工作台。支持读取飞书需求、生成测试用例、审查迭代分支、触发 Web 和 App 验证，以及通过飞书机器人发送和复审代码问题。

Windows 安装 Python 3.12 后双击 `Start-TestAgent.bat`，首次运行会自动安装项目依赖并打开工作台。

安装 Magpie CLI 后，一键启动会启动或复用本机 Magpie 网关。在「配置 → 模型密钥」保存网关地址和 Key，即可为用例生成、Review、Web 和 App 分别选择具体模型。

- [安装、配置与使用](使用说明.md)
- [部门分享与产线接入指南](TEAM_GUIDE.md)
- [AI 操作说明](AI_RUNBOOK.md)
- [AI 配置说明](AI_CONFIGURATION.md)
- [更新说明](更新说明.md)
- [MIT License](LICENSE)
- [需求估分与测试排期](需求测试排期.md)


## 参与开发

使用 Python 3.12 创建虚拟环境，安装依赖后运行测试。

```sh
python -m pip install -r requirements.txt
python -m pytest -q
```

从 `.env.example` 复制本地配置。提交前检查暂存差异，去除真实姓名、邮箱、租户地址、项目编号和凭据。请用虚构数据复现问题，避免上传浏览器会话、数据库、截图及 `results/` 内的执行记录。

## TMS 网关

批量同步、执行计划、结果回写和缺陷提交需要自行提供兼容的 HTTPS 网关。仓库只提供客户端和模拟测试。通用命令行用例读写仍可选择 `custom` 或 `yunxiao`。

在本机 `.env` 设置 `TMS_API_BASE=https://gateway.example.com`（不含 `/v1`），通过工作台或 `TMS_TOKEN` 配置授权头的完整值。命令行使用网关时设置 `PLATFORM_BACKEND=tms`。网关从 `Authorization` 读取凭据，成功响应格式为 `{"code":0,"data":{}}`，其中 `data` 按接口返回对象或数组。

| 能力 | 网关路径示例 | 请求与响应示例 |
| --- | --- | --- |
| 查找需求与目录 | `POST /v1/stories/search`、`POST /v1/stories/tree` | [需求同步测试](tests/test_requirement_sync.py) |
| 读取与创建用例 | `POST /v1/folders/children`、`POST /v1/cases/add` | [用例网关测试](tests/test_tms.py) |
| 获取计划与发布结果 | `GET /v1/plans/list`、`POST /v1/plans/{id}/result` | [执行回写测试](tests/test_tms_execution.py) |

使用隔离环境核对权限和回执，再开启真实写入。旧环境的待执行任务、发布记录和配置不能直接迁移。
