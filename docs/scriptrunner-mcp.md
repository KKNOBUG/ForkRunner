# ScriptRunner MCP 使用指南

ScriptRunner MCP 把平台上的接口、脚本、任务和报告接到支持 MCP 的 Agent。用户用自然语言描述目标，Agent 通过结构化工具查询资产、编排步骤、补提取和断言，或提交真实执行。Python 与 JMeter 导入也会生成可接手的草稿。用户可以先检查转换结果，再发布到平台的脚本管理页。

多人共用网关时，每位用户用自己的平台账号完成 HTTP OAuth 授权。正式脚本的发布回执、脚本列表与详情中的 `created_user` 来自平台保存的创建人。个人 stdio 客户端使用自己的令牌；多人共享同一平台令牌时，平台只能识别该令牌所属账号。

## 接入本地 Agent

1. 按项目 README 启动平台后端，使用项目已有的 Python 3.13 虚拟环境。平台原生任务使用现有 Celery worker 和 Beat。首次部署本版后端，使用平台管理员刷新路由（`POST /yk/base/router/refresh`），按角色授予需要的项目、脚本、步骤、任务、报告及导入权限。
2. 使用自己的平台登录令牌（平台登录接口为 `POST /yk/user/login`）。把令牌放入启动 MCP 子进程的环境变量 `MCP_PLATFORM_TOKEN`，或放入仅当前用户可读的 `backend/.env`。使用客户端的秘密配置传入令牌。平台与网关分开部署时，配置 `MCP_PLATFORM_URL` 为平台根地址。
3. 在支持 stdio 的 MCP 客户端添加下面的服务。路径为本工作区的示例，其他机器应换成实际绝对路径。脚本可从任意目录启动。`--family all` 同时提供两个工具组，也可选 `scripts` 或 `imports`。

```json
{
  "mcpServers": {
    "scriptrunner": {
      "command": "/Users/shengjie/Coding/ScriptRunner/backend/.venv/bin/python",
      "args": ["/Users/shengjie/Coding/ScriptRunner/backend/scripts/scriptrunner_mcp.py", "--family", "all"]
    }
  }
}
```

连接后先对 Agent 说“列出我能访问的项目，再找订单相关脚本，告诉我每个脚本的应用和步骤”。若只需检查连接，可用 MCP 客户端的 `initialize`、`tools/list`。仓库锁定的官方 Python SDK 1.23.0 实测协商版本为 `2025-06-18`。

## 接入远程 Agent

网关与 FastAPI 平台后端分别运行。网关、平台 API 和执行任务的 worker 应使用同一套 MCP 持久化配置和部署密钥。以下是在 `backend/` 下运行的本机示例。

```bash
MCP_PUBLIC_URL=http://127.0.0.1:8520 \
MCP_PLATFORM_URL=http://127.0.0.1:8518 \
  .venv/bin/python -m uvicorn applications.autotest.mcp.http:create_app \
  --factory --host 127.0.0.1 --port 8520
```

在 Agent 的远程 MCP 设置中，编排填写 `http://127.0.0.1:8520/mcp/scripts`，导入填写 `http://127.0.0.1:8520/mcp/imports`。远程部署把根地址换成对客户端可达的 HTTPS 域名，反向代理保留对应 Host。网关按端点提供 OAuth 受保护资源元数据和 PKCE。Agent 打开同意页面后，核对客户端名、回调和权限，再输入自己的平台令牌。平台凭证只用于网关访问平台；Agent 获得限定端点与权限的独立令牌。两个端点分别授权，MCP 访问令牌有效期 30 分钟。客户端使用非回环回调时，把准确的回调 URI 加到 `MCP_OAUTH_REDIRECT_URIS`。[MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

| 配置 | 用途 |
|---|---|
| `MCP_PLATFORM_URL` | 后端根地址。省略时以本机回环地址及平台配置的 SERVER_PORT 连接 |
| `MCP_PUBLIC_URL` | HTTP 网关对外根地址。stdio 用户若需要浏览器上传页，可配置同一网关地址 |
| `MCP_STORE_BACKEND` | `sqlite` 用于同机部署，`mysql` 用于 API、网关与 worker 分布在多台主机的部署 |
| `MCP_STATE_PATH` | SQLite 的私有状态文件，默认在 `backend/output/mcp/state.sqlite3`。同机各进程须指向同一文件 |
| `MCP_PLATFORM_TOKEN` | stdio 子进程使用的个人平台凭证 |
| `MCP_OAUTH_REDIRECT_URIS` | 可信远程客户端回调列表，例 `["https://agent.example.org/oauth/callback"]` |

MySQL 模式下，管理员先在配置的平台数据库应用一次建表 SQL，然后在各进程统一配置 `MCP_STORE_BACKEND=mysql`。数据库中保存按用户隔离的修订、操作回执、导入记录及授权元数据。已发布的脚本和任务仍保存在平台原生业务表。切换存储前需要迁移仍在使用的草稿与回执。配置示例与建表语句随仓库提供。[环境配置](../.env.example) · [MySQL 建表 SQL](../scripts/mcp_state.sql)

## 可以怎样对 Agent 说

| 意图 | 示例 | 预期结果 |
|---|---|---|
| 查询 | “在订单项目里找名称含支付的脚本，展开第二个的步骤。” | 返回可见脚本、正式 ID、步骤树。跨应用同名时按应用和标识选择 |
| 创建与串联 | “先创建订单，再查订单。查询入参 orderId 来自下单响应，帮我串好。” | 草稿中出现生产步骤、消费字段与候选路径；缺少证据时补样例，多个候选时选择来源 |
| 利用已发送的响应 | “这是刚才下单的响应引用。提取 data.orderId 给下一步，再断言 status 等于 PAID。” | 在当前修订添加提取、断言和绑定，使用已有响应离线演算 |
| 使用平台函数 | “请求日期填今天，生成一个允许前导零的六位订单码，两个请求共用。” | 查已支持函数，将日期和随机码编译为原生表达式，把复用的值保存到本次执行的变量池 |
| 执行及排错 | “拿刚保存的脚本在订单联调环境跑一次，只列本次失败的断言。” | 预览实际接口及环境，提交后按本次 run_id 查报告 |
| 创建任务 | “给这两份回归脚本建一个串行任务，每周一上午九点执行。” | 先预览用例、环境和触发时间，再建平台任务；要求定时执行时再启用 |
| 导入 | “将这个 JMX 或 Python 附件转成平台脚本，列出日期、随机数如何转换，以及还缺什么。” | 取得文件 ID、转换清单和草稿版本，可继续补配置并发布 |

### 创建“下单 → 查询订单”

用 `get_script_context` 查询 `projects`、`assets`、`environments`、`configs` 和 `tags`。把查到的 ID 和配置模式填入下面的 `prepare_script` 示例。创建时可以先留空待补字段，Agent 会在预览列出哪些信息影响发布。

```json
{
  "action": "create", "request_id": "create-order-flow-01", "project_id": 1, "mode": "single",
  "scripts": [{
    "script_key": "order", "name": "创建并查询订单", "case_attr": "正案例", "tag_ids": [4],
    "steps": [
      {"step_key": "create_order", "kind": "http", "name": "创建订单", "asset_case_id": 31,
       "env_ref": {"env_id": 21, "config_mode": "orders"},
       "request": {"method": "POST", "url": "/orders", "body_kind": "json", "body": {"sku": "book"}}},
      {"step_key": "query_order", "kind": "http", "name": "查询订单", "asset_case_id": 32,
       "env_ref": {"env_id": 21, "config_mode": "orders"},
       "request": {"method": "GET", "url": "/orders/detail", "query": {"orderId": ""}}}
    ]
  }]
}
```

若已有脚本，`prepare_script` 的 `action=copy_case` 接受 `project_id,case_id,expected_case_version,name,request_id`。Agent 可以据此得到一份可改名、加步骤和补断言的草稿。脚本支持顺序、条件分支、循环和等待。将多个脚本分别保存选 `collection`，需要 A 的输出分别传给 B、C 时选 `chain`。每个消费者都能追溯到生产步骤、提取规则和本轮报告。

### 从一次真实响应补规则

接口管理或脚本单步调试拿到 HTTP 响应后，点击 **在 Agent 中使用此响应**，复制 `capture_id`。该引用仅限同一账号和所属项目，有效期 30 分钟。也可给出有权读取的报告明细，或直接粘贴 JSON 样例。下面是一条修订输入，将示例 ID 替换成上一次工具返回值。

```json
{
  "action": "revise",
  "request_id": "order-observation-01",
  "draft_id": "<draft_id>",
  "expected_revision": 1,
  "observations": [
    {"step_key": "create_order", "source": {"kind": "capture", "capture_id": "<capture_id>"}}
  ],
  "input_hints": [
    {"producer_step_key": "create_order", "to": {
      "script_key": "order", "step_key": "query_order", "part": "query", "path": "orderId"
    }}
  ]
}
```

用返回的 `proposal_id` 在下一修订提交 `decisions:[{"proposal_id":"…","decision":"accept"}]`。若已明确路径，可传 `field_rules`，包含 `step_key,source,expr` 和 `extract_as`、`targets`、`assertions` 中所需的项。出现 `buyer.id` 与 `order.id` 这类同名字段时，让 Agent 展示完整路径再选。基准验证和新增规则都复用已有响应；若确需试发一个步骤，用 `run_script` 预览并提交 `target={draft_id,revision,step_key}`，将返回的 `capture_id` 挂回草稿。

`verify_script_samples` 的 `purpose=diagnostic` 可检查一份预期会失败的响应，`purpose=baseline` 会登记本次发布依据。基准失败时先改草稿。保存时用最新 `revision` 作为 `expected_revision`，传 `draft_id,review_id,request_id,decision="confirm"`。对准备接受的未验证项逐项传 `acknowledged_issue_ids`。保存回执中的 `case_id` 可直接在脚本管理页查到。

### 上传 Python 或 JMeter

1. 调用 `prepare_script_upload`，传 `action=open`、唯一 `request_id`、`project_id` 及可选 `format`。HTTP 网关返回 `upload_page_url`。浏览器选文件并用建立会话的同一账号上传。
2. 能读取用户所选附件的宿主也可使用 `action=upload`，传 `upload_session_id,request_id,files:[{name,content_base64}]`。随后用 `action=get` 取 `main_file_id` 和具名依赖。单文件最多 1 MiB，会话合计 2 MiB，最多一个主件和七个 CSV。
3. 调用 `start_script_import`，传 `request_id,project_id,file_id`（此处使用 main_file_id）及 `dependencies`。用 `get_script_import(import_id)` 分页查看 `mapped/config_needed/changed/unsupported`。返回的 `draft_id/revision` 直接用于编排。只有可确定的语言与控制流子集会被转换。未绑定的公共接口、环境、标签或不支持的处理器会带出位置及影响范围。
4. 补上传同一来源的依赖时，在下次 `start_script_import` 传入 `target={"draft_id":"…","expected_revision":2}`。平台对照上次转换结果合并，保留用户对其他字段的修改。若版本已变化，或文件与用户改了同一字段，回执会指向单独保留的转换稿。

主文件与依赖合计超过 64 KiB 时，工具返回 `import_id`，平台通过 Celery 在后台解析。用 `get_script_import` 查看 `queued → parsing → converted/partial` 或 `failed`。部署时让 Worker 消费平台默认队列。遇到派发中断，可重试原来的 `start_script_import` 请求键，继续跟踪同一任务。

例如 `datetime.now().strftime('%Y-%m-%d')` 和 `${__time(yyyy-MM-dd,)}` 都对应平台日期函数。`random.randint(1,9)` 和 `${__Random(1,9,)}` 对应闭区间随机整数；六位字符串码则使用显式数字字符集，保留前导零。转换预览保存表达式，实际运行按源脚本的作用域生成。对需要稳定随机序列、动态参数或变量回写的写法，以本次转换清单的判定为准。可用 `get_script_context(kind="capabilities",family="functions")` 查看本版开放的函数。

| 源脚本情况 | 在平台中的处理 |
|---|---|
| Python 生成一个值后被两次请求复用 | 生成值声明记录求值时机，两步引用同一变量。日期、毫秒时间戳、UUID、随机整数、指定字符集的字符串等按参数语义转换 |
| JMeter 的 HTTP 状态判断 | 采样器的默认成功范围为 200–399，可表达的显式状态断言落为原生 `response_status`。Python 中的状态断言按源代码转换 |
| JMeter 读取具名 CSV 附件 | 支持单线程、单 HTTP 采样器、最多 64 次且不越过 EOF 的有限迭代。单个变化列用原生列表循环，多变化列按行展开。保留前导零、空字符串和列间配对，可追溯到 CSV 行号 |
| 动态 Python 调用、未支持的 JMeter 处理器或 CSV 共享语义 | 转换清单标明来源位置和受影响步骤。用户可以补数据或明确缩小转换范围 |

常见源函数的对应关系如下。Agent 可以把同一组平台函数直接用于自然语言建稿。

| 目标值 | Python 示例 | JMeter 示例 | 平台函数 |
|---|---|---|---|
| 当天日期字符串 | `date.today().isoformat()` | `${__time(yyyy-MM-dd,)}` | `generate_datetime` |
| 毫秒时间戳 | `time.time_ns() // 1000000` | `${__time()}` | `generate_epoch_milliseconds` |
| 闭区间随机整数 | `random.randint(1,9)` | `${__Random(1,9,)}` | `generate_random_int` |
| 可含前导零的字符串 | `''.join(random.choices('0123456789', k=6))` | `${__RandomString(6,0123456789,)}` | `generate_random_string` |
| UUID 字符串 | `str(uuid.uuid4())` | `${__UUID()}` | `generate_uuid` |

### 执行和任务

对已保存的脚本，先按 `case_id` 查详情，并选定每个 HTTP 步骤的 APP 环境绑定。提交给 `run_script` 的预览可写为：

```json
{
  "action": "preview",
  "target": {"case_id": 101},
  "options": {"steps_execute_config": {
    "301": {"env_id": 21, "config_type": "APP", "config_mode": "order"}
  }}
}
```

这里的 `101`、`301` 和 `21` 分别是示例用例、步骤及环境绑定 ID。取得 plan_id 后发送 `{"action":"submit","request_id":"order-run-01","plan_id":"<plan_id>"}`。真实请求使用已登记的公共 HTTP 接口、方法和应用配置。拿到 run_id 后调用 `get_script_context(kind="run",run_id=…)` 或 `inspect_script_report(selector={"run_id":"…"})`。重试同一操作时复用请求键，可以避免重复执行。

单份脚本的具名场景会写入平台原生测试数据。可在 `options.selected_dataset_names` 选择本次要跑的场景，在页面中也能看到对应的请求字段和断言期望。预览会标记无法由原生矩阵精确定位的字段。例如，同名字段同时出现在 Query 和 JSON 正文时，要先消除会连带改动另一字段的覆盖。

创建任务使用 `create_execution_task` 的 preview 和 submit。独立脚本目标包含 `case_ids,execute_mode,cases_execute_config`。创建后返回原生 `task_id`，默认停用。用 `set_task_schedule` 传 `request_id,task_id,action,expected_config_hash` 启停，摘要来自任务详情或创建回执。启动时重新核对可见资产和目标配置，worker 在实际执行前核对委托状态。停止调度控制未来触发。

对跨脚本串联，手工运行使用 `target={"chain_id":"…"}`，可在 `options.scene_keys` 选择具名场景，或用 `initial_inputs` 提供本轮已声明的输入。同一订单链可用不同场景的 JSON 字段、Header、Query 和断言期望验证 201 与 409 两种响应。链任务使用 `spec.target={"chain_id":"…","scene_keys":["paid"]}`；定时输入取自已发布的场景。每周一上午九点可写为：

```json
{
  "timezone": "Asia/Shanghai",
  "schedule": {
    "task_periodic_expr": "执行N次",
    "task_schedule_expr": {"trigger_cycle": "weekly", "trigger_weeks": [1], "trigger_times": ["09:00:00"]}
  }
}
```

上段是 `create_execution_task` 的 `spec` 片段，还需填写 `name,project_id,target`。多个分支共享上游输出时，报告按场景和节点列出结果；缺少输出的依赖节点会注明阻断原因。

## 工具索引

| 工具 | 返回内容 |
|---|---|
| `get_script_context` | 项目、资产、已保存脚本、任务、能力、草稿及运行上下文 |
| `prepare_script` | 新建或修订后的预览、建议、待补问题与修订号 |
| `verify_script_samples` | 离线检查、渲染结果、失败及缺失证据 |
| `save_script` | 发布标识、正式 case 和 step 对照 |
| `inspect_script_report` | 授权范围内的报告、断言与可引用的响应明细 |
| `run_script` | 执行预览、提交回执和 run_id |
| `create_execution_task` | 任务预览、正式任务标识和配置摘要 |
| `set_task_schedule` | 启停结果及调度状态 |
| `prepare_script_upload` | 上传会话、交接状态、主文件和依赖 ID |
| `start_script_import` | 导入状态、清单摘要及草稿定位 |
| `get_script_import` | 逐项转换清单、源位置、依赖与差异 |

## 处理常见结果

- `UNAUTHENTICATED` 或 HTTP 401 时，检查 stdio 的平台令牌，或重新完成当前 HTTP 端点的授权。`FORBIDDEN` 时核对 OAuth 范围和平台角色的实际操作权限。
- `needs_input`、`partial` 表示已有可编辑结果。按 `issues/questions` 指向的步骤补资产、环境或确认映射，再取新修订。`incomplete` 表示离线演算仍缺证据。
- `REVISION_CONFLICT`、`PLAN_STALE` 表示草稿或执行配置已改变。重读当前草稿或生成新执行预览后提交。
- `REQUEST_KEY_REUSED` 表示同一请求键对应了不同载荷。相同动作重试使用原键，改变内容的新操作使用新键。若真实请求的结果未知，先按已有运行标识核对报告。
