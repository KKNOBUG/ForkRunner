# ScriptRunner MCP

网关、平台接口、脚本转换、运行扩展和配套测试都在此目录。以下命令从后端仓库根目录执行。

| 位置 | 职责 |
| --- | --- |
| [server.py](server.py)、[http.py](http.py)、[catalog.py](catalog.py) | stdio 和 HTTP 服务、工具定义 |
| [settings.py](settings.py)、[authorization.py](authorization.py)、[route_policy.py](route_policy.py) | 配置声明、委托令牌校验、权限与审计规则 |
| [views](views/)、[schemas](schemas/) | 注册平台接口和校验导入参数 |
| [services](services/)、[import_worker.py](import_worker.py) | JMeter 转换、脚本隔离解析 |
| [runtime](runtime/)、[operation_json.py](operation_json.py) | 执行快照、变量生成、正文渲染和提取 |
| [tasks](tasks/)、[operation_task.py](operation_task.py) | 导入任务、委托调度和授权执行 |
| [scripts](scripts/)、[tests](tests/) | 启动入口、状态表 SQL、离线验证和回归测试 |

## 启动与验证

在项目 MySQL 库执行一次 [状态表 SQL](scripts/mcp_state.sql)。网关监听 `0.0.0.0:8520`，内部调用固定使用 `127.0.0.1` 和平台 SERVER_PORT。其他机器通过 `http://<服务器IPv4>:8520/mcp` 携带白名单 Bearer 令牌访问，本机也可使用 `http://127.0.0.1:8520/mcp`。请限制 8520 端口的访问来源，跨机器传输令牌时使用加密网络。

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

## 平台接入

[逐文件接入说明](INTEGRATION.md) 记录与 master 的差异和各处保留原因。

- [应用初始化](../../core/initializations/app_initialization.py) 调用 [register_mcp_routers](views/__init__.py)。已有接口沿用原路径和鉴权依赖。
- [自动化服务](../autotest/services/) 的单步调试、整脚本和任务执行共用导入规则。已发布脚本由平台执行，运行时仍需要这些接入点。
- 平台继续负责配置加载、权限判定、审计和 Celery 任务注册。MCP 专用处理逻辑在此目录维护。

详见 [接入指南](../../docs/scriptrunner-mcp.md) 和 [JMeter 转换说明](../../docs/jmeter-script-conversion.md)。
