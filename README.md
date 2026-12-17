# ForkRunner 后端

ForkRunner 后端是测试管理平台的服务端：为 Web 前端提供 HTTP API，并承载接口自动化、测试数据生成与平台治理的后台执行。

核心能力：

- **接口自动化**：用例与步骤树编排、数据源驱动、环境配置、任务调度、报告与执行明细，以及 HTTP、TCP、数据库、Redis、Python、openapi 等 15 类步骤的执行与调试；
- **测试数据生成**：接口文档解析 + 规则校验生成，可选 Claude Agent 沙箱智能生成，结果可一键应用到步骤数据源；
- **平台治理**：用户、角色、部门、菜单与路由管理，接口 RBAC 与行级数据权限，操作审计；
- **任务与调度**：Celery 异步队列、RedBeat 定时扫描、执行记录与产物下载；
- **辅助工具**：报文比对、虚拟数据生成、TCP Mock 调试端口。

技术形态为 FastAPI（Starlette + Pydantic 2）异步 API + Tortoise-ORM/MySQL + Celery/RedBeat + Redis。

## 目录

**第一部分 · 新手入门**

- [1. 快速开始](#1-快速开始)
- [2. 技术栈与基线](#2-技术栈与基线)
- [3. 目录结构](#3-目录结构)

**第二部分 · 开发必知**

- [4. 系统架构](#4-系统架构)
- [5. 环境配置](#5-环境配置)
- [6. 部署脚本](#6-部署脚本)
- [7. 数据库与迁移](#7-数据库与迁移)
- [8. 种子数据](#8-种子数据)
- [9. Celery 与异步任务](#9-celery-与异步任务)
- [10. 日志](#10-日志)

**第三部分 · 维护规范**

- [11. 业务模块](#11-业务模块)
- [12. 统一响应与异常](#12-统一响应与异常)
- [13. 中间件与白名单](#13-中间件与白名单)
- [14. 接口约定与路由 tags](#14-接口约定与路由-tags)
- [15. 权限控制](#15-权限控制)

---

## 第一部分 · 新手入门

> 包含：快速开始、技术栈与基线、目录结构。目标：完成依赖安装、配置准备与服务启动，建立工程与代码结构认知。

## 1. 快速开始

### 1.1 安装依赖

```shell
# 仓库根目录创建虚拟环境（无 pyproject/uv，唯一依赖清单为 requirements.txt）
cd ForkRunner
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 离线安装（有内网 wheel 源时）
pip install --no-index --find-links=/path/to/wheels -r requirements.txt
```

- 运行时要求 Python 3.13；`requirements.txt` 为 `pip` 全量冻结，没有 `pyproject.toml` / `uv.lock`。
- 仓库**未内置**离线 wheel 包（`output/docs/` 只有占位 `__init__.py`），离线部署需自备 wheel 目录或内网 PyPI 镜像。

### 1.2 准备配置

```shell
cp .env.example .env
vi .env
```

至少核对：`SERVER_PORT`、`SERVER_DEBUG`、`AUTH_SECRET_KEY`、`SECURITY_RSA_PRIVATE_KEY`、`DATABASE_*`、`REDIS_*`、`CELERY_BROKER_DB` / `CELERY_BACKEND_DB` / `CELERY_REDBEAT_DB`、`THIRD_PARTY_*`。

```sql
-- 数据库需提前建空库（表结构由启动时 aerich 迁移创建）
CREATE DATABASE <DATABASE_NAME> DEFAULT CHARACTER SET utf8mb4;
```

- `.env` 是全环境唯一配置且不入 git，修改后需重启服务生效；字段含义见第 5 章。
- `SERVER_HOST` **不在** `.env.example` 中，取代码默认值 `192.168.130.76`：换机部署必须 `export SERVER_HOST=<本机内网IP>`（或写进 `.env`），否则启动报 `cannot assign requested address`。
- `CELERY_*_DB` 应是三个互不相同的 Redis 库号（开发 7/8/9、测试 10/11/12、生产 13/14/15 为约定示例）；代码只校验非空，不强制校验互异，需部署时自行保证。

### 1.3 启动服务

#### 1.3.1 开发（前台直启 / 热重载）

```shell
# 仓库根目录
source .venv/bin/activate
python backend_main.py
```

顶层导入依赖「仓库根在 `sys.path`」：直跑时脚本所在目录即仓库根，无需额外设置；用 `uvicorn`/`gunicorn` CLI 时必须在仓库根启动（gunicorn 会把启动目录插入 `sys.path`）。部署脚本另导出 `PYTHONPATH=<项目根的上一级>`（沿用脚本口径，不影响顶层导入）。

需要热重载时用 uvicorn CLI（同样在仓库根目录）：

```shell
uvicorn backend_main:app --reload --host 127.0.0.1 --port <SERVER_PORT>
```

- `python backend_main.py` 内部是 `uvicorn.run(host=SERVER_HOST, port=SERVER_PORT)`，只适合本地单进程调试；端口必须与 `.env` 的 `SERVER_PORT` 一致——Celery 队列名、PID 文件、日志文件名、worker 节点名都按该端口派生，端口不一致会让同机实例互相串扰。
- 使用 uvicorn CLI 时监听地址由命令行决定，`.env` 的 `SERVER_PORT` 只参与上述派生。
- Windows 激活脚本为 `.venv\Scripts\activate`；同样必须在仓库根目录启动。
- 首次启动会连接数据库，按迁移策略创建/升级表，并写入系统必需种子（见第 7、8 章）；启动日志出现 `[权限契约]` ERROR 即为路由契约不合规（处理见 14.6）。`[权限规则]` ERROR 只在首轮种子初始化或调用 `POST /yk/base/router/refresh` 时输出，常规重启不会出现，不能仅凭启动日志判断其无问题。

#### 1.3.2 生产（Gunicorn）

```shell
# 仓库根目录（gunicorn 已在 .venv 中）
source .venv/bin/activate
export PYTHONPATH="$(cd .. && pwd)"
gunicorn -c gunicorn.conf.py backend_main:app

# 或走部署脚本：停旧 → 拉分支覆盖本地 → 启动 → 状态
./fastapi_deploy.sh start
```

- 生产不要用 `--reload`，也不要用 `python backend_main.py` 直启；进程管理、日志接管与多 worker 共写由 `gunicorn.conf.py` 负责（脚本见第 6 章）。
- 手动部署的完整命令（PID 停止、拉码、启动、校验）见 6.1 与本章命令组合，推荐直接用脚本。

#### 1.3.3 `gunicorn.conf.py` 的关键行为

| 配置项 | 值 | 行为说明 |
|--------|----|----------|
| `worker_class` | 自定义 `UvicornWorker` | 在 Gunicorn 进程内跑 ASGI（Uvicorn）；关闭 uvicorn 自带日志配置，日志统一交给 Loguru |
| `bind` | `SERVER_HOST:SERVER_PORT` | 监听本机内网 IP，**不是 `0.0.0.0`**；跨机访问受网卡与防火墙约束 |
| `workers` / `threads` | `4` / `4` | 4 个 worker 进程；`UvicornWorker` 是异步 worker，实际并发由事件循环与 worker 数承担，`threads` 仅在切换到 gthread 类 worker 时生效 |
| `preload_app` | `False` | 每个 worker 独立 import 应用，避免 fork 后连接池、事件循环等状态共享；代价是内存占用更高，且**每个 worker 的 lifespan 都会各跑一次迁移** |
| `timeout` | `300` | worker 单请求超时 5 分钟，超时由 master 重启该 worker |
| `max_requests` / `max_requests_jitter` | `1000` / `200` | 每个 worker 处理 1000–1200 个请求后自动重启（jitter 打散，避免同时重启），缓解内存泄漏 |
| `logger_class` | `InterceptGunicornLogger` | Gunicorn 自身 error 日志丢弃；HTTP 访问由 `uvicorn.access` 经 Loguru 写入应用日志（不混入 `gunicorn.error` 噪声） |
| `post_worker_init` | 重新 `wire_standard_loggers()` | Gunicorn 在 import 应用后会再次覆盖 handler，此处复接 Loguru，保证 worker 内日志不丢不重 |

### 1.4 启动 Celery 与 Beat

Celery 与应用共用同一份 `.env`（队列、库号、键空间均由配置派生），只在需要执行异步任务/定时任务时启动。

#### 1.4.1 开发（前台手工启动，便于看日志）

```shell
# 仓库根目录，两个终端分别执行
source .venv/bin/activate
export PYTHONPATH="$(cd .. && pwd)"

# Worker：-Q 必须覆盖默认队列与用例执行队列（示例端口 8520）
celery -A celery_scheduler.celery_worker:celery worker \
    --pool=solo -l INFO --hostname=worker_8520@%h \
    -Q 8520_default,8520_autotest

# Beat：定时扫描任务（调度器已由 celery_config 指定为 RedBeat，无需再传 --scheduler）
celery -A celery_scheduler.celery_worker:celery beat -l INFO
```

- 只消费 `{port}_default` 会让 `{port}_autotest` 上的用例执行任务永久滞留。
- 未传 `--logfile` 时日志落到 `output/logs/celery_logs/`（见第 10 章）；`--pool=solo` 为单进程串行，适合调试与重任务。
- 需要 prefork 并行时把 `--pool=solo` 换成 `-c <并发>`（默认 prefork），改之前先看 6.2 的进程重置要求。

#### 1.4.2 生产（部署脚本托管）

```shell
./celery_deploy.sh start        # 停旧 → 启动 Worker → 启动 Beat → 状态
./celery_deploy.sh status
./celery_deploy.sh restart      # 重启，不重新拉代码
./celery_deploy.sh stop
```

- 脚本按 `.env` 的 `SERVER_PORT` 生成队列、PID、日志与 `--hostname`，默认覆盖 `{port}_default,{port}_autotest` 两个队列。
- Worker 以 `--pool=solo --detach` 运行（单进程串行），`start` 后可跟一个并发数参数，但该参数在 solo 池下不提高实际并发。
- Celery 与 FastAPI 互不代管：`fastapi_deploy.sh` 不起 Celery，`celery_deploy.sh` 不碰 Gunicorn。

### 1.5 访问入口

FastAPI 默认的 `/docs` 已关闭（`docs_url=None`），`/redoc` 改挂到 `/toolbox/redoc`；只保留下列自定义路径：

| 入口 | 开发（本机） | 生产（示例） | 说明 |
|------|--------------|--------------|------|
| 根路由 | `http://127.0.0.1:8520/` | `http://<SERVER_HOST>:<SERVER_PORT>/` | 存活探测，返回统一成功响应体 |
| Swagger UI | `http://127.0.0.1:8520/toolbox/docs` | `http://<SERVER_HOST>:<SERVER_PORT>/toolbox/docs` | 自定义增强脚本（`static/swagger-ui/swagger-ui-enhancer.js`） |
| ReDoc | `http://127.0.0.1:8520/toolbox/redoc` | 同上（替换主机端口） | 使用本地 redoc bundle |
| OpenAPI | `http://127.0.0.1:8520/toolbox/openapi_url` | 同上（替换主机端口） | OpenAPI JSON |
| 静态资源 | `http://127.0.0.1:8520/static/*` | 同上（替换主机端口） | 头像、swagger-ui、redoc |

- 业务路由**没有**统一 `/api` 前缀：以 `/yk` 开头（`/yk/base`、`/yk/user`、`/yk/dept`、`/yk/toolbox`、`/yk/autotest`），另有一组 `/user` 自身接口。若前端/网关希望统一 `/api` 前缀，需在代理侧改写；文档入口是否对外暴露由网关策略决定。
- 直接验证服务是否起来，用 `curl http://127.0.0.1:8520/` 比打文档页更快。

## 2. 技术栈与基线

### 2.1 运行环境

| 组件 | 版本 / 要求 | 作用与约束 |
|------|-------------|------------|
| Python | 3.13 | 全部后端代码；使用 3.13 语法与标准库特性 |
| MySQL | 8.x，需预先建库，字符集 `utf8mb4` | 业务主库。连接串固定 `charset=utf8mb4&time_zone=+08:00`，`use_tz=False`、时区 `Asia/Shanghai`；连接池参数见 5.2 |
| Redis | 6+，需支持密码（用户名可空）与多库 | 业务缓存用库 0；Celery 另用 broker / result / redbeat 三个库，同机多实例靠库号隔离 |
| Oracle Instant Client | 可选 | 仅当用例需要连 Oracle 且 `ORACLE_CLIENT_MODE=thick` 时需要；连 11g 需 Client 19 |
| 操作系统 | 生产 Linux；开发 macOS / Windows | 生产（非 debug + Linux）启动强制迁移；开发迁移受 `DATABASE_AUTO_MIGRATION` 控制 |
| 包管理 | pip + `requirements.txt` | 无 pyproject/uv；升级依赖直接改清单并重装 |
| 部署命令 | `git`、`expect`、`gunicorn`、`celery` | `fastapi_deploy.sh start` 用 `expect` 完成交互式 `git fetch` |

### 2.2 Python 依赖

版本以 `requirements.txt` 冻结值为准，下表只列主链路依赖，完整清单见 `requirements.txt`。

| 类别 | 依赖（版本） | 作用 |
|------|--------------|------|
| Web 框架 | `fastapi` 0.115.6、`starlette` 0.40.0 | 路由、依赖注入、异常处理、OpenAPI 文档 |
| ASGI 服务器 | `uvicorn` 0.33.0、`gunicorn` 26.0.0、`uvloop` 0.21.0 | 开发直启；生产由 Gunicorn 管理 UvicornWorker；uvicorn 默认 `loop=auto`，装了 uvloop 即自动启用 |
| ORM / 迁移 | `tortoise-orm` 0.25.1、`aerich` 0.9.0、`pypika-tortoise` 0.6.5 | 全异步 ORM、模型迁移与 SQL 构建 |
| MySQL 驱动 | `asyncmy` 0.2.10（Tortoise 首选）、`aiomysql` 0.3.2、`pymysql` 1.1.1 | Tortoise 的 mysql 后端**优先** `asyncmy`、缺失才回落 `aiomysql`；被测库连接池用 `aiomysql`，同步脚本用 `pymysql` |
| 校验 / 配置 | `pydantic` 2.11.0、`pydantic-settings` 2.7.1 | 请求/响应 schema、`.env` → `PROJECT_CONFIG` |
| 任务队列 | `celery` 5.4.0、`celery-redbeat` 2.4.1 | 异步任务、定时调度与分布式锁 |
| 缓存 | `redis` 5.2.1 | 业务缓存、Celery broker/result/redbeat |
| HTTP 客户端 | `httpx` 0.28.1（主用）、`aiohttp` 3.10.11、`requests` 2.32.3 | 步骤引擎、第三方校验/同步均用 httpx（`HttpxClient` 封装）；`common/request` 里的 aiohttp/requests 封装当前业务代码未调用，属预留能力 |
| 加密 / 认证 | `cryptography` 45.0.7、`pyjwt` 2.10.1、`passlib` 1.7.4、`argon2-cffi` 23.1.0 | RSA-2048 传输加密、JWT 签发校验、argon2 口令哈希 |
| 数据 / 文件 | `openpyxl` 3.1.5、`pandas` 3.0.3、`numpy` 2.4.6、`aiofiles` 22.1.0、`python-multipart` 0.0.20 | xlsx 数据源与导入导出、上传下载 |
| 报文处理 | `jsonpath-ng` 1.7.0、`jsonpath` 0.82.2、`lxml` 5.3.0、`xmltodict` 0.14.2、`pyyaml` 6.0.2 | JSONPath/XPath 提取、XML/JSON 报文替换与比对、YAML 解析 |
| 造数 | `faker` 18.10.1、`xpinyin` 0.7.6 | 虚拟数据生成、中文转拼音 |
| 日志 / 序列化 | `loguru` 0.7.3、`concurrent-log-handler` 0.9.25、`orjson` 3.10.15 | 日志、跨进程时间轮转、快速 JSON |
| 数据库客户端 | `oracledb` 3.3.0、`asyncpg` 0.32.0、`pymysql` 1.1.1 | 执行库 Oracle / PostgreSQL 连接池、脚本/同步访问 MySQL |
| AI | `claude-agent-sdk` 0.2.96、`json_repair` 0.63.4 | 智能数据生成、枚举抽取结果的 JSON 修复 |

> `croniter`、`tenacity`、`jsonschema`、`dictdiffer`、`mcp`、`sse-starlette` 等在当前代码中未被直接 import（预留或由第三方包间接依赖），不要基于它们写新逻辑；`uvloop` 由 uvicorn 自动启用，属于实际生效的依赖。

### 2.3 工程基线

- **包前缀**：运行目录为仓库根，导入一律顶层包（`from configure import ...`、`from applications.autotest...`）；仓库根必须位于 `sys.path`（直跑时脚本目录即仓库根；gunicorn 会把启动目录插入 `sys.path`）。
- **模型发现**：`PROJECT_CONFIG.APPLICATIONS_MODELS` 扫描 `applications/<模块>/models/`，文件名主干以 `model` 结尾（`*_model.py`）才收录，末尾追加 `aerich.models`；新增模块目录或改模型文件名属结构性变更。
- **分层**：`models → schemas → services（*_crud.py 以单表持久化为主、部分文件同时承担跨表编排 / *_service.py 跨表编排）→ views（以编排为主）`，跨模块走对方 CRUD/Service。
- **配置唯一**：只有根 `.env`，没有多环境文件；禁止硬编码 host/port/队列名/密钥/路径。
- **依赖锁定**：只有 `requirements.txt`，无锁文件；升级依赖必须同步本文与清单。
- **时区与字符集**：数据库 `+08:00`、`utf8mb4`；Celery `Asia/Shanghai`；时间字段统一 `YYYY-MM-DD HH:MM:SS`。
- **任务契约**：新增 Celery 任务必须在 `CELERY_TASK_META` 登记，否则执行记录无法归类。
- **命名**：表统一 `tbx_` 前缀；模型文件 `*_model.py`（自动发现的前提）；CRUD 类继承 `ScaffoldCrud[Model, Create, Update]`；Schema 用 `<Entity>Create / Update / Select` 三段式；视图模块级 `APIRouter` 并在 `views/__init__.py` 聚合挂载。
- **字段约定**：主键统一 `ScaffoldModel.id`（BigInt），对外序列化改名为 `<entity>_id`；`created_user/updated_user` 用 `UpperCharField(16)` 且判定走 `normalize_username`（去空白+大写+截断 16）；软删统一 `state`（0 启用 / 1 禁用）；需要保序或避免 MySQL 键重排的 JSON 用 `JSONTextField`（LONGTEXT）。
- **文档与日志**：公共方法写中文 docstring（`:param:` / `:return:` / `:raises:`）；日志统一 `from configure import LOGGER`，关键路径记录「关键字段 + 异常回溯」，禁止打印凭证。

## 3. 目录结构

```
┌─ForkRunner
│  ├─applications                  - 项目下所有子应用存储目录
│  │  ├─autotest                   - 自动化测试：用例/步骤/数据源/环境/任务/报告/明细/调试
│  │  │  ├─models                  - 数据模型（*_model.py，启动自动发现注册）
│  │  │  ├─schemas                 - Pydantic 请求/响应模型
│  │  │  ├─services                - 业务逻辑与持久化（*_crud.py / *_service.py）
│  │  │  │  └─autotest_runtime     - 执行内核：协议/占位符/报文替换/提取断言/校验/沙箱
│  │  │  ├─views                   - 路由与视图函数（16 个）
│  │  │  └─dependencies.py         - 子应用依赖注入入口（AutoTestServices 聚合）
│  │  ├─data_generation            - 测试数据生成：文档解析/规则生成/智能生成/结果管理
│  │  │  ├─models / schemas
│  │  │  ├─services                - 任务状态机、文档解析、枚举抽取、工作簿导出
│  │  │  ├─views                   - 11 个数据生成接口
│  │  │  └─dependencies.py
│  │  ├─base                       - 菜单/角色/路由/审计/文件/权限规则/脚手架
│  │  ├─user                       - 登录、用户信息、白名单用户
│  │  ├─department                 - 部门树与闭包表
│  │  └─toolbox                    - 便捷工具
│  ├─celery_scheduler              - Celery 实现
│  │  ├─celery_base.py             - Tortoise 懒初始化、prefork 上下文、LOCAL_CONTEXT_VAR
│  │  ├─celery_worker.py           - Worker 实现：信号、日志接管、async 任务调度
│  │  ├─celery_task_contract.py    - 任务注册元数据与执行记录信封契约
│  │  └─tasks                      - 各个子应用的任务定义文件存放目录（task*.py 自动 import）
│  ├─common                        - 总项目中的公共方法、公共组件、公共工具类
│  │  ├─cache                      - Redis 连接池（按环境配置建池；另有同步池为预留）
│  │  ├─database                   - 被测库 MySQL/Oracle 连接池与执行（按环境配置建池）
│  │  ├─excel                      - xlsx 读写（openpyxl / pandas）
│  │  ├─request                    - httpx 客户端与 TCP 工具（aiohttp/requests 封装为预留）
│  │  ├─ai_prompts                 - 枚举抽取 Prompt
│  │  ├─jsonpath/xpath/xml/replace/convert   - 报文定位、替换与格式转换
│  │  ├─file/shell/url/generate    - 文件、系统命令、URL 拼装、虚拟数据生成
│  │  └─yaml/configparser/api_doc_convert    - 预留工具（当前业务未调用）
│  ├─configure                     - 总项目的各个配置文件存放目录
│  │  ├─project_config.py          - .env → PROJECT_CONFIG（唯一配置源）
│  │  ├─celery_config.py           - 队列、broker/result/redbeat、路由、Beat、时限
│  │  ├─database_config.py         - 被测库静态登记（预留，当前执行链路不使用）
│  │  ├─logging_config.py          - Loguru 初始化、stdlib 接管、日志轮转与清理
│  │  └─global_config.py           - 全局常量（日期时间格式等）
│  ├─core                          - 核心功能和实现
│  │  ├─decorators                 - 装饰器
│  │  ├─exceptions                 - 业务异常与全局异常处理器
│  │  ├─initializations            - 初始化：数据库/迁移/系统种子/权限契约
│  │  ├─middlewares                - 请求上下文、认证、审计中间件
│  │  └─responses                  - 统一响应处理
│  ├─enums                         - 总项目中的枚举构造：业务枚举、ResourceTag、错误码
│  ├─output                        - 总项目中的输出文件存储目录（不入 git）
│  │  ├─download                   - 导出下载产物（异步任务附件，storage_key 根目录）
│  │  ├─upload                     - 上传文件（数据源/接口文档，按用例/步骤分目录）
│  │  ├─logs                       - 应用与 Celery 日志（celery_logs 子目录）
│  │  ├─skills                     - Claude Agent Skill 包（智能数据生成，随仓库交付）
│  │  ├─template                   - 导入/导出模板 xlsx（数据生成模板按固定文件名读取，4 个数据生成模板仓库未提供）
│  │  ├─datagram                   - 预留目录（当前代码未使用）
│  │  ├─docs                       - 预留目录（当前代码未使用）
│  │  ├─jmx                        - 预留目录（当前代码未使用）
│  │  └─xlsx                       - 预留目录（当前代码未使用）
│  ├─services                      - 公共业务底座：依赖注入/数据权限/密码/加密/文件/信号量
│  ├─static                        - 静态资源：swagger-ui/redoc/默认头像
│  ├─migrations
│  │  └─models                     - aerich 迁移产物（不入 git）
│  ├─scripts                       - 部署脚本副本、业务种子 SQL、运维脚本（口令加密/迁移对齐/历史数据修复）
│  ├─docs                          - 专题文档（架构/配置/运维/接口契约/模块）
│  ├─fastapi_deploy.sh             - FastAPI（Gunicorn）Linux 启动/停止/状态脚本
│  ├─celery_deploy.sh              - Celery Worker/Beat Linux 启动/停止/状态脚本
│  ├─backend_main.py               - 项目的启动文件（app 定义与 lifespan）
│  ├─gunicorn.conf.py              - Gunicorn 进程管理器的配置文件
│  ├─requirements.txt              - pip 全量冻结依赖清单
│  ├─.env.example                  - 环境配置模板（.env 同名文件不入 git）
│  └─README.md                     - 项目的说明文档
```

- `services/*_crud.py` 以单表持久化为主（case/step/task 等同时承担跨表编排）、`*_service.py` 负责跨表编排与事务；`views` 以参数接收与响应为主，不新增复杂业务规则。
- `output/` 是运行产物目录（日志、下载、上传等不入 git）；`output/template/*.xlsx` 与 `output/skills/` 是随仓库交付的资产。
- `migrations/models/*.py` 由运行环境生成、被 `.gitignore` 忽略，磁盘编号不连续属正常现象。
- 本文是唯一维护口径；`docs/` 下的专题文档为补充材料，冲突时以本文与代码为准。

---

## 第二部分 · 开发必知

> 包含：系统架构、环境配置、部署脚本、数据库迁移、种子数据、Celery 异步任务、日志收集。目标：理解系统如何运行、如何部署，以及开发期必须遵守的约定。

## 4. 系统架构

### 4.1 分层与运行视图

```text
┌──────────────────────────────────────────────────────────────────────┐
│ 调用方（Web 前端，经代理或网关）                                      │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ 开发：Vite/网关代理按需转发
                               │ 生产：网关转发（后端无统一 /api 前缀）
┌──────────────────────────────▼───────────────────────────────────────┐
│ FastAPI 应用（Gunicorn master + 4 × UvicornWorker）                    │
│                                                                      │
│ 中间件：GZip → 请求上下文(trace/span) → 审计日志 → 认证(token) → CORS     │
│ 分层：views → dependencies → services/CRUD → models                   │
│ 横切：RBAC(ResourceTag/action) · 行级 DataScope · 统一响应/异常          │
└───────┬────────────────────────┬────────────────────────┬────────────┘
        │ Tortoise ORM           │ redis.asyncio          │ apply_async / task_routes
┌───────▼────────┐    ┌──────────▼─────────┐    ┌─────────▼──────────────────┐
│ MySQL 业务库    │    │ Redis              │    │ Celery                     │
│（唯一主数据）   │    │ db0：业务缓存       │    │ 队列：{port}_default        │
│                │    │ 另三库：broker /    │    │        {port}_autotest     │
│                │    │ result / redbeat   │    │                            │
└────────────────┘    └────────────────────┘    │ Beat：RedBeat，60s 扫描     │
                                               └─────────┬──────────────────┘
                                                         │ consume
                                          ┌──────────────▼─────────────────┐
                                          │ Worker（脚本默认 solo 单进程）   │
                                          │ ├ autotest：步骤引擎            │
                                          │ ├ 导入导出：xlsx → download     │
                                          │ └ 数据生成：文档解析/AI 生成     │
                                          └───────┬───────────────┬────────┘
                                                  │ 目标库连接      │ HTTP/TCP 请求
                                          ┌───────▼───────┐ ┌─────▼───────────────┐
                                          │ MySQL/Oracle  │ │ 被测系统            │
                                          │（业务执行库）  │ │（HTTP/TCP/Redis）   │
                                          └───────────────┘ └─────────────────────┘
```

- **纯 HTTP 平面**（Gunicorn/Uvicorn）以接口编排、查询与结果回写为主；批量/长耗时执行交给 Celery。单用例调试、数据源同步接口、`batch_execute` 等仍在请求内同步执行（见 11.1.1），属于已知的长请求风险点。
- **Celery 平面**与 Web 进程共享同一份 `.env`、同一个 MySQL 与 Redis 实例，靠队列名与三个 Celery 库号隔离。
- **Worker 直接读写业务库**：执行时读取用例/步骤/环境配置，回写报告/明细/用例状态与执行记录；不经过 HTTP 平面，但使用同一份 `PROJECT_CONFIG`。
- **数据生成**同样运行在 Worker：常规模式无外部依赖，智能模式调用 Claude Agent SDK（沙箱内运行 Skill）。
- 静态资源与文档由应用自身挂载（`/static/*`、`/toolbox/docs`）；生产经网关时需一并放行，或按安全策略关闭对外文档。

### 4.2 请求主链路

一次请求依次经过：GZip → 请求上下文 → 审计 → 认证 → CORS → 路由依赖（RBAC → 数据权限）→ 视图 → 服务/CRUD。

- 中间件职责、白名单与审计规则见第 13 章；
- 权限判定、角色分配与行级数据范围见第 15 章；
- 响应包装与异常映射见第 12 章。

### 4.3 部署视图

| 形态 | 入口 | 进程与端口 | 说明 |
|------|------|-----------|------|
| 开发 | `python backend_main.py` 或 `uvicorn backend_main:app --reload --port <SERVER_PORT>` | 单进程、热重载；Celery 前台手工启动 | 绑 `127.0.0.1`（uvicorn CLI）或 `SERVER_HOST`（直启）；队列与日志命名仍按 `.env` 端口派生 |
| 生产 | 网关 → `SERVER_HOST:SERVER_PORT` | Gunicorn master + 4 worker；Celery Worker/Beat 由 `celery_deploy.sh` 托管 | PID、日志、队列名按端口隔离；同机多实例需错开库名与 Celery 库号 |

启动脚本、日志路径与队列名见第 1、6、9、10 章。

## 5. 环境配置

唯一配置源：全环境共用一份 `.env`，由部署负责人按目标机器填写，**修改后重启生效**。`configure/project_config.py` 用 Pydantic Settings 加载该文件构建 `PROJECT_CONFIG` 单例，启动时校验必填项并组装连接串。

### 5.1 服务与安全

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `SERVER_PORT` | 是 | — | 服务监听端口（1–65535）。派生 Celery 两个在用队列名、PID 文件名、日志文件名、worker 节点名与 Gunicorn 进程名；同机多实例必须不同 |
| `SERVER_DEBUG` | 是 | — | 调试开关。`true`：额外输出彩色控制台日志、FastAPI 调试异常页、Tortoise 异常处理；`false`：只写文件日志。迁移策略见 7.2 |
| `SERVER_HOST` | 否 | `192.168.130.76`（代码默认） | 监听地址，同时用于 Gunicorn `bind` 与 TCP Mock。**不在 `.env.example` 中**，换机必须覆盖，否则 `cannot assign requested address` |
| `AUTH_SECRET_KEY` | 是 | — | JWT 签名密钥（长度 ≥ 64）。登录令牌签发与校验都用它，更换后所有已发令牌立即失效；与 RSA 私钥相互独立 |
| `AUTH_JWT_ALGORITHM` | 否 | `HS256` | JWT 签名算法，一般不改 |
| `AUTH_JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | 否 | `120` | 访问令牌有效期（分钟），写入 JWT 的 `exp` |
| `SECURITY_RSA_PRIVATE_KEY` | 是 | — | 传输加密 RSA-2048 私钥（PEM 的单行 base64）。环境配置口令解密使用；位数不符在首次使用时直接报错 |
| `THIRD_PARTY_USER_AUTH_URL` | 是 | — | 第三方/迁移用户校验地址，供登录回退校验调用 |
| `THIRD_PARTY_SYNC_APPS_URL` | 是 | — | 第三方应用信息同步地址，供 `POST /yk/autotest/project/sync` 调用 |
| `OPEN_API_RELAY_URL` | 否 | 空 | openapi 加解密中转地址；兼容旧键名 `OPENAI_RELAY_URL`。为空时 openapi 步骤会报“请设置有效的 OPEN_API_RELAY_URL 中转地址” |

### 5.2 MySQL

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `DATABASE_HOST` | 是 | — | 业务库 MySQL 主机地址 |
| `DATABASE_PORT` | 是 | — | 业务库 MySQL 端口 |
| `DATABASE_NAME` | 是 | — | 业务库库名；同机多实例必须不同 |
| `DATABASE_USERNAME` | 是 | — | 业务库账号 |
| `DATABASE_PASSWORD` | 是 | — | 业务库密码；只写入 `.env`，不得进日志或仓库 |
| `DATABASE_AUTO_MIGRATION` | 否 | `True` | 开发环境启动是否执行 aerich 迁移；仅 `SERVER_DEBUG=True` 时生效，生产（Linux）无条件迁移 |

> `DATABASE_URL` / `DATABASE_CONNECTIONS` 由上述字段自动组装：连接名 `default`、`charset=utf8mb4`、`time_zone=+08:00`、连接池 `minsize=10 / maxsize=40`、`pool_recycle=3600`、`autocommit=True`。

### 5.3 Redis 与 Celery

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `REDIS_HOST` | 是 | — | Redis 主机；业务缓存与 Celery 共用该实例 |
| `REDIS_PORT` | 是 | — | Redis 端口 |
| `REDIS_USERNAME` | 否 | 空 | Redis ACL 用户名，无 ACL 时留空 |
| `REDIS_PASSWORD` | 是 | — | Redis 密码；进入连接串时做 URL 编码 |
| `CELERY_BROKER_DB` | 是 | — | Celery broker（任务消息）库号；同机多实例须错开 |
| `CELERY_BACKEND_DB` | 是 | — | Celery result backend（任务结果）库号；建议与 broker 分开 |
| `CELERY_REDBEAT_DB` | 是 | — | RedBeat 调度与分布式锁库号；同机多实例**必须**错开，否则定时任务会重复/互抢 |

> 业务缓存固定使用库 0（`REDIS_URL` 由代码组装）；三个 Celery 库号应在部署时配置为互不相同，避免消息、结果与调度锁相互污染（代码不强制校验互异）。

### 5.4 Oracle

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `ORACLE_CLIENT_MODE` | 否 | 空（按 `thick`） | Oracle 连接模式，仅允许 `thick` / `thin`；`thin` 不兼容 11g 与部分 12.1，连 11g 需 `thick` + Instant Client 19 |
| `ORACLE_CLIENT_PATH` | 否 | 空 | `thick` 模式的 Instant Client 目录（`lib_dir`）；macOS/Windows 一般必填，Linux 可依赖 `ldconfig` / `LD_LIBRARY_PATH` |

### 5.5 日志

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `LOGGER_RETENTION_DAYS` | 否 | `30` | 启动时按文件最后修改时间清理应用/Celery 历史日志（含归档）；`0` 不清理 |
| `LOGGER_ROTATION_BACKUP_COUNT` | 否 | `30` | 每天零点轮转后保留的归档个数（`执行日志.log.YYYY-MM-DD`） |
| `LOGGER_FILE_NAME_PREFIX` | 否 | `执行日志` | 应用日志文件名前缀，决定 `output/logs/{前缀}.log`；一般无需修改 |

### 5.6 AI 能力（可选）

| 字段 | 必填 | 默认 | 功能与用途 |
|------|------|------|------------|
| `ENUM_AI_EXTRACTION_ENABLED` | 否 | `false` | 是否启用「接口文档备注枚举值抽取」（常规数据生成、勾选枚举规则时使用） |
| `ENUM_AI_MODELS` | 启用时必填 | `[]` | JSON 数组，按顺序故障转移；每项含 `name`、`api_key`、`base_url`、`model_name`、`response_format_type`（`json_schema`/`json_object`）、`timeout_seconds`、`max_retries`；`name` 不可重复 |
| `ENUM_AI_BATCH_SIZE` | 否 | `20` | 单批字段数（1–200） |
| `ENUM_AI_BATCH_MAX_CHARS` | 否 | `12000` | 单批备注字符上限（2000–100000） |
| `ENUM_AI_MAX_CONCURRENCY` | 否 | `2` | 批并发（1–5） |
| `ENUM_AI_TOTAL_TIMEOUT_SECONDS` | 否 | `60` | 枚举抽取总超时（秒） |
| `ENUM_AI_MAX_COMPLETION_TOKENS` | 否 | `8192` | 单次补全 token 上限（512–65536） |
| `CLAUDE_AGENT_ENABLED` | 否 | `false` | 是否启用数据生成「智能」模式 |
| `CLAUDE_AGENT_AUTH_TOKEN` | 启用时必填 | 空 | Bearer Token；兼容别名 `ANTHROPIC_AUTH_TOKEN` |
| `CLAUDE_AGENT_BASE_URL` | 否 | 空 | Agent 网关地址；为空使用 Anthropic 官方接口，必须 http(s) |
| `CLAUDE_AGENT_WORKSPACE_ID` | 否 | 空 | 网关侧工作区标识 |
| `CLAUDE_AGENT_MODEL` | 否 | `sonnet` | 模型名 |
| `CLAUDE_AGENT_MAX_TURNS` | 否 | `30` | 单任务最大轮次（1–100） |
| `CLAUDE_AGENT_MAX_BUDGET_USD` | 否 | `2.0` | 预算配置（当前不参与限费，仅保留字段） |
| `CLAUDE_AGENT_TIMEOUT_SECONDS` | 否 | `4800` | Agent 总超时（>0 且 ≤6000，实际应小于数据生成任务时限 6000s） |
| `CLAUDE_AGENT_CLI_PATH` | 否 | 空 | 外部 CLI 路径；默认使用 SDK 内置 CLI，非必要不填 |

> 两个开关互相独立：常规模式只在「project/integration 样式 + 勾选枚举规则」时调用枚举 AI；智能模式只走 Claude Agent，不走枚举 AI。启用前必须存在 `output/skills/test_data_generator/SKILL.md`，否则启动校验失败。

### 5.7 派生内容与代码内默认

| 派生项 | 规则 |
|--------|------|
| `DATABASE_URL` / `DATABASE_CONNECTIONS` | 由 `DATABASE_*` 组装，连接名 `default` |
| `REDIS_URL` | 由 `REDIS_*` 组装，固定库 0 |
| Celery `broker_url` / `result_backend` / `redbeat_redis_url` | 分别使用 `CELERY_BROKER_DB` / `CELERY_BACKEND_DB` / `CELERY_REDBEAT_DB` |
| 队列名 | `{SERVER_PORT}_default`、`{SERVER_PORT}_autotest`（代码另定义 `{SERVER_PORT}_perf` 与两条性能任务路由，但任务模块不存在，属预留/死配置） |
| PID / 日志 / 进程名 | 由部署脚本按端口命名：`gunicorn_{port}.pid`、`celery_worker_{port}.pid`、`celery_beat_{port}.pid`、`backend_main_{port}.log`、`Worker-{port}.log`、`Beat-{port}.log` |
| 监听地址 | `SERVER_HOST` 取代码默认值 `192.168.130.76`（不读 `.env.example`），**不是 `0.0.0.0`** |

- 应用标题/版本、文档路径（`/toolbox/docs` 等）、CORS、上传大小与后缀、分页默认值等是代码内默认，不通过 `.env` 配置；确需变更按代码修改流程处理。
- `.env.example` 未列出 `SERVER_HOST`、`AUTH_JWT_*`、`DATABASE_AUTO_MIGRATION`、`LOGGER_ROTATION_BACKUP_COUNT`、`LOGGER_FILE_NAME_PREFIX`，不写即按上表默认值生效，需要调整时自行补充。
- `.env.example` 中的 `DEV_DATABASE_HOST/PORT/NAME/USERNAME/PASSWORD` 五个键**当前配置类不读取**（`extra="ignore"`），属历史遗留，填写不生效。

## 6. 部署脚本

两个脚本都从 `.env` 读取 `SERVER_PORT`，自动 `cd` 到脚本所在目录、导出 `PYTHONPATH`（项目根的上一级），并在未激活虚拟环境时自动激活 `.venv`。

### 6.1 `fastapi_deploy.sh`

```shell
./fastapi_deploy.sh start     # 停旧 → 拉分支覆盖本地 → 启动 → 状态
./fastapi_deploy.sh restart   # 停旧 → 启动（不拉代码）
./fastapi_deploy.sh stop
./fastapi_deploy.sh status
```

- `start` 执行 `git fetch origin <GIT_BRANCH>` + `git reset --hard origin/<GIT_BRANCH>`，**放弃本地未提交改动**；不想拉代码用 `restart`。
- 脚本内 `GIT_BRANCH` 默认为 `toolbox-runner`、`GIT_USERNAME` / `GIT_PASSWORD` 为内置值：首次使用前按实际分支与账号修改（不要把真实凭据提交到公共仓库）。**当前脚本已内置明文凭据且被 git 跟踪，属安全风险，建议改为环境变量或凭据管理器**；当前远端没有 `toolbox-runner` 时 `fetch` 会失败。
- `stop`/`restart` 停止前会校验 PID 对应进程确为 gunicorn；PID 被无关进程复用时只清理过期 PID 文件，不误杀。
- 产物：`gunicorn_{port}.pid`、`backend_main_{port}.log`。

手动部署（不复用脚本时，`/zdhgj/python_projects/ForkRunner` 为示例部署路径，按实际目录替换）：

```shell
cd /zdhgj/python_projects/ForkRunner
source .venv/bin/activate
export PYTHONPATH="$(cd .. && pwd)"
SERVER_PORT="$(grep -E '^SERVER_PORT=' .env | head -n1 | cut -d= -f2 | tr -d ' \r')"

# 停旧：优先 PID 文件，命令行兜底
[ -f "gunicorn_${SERVER_PORT}.pid" ] && kill -TERM "$(cat gunicorn_${SERVER_PORT}.pid)"
sleep 10
pkill -f "backend_main:app" || true

# 拉码
git fetch origin <branch> && git reset --hard origin/<branch>

# 启动
nohup gunicorn -c gunicorn.conf.py backend_main:app \
      --pid="gunicorn_${SERVER_PORT}.pid" \
      --name="gunicorn_${SERVER_PORT}" \
      > "backend_main_${SERVER_PORT}.log" 2>&1 &

# 校验
sleep 10
ps -p "$(cat gunicorn_${SERVER_PORT}.pid)" -o pid,args
curl -s "http://${SERVER_HOST:-192.168.130.76}:${SERVER_PORT}/"
```

> 上面导出的 `PYTHONPATH` 指向项目根上一级，与部署脚本保持一致；启动目录仍是项目根，gunicorn 会把该目录插入 `sys.path`，顶层包导入因此可用。

### 6.2 `celery_deploy.sh`

```shell
./celery_deploy.sh start [并发数]        # 停旧 → Worker → Beat → 状态
./celery_deploy.sh restart [并发数]
./celery_deploy.sh stop
./celery_deploy.sh status
./celery_deploy.sh start-worker [并发数] | stop-worker
./celery_deploy.sh start-beat          | stop-beat
```

- Worker 以 `--pool=solo --detach` 启动，`-Q` 默认覆盖 `{port}_default,{port}_autotest`，`--hostname=worker_{port}@%h`。
- `--pool=solo` 为单进程串行执行，并发数参数不会提高实际并发度；改用 prefork 前必须验证 `worker_process_init` 中 Tortoise / 事件循环 / 日志 sink 的重置逻辑（`celery_worker.py` 已实现，改动需回归）。
- 产物：`celery_worker_{port}.pid`、`celery_beat_{port}.pid`、`output/logs/celery_logs/Worker-{port}.log`、`Beat-{port}.log`。
- 手动启动 Worker/Beat 的完整命令见 1.4.1。

### 6.3 同机多实例

一份代码目录只能有一份 `.env`，因此同机双环境需要**两份独立目录**（各自完整代码 + 各自 `.env`）。第二份 `.env` 至少错开：

| 字段 | 要求 |
|------|------|
| `SERVER_PORT` | 必须不同（队列、PID、日志、进程名随之错开） |
| `DATABASE_NAME` | 必须不同；MySQL 实例也不同时，`DATABASE_HOST/PORT/USERNAME/PASSWORD` 一并对齐 |
| `CELERY_BROKER_DB` / `CELERY_BACKEND_DB` / `CELERY_REDBEAT_DB` | 共用同一 Redis 实例时必须错开（如 7/8/9 → 10/11/12）；各自独立 Redis 时可相同 |
| `AUTH_SECRET_KEY` / `SECURITY_RSA_PRIVATE_KEY` | 建议各自独立，避免两环境令牌互通 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | 建议独立实例；共用时靠上面的库号隔离 |

之后在各自目录执行 `./fastapi_deploy.sh start` 与 `./celery_deploy.sh start`，命令完全一致。

## 7. 数据库与迁移

### 7.1 启动时的实际动作

`lifespan` 依次执行：绑定路由契约 → 校验契约（只报 ERROR 不阻断）→ `register_database` → `init_database_table`。其中 `register_database`：

1. `register_tortoise(..., generate_schemas=False)`，业务库连接名 `default`；
2. `aerich init_db(safe=True)`：aerich 表或业务表已存在则跳过建表；迁移目录若存在但无 `.py` 文件会先清理重建；
3. `aerich init()`；
4. 满足迁移条件时 `migrate(name="auto_migrate", no_input=True)`，再 `upgrade(run_in_transaction=True)`。

`no_input=True` 保证无人值守启动不会因 aerich 的交互确认卡住；同类型删列+新增的自动判定按 rename 处理，**改模型字段前必须先声明字段、索引、存量数据与回滚方案，确认后再迁移**。

迁移异常分支（代码实际行为）：

| 异常 | 处理 |
|------|------|
| `AttributeError`（迁移元数据与库记录不一致） | 删除 `migrations/` 后 `init_db(safe=True)`。注意：进入该分支时 `aerich_should_run_on_startup` 恒为真，代码中的 `else: raise RuntimeError` 实际不可达，开发环境同样会自动重建迁移目录 |
| 报错含 `init-db` / `init_db`（空库/未初始化） | 视为空库：`init_db(safe=True)` + `upgrade(run_in_transaction=True)` |
| 其它异常（字段已存在） | `upgrade(run_in_transaction=True, fake=True)`，记 WARNING「数据库已有本次迁移字段」 |

### 7.2 迁移何时执行

| 场景 | 是否迁移 |
|------|----------|
| `SERVER_DEBUG=False` 且 `SERVER_SYSTEM=Linux` | 始终执行，不提供关闭选项 |
| `SERVER_DEBUG=True` 且 `DATABASE_AUTO_MIGRATION=True`（默认） | 执行 |
| `SERVER_DEBUG=True` 且 `DATABASE_AUTO_MIGRATION=False` | 跳过，启动日志打印 WARNING |

> gunicorn 多 worker 时每个 worker 的 lifespan 都会各跑一次迁移，靠 `safe=True` 与异常兜底收敛；破坏性变更应前置为独立的发布步骤，不要依赖自动迁移。

### 7.3 迁移文件管理

- `migrations/models/*.py` 被 `.gitignore` 忽略，**不纳入 git**；磁盘编号不连续属正常现象，不能用它推断线上版本。
- 线上迁移状态以数据库 `aerich` 表记录为准；它与磁盘迁移文件对不上时，停掉应用后执行 `scripts/repair_aerich_alignment.py` 对齐，不要手工改 aerich 表。
- `scripts/repair_legacy_config_data.py` 用于历史环境配置数据纠正（只改数据不改表结构）；`scripts/encrypt_env_config_passwords.py` 用于把历史明文口令批量加密成 RSA 密文。

## 8. 种子数据

### 8.1 系统必需种子（启动自动写入）

由 `core/initializations/data_initialization.py` 在每次启动时执行，按「表非空即跳过」保证幂等：

| 分类 | 表 | 内容 |
|------|-----|------|
| 菜单 | `tbx_menu` | 7 个目录 + 33 个子菜单 + 1 个一级菜单；其中「Web 测试 / App 测试」「缓存数据库管理 / 外部数据库管理」「Python 帮助文档 / 文本解析 / 数据查询」等属前端占位项，后端无对应模块 |
| 路由 | `tbx_router` | 与 FastAPI RBAC 路由同源（`refresh_router` 写入，当前 204 条） |
| 角色 | `tbx_role` + `tbx_role_menus` + `tbx_role_routers` | 管理员 / 普通用户 / 访客用户三个内置角色及其数据范围、菜单与路由绑定 |
| 部门 | `tbx_dept` + `tbx_dept_nest` | `SYSTEM_DEPT`、`AUTOTEST_DEPT` 与闭包表 |
| 用户 | `tbx_user` + `tbx_user_role` | `admin`（超管）、`tester`、`guest`；初始密码见 `data_initialization.py`，首次登录后请立即修改 |

角色已存在时不会重建，但会把管理员角色的数据范围校正为 `ALL`；用户初始化要求部门与角色已就绪，否则报错并跳过，需确认前面的初始化是否成功。

### 8.2 业务示例种子

应用/标签/环境等**业务数据不随启动灌入**，需要时手工执行 `scripts/data_initialization.sql`：

```shell
mysql -h <host> -P <port> -u <user> -p <database> < scripts/data_initialization.sql
```

- 共 5 个分类，编号即依赖顺序：应用（ToolBox工具箱）→ 标签（3 个）→ 环境字典（UAT1–UAT3）→ 环境绑定（3 环境 × app/database/file）→ 环境配置（15 配置 × 3 环境）。
- 全部语句按自然键 `NOT EXISTS` 防重，可重复执行，不覆盖已有数据；前提是表已由 aerich 创建且应用至少启动过一次（负责人账号来自启动种子）。
- 环境配置中的地址与凭据是占位值，执行后需按真实环境修正；环境配置口令必须以 RSA 密文形态落库（保存接口会校验密文格式），不要直接塞明文。
- 跳过该 SQL 不影响启动与登录，只是没有示例应用/环境可用。

## 9. Celery 与异步任务

### 9.1 队列与路由

队列名只能由 `configure/celery_config.py` 派生：`{port}_default`、`{port}_autotest`（另有 `{port}_perf` 定义，但当前无对应的性能任务模块）。生产者必须经 `task_routes` 路由，禁止在 `apply_async` 中硬编码 `queue`。

| 任务注册名 | 队列 | 时限（软/硬，秒） |
|-----------|------|------------------|
| `celery_scheduler.tasks.task_autotest_case.run_autotest_task` | `{port}_autotest` | 25200 / 28800 |
| `celery_scheduler.tasks.task_execute_assign_case.execute_step_tree_task` | `{port}_autotest` | 3300 / 3600（全局） |
| `...task_export_case_datagram.export_testcases_task` | `{port}_default` | 3300 / 3600（全局） |
| `...task_export_case_script.export_case_scripts_task` | `{port}_default` | 3300 / 3600（全局） |
| `...task_import_case_script.import_case_scripts_task` | `{port}_default` | 3300 / 3600（全局） |
| `...task_public_api_to_script.generate_case_scripts_task` | `{port}_default` | 3300 / 3600（全局） |
| `...task_autotest_case.scan_and_dispatch_autotest_tasks` | `{port}_default` | 3300 / 3600（Beat 触发） |
| `...task_autotest_data_generate.generate_test_data_task` | `{port}_default` | 6000 / 6000 |
| `...task_autotest_data_generate.recover_timed_out_data_generate_tasks` | —（无 Beat 调度） | — |

另有 `task_example.task_example` 示例任务（无显式注册名、不参与业务）。任务文件按 `celery_scheduler/tasks/task*.py` 自动 import；新增任务还需在 `celery_scheduler/celery_task_contract.py` 的 `CELERY_TASK_META` 登记，否则执行记录拿不到 `task_type` 与展示名。数据生成的两个任务当前未登记，执行记录只有节点名。

### 9.2 关键运行参数

| 参数 | 值 | 影响 |
|------|----|------|
| `task_acks_late` | `True` | 任务执行完才 ack |
| `task_acks_on_failure_or_timeout` | `False`（全局） | 失败/超时不 ack，配合 `acks_late` 会在可见性超时后重投；`run_autotest_task` 单独设为 `True` 以终结消息 |
| `task_reject_on_worker_lost` | `True` | worker 崩溃时重投 |
| `visibility_timeout` | `36000` | 必须不小于最长任务硬时限（28800），防止长任务执行中被判失联重投 |
| `worker_prefetch_multiplier` | `1` | 一次只预取一个任务 |
| `worker_max_tasks_per_child` | `1000` | prefork 子进程处理满 1000 个任务后回收（solo 池不生效） |
| `result_expires` | `3600` | 结果 1 小时过期；业务查询一律读库，不依赖 result backend |
| `beat_schedule` | `scan-autotest-tasks`，60 秒 | 扫描到期定时任务并下发到 default 队列 |
| RedBeat 锁 | `redbeat_lock_timeout=600`、续租 `420` | 多 Beat 实例只有持锁者调度 |

执行记录 `tbx_autotest_record` 由 `task_prerun` / `on_success` / `on_failure` 信号维护：创建时回填 `celery_id`、节点名、`celery_trace_id`、触发方式、报告类型与执行快照，终态写 `celery_status`、耗时、`task_summary` 与 `task_error`；扫描任务不写记录。

### 9.3 执行记录与调度

- **记录维度**：一条 Celery 消息一条记录；`trigger_type` 由 `report_type == ASYNC_EXEC` 判为手动，否则为定时；`created_user` 优先取消息参数，任务类再回落任务维护人。
- **信封**：`task_summary` 统一为 `{success, error, message, batch_code, attachments, raw}`；`success` 仅在全部成功时为 true；错误摘要优先级为「显式 error → Celery 堆栈 → 业务失败明细（最多 3 条）→ 状态兜底文案」；附件通过 `storage_key`（必须在 `output/download` 内）下载。
- **到期判定**：扫描任务反推「不晚于当前的最近触发点」，`last_execute_time < prev_fire` 即到期（停机后只补发一次）；从未执行过时基准回落 `created_time`。
- **时效**：执行 N 次按日/周/月周期（回溯窗口 +2/+8/+62 天）；执行 1 次按 `trigger_dates`，本次启动时刻越过最后一个触发点后自动关闭调度。

## 10. 日志

| 服务 | 位置 | 轮转与保留 |
|------|------|-----------|
| 应用 | `output/logs/执行日志.log`（固定名，INFO 及以上） | 每天零点轮转，归档为 `执行日志.log.YYYY-MM-DD`；归档个数 `LOGGER_ROTATION_BACKUP_COUNT` |
| Celery | `output/logs/celery_logs/Worker-{port}.log`、`Beat-{port}.log`（或 `--logfile` / `CELERY_LOGFILE` 指定） | 同上，零点轮转；prefork 子进程会重建 sink |
| Gunicorn nohup | `backend_main_{port}.log`（项目根） | 由部署脚本重定向，不轮转，按需人工清理 |

- 应用日志由 `ConcurrentTimedRotatingFileHandler` 跨进程加锁，多个 Gunicorn worker 共写同一文件；
- 启动时按文件最后修改时间清理超过 `LOGGER_RETENTION_DAYS` 的应用日志与 Celery 日志（含归档、旧命名存量），跳过 `*.lock`；
- 每条日志自动携带 `trace_id`/`span_id`；客户端传入 `X-Trace-ID` 时响应头回传该值，并始终回传 `X-Span-ID`；`SERVER_DEBUG=True` 时额外输出到 stdout；Celery 前台启动（非 `--detach` 且 stderr 为终端）会追加终端 sink；
- Celery 只写自己的 Worker/Beat 日志，应用日志文件不混入 Celery 输出；
- Gunicorn 自身 error 日志被 `InterceptGunicornLogger` 丢弃，HTTP 访问由 `uvicorn.access` 写入应用日志。

---

## 第三部分 · 维护规范

> 包含：业务模块（autotest 为核心）、统一响应、统一异常、中间件、白名单、路由 tags、接口约定、权限控制（用户认证、数据行权限）。目标：统一维护口径，确保新增与维护代码和既有体系一致。

## 11. 业务模块

后端按领域拆成 6 个模块，基础设施类模块只做职责说明；`autotest` 是当前最复杂的业务域，下面按执行、代码、数据、步骤、契约与边界说明。

| 模块 | 职责 | 本文覆盖 |
|------|------|----------|
| `autotest` | 用例、步骤、数据源、环境配置、任务调度、报告、明细、调试、TCP 测试、报文比对 | **本章详细展开** |
| `data_generation` | 接口文档解析、常规/智能数据生成、结果应用与导出 | 11.2 |
| `base` | 菜单、角色、路由、审计、文件、权限规则、模型脚手架 | 略（基础设施） |
| `user` | 登录/迁移登录、令牌、自身信息、白名单用户 | 略 |
| `department` | 部门树与闭包表 | 略 |
| `toolbox` | 虚拟信息生成（`POST /yk/toolbox/generate/create_info`） | 略 |

### 11.1 autotest — 接口自动化

#### 11.1.1 执行链路拓扑

```text
手动入口                                    定时入口
POST /yk/autotest/task/run                  Celery Beat 每 60s
（任务 ID + 数据可见范围校验）                 scan_and_dispatch_autotest_tasks
        │                                          │ 到期任务下发 run_autotest_task
        └──────────────────┬───────────────────────┘
                           ▼
        apply_async(run_autotest_task) → {port}_autotest（__task_id 携带任务主键）
                           ▼
        _run_autotest_task_impl
          ├─ claim_execution：原子抢占执行权（多端点击 / Beat 重投只放行一条）
          ├─ 空用例直接写失败终态，不进入执行
          └─ AutoTestStepCrud.batch_execute_cases(...)
                           ▼
        batch_code = 时间戳-UUID（贯穿本批次全部报告与执行记录；明细通过 report_code 归属）
          ├─ PARALLEL：asyncio.gather 并发用例（结果保序）
          └─ SERIAL：逐用例串行
                           ▼
        _execute_one_case（单用例异常在此兜底，不中断整批）
          ├─ 执行次数 × 数据场景（dataset_enabled 时按数据源场景展开）
          ├─ 每轮 execute_single_case(update_case_state=False)
          └─ 全部轮次结束后 finalize_case_execute_state（全部成功才算成功）
                           ▼
        AutoTestStepExecutionEngine.execute_case
          返回七元组：(results, logs, report_code, statistics,
                        session_variables, defer_create_report, pending_create_details)
                           ▼
        同一事务落库：tbx_autotest_report + tbx_autotest_details + 用例状态
```

单用例入口与任务链路的差异：

| 入口 | 行为 |
|------|------|
| `POST /yk/autotest/task/run` | 只做校验与入队，立即返回 `task_id`；真正执行在 Worker |
| `POST /yk/autotest/step/execute_or_debugging`（无 `steps`，无数据场景） | 请求内同步执行已保存步骤树并落库 |
| `POST /yk/autotest/step/execute_or_debugging`（无 `steps`，带 `selected_dataset_names`） | 转 Celery（`execute_step_tree_task`），按数据场景逐轮执行 |
| `POST /yk/autotest/step/execute_or_debugging`（有 `steps`） | 调试执行（报告类型 `DEBUG_EXEC`），同步落库；数据场景最多 1 个 |
| `POST /yk/autotest/step/batch_execute` | 请求内同步批量执行（`env_id` 入参当前未接入引擎，仅告警） |

#### 11.1.2 代码模型拓扑

```text
views/（16 个业务视图 + __init__ 聚合出 autotest / autotest_public 两个蓝图）
   │  以参数接收、异常映射、统一响应为主；数据源/步骤视图含场景一致性等业务校验
   ▼
dependencies.py（AutoTestServices 聚合 13 项 CRUD/服务）
   + DependTagScope / autotest_scope_guard（用例归属收敛）
   ▼
services/
   ├─ 持久化服务 ×12（12 个 *_crud.py 文件；case/step/task 同时承担跨表编排）
   │    case / step / data_source / env / env_config / task / record /
   │    report / detail / project / tag / case_transfer
   ├─ 执行与领域编排（与上列部分文件交叉，不是独立文件集）
   │    step_engine（执行内核门面）· step_crud（树保存与批量执行）· step_debug（调试）
   │    data_source_service + data_source_parser · dataset_loader
   │    task_schedule（定时表达式）· report_crud / detail_crud / record_crud
   │    case_excel_service + case_excel_codec · project_sync_service · tool_service
    └─ autotest_runtime/（执行期，不碰 ORM）
         protocol_http / protocol_tcp / protocol_open_api / sandbox / builtin_variables / util_kv
         context / raw_text · placeholders/ · datagram/ · exchange/ · validation/
   ▼
models/*_model.py（12 个文件 / 13 个模型）→ Tortoise → MySQL

旁路：common/（HTTP/TCP 工具、DB/Redis 连接池、excel、jsonpath）
      celery_scheduler/tasks/（任务执行、单用例执行、4 个导入导出任务、数据生成任务）
      output/（upload / download / xlsx / datagram / logs / skills）
```

- 分层边界：view 以编排为主（部分视图含场景一致性校验）；CRUD 以单表持久化为主，case/step/task 等同时承担跨表编排；`autotest_runtime` 不访问数据库。
- 数据源链路：`views → DataSourceService（准入/分区采集/字段同步/矩阵清洗）→ DataSourceMatrixParser（方向识别与字符串化）→ CRUD`。

#### 11.1.3 数据模型拓扑

```text
tbx_autotest_project（应用主数据，project_code）
   │
   ├─< tbx_autotest_case（case_project→project.id，case_code，owner_user，case_tags JSON）
   │      ├─< tbx_autotest_step（case_id，parent_step_id 逻辑自关联，
   │      │        step_no，step_code，step_type，branch_index）
   │      │      └─< tbx_autotest_data_source（case_id + step_code，step_id，data_source_code）
   │      ├─< tbx_autotest_report（report_code 全局唯一，batch_code，round_no，
   │      │        case_state，step_pass_ratio）
   │      │      └─< tbx_autotest_details
   │      │            （report_code + case_code + step_code + loop_cycles 唯一）
   │      └─< tbx_autotest_case_transfer（prev_owner_user / next_owner_user）
   ├─< tbx_autotest_tag（tag_project→project.id，tag_code，tag_mode / tag_name）
   ├─< tbx_autotest_task（task_project→project.id，task_case_ids JSON，
   │        cases_execute_config）—— task_case_ids 逻辑指向 case，无外键
   └─< tbx_autotest_env_bind（project_id，env_type，env_code）
          ├── env_enum ──物理外键(RESTRICT)──▶ tbx_autotest_env
          │                                   （全局字典：无 state、无归属）
          └─< tbx_autotest_env_config（env_bind 物理外键，config_mode，
                  config_name，config_password）

tbx_autotest_record（task_code / batch_code / case_ids JSON / celery_id /
                    celery_status / task_summary）
   —— 独立记录表，一行对应一条 Celery 消息，按 task_code、batch_code 逻辑关联
```

- **autotest 模块内物理外键只存在于环境链**：`env_bind.env_enum → env`、`env_config.env_bind → env_bind`（`on_delete=RESTRICT`）。
- 其余关联用 BigInt 或 JSON 逻辑关联（`project_id`、`case_id`、`step_id`、`task_code`、`case_tags` 等），禁止新增物理外键。
- 对外契约优先 `*_code`；同聚合内部用 `id`。`report_code` 全局唯一，明细唯一键为 `(report_code, case_code, step_code, loop_cycles)`。
- 用例标签以 `case_tags`（标签 ID 列表）落在用例行上，标签表按 `tag_project` 归属应用；转让历史独立存 `tbx_autotest_case_transfer`。
- `tbx_autotest_env` 是全局共享字典：没有 `state` 与 `created_user`，不要套软删条件；`tbx_autotest_record` 按消息维度记录执行观测，扫描任务不写记录。

#### 11.1.4 步骤种类

`AutoTestStepType` 共 15 种，枚举存储中文值，前端常量与后端枚举必须同步：

| 存储值 | 关键配置 | 说明 |
|--------|----------|------|
| 用户变量 | `session_variables`（key/value/desc） | 按声明顺序解析后合并进会话变量池；`defined_variables` 是请求类步骤的局部变量，不是本步骤的载体 |
| 条件分支 | `branch_items`（if/elif/else）、子步骤 `branch_index` | 按序评估、命中即执行；子步骤按 `branch_index` 归属分支 |
| 等待控制 | `wait`（秒） | 暂停执行，0–300s |
| 循环结构 | `loop_mode`、`loop_maximums`/`loop_iterable`/`loop_conditions`、`loop_on_error` | 次数/列表/字典/条件四种模式；错误策略见 11.1.5 |
| TCP请求 | `tcp_*`（进制、长度前缀、结束符、连接方式、编码、HEX、读超时） | 长度前缀/结束符/RAW；支持 HEX、GBK |
| HTTP请求 | `request_url`/`request_method`/`request_header`/`request_body`、`request_config_mode` | 相对地址按环境配置解析，绝对地址不依赖配置 |
| openapi加解密 | `request_url` 等 + 中转地址 | 经 `OPEN_API_RELAY_URL` 中转加解密，业务体剥 `data` 层 |
| 代码请求(Python) | `code` | 受限沙箱：长度、模块白名单、禁改属性、反射逃逸名单 |
| 数据库请求 | `database_operates`（每项含 `config_mode`）、`database_searched` | 执行期按引用配置建池并解密密码；查到即止=返回行数>0 |
| Redis请求 | `redis_operates`（每项含 `config_mode`）、`redis_searched` | 同上，库号由配置决定；免密按密码是否为空判断，`is_no_password` 仅保存/展示、执行期未消费；查到即止=非 None/非空 |
| 引用公共脚本 | `quote_case_id`（运行期按用途重新拉取被引用用例的步骤树） | 复用公共脚本步骤树：被引用用例在独立变量池执行，结束后整体回灌外层（同名以被引用方为准） |
| 引用接口 | `quote_case_id` | 被引用用例必须只有一个 HTTP/TCP/openapi 根请求步骤 |
| 报文比对 | `datagram_field_compare` | JSON/XML 字段级差异 |
| 断言 | `assert_validators`（expr/operation/except_value） | 16 种比较方式，命中失败即步骤失败 |
| 提取 | `extract_variables`（name/scope/source/expr/index） | 请求类执行器在 `_execute()` 内完成提取/断言 |

新增或修改步骤类型时，后端至少同步这几处：`AutoTestStepType` 枚举、步骤/明细模型的容器字段（如 `request_*`、`tcp_*`、`loop_*`、`assert_validators`）、对应 schema 与校验、执行器并登记 `EXECUTOR_MAP`、runtime 校验（字段与变量引用）、步骤 CRUD 的字段规范化；前端类型/面板不在本仓库，需与前端同步发布。

#### 11.1.5 关键契约

| 契约面 | 约束 |
|--------|------|
| 保存 | 步骤树保存是整树事务；被淘汰步骤（含分支差量）物理删除并同步硬删其数据源；树结构校验只允许「循环结构 / 条件分支」挂子步骤并拦截祖先链循环引用；`POST /step/validate_tree` 在结构校验后追加「执行器字段 → 变量引用链」深度校验（`deep_validate=false` 只做结构）；`step_no` 不逐节点拦截，整树写完后 `assert_step_no_unique` 终态校验；公共族在根级调用时做整树约束校验 |
| 执行 | `execute_case` 返回七元组且执行阶段不写库；报告/明细/用例状态由调用方同事务落库；多轮调用 `update_case_state=False`，最后由 `finalize_case_execute_state` 统一回写 |
| 循环 | `loop_on_error`：`CONTINUE` 进入下一轮、`BREAK` 只中断循环、`STOP` 置 `stop_case_execution` 逐层上传到根；条件循环 100 轮护栏，超时只 break 不算失败 |
| 明细 | 只追加，执行链不得反写步骤定义；跳过步骤不写明细、不计统计；唯一键 `(report_code, case_code, step_code, loop_cycles)`，非循环步骤 `loop_cycles` 为 NULL |
| 数据源 | 仅 HTTP/TCP/openapi 请求步骤，以及用户脚本中的「引用接口」壳步骤可挂数据驱动（数据源挂在壳步骤，执行时注入内层请求步骤），公共族禁止；DB 唯一键 `(case_id, step_code)`，场景名由 dataset 内的 key 区分；分区键小写 `head/body/assert_head/assert_body`；整树保存会对携带 `data_source_id` 的新步骤复制出独立数据源（只复制解析结果，文件字段置空；复制失败不中断保存，仅清空指针） |
| 环境 | `env → env_bind（应用×环境×节点类型）→ env_config`；`config_mode` 是同应用同节点跨环境的逻辑唯一键；任务 `cases_execute_config` 三级引用（任务级 `env_mode`、用例级次数/环境、步骤级 `{env_id, config_type, config_mode}`）；执行前 `preload_execute_configs` 至多两次批量查询，把引用键解析为名称/地址快照 |
| 变量 | 两层池 `session_variables / defined_variables`；`extract_variables` 的产出写回 session；仅支持 `${...}`；占位符解析 `defined > session`，提取/断言查找 `session > defined` |
| 密码 | RSA 密文即存储态，保存只校验格式，仅执行期建 DB/Redis 连接池时解密 |
| 报告 | 每条数据场景独立报告；`report_code` 全局唯一；报告与明细同事务写入；批次查询按 `batch_code` 聚合 |
| 记录 | `tbx_autotest_record` 一行对应一条 Celery 消息；`task_prerun` 建 RUNNING，终态写 `celery_status`、耗时与 `task_summary`；扫描任务不写记录 |
| 权限 | 步骤/数据源无独立归属，范围跟随所属用例（`scope.for_tag(autotest.case)` + `assert_case_writable`），不能用 `STEP`/`DATASET` 标签判定 |

#### 11.1.6 配套能力

| 能力 | 入口 | 代码位置 |
|------|------|----------|
| 辅助函数 / 内置变量 | `GET /yk/autotest/tool/get`、`/yk/autotest/tool/builtin_variables` | `applications/autotest/views/autotest_tool_view.py` |
| 单用例执行 / 调试 | `POST /yk/autotest/step/execute_or_debugging`、`/yk/autotest/step/batch_execute` | `applications/autotest/views/autotest_step_view.py` |
| 公共接口导入/导出/转脚本 | `/yk/autotest/case/*` 下 4 个 `*_async`（报文导出、脚本导出、脚本导入、转脚本）+ 模板下载 | `applications/autotest/views/autotest_case_view.py`、`applications/autotest/services/autotest_case_excel_service.py` |
| 数据源 xlsx | 单步/多步上传下载、汇总模板、字段同步、矩阵构建 | `applications/autotest/views/autotest_data_source_view.py` |
| 应用同步 | `POST /yk/autotest/project/sync` | `applications/autotest/services/autotest_project_sync_service.py` |
| 用例转让 | `/yk/autotest/case/transfer/*` | `applications/autotest/views/autotest_case_transfer_view.py` |
| 报文比对 | `POST /yk/autotest/datagram_diff/compare` | `applications/autotest/services/autotest_runtime/datagram/datagram_diff.py` |
| TCP 测试服务器 | `/yk/autotest/tcp_test/*`（9091–9099 共 9 个端口） | `applications/autotest/views/autotest_tcp_test_view.py` |
| 定时调度 | Beat 60s → `scan_and_dispatch_autotest_tasks` | `celery_scheduler/tasks/task_autotest_case.py` |

#### 11.1.7 行为边界

- **公共族**：公共接口禁止打标签、挂数据源、拆多步骤，且自身不能再引用其他用例；公共脚本可选标签、禁止数据源；用户脚本必须打标签。公共用例被引用时禁止删除；切换为公共类型前要校验存量数据源与根步骤形态。
- **删除**：用例单删为物理删除（连带物理删步骤与数据源），批量删为软删（连带软删步骤）；步骤树保存时淘汰步骤物理删除。批量删除一律“全有或全无”。
- **TCP**：长连接是预留实现，执行与调试按短连接降级并记日志；`只发不收(长连接)` 仅发送不读取响应；对端无任何响应字节时只记日志、不判步骤失败（适合只发不答协议），最终成败仍由断言决定。
- **调试**：`DEBUG_EXEC` 走同一引擎并落 1 条报告 + 明细（不带 `batch_code`、不走 finalize），数据场景最多 1 个；`step_id`/`step_code` 缺失时用临时值兜底，调试明细不可按步骤关联。
- **统计与版本**：步骤统计按 `step_code` 去重，循环 N 轮只算 1 步；`case_version` 是用例通用版本号，任何 `update_case` 都会 +1，执行场景下多轮只在 finalize 回写一次、不按轮次累加；跳过与未执行步骤不计数、不写明细。
- **沙箱**：Python 步骤源码 ≤64KiB、import 白名单、禁自省属性、剔除危险 builtins，`type`/`print` 不注入；不要试图从步骤代码访问文件系统或网络。
- **历史示例与保留接口**：`/yk/autotest/http_xml_test/*` 是历史报文示例，禁止扩展；明细表另有超管维护接口，业务代码不得使用；`/yk/autotest/project/sync` 属外部系统集成边界。
- **跨模块**：数据生成任务未在 `CELERY_TASK_META` 登记，其执行记录只有节点名、没有 `task_type` 与任务展示名；`autotest_runtime` 与数据生成各自维护报文解析实现，涉及共享字段/报文契约时必须在同一批变更中同步两边。

### 11.2 data_generation — 测试数据生成

| 项 | 说明 |
|----|------|
| 表 | `tbx_autotest_data_generate_task`（任务，`task_code`/`celery_id` 唯一）、`tbx_autotest_data_generate_result`（场景结果，`(task_id, scene_name)` 唯一） |
| 状态机 | 进行中 → 成功 / 失败；终态不可回退；重复投递靠 `celery_id` 执行权校验 |
| 常规模式 | `POST /yk/autotest/data_generate/tasks_create`（xlsx + 规则码 0/1/2/3）；仅 project/integration 且勾选枚举时才调枚举 AI |
| 智能模式 | `POST /yk/autotest/data_generate/tasks/intelligent_create`；Claude Agent 沙箱分批生成，输出固定表头、禁公式 |
| 执行 | 队列 `{port}_default`；soft=hard=6000s；瞬时失败最多重试 2 次（15s/30s 退避） |
| 限制 | 文档 ≤16MB / 20000 行 / 256 列；请求字段 ≤10000；场景 ≤10000；智能输出 ≤64MB |

边界：模板下载接口依赖 `output/template/` 下的固定文件名（`ESB接口文档模板.xlsx`、`项目接口文档模板.xlsx`、`整合接口文档模板.xlsx`、`平台贷模版.xlsx`），仓库未提供时返回“{文件名}不存在，请将模板上传至output/template目录”；常规模式勾选枚举规则会就地改写上传文档（`interface_file_hash` 仍为改写前值）；`CLAUDE_AGENT_MAX_BUDGET_USD` 当前不参与限费。

### 11.3 平台治理（base / user / department / toolbox）

| 模块 | 能力 | 关键约束 |
|------|------|----------|
| `base` | 路由刷新、菜单、角色、审计、文件传输、传输加密公钥 | 路由刷新只收 `permission` 模式；审计脱敏与拒绝留痕；文件路径必须在 `output/` 内 |
| `user` | 登录（本地失败回退第三方迁移校验）、登出、自身信息、头像、用户 CRUD、白名单用户 | 登出递增 `token_version`；白名单用户独立令牌 + 有效期策略，禁止超管身份 |
| `department` | 部门树 + 闭包表 `tbx_dept_nest` | 部门变更需维护闭包表；数据范围按归属人当前部门动态解析 |
| `toolbox` | 虚拟信息生成 | 无持久化 |

## 12. 统一响应与异常

常规 JSON 接口返回同一响应结构，下载类接口直接返回文件流（异常时仍返回统一错误结构）；异常统一由全局处理器转成该结构，视图层只负责按类型映射。

### 12.1 统一响应

```json
{"code": "000000", "status": "success", "message": "请求成功", "data": null, "total": null}
```

| 场景 | code / status | HTTP |
|------|---------------|------|
| 成功 | `000000` / `success` | 200 |
| 通用失败 | `999999` / `failure` | 200 |
| 参数校验失败 | `400400` | 200 |
| 认证失败 | `400401` | 200（认证中间件令牌校验失败为 401） |
| 无权限 | `400403` | 200 |
| 资源不存在 | `400404` | 200 |
| 服务端错误 | `500500` | 200（除 401 外业务响应不使用非 200 状态码） |

- 响应类在 `core/responses`：`SuccessResponse`、`FailureResponse`、`ParameterResponse`、`NotFoundResponse`、`DataBaseStorageResponse`、`DataAlreadyExistsResponse`、`ForbiddenResponse`、`UnauthorizedResponse`、`InternalErrorResponse` 等。
- `data` 未传时为 `null`（不是 `{}`）；单条对象主键对外改名为 `<entity>_id`；`total` 为分页总数或单条计数。
- 业务失败码粒度较粗：参数、存储、已存在都可能返回 `400400`；`400404`、`400403`、`400401` 分别对应不存在、无权限、认证失败。
- 业务异常默认 HTTP 200；只有认证中间件的令牌校验失败使用 401，登录失败仍是 200 + `400401`。
- 调用方以 `message` 展示错误；401/403 另由拦截器统一处理。

### 12.2 统一异常

业务异常统一继承 `core/exceptions.BaseExceptions`，常用子类：`ParameterException`、`NotFoundException`、`DataAlreadyExistsException`、`DataBaseStorageException`、`NoPermissionException`、`NoAuthenticateException`、`NotImplementedException`，以及文件、序列化、超时类异常。

视图标准捕获顺序（`NoPermissionException` 必须最先重抛）：

```python
try:
    ...
except NoPermissionException:
    raise
except NotFoundException as e:
    return NotFoundResponse(message=str(e.message))
except ParameterException as e:
    return ParameterResponse(message=str(e.message))
except DataAlreadyExistsException as e:
    return DataAlreadyExistsResponse(message=str(e.message))
except DataBaseStorageException as e:
    return DataBaseStorageResponse(message=str(e.message))
except Exception:
    LOGGER.error(...)
    return FailureResponse(message="暂时无法完成操作，请稍后重试")
```

全局处理器兜底规则：

| 触发 | 处理方式 | 返回 |
|------|----------|------|
| `RequestValidationError` / `ResponseValidationError` | 汇总字段路径与提示 | `ParameterResponse`（`400400`） |
| `HTTPException` | 401/403/404/405/408/429/500/502/504 逐项映射；403 写 `request.state.audit_denied` | 对应的 `Unauthorized` / `Forbidden` / `NotFound` 等 |
| `NoPermissionException` | 写 `audit_denied`，由审计中间件留痕 | `ForbiddenResponse`（`400403`） |
| `DoesNotExist` | 只记 WARNING，不输出模型名与查询条件 | `NotFoundResponse`（`400404`） |
| 视图未捕获的 `BaseExceptions` | 只记 WARNING | `FailureResponse`（`999999`，**子类业务码会丢失**） |
| 其他未预期异常（`ValueError`、`OSError`、ORM 异常等） | ERROR + 完整堆栈 | `FailureResponse`（`999999`），不暴露异常原文 |

- 预期业务异常必须在视图捕获并映射，不能依赖全局处理器保留错误码。
- 用户文案与日志分离：响应不出现表名、SQL、异常类名、堆栈、密码、令牌；完整堆栈只进日志。
- 文案约定：未预期兜底用“暂时无法{动作}{对象}，请稍后重试”；可归因失败用“{动作}失败，{原因}”；查无数据用“未找到[{字段}={值}]的{对象}记录，请稍后重试”。

## 13. 中间件与白名单

中间件顺序固定，调整顺序会改变认证与审计语义。

### 13.1 执行顺序

| 顺序 | 中间件 | 职责 |
|------|--------|------|
| 1 | `GZipMiddleware` | 响应压缩（大于 1KB 时） |
| 2 | `request_context_middleware` | 解析 `X-Trace-ID`（可选，不生成）、分配 SpanID，按需回传响应头；日志自动带 trace/span |
| 3 | `logging_middleware` | 审计落库与脱敏；只处理写类动作、未识别动作与 403 拒绝 |
| 4 | `auth_middleware` | 白名单放行；其余校验 `token`，失败返回 401 |
| 5 | `CORSMiddleware` | 跨域策略（`PROJECT_CONFIG.CORS_*`） |
| 6 | 路由依赖 | `DependPermission`（RBAC）→ `DependTagScope`（行级数据权限）→ 视图 |
| 7 | 视图 → 服务 → CRUD/模型 | 业务编排、事务、持久化 |

### 13.2 请求上下文

- `X-Trace-ID` 由客户端传入（可选，缺失时不生成）；服务端为每次入站请求生成 `X-Span-ID`。响应头仅在对应值存在时回传 `X-Trace-ID`/`X-Span-ID`/`X-Parent-Span-ID`，父 Span 使用 `X-Parent-Span-ID`。
- 日志自动注入 `trace_id`/`span_id`；Celery 任务通过消息头延续同一条追踪链（下发时写入 headers，Worker 在任务执行前恢复）。

### 13.3 审计

- 只对 `AUDITED_ACTIONS`（新增、更新、删除、上传、下载、执行）、`unknown` 与 403 拒绝落 `tbx_audit`；普通查询直接透传。
- `unknown` 采用 fail-closed：行为无法判定时也记录，避免漏审。
- 403 拒绝即使命中排除路由也要留痕；排除项：`/static/*`、`/`、`/yk/base/audit/list`、`/yk/base/audit/search`、docs/redoc/openapi。
- 请求体为 JSON 时递归脱敏后落库；非 JSON 原文不落审计；下载、HTML、图片、长文本只记占位符（如 `<FILE DOWNLOAD>`）。
- 审计记录包含资源族（`request_tags`）、summary、方法、路径、客户端、请求头、参数与响应摘要。

### 13.4 认证与白名单

令牌放在请求头 `token`（不是 `Authorization: Bearer`）。公开白名单（`auth_middleware.PUBLIC_WHITELIST`）：

| 方法 | 路径 | 用途 |
|------|------|------|
| `POST` | `/yk/user/login` | 登录 |
| `GET` | `/` | 根路由/存活探测 |
| `GET` | `/toolbox/docs` | Swagger UI |
| `GET` | `/toolbox/redoc` | ReDoc |
| `GET` | `/toolbox/openapi_url` | OpenAPI JSON |
| `*` | `/static/*` | 静态资源 |
| `*` | `/yk/autotest/tcp_test/*` | TCP 测试服务器 |
| `POST` | `/yk/autotest/task/devops/publish/start` | DevOps 发布触发（第三方免鉴权） |

- 可选认证（`OPTIONAL_AUTH_WHITELIST`）：`POST /yk/user/logout`，允许失效令牌完成本地退出。
- 白名单之外先认证：无令牌、令牌无效或过期返回 HTTP 401；非 401 的认证异常返回 HTTP 200 + `500500`，避免调用方误判为登出。
- 认证结果缓存在 `request.state.current_user`，同一请求的中间件、依赖、审计只查一次用户表。

### 13.5 CORS

- 由 `PROJECT_CONFIG.CORS_*` 控制：默认来源包含 localhost 系列与 `*`，方法与请求头为 `*`，允许携带凭证，暴露头 `*`，预检缓存 600 秒；生产按实际域名收紧（`*` + 凭证组合存在风险）。

### 13.6 约定

- 新增公开接口必须同步白名单，否则会被 401 拦截；只需登录态、不参与 RBAC 的接口用 `DependAuth`，不要加白名单。
- 公开与仅认证路由不会写入 `tbx_router`，也不参与角色授权（详见第 15 章）。
- 白名单按「方法 + 路径」精确匹配或前缀匹配，路径结尾 `/` 会先归一。

## 14. 接口约定与路由 tags

### 14.1 路径与行为

接口行为由**路径末段动词**决定（`common/permission_action.derive_action`），不看 `summary`：

1. `DELETE` 一律判为删除；
2. 末段按 `_` 分词，取位置最后的已知动词（`query_export` → 下载，`export_query` → 查询）；
3. `GET` 无动词回落为查询；
4. 其他方法无动词为 `unknown`：动作无法归类，启动日志输出 ERROR；审计会按 `unknown` 记录（fail-closed），但该记录不能作为可靠的动作语义。路由仍会写入 `tbx_router`：业务域资源会按资源族补绑，系统域资源因不满足 `read` 条件不会绑定给普通/访客角色（实际 403）。因此它既不能作为可靠语义，也不能当统一兜底，必须修正。

| 行为 | 动词 |
|------|------|
| 新增 | `create`、`add`、`copy`、`duplicate`、`generate`、`register`、`sync` |
| 更新 | `update`、`save`、`move`、`pin`、`bind`、`unbind`、`transfer`、`authorized`、`reset`、`renew`、`assign`、`enable`、`disable` |
| 删除 | `delete`、`deletes`（批量）、`remove`、`clear`、`logout`、`revoke` |
| 上传 | `upload`、`import`、`parse` |
| 下载 | `download`、`export` |
| 执行 | `run`、`start`、`stop`、`debug`、`debugging`、`execute`、`compare`、`precheck`、`test`、`connection`、`login` |
| 查询 | `search`、`list`、`get`、`query`、`validate`、`build`、`read`、`fetch` |
| 运维 | `refresh` |

新增动词必须同时改 `common/permission_action.py` 的 `VERB_ACTIONS` 与上表。

### 14.2 模块前缀

| 前缀 | 挂载方式 | 说明 |
|------|----------|------|
| `/yk/base` | `router_secure` / `menu_secure` / `role_secure` / `audit_secure` / `file_secure`，均 `DependPermission` | 系统管理：路由、菜单、角色、审计、文件 |
| `/yk/base/security` | `security_self`，`DependAuth` | 传输加密公钥（仅认证，不入路由表） |
| `/yk/user` | `user_public` / `user_secure`（`DependPermission`） | 登录、用户管理 |
| `/user` | `user_self`（`DependAuth` + `DependLoginUser`）/ `accept_user_secure`（`DependPermission` + `DependSuperUser`） | 自身信息、白名单用户管理 |
| `/yk/dept` | `DependPermission` | 部门树 |
| `/yk/toolbox` | `DependPermission` | 便捷工具 |
| `/yk/autotest` | `DependPermission`；`/yk/autotest/tcp_test` 与 `/yk/autotest/task/devops` 由公开蓝图挂载 | 自动化测试、数据生成（`/data_generate` 子前缀） |

`/yk/autotest/tcp_test/*` 与 `/yk/autotest/task/devops/publish/start` 与公开白名单同时生效：无需令牌、审计按 `user_id=0` 记录。

### 14.3 路由 tags 的作用

路由 `tags` 必须写 `ResourceTag.X.desc`（如 `自动化测试:用例`），它是**资源族的唯一来源**，禁止手写中文字面量。`include_router(..., tags=[ResourceTag.X.desc])` 后，启动契约按 `desc` 精确匹配（含半角冒号），取第一个命中的 tag。

> 现状例外：`app_initialization.py` 中 `/yk/user`、`/user`、`/yk/toolbox` 共 5 处仍手写 `"系统管理:用户"` / `"便捷工具:工具箱"`，取值与 `ResourceTag.USER.desc` / `TOOLBOX.desc` 相同，因此当前契约正常；修改这两个 `desc` 前必须先把这 5 处改为 `ResourceTag.*.desc`。

| 作用面 | 说明 |
|--------|------|
| 权限契约 | 绑定 `route.resource`；未命中为 `None`，启动日志输出 `[权限契约]` ERROR |
| 角色自动绑定 | 内置角色按资源族分配路由；未登记资源族的路由只绑定给管理员 |
| 审计归类 | 写入 `tbx_audit.request_tags`，未登记归 `legacy` |
| 行级数据权限 | 只有 `scope_aware=true` 的资源族进入标签范围配置与 `DataScope` 过滤 |
| 授权配置面 | 资源族决定标签范围的可选项；若有本地资源族常量或文案表，需同步维护 |

**资源族注册表（`enums/resource_enum.py` 的 `ResourceTag`）**：

| code | 路由 tags（`desc`） | 资源域 | 行级数据权限（`scope_aware`） |
|------|--------------------|--------|------------------------------|
| `system.user` | 系统管理:用户 | 系统管理 | 否 |
| `system.router` | 系统管理:路由 | 系统管理 | 否 |
| `system.menu` | 系统管理:菜单 | 系统管理 | 否 |
| `system.role` | 系统管理:角色 | 系统管理 | 否 |
| `system.audit` | 系统管理:审计 | 系统管理 | 否 |
| `system.file` | 系统管理:文件 | 系统管理 | 否 |
| `system.dept` | 系统管理:部门 | 系统管理 | 否 |
| `system.security` | 系统管理:安全 | 系统管理 | 否 |
| `application.project` | 应用管理:项目 | 应用管理 | 是 |
| `application.env` | 应用管理:环境 | 应用管理 | 是（指环境绑定 `tbx_autotest_env_bind`，不是环境字典） |
| `application.env_config` | 应用管理:环境配置 | 应用管理 | 是 |
| `application.tag` | 应用管理:标签 | 应用管理 | 是 |
| `autotest.case` | 自动化测试:用例 | 自动化测试 | 是 |
| `autotest.step` | 自动化测试:步骤 | 自动化测试 | 否（范围跟随所属用例） |
| `autotest.report` | 自动化测试:报告 | 自动化测试 | 是 |
| `autotest.detail` | 自动化测试:明细 | 自动化测试 | 是 |
| `autotest.tool` | 自动化测试:工具 | 自动化测试 | 否 |
| `autotest.data_generation` | 自动化测试:数据源生成 | 自动化测试 | 否 |
| `autotest.dataset` | 自动化测试:数据源 | 自动化测试 | 否（范围跟随所属用例） |
| `autotest.debug` | 自动化测试:调试 | 自动化测试 | 否 |
| `task.task` | 任务管理:任务 | 任务管理 | 是 |
| `toolbox.toolbox` | 便捷工具:工具箱 | 便捷工具 | 否 |
| `toolbox.http_compare` | 便捷工具:报文比对 | 便捷工具 | 否 |

### 14.4 列表与分页

- `GET /xxx/list`、`GET /xxx/get` 用 Query；`POST /xxx/search` 用 Body；
- 分页字段 `page`（默认 1）、`page_size`（默认 10；主列表一般为 `10–99999`，明细/子列表按各自 schema 收紧，如 `1–100`、`1–200`）、`order`（字段数组，`-` 表示倒序）；
- 响应 `total` 为总条数，`data` 为当前页列表或对象；行级删除权限由后端在列表项注入 `can_delete`。

### 14.5 示例：新增接口

需求：给用例增加“查询执行趋势”接口。第一版这样写（新视图挂在 `prefix="/case"` 下，tags 误写成中文标签）：

```python
# applications/autotest/views/autotest_case_trend_view.py
@autotest_case_trend.post("/trend", summary="查询用例执行趋势", description="按天统计用例执行结果")
async def search_case_trend(...):
    ...

# applications/autotest/views/__init__.py —— 错误写法：手写中文标签
autotest.include_router(autotest_case_trend, prefix="/case", tags=["自动化测试:用例统计"])
```

问题一：`tags` 未命中 `ResourceTag.desc`，`resource=None`；问题二：`POST /yk/autotest/case/trend` 末段 `trend` 不是已知动词，`action=unknown`。启动日志会同时报两条：

```text
[权限契约] 资源族未登记 tags=['自动化测试:用例统计'] POST /yk/autotest/case/trend
[权限契约] 路径末段不符 缺少预定义词根 POST /yk/autotest/case/trend
[权限契约] 共 2 项待修正，启动继续；
```

刷新路由（或在角色补绑阶段）还会再报：

```text
[权限规则]路由资源族未登记, method=POST, path=/yk/autotest/case/trend, tags='自动化测试:用例统计'。请按 backend/README.md「接口路径与行为规范」修正
[权限规则]路由路径末段缺少已知动词, method=POST, path=/yk/autotest/case/trend, tags='自动化测试:用例统计'。请按 backend/README.md「接口路径与行为规范」修正
```

> 代码提示中的 `backend/README.md` 是历史路径，本仓库实际文档为根目录 `README.md`，按本文修正即可。

两类问题的后果不同：

| 问题 | 实际后果 | 是否直接 403 |
|------|----------|--------------|
| tags 未命中资源族 | 非管理员内置角色不会绑定该路由；审计归 `legacy`；行级数据权限无法按资源族配置 | 是（普通/访客用户调用 403，管理员与超管不受影响） |
| 末段动词未命中（POST） | `action=unknown`，审计按 unknown 记录但不能作为可靠动作归类；路由仍写入 `tbx_router`：业务域资源按资源族补绑，系统域资源不绑定给普通/访客角色 | 业务域否（接口能调，但权限与审计语义不可靠）；系统域会 403，必须修正 |

修正方式：

1. **动词挪到末段并选对语义**。POST 查询接口用 `search`/`list`/`get`/`query`/`read`/`fetch` 收尾；不要用 `trend`、`summary`、`detail`、`status` 这类非动词收尾（GET 无动词会回落为查询，POST 不会）：

```python
@autotest_case_trend.post("/trend_search", summary="查询用例执行趋势", description="按天统计用例执行结果(只读)")
async def search_case_trend(...):
    ...
```

2. **tags 复用已登记的资源族**，禁止手写中文字面量：

```python
from enums import ResourceTag

autotest.include_router(autotest_case_trend, prefix="/case", tags=[ResourceTag.CASE.desc])
```

3. 改完先本地验证判定，不必先起服务：

```shell
./.venv/bin/python - <<'PY'
from common.permission_action import derive_action
from enums import ResourceTag

for path in ("/yk/autotest/case/trend", "/yk/autotest/case/trend_search"):
    print("POST", path, "->", derive_action("POST", path))
print("tags ->", ResourceTag.of_tags(["自动化测试:用例统计"]))
print("tags ->", ResourceTag.of_tags([ResourceTag.CASE.desc]))
PY
```

```text
POST /yk/autotest/case/trend -> unknown
POST /yk/autotest/case/trend_search -> read
tags -> None
tags -> ResourceTag.CASE
```

4. 启动服务确认 `[权限契约]` 无 ERROR，再执行 `POST /yk/base/router/refresh`，确认 `[权限规则]` 无 ERROR、新路由已入库并按业务域补绑给普通/访客角色。

易错点：

- **顺序决定语义**：按 `_` 分词后取**位置最后**的已知动词，`query_export` → 下载、`export_query` → 查询、`summary_compare` → 执行（`compare` 命中）。想表达“查询”就把查询动词放最后。
- **语义错位同样算错**：`/trend_compare` 虽然能命中 `compare`，但会被判成执行类并进审计；只读接口应改成 `/compare_search`。
- **`summary` / `description` 不参与判定**：写得再规范也救不了路径；它们只用于文档展示与审计检索。
- **`unknown` 不是安全兜底**：资源族正常登记时它不会阻断访问，审计会按 unknown 记录但动作语义丢失；它也不能替代修正路径。
- **写操作必须命中写动词**：只有 `create`/`update`/`delete`/`upload`/`download`/`execute` 会进审计（`AUDITED_ACTIONS`），查询类不进。

### 14.6 扩展与自检

如果确实没有可复用的资源族或动词：

- **新增资源族**：在 `enums/resource_enum.py` 登记，如 `CASE_TREND = ("autotest.case_trend", "自动化测试:用例趋势", ResourceDomain.AUTOTEST, True)`。`desc` 必须与路由 `tags` 完全一致（含半角冒号）；`scope_aware=True` 时还要按 15.5 接入 `DataScope` 与归属过滤，否则只做接口级权限。之后执行 `POST /yk/base/router/refresh`。
- **新增动词**：在 `common/permission_action.py` 的 `VERB_ACTIONS` 登记，一个动词只能归属一种行为；同时更新 14.1 的动词表并自测 `derive_action`。能复用现有动词就不要新增。

**自检**：启动日志出现 `[权限契约]` ERROR，或调用 `POST /yk/base/router/refresh` 后出现 `[权限规则]` ERROR，即表示路径末段缺动词或 tags 未命中资源族，按 14.1、14.3 修正；角色补绑与授权检查见 15.6。

## 15. 权限控制

权限分两层：**接口权限**（RBAC，能不能调这个接口）与**数据行权限**（DataScope，能看/改/删哪些行），两者正交。

### 15.1 用户认证

- 令牌放在请求头 `token`；JWT 默认 `HS256`，有效期 120 分钟，必须包含 `exp`、`user_id`、`token_version` 三个声明。
- 逐项校验：用户存在且未软删、`token_version` 与库内一致、白名单用户令牌与过期时间有效；任一不通过返回 HTTP 401。
- 认证成功把用户写入 `request.state.current_user` 与请求上下文，同一请求只查一次用户表。
- 登录是公开接口，登出走可选认证；管理员专属接口在 `DependPermission` 外叠加 `DependSuperUser`。
- 第三方迁移登录：本地认证失败后调用 `THIRD_PARTY_USER_AUTH_URL`，通过则自动建号；`CS1001~CS1010` 为演示直通账号，上线前必须关闭该分支或改为环境开关控制。

### 15.2 路由权限契约

**契约绑定（启动时一次性完成）**：`permission_contract.bind_route_contracts` 遍历每个 `APIRoute`，绑定四个属性；下游（路由刷新、权限判定、审计、数据范围）只读绑定结果，不再解析 tags 或路径。

| 绑定属性 | 取值来源 | 用途 |
|----------|----------|------|
| `resource` | `ResourceTag.of_tags(route.tags)`，按 `desc` 精确匹配；未命中为 `None` | 资源族判定、内置角色分配、行级数据权限、审计归类（未登记归 `legacy`） |
| `action` | `derive_action(method, path)`（14.1 的动词表） | 审计、角色规则（`ops` 不向非管理员内置角色放行） |
| `auth_mode` | 依赖树：含 `PermissionControl.has_permission` → `permission`；含 `AuthControl.is_authed` → `self`；都无 → `public` | 决定是否入库 `tbx_router`、是否参与 RBAC |
| `available_only_admin` | 依赖树出现 `get_superuser`（`DependSuperUser`） | 标记管理员专属，不自动绑定非管理员角色，刷新时回收残留 |

### 15.3 认证模式与路由入库

| `auth_mode` | 路由依赖 | 写 `tbx_router` | 典型场景 |
|-------------|----------|------------------|----------|
| `public` | 无认证/权限依赖（登出走可选认证） | 否 | 登录、登出、根路由、文档、TCP 测试、DevOps 触发 |
| `self` | `DependAuth`（可叠加 `DependLoginUser`） | 否 | 当前用户自身操作：改密、个人信息、头像、菜单、权限键、公钥 |
| `permission` | `DependPermission` | 是 | 业务接口，参与角色绑定与审计 |
| `permission` + 超管 | `DependPermission` + `DependSuperUser` | 是（`available_only_admin=true`） | 白名单用户管理、角色授权、路由刷新、报告/明细写接口等 |

当前规模：218 条路由，其中 `permission` 204 条（入 `tbx_router`）、`self` 7 条、`public` 7 条；管理员专属 15 条。

### 15.4 内置角色路由分配规则

规则实现在 `applications/base/services/permission_rule.py`：

- 管理员（`Administrators`）：全部放行，运行期不做 RBAC 拦截，`ops` 路由、管理员专属路由与未登记资源族的路由也都绑定给它；
- 普通用户（`Users`）：业务域（应用/自动化/任务/工具）全开，系统域仅 `read`；不获得 `ops` 路由、管理员专属路由与未登记资源族的路由；
- 访客用户（`Guests`）：同上，业务域全开（删除由行级数据权限按归属收口），系统域仅 `read`；
- `available_only_admin` 路由不绑定非管理员角色，刷新时从非管理员角色上回收残留（`drop_available_only_admin_bindings`）；补绑整体只追加不回收，回收仅限这一例外；
- 角色菜单是管理员人工配置，路由刷新不会覆盖。

### 15.5 数据行权限

接口权限回答“能不能调这个接口”，行级数据权限回答“能看/改/删哪些行”，只对 `scope_aware=True` 的资源族生效。

**实现链路**：

```text
请求 → 路由依赖 DependTagScope
  └─ get_tag_scope()

       ├─ tag = route.resource.value（未识别归 legacy，回落角色全局范围）
       ├─ 超管 → DataScope(三档 None, is_system=True)
       └─ 普通用户 → DataScope.from_user(user, tag, roles=请求级角色缓存)
            └─ _ScopeResolver
                 ├─ 角色默认：Role.select_scope / update_scope / delete_scope
                 ├─ 标签覆盖：RoleTags 按资源族逐字段覆盖（空字段回落角色默认）
                 ├─ 多角色逐字段取最宽：ALL > DEPT_AND_CHILD > DEPT > SELF
                 ├─ 枚举 → 部门集合：ALL=None；DEPT=[本部门]；
                 │    DEPT_AND_CHILD=闭包表后代（为空回落本部门）；SELF=空集
                 └─ 写/删收敛：write = write ∩ read，delete = delete ∩ read

  └─ 视图
       ├─ 列表：query.filter(scope.read_q(owner_field))
       │    → 本人 OR owner_user IN (SELECT LEFT(UPPER(TRIM(username)),16)
       │                              FROM tbx_user WHERE dept_id IN (...))
       ├─ 单条：scope.load_owners([...]) → can_read / can_write / can_delete
       └─ 跨资源：scope.for_tag(parent_tag) + autotest_scope_guard
```

关键实现点：

- **范围语义**：`None`=不限；空集=仅本人；部门集合=本人 + 集合内部门成员。部门按归属人**当前**部门动态解析，不落业务表快照。
- **标签覆盖**：`RoleTags` 只对 `scope_aware` 资源族配置；逐字段覆盖，空值回落角色默认；多角色合并取最宽。
- **收敛**：运行期 `_clamp_to_read` 保证写/删不超过读（`None` 表示不限，交集时以较窄侧为准）；保存期全局三字段由 `RoleCrud._assert_scope_order`、标签覆盖由 `_assert_tag_scope_order` 拒绝超范围配置。
- **列表下推**：`read_q` 生成用户表子查询（`LEFT(UPPER(TRIM(username)),16)`，与 `normalize_username` 同口径，`state<>1`），SQL 长度与部门人数无关，不做内存展开。
- **单条判定**：写/删前 `load_owners` 只反查本次涉及的归属人（请求级缓存），不展开整个部门；未预取的归属人按“不在范围”处理并打 ERROR；本人始终可见；归属人已软删/不存在时仅本人可访问。
- **跨资源**：步骤/数据源/环境配置/标签等子资源没有独立归属，必须经 `autotest_scope_guard`（`load_readable_project` / `assert_parent_readable` / `assert_case_writable` / `assert_cases_readable`）跟随父资源判定。
- **系统上下文**：`DataScope.system()` 三档不限，仅用于无登录态的可信链路（引擎/任务回写用例状态、公共接口转脚本落库、调试落库），前提是入口层已完成权限校验。
- **接入范围**：12 个 autotest 视图注入 `DependTagScope`；`scope_aware` 资源族见 14.3（application.*、autotest.case/report/detail、task.task）。

新增受控资源的接入顺序：

1. 登记 `ResourceTag`，需要行级则 `scope_aware=True`；
2. 路由写 `tags=[ResourceTag.X.desc]`；
3. 视图注入 `DependTagScope`，列表查询加 `q &= scope.read_q(owner_field)`；
4. 单条先 `load_owners`，再判定 `can_read` / `can_write` / `can_delete`；
5. service 写方法显式传 `scope`（多处签名默认 `None` 仅为兼容内部可信路径，业务入口不得省略）；内部可信路径用 `DataScope.system()`；
6. 按 `ALL/DEPT_AND_CHILD/DEPT/SELF` × 读/写/删 × 本人/同部门/跨部门/无部门 矩阵验证。

### 15.6 自检

- 启动日志无 `[权限契约]` ERROR；首轮初始化或调用 `POST /yk/base/router/refresh` 后无 `[权限规则]` ERROR。
- 新增/改名接口后执行 `POST /yk/base/router/refresh`，确认日志无新增 ERROR，角色补绑符合预期。
- 公开或仅认证路由不写 `tbx_router`，不会出现在角色授权列表。
- 权限调整后按 15.5 的矩阵回归读/写/删三类操作；跨资源接口额外验证父资源不可见时返回 403。
