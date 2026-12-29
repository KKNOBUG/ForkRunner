# MCP 与平台的接入点

本次核对基于本地 `master` 的 `968e52e9`。在后端仓库执行 `git diff --numstat --diff-filter=M master`，可以复核原有文件的差异。下表对照本轮调整前后原有文件的新增行数，包含注释、空行和缩进引起的整行替换。新目录、未跟踪文件、新增文档和兼容软链接均不计入。

本轮调整后，原有文件的差异从 22 个文件新增 123 行、删除 27 行降至 21 个文件新增 121 行、删除 27 行。保留的 121 行中，105 行用于运行和接入，1 行属于已有的日志安全修复，15 行属于配置示例、忽略规则和文档。

## 本轮兼容性修复

- [Python 清理](runtime/execution.py) 同时核对固定程序和导入来源。旧版重用清理步骤名时还需有来源描述或完整发布编码。普通步骤即使代码相同也按原生规则写回结果。导入步骤完成变量清理后继续执行断言。
- [JDBC 识别](runtime/database.py) 在变量校验和执行阶段区分普通备注和版本化映射。仅有 `@jmeter.jdbc.notes` 不触发导入分支。已识别的导入操作仍须通过只读 SQL 和目标配置校验。
- [专用生成函数](runtime/generators.py) 由 MCP 维护，四个函数不再挂到平台的 GenerateUtils 类。平台辅助函数列表恢复到 master。网关按原有名称合并可选函数，内部文本标记不作为用户可选的生成值。

## 运行时接入

- [HTTP 响应元数据](runtime/response.py) 随本次响应头对象携带状态码和未合并的重复头，无需修改平台的状态码传递参数。状态码存为对象属性，不添加响应头键，原生报告和调试结果仍返回普通字典。内部管线恢复 master 签名，曾直接传入临时关键字 `response_status` 的仓库外 Python 调用方应改用 `ResponseHeaders.from_response`。HTTP 和 MCP 接口契约保持不变。
- [公共接口引用快照](runtime/execution.py) 在[授权阶段](services/operations/execution.py)组装用例与根步骤，执行器沿用平台读取根步骤的方式。引用不匹配时仍阻断执行。
- [定时任务派发](tasks/schedule.py) 只为受托任务补充计划时刻，无法计算时跳过。普通任务沿用 master 的入队参数。

## 各文件保留原因

调整后为零的文件已与 master 一致。

| 文件 | 调整前 | 调整后 | 用途与影响 |
| --- | ---: | ---: | --- |
| [.env.example](../../.env.example) | 12 | 12 | 配置示例。记录环境变量和建表脚本位置，运行时不读取此文件。 |
| [.gitignore](../../.gitignore) | 2 | 2 | 本地保护。避免将草稿、回执和状态库提交到仓库。统计包含文件末尾换行的变化。 |
| [README.md](../../README.md) | 1 | 1 | 文档入口。链接到 MCP 接入指南。 |
| [autotest_dataset_loader.py](../../applications/autotest/services/autotest_dataset_loader.py) | 4 | 4 | 受托执行读取已确认的数据场景。回退到实时数据源会使执行内容偏离预览。 |
| [context.py](../../applications/autotest/services/autotest_runtime/context.py) | 0 | 0 | 已恢复原版，状态码由 MCP 在单次 HTTP 交换内传递。 |
| [assert_pipeline.py](../../applications/autotest/services/autotest_runtime/exchange/assert_pipeline.py) | 2 | 2 | 解析显式标记的场景断言默认值，供单步调试和直接断言调用。 |
| [extract_pipeline.py](../../applications/autotest/services/autotest_runtime/exchange/extract_pipeline.py) | 5 | 5 | 提取管线支持一条规则产生多个变量，也允许正则无匹配时跳过写入。 |
| [extractors.py](../../applications/autotest/services/autotest_runtime/exchange/extractors.py) | 3 | 3 | 注册状态码提取，保留同名数据库结果变量的原有语义。 |
| [pipeline.py](../../applications/autotest/services/autotest_runtime/exchange/pipeline.py) | 3 | 3 | 更新变量池前清理上轮残留行，断言前选择当前场景的期望值。 |
| [arithmetic.py](../../applications/autotest/services/autotest_runtime/placeholders/arithmetic.py) | 0 | 0 | 与 master 完全一致。保留原平台的变量拼接、算术判断和异常回退行为。 |
| [resolver.py](../../applications/autotest/services/autotest_runtime/placeholders/resolver.py) | 4 | 6 | 显式类型生成器保留数值，导入文本逐段拼接，专用函数经 MCP 白名单解析。 |
| [variable_flow.py](../../applications/autotest/services/autotest_runtime/validation/variable_flow.py) | 5 | 5 | 校验数据库结果列和行号变量，识别损坏的列映射。 |
| [autotest_step_debug_service.py](../../applications/autotest/services/autotest_step_debug_service.py) | 6 | 6 | 单步调试与整脚本共用 JSON 类型、原始重复响应头、状态码与变量清理。 |
| [autotest_step_engine.py](../../applications/autotest/services/autotest_step_engine.py) | 31 | 31 | 保留运行扩展导入 1 行、上下游变量核对 5 行、循环快照 2 行、Python 清理 2 行、引用快照 3 行、数据库执行分支与异常处理 14 行、HTTP 正文和响应处理 4 行。 |
| [user_crud.py](../../applications/user/services/user_crud.py) | 1 | 1 | 已有安全修复。避免将密码写入日志，建议独立保留。 |
| [celery_task_contract.py](../../celery_scheduler/celery_task_contract.py) | 3 | 3 | 登记导入任务与异步中心的对应关系，元数据在 MCP 的 tasks/contract.py 声明。 |
| [task_autotest_case.py](../../celery_scheduler/tasks/task_autotest_case.py) | 21 | 21 | 保留调度时刻与授权参数、重复触发检查、批次执行入口选择和扫描派发入口。任务抢占、批次和终态处理继续共用平台流程。 |
| [generate_utils.py](../../common/generate_utils.py) | 4 | 0 | 已恢复原版。原生辅助函数列表、签名与说明保持不变。 |
| [permission_action.py](../../common/permission_action.py) | 4 | 4 | 按原路径把受托任务回执判定为只读，避免改变权限同步结果。 |
| [celery_config.py](../../configure/celery_config.py) | 2 | 2 | 让 Worker 发现位于 MCP 目录下的导入任务。 |
| [project_config.py](../../configure/project_config.py) | 3 | 3 | 将 MCP 设置并入平台唯一的配置实例，复用原环境变量读取方式。 |
| [app_initialization.py](../../core/initializations/app_initialization.py) | 2 | 2 | 注册平台路由，沿用原路径及权限依赖。 |
| [app_middleware.py](../../core/middlewares/app_middleware.py) | 4 | 4 | 过滤响应样例请求正文，只将导入预览摘要写入审计。即使请求未到达视图，也需要保护正文。 |
| [autotest_enum.py](../../enums/autotest_enum.py) | 1 | 1 | 保留导入任务类型，供任务记录和异步中心读取。 |

## 兼容边界

- [原生对照测试](tests/test_native_compatibility.py) 比较本地 master 和工作区的辅助函数目录、实际请求、提取、Python 断言与普通数据库结果。[模板测试](tests/test_jmeter_functions.py) 以普通用例为对照，核对仅带 MCP 前缀的用例沿用平台解析规则。新导入模板和旧版已发布模板单独校验日期与地址的完整文本。
- 新导入的四个专用函数在模板中使用 `mcp_generate_` 前缀。旧版已发布脚本通过完整用例编码识别旧名称，MCP 草稿试发会在副本中补齐前缀。脱离用例上下文单独调试无标记的旧表达式时，平台沿用 master 的未定义函数处理方式。部署时同步升级网关、API 和 Worker，避免旧版执行器无法解析新模板。
- [导入器](services/jmeter/functions.py) 在需要保留文本格式时加入空字符串生成函数。运行时识别该标记和导入专用函数。旧版无标记的多变量模板按发布器生成的完整用例编码识别，仅在提供该编码的执行上下文中生效。
- [数据库适配](runtime/database.py) 逐条检查操作描述中的 `@jmeter.jdbc.` 映射。变量名相同的普通查询走原平台流程。映射损坏或版本未知时停止执行。映射被清空时，结合步骤来源与导入变量识别。旧版无来源步骤还需要完整的发布用例编码和导入阶段名称。

## 后续维护

- 工具、转换规则和导入逻辑在本模块内维护。平台自动化服务仅引用 [runtime](runtime/) 中的执行、数据库、HTTP 交换和变量生成入口。增加同类规则可复用这些入口。
- [调度适配](tasks/schedule.py) 选择受托执行函数。普通任务继续调用平台的 `batch_execute_cases`。导入查询先绑定受检参数，普通查询继续调用连接池的 `execute_sql`。
- Celery 的第 4 个位置参数沿用 master 的 `batch_code`。MCP 的 `scheduled_for` 和 `mcp_request` 按名称传递。仓库外若按旧 MCP 分支的位置传参，需改用关键字。
- 关闭独立网关不会移除已发布脚本的运行需求。即使只通过平台调试或任务调度执行这些脚本，后端和 Worker 也需要安装同版本的 MCP 模块。
