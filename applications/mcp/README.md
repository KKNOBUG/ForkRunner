# ScriptRunner MCP

网关、平台接口、脚本转换、运行扩展和配套测试都在此目录。以下命令从后端仓库根目录执行。

| 位置 | 职责 |
| --- | --- |
| [server.py](gateway/server.py)、[http.py](http.py)、[catalog.py](gateway/catalog.py) | stdio 和 HTTP 服务、工具定义 |
| [settings.py](settings.py)、[authorization.py](auth/authorization.py)、[route_policy.py](route_policy.py) | 配置声明、委托令牌校验、权限与审计规则 |
| [views](views/)、[schemas](schemas/) | 视图注册平台路由并处理请求和响应，模型定义平台接口及 MCP 工具的参数与校验规则 |
| [drafts](services/drafts/)、[operations](services/operations/) | 草稿编排、样例采集、发布、脚本执行和受托任务管理 |
| [imports](services/imports/)、[jmeter](services/jmeter/) | 附件上传、脚本隔离解析、JMeter 转换和导入预览 |
| [storage](storage/) | 按账号管理草稿、附件、授权和回执 |
| [runtime](runtime/)、[json_body.py](runtime/json_body.py) | 执行快照、变量生成、正文渲染和提取 |
| [tasks](tasks/)、[task.py](services/operations/task.py) | 导入任务、委托调度和授权执行 |
| [scripts](scripts/)、[tests](tests/) | 启动入口、状态表 SQL、离线验证和回归测试 |

## 按调用链定位代码

| 入口 | 职责分工 |
| --- | --- |
| [网关分发](gateway/dispatch.py) | [参数校验](gateway/validation.py) 按动作校验一次并归一化应用标识，[请求回执](gateway/receipts.py) 负责幂等、权限重验及重试恢复。 |
| [草稿操作](services/drafts/handler.py) | [草稿模型](schemas/draft_schema.py) 引用 [脚本和步骤模型](schemas/step_schema.py)。[状态管理](services/drafts/state.py) 负责快照和写入锁，[修订](services/drafts/revision.py) 应用编辑，[样例验证](services/drafts/verification.py) 和 [发布校验](services/drafts/validation.py) 分别检查离线结果和发布条件。 |
| [脚本导入](services/imports/handler.py) | [上传](services/imports/uploads.py) 管理附件和归属。[转换](services/imports/conversion.py) 启动隔离进程，解析结果由 [Python 语句解析](services/imports/python_script.py) 或 [JMX 草稿适配](services/imports/jmx_to_draft.py) 生成。 |
| [JMeter 解析](services/jmeter/parser.py) | [组件树](services/jmeter/components.py) 保存单次转换上下文，[采样器转换](services/jmeter/samplers/converter.py) 生成请求步骤。内联脚本由 [脚本入口](services/jmeter/scripting/script.py)、[语句编译](services/jmeter/scripting/compiler.py) 和 [表达式解析](services/jmeter/scripting/expressions.py) 分层处理。 |
| [执行操作](services/operations/handler.py) | [计划预览](services/operations/plans.py) 准备待确认操作，[资源查询](services/operations/resource_query.py) 恢复上下文，查询和报告共用 [运行回执](services/operations/runs.py) 核对目标与执行状态。 |

[单步样例检查](services/drafts/sample_checks.py) 按生成、绑定、提取和断言的顺序更新场景状态。[自动发布](services/drafts/auto_publish.py) 复用网关提交入口，建稿和正式保存各自使用独立请求键。[发布事务](services/drafts/publisher.py) 批量查重后按脚本顺序写入，通过原生批量步骤树接口读取最终定义。

运行时只消费已编译的规则。[JSON 和正则提取](runtime/extractors/) 以及 [只读查询执行](runtime/jdbc_query.py) 在运行时实现。JMX 节点解析和转换留在 [JMeter 服务](services/jmeter/)。[依赖检查](tests/test_runtime_dependencies.py) 同时检查模块级和函数内的导入。

导入和执行共用 [JDBC 映射](runtime/jdbc_mapping.py) 与 [变量生成规则](runtime/generators.py)。调度和执行共用 [任务标识](tasks/contract.py)。修改这些规则时，从对应的共享模块入手，避免运行时反向依赖导入或草稿入口。

## 启动与验证

MCP 专用接口统一使用 `/zsj/autotest/mcp/`，升级时核对 [路由与角色 SQL](scripts/mcp_permissions.sql) 和 [部署说明](../../docs/scriptrunner-mcp.md#首次部署)。普通用户的 HTTP 授权只覆盖编排与导入。

在项目 MySQL 库执行一次 [状态表 SQL](scripts/mcp_state.sql)。网关监听 `0.0.0.0:8585`，内部调用固定使用 `127.0.0.1` 和平台 SERVER_PORT。其他机器通过 `http://<服务器IPv4>:8585/zsj/autotest/mcp/` 携带白名单或已授权普通用户的 Bearer 令牌访问，本机也可使用 `http://127.0.0.1:8585/zsj/autotest/mcp/`。走内网代理可使用 [Nginx 示例](scripts/nginx_mcp.conf.example)，只允许代理或受信任客户端访问 8585。

```bash
.venv/bin/python -m applications.mcp.scripts.scriptrunner_mcp --family all
```

旧的 `scripts/scriptrunner_mcp.py` 通过软链接指向同一个入口。HTTP 服务使用 `applications.mcp.http:create_app` 或 `applications.mcp.http:create_shared_app`。平台 API、网关和 Celery Worker 部署时使用同一版后端。已入队的导入任务继续使用原任务名。

```bash
.venv/bin/python -B -m unittest applications.mcp.tests.test_native_compatibility
.venv/bin/python -B -m unittest discover -s applications/mcp/tests -t .
.venv/bin/python -B -m applications.mcp.scripts.verify_jmeter_conversion ../Jmeter脚本
```

第一条命令在两个独立 Python 进程中对照本地 `master` 与工作区，使用进程内 HTTP 服务，无需切换分支。第二条运行包含对照测试的全套用例。没有本地 `master` 时跳过对照测试，未设置 `MCP_TEST_MYSQL_SOCKET` 时跳过真实 MySQL 执行。运行数据库用例须指向专用临时实例的套接字，使用空密码的本机 root 账户，并在实例中预建 `mcp_isolated_test` 空库。并发测试会在该库建表和写入，其余数据库用例会创建并清理独立的随机测试库。请勿连接业务实例。

最后一条命令离线验证真实 JMX，只统计转换结果，不请求业务服务。

## 客户端判断结果

先判断 HTTP 状态，再读取工具结果。网关返回 401 时保留 `WWW-Authenticate`，请检查 Bearer 凭据。403 且带 `X-MCP-Error: ORIGIN_REJECTED` 表示主机、来源或访问路径未通过校验，正文保持为空。身份接口拒绝访问时返回 403 和 `FORBIDDEN`。身份路由缺失、响应不符合约定时返回 502，平台连接不可用时返回 503。413 的 `error.details.max_bytes` 给出对应请求体限制。

MCP 工具的文本与 `structuredContent` 包含同一份结果。`isError=true` 时读取 `error.code`、`message`、`retryable` 与 `details`。字段校验错误使用 `INVALID_ARGUMENT`，每条诊断的 `path` 按从零开始的数组下标定位，`reason` 表示具体原因，`hint` 给出修改建议。

`ok=true` 表示工具已返回业务数据。按工具检查下列字段后再决定是否继续。

| 工具 | 字段 | 处理方式 |
| --- | --- | --- |
| prepare_script | data.state | needs_input 时处理 questions 和 issues，ready_for_review 表示待确认，published 才有正式脚本 |
| verify_script_samples | data.status | 检查 checks。failed 或 incomplete 都不能报告全部通过，发布结果看 preview.state |
| prepare_script_upload | data.status | open 建立会话，upload 提交文件，get 查询。ready 后将 main_file_id 用作导入的 file_id |
| start_script_import、get_script_import | data.status | queued、parsing 时按 import_id 查询。partial、failed 时查看 message、issues 和 source_ref。converted 表示草稿转换完成 |
| run_script | data.status | 提交后仅 passed 表示通过。blocked 时检查 reason 和 details，unknown 时按 run_id 查询，failed、partial 时检查报告 |

同一写操作保留原参数和 `request_id`。补齐权限后，上传、建稿和保存可以用原键重试权限拒绝的请求。上传会话已过期时使用新键重新打开并上传文件。收到 `REQUEST_IN_PROGRESS` 时稍后按原键查询，收到 `RESULT_UNKNOWN` 时先核对原回执或目标记录，避免换键重复提交。

### Dify 上传与保存

更新网关后，在 Dify 的 MCP 服务中刷新工具。上传工具的顶层参数包含三个动作的字段，各动作只传对应参数。

1. 用 `action=open`、`request_id`、应用标识和 `format=jmeter` 打开会话。
2. 能读取文件的工作流用新请求键、`action=upload`、`upload_session_id` 和 `files` 上传。每个文件传原始文件名 `name` 和字节的标准 Base64 编码 `content_base64`。不要让模型转写文件。仅有对话能力时，用户可使用 `upload_page_url` 上传。
3. 用 `action=get` 和 `upload_session_id` 查询文件，状态为 ready 时调用 `start_script_import`。等待异步任务时用 `get_script_import` 查询。
4. `status` 描述转换结果，`state` 描述草稿状态。按 `next_action` 处理阻塞项、待建配置和 `review_issues`。有样例时可按 `review_steps` 的步骤标识调用 `verify_script_samples`。基准验证可能改变审阅标识，使用最新的 `preview` 或重新查询导入结果。
5. 用户要求保存且审阅完成后，用 `save_script` 提交新请求键、`draft_id`、`expected_revision`（取 revision）、`review_id`、`decision=confirm` 和已确认的警告 ID。无需空修订。原导入版本与当前草稿版本不同时按提示读取最新预览。已发布时直接展示 `cases`。

## 数据驱动特殊值

在 `prepare_script` 的 `scenarios[].overrides` 中指定已有的请求字段。正文使用 JSON Pointer，请求头与查询参数使用键名。省略该条覆盖可保留原报文。原始请求模板中的同名文本不会自动转换。

| 单元格 | JSON 正文 | 业务请求头和查询参数 | 场景断言期望 |
| --- | --- | --- | --- |
| `#空字符串` | 空字符串 | 空字符串 | 空字符串 |
| `#NULL`（忽略大小写） | null | 空字符串 | null |
| `#单个空格` | 一个空格 | 一个空格 | 一个空格 |
| `#不发送` | 删除字段 | 移除该项 | 无删除语义 |

`#空值` 并非平台标记，需明确选择空字符串或 null。请求头仍遵守已有的名称限制。独立脚本会阻止同时改动同名正文与查询参数的覆盖。

JMeter 的 CSV 数据集默认按原文导入。仅在明确需要平台规则时，对 `start_script_import` 传 `csv_special_values=true`。已支持的单线程有限行、整字段变量引用会按行展开，适用于查询参数、业务请求头和 URL 编码表单。该选项不改变 JDBC 快照和 Python 文件的解析。

## 平台接入

[逐文件接入说明](INTEGRATION.md) 记录与 master 的差异和各处保留原因。

- [应用初始化](../../core/initializations/app_initialization.py) 调用 [register_mcp_routers](views/__init__.py)。已有接口沿用原路径和鉴权依赖。
- [自动化服务](../autotest/services/) 的单步调试、整脚本和任务执行共用导入规则。已发布脚本由平台执行，运行时仍需要这些接入点。
- 平台继续负责配置加载、权限判定、审计和 Celery 任务注册。MCP 专用处理逻辑在此目录维护。

详见 [接入指南](../../docs/scriptrunner-mcp.md) 和 [JMeter 转换说明](../../docs/jmeter-script-conversion.md)。
