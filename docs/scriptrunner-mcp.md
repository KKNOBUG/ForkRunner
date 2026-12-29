# ScriptRunner MCP 使用指南

ScriptRunner MCP 把平台上的接口、脚本、任务和报告接到支持 MCP 的 Agent。用户用自然语言描述目标，Agent 通过结构化工具查询资产、编排步骤、补提取和断言，或提交真实执行。Python 与 JMeter 导入也会生成可接手的草稿。用户可以先检查转换结果，再发布到平台的脚本管理页。

平台账号决定访问权限和正式脚本的创建人 `created_user`。第三方平台无法区分实际操作人时，MCP 会在首次写入前让 Agent 询问本次工号。用户自报的工号未经核验，只记录在 MCP 来源信息中。共享账号下的用户仍共用该账号的可见范围和草稿，工号不提供数据隔离。

## 第一次使用

| 你想做什么 | 从这里开始 |
| --- | --- |
| 已有网关，接入 Dify 或其他客户端 | [接入 HTTP 网关](#接入-http-网关)，选择 Streamable HTTP |
| 在本机由 Agent 启动 MCP 子进程 | [接入本地 Agent](#接入本地-agent)，选择 stdio |
| 从零搭建服务 | 先完成[首次部署](#首次部署)，再选一种连接方式 |
| 已经连通，开始编排脚本 | [自然语言创建脚本](#自然语言创建脚本) 或 [上传 Python 或 JMeter](#上传-python-或-jmeter) |
| 维护或排查后端 | [按调用链定位代码](../applications/mcp/README.md#按调用链定位代码) · [平台接入点](../applications/mcp/INTEGRATION.md) |

**从上一版升级**　HTTP 客户端请把原来的 `/mcp` 改为 `/zsj/autotest/mcp/`，保留末尾斜杠。本机 OAuth 客户端需重新授权。启动工厂、stdio 脚本、工具名和参数保持不变。已有 MySQL 状态表的部署无需因本次重构重新建表。平台 API、网关和 Celery Worker 使用同一版后端，更新后重启相关进程。自定义启动器若直接导入旧的 `applications.mcp.server`，请改用下文的 [stdio 启动脚本](../applications/mcp/scripts/scriptrunner_mcp.py)。

### 用只读查询验证连接

连接后可直接对 Agent 说下面这句话。

> 列出我能访问的前 5 个应用，显示应用名称、PASO 和应用 ID。只查询，不创建或执行脚本。

1. 客户端完成 `initialize` 后调用 `tools/list`。HTTP 和 stdio 的 `--family all` 提供 11 个工具。`scripts` 提供 8 个编排与执行工具，`imports` 只提供 3 个导入工具。要在同一连接中完成导入、编辑和发布，请选 `all`。
2. 在包含编排工具的连接中调用 `get_script_context`，传入下面的参数。本文的工具示例只展示 `tools/call` 的 `arguments`，可直接填入客户端对应工具的参数框。

```json
{"kind":"projects","limit":5}
```

3. 在 `structuredContent` 或文本结果中查看 `ok`。`ok=true` 时从 `data.items` 读取 `project_name`、`project_mark` 和 `project_id`。若列表为空，查看 `data.question.prompt` 并核对账号权限。`ok=false` 时按 [常见结果](#处理常见结果) 排查 `error.code`。

## 何时询问工号

| 连接方式 | 工号处理 |
| --- | --- |
| 独享白名单账号的 HTTP 连接 | 使用默认的 `applications.mcp.http:create_app`。能够识别个人账号时免问，不能用工号覆盖平台身份 |
| 第三方平台共用一个 HTTP 授权账号 | 将下方 Uvicorn 命令的工厂名改成 `applications.mcp.http:create_shared_app`。支持白名单 Bearer，本机也支持白名单 OAuth，逐次追问实际操作人的工号 |
| stdio | 默认按无法区分个人处理。只有令牌由个人独享时，才在启动参数中添加 `--personal-account` 免问 |

共享客户端和个人客户端发出的同一份凭证无法自动区分。HTTP 网关未授权时仍返回 401。stdio 缺少有效平台凭证时，填写工号也无法读写平台。使用共享模式时为该连接配置仅具备所需权限的平台账号，避免通过聊天传递凭证。

`prepare_script_upload(action="open")` 和 `prepare_script(action="create" 或 "copy_case")` 需要工号时，工具返回 `EMPLOYEE_NO_REQUIRED`。此时尚未创建项目、上传会话或草稿，也没有占用请求键。Agent 应将 `error.details.prompt` 展示给用户，等待本人回答。

> 当前连接无法识别实际操作人，请问你的工号是多少？工号仅用于记录本次脚本来源。

收到回答后，用原工具、原参数和原 `request_id` 补传字符串 `employee_no`。保留前导零，最长 64 个字符，以字母或数字开头，可包含点、下划线和连字符。例如用户回答 00127 后，提交以下上传会话请求。

```json
{"action":"open","request_id":"import-orders-01","employee_no":"00127","paso":"ORDERS"}
```

同一上传会话中的附件、后台转换、草稿修订和发布沿用本次回答。新会话、新建草稿和复制脚本须重新询问。已成功的请求不能用同一请求键改报工号。

## 首次部署

MCP 状态使用项目 MySQL。首次部署时在项目库执行一次 [建表脚本](../applications/mcp/scripts/mcp_state.sql)，创建 `tbx_autotest_mcp_record`。平台、网关、stdio 和 Worker 复用项目数据库配置。草稿、修订、操作回执、上传和授权按账号保存。已发布脚本和任务仍使用平台原有业务表。

### 升级 MCP 专用路径与权限

1. 备份角色和路由绑定，暂停旧版本调用。在同一 MySQL 会话运行 [权限 SQL](../applications/mcp/scripts/mcp_permissions.sql)。如需迁移自定义角色的旧授权，在新版启动自动清理旧路由前执行。脚本需要临时表权限，可以重复执行。它只登记 13 条受角色保护的 POST，身份查询、上传页面和 MCP 协议入口由各自的鉴权机制处理。
2. 同步升级两台机器的 FastAPI、网关、stdio 和导入 Worker。网关和 14 条平台 MCP 专用接口统一使用 `/zsj/autotest/mcp/` 前缀。原 `/zsj/autotest/case/import_jmeter_preview` 迁入 `case/import_jmeter_preview`，原 `/zsj/autotest/mcp_runtime/*` 迁入 `runtime/*`。身份、样例、发布和上传页地址保持不变。共用业务接口仍使用 `/yk/autotest/`。
3. 管理员在新版平台执行 `POST /yk/base/router/refresh`。该操作会清理平台上已不存在的路由。检查权限契约告警，确认 SQL 最后的 `users_mcp_routes` 为 13，未配齐建稿权限的白名单账号列表为空。
4. 平台 API 使用 `token` 请求头。用两类账号分别请求 `GET /zsj/autotest/mcp/identity/get`，检查 `routes`、`draft_bearer` 和 `whitelist`。网关使用 `Authorization: Bearer <令牌>`。令牌只在客户端秘密配置中填写。

SQL 保留普通用户原有数据范围。白名单默认使用 `Users`。仅绑定自定义角色的白名单账号通过 `McpDraftZsj` 补齐预览、样例和发布权限，新增角色数据范围为仅本人。该角色不会替代项目、环境、配置、标签和用例等原生权限。脚本不会签发或修改任何令牌。

仅从旧文件存储迁移到 MySQL 时，需要先停止旧进程写入，备份旧状态文件并迁移仍有效的记录，核对账号、修订和回执后再启动新版本。运行时不会读取旧状态文件或自动迁移。

## 接入本地 Agent

1. 按项目 README 启动平台后端，使用项目已有的 Python 3.13 虚拟环境。平台原生任务使用现有 Celery worker 和 Beat。首次部署本版后端，使用平台管理员刷新路由（`POST /yk/base/router/refresh`），按角色授予需要的项目、脚本、步骤、任务、报告及导入权限。
2. 长期连接使用下文的白名单访问令牌，个人临时连接也支持平台登录令牌。通过客户端的秘密配置将令牌原文传入子进程环境变量 `MCP_PLATFORM_TOKEN`，不带 `Bearer` 前缀。平台接口固定使用 `http://127.0.0.1:<SERVER_PORT>`。使用浏览器上传页时还需启动本机 HTTP 网关。
3. 在支持 stdio 的 MCP 客户端添加下面的服务。路径为本工作区的示例，其他机器应换成实际绝对路径。脚本可从任意目录启动。`--family all` 同时提供两个工具组，也可选 `scripts` 或 `imports`。

```json
{
  "mcpServers": {
    "scriptrunner": {
      "command": "/Users/shengjie/Coding/ScriptRunner/backend/.venv/bin/python",
      "args": ["/Users/shengjie/Coding/ScriptRunner/backend/applications/mcp/scripts/scriptrunner_mcp.py", "--family", "all"]
    }
  }
}
```

在 `backend/` 下也可以用模块方式检查启动参数。客户端已启动子进程时，无需另开一个 stdio 服务。

```bash
.venv/bin/python -B -m applications.mcp.scripts.scriptrunner_mcp --help
```

连接后按[只读查询](#用只读查询验证连接)核对账号实际可见的应用。仓库锁定的官方 Python SDK 1.23.0 实测协商版本为 `2025-06-18`。

## 接入 HTTP 网关

### 本机一键启动

在工作区根目录执行 `./start.sh`，前后端、Redis、Celery 和 MCP 网关会一同启动。网关监听 `0.0.0.0:8585`，平台后端仍只监听本机回环地址。默认按独享账号处理，多人共用同一个平台授权账号时改用 `./start.sh --mcp-shared`。使用 `./stop.sh` 或在启动终端按 Ctrl+C 一起停止。启动前可用 `./start.sh --check` 检查依赖和端口。网关日志在启动输出所示目录的 `mcp.log`。

本机入口为 `http://127.0.0.1:8585/zsj/autotest/mcp/`，服务名为 `ScriptRunner`。一个连接提供 11 个工具，可查询项目，上传 JMX、Python 和附属 CSV，查看转换清单，编辑、验证和保存脚本，执行脚本，管理任务和查询报告。每次调用都按授权范围和平台账号权限校验。

导入返回的 `draft_id` 和 `revision` 可直接用于同一连接的草稿编辑和发布。请先选择已有应用，未指定时按 `PROJECT_REQUIRED` 询问用户。

### 其他机器通过平台令牌访问

1. 在服务器上启动网关，确认客户端能访问服务器的 IPv4 地址和 TCP 端口 8585。请用防火墙限制来源。HTTP 不加密令牌，跨机器建议通过加密 VPN 连接，避免向公网开放端口。
2. 在客户端选择 Streamable HTTP，填写 `http://<服务器IPv4>:8585/zsj/autotest/mcp/`。请将占位符替换为客户端能到达的服务器网卡地址。`0.0.0.0` 仅用于绑定监听端口。
3. 关闭客户端的 OAuth 自动授权，在凭据设置中配置下文的 Authorization 请求头。每次请求都要携带有效的普通用户登录令牌或白名单令牌。网关不会使用服务器的 stdio 令牌代替调用者授权。
4. 调用 `tools/list` 确认连接，再调用 `get_script_context(kind=projects)` 验证项目权限。上传页通过同一个网关地址访问，需使用建立会话的同一账号。

#### 内网 Nginx 和 Dify

两台服务器可运行相同版本，连接同一 MySQL 和 Redis。将 [Nginx 示例](../applications/mcp/scripts/nginx_mcp.conf.example) 放入已有内网 HTTP 的 server 块，替换示例 IP。Dify 选择 Streamable HTTP，填写 `http://<内网入口>/zsj/autotest/mcp/`，按上面的方式配置 Bearer。Dify 调用工具只需要第一条精确匹配规则，保留请求路径和末尾斜杠。原有平台流量继续走原配置。

| 路径 | 处理服务 | 用途 |
| --- | --- | --- |
| `/zsj/autotest/mcp/` | B 的 8585 | 唯一协议入口，包括工具调用和工具上传 |
| `/zsj/autotest/mcp/upload/{session_id}` | B 的 8585 | 可选浏览器上传页，链接仍使用网关实际接收请求的地址 |
| 同前缀下的 `identity/`、`capture/`、`publication/`、`case/`、`runtime/` | B 的 FastAPI | 14 条内部平台接口，网关访问本机 `http://127.0.0.1:<SERVER_PORT>` |

网关复用平台六项 CORS 配置。示例直接代理到 B 的 IPv4 和端口，使用 `Host $proxy_host`，无需新增域名配置。若透传访问域名作为 Host，须在平台 `CORS_ORIGINS` 明确列出对应 HTTP 来源，含非默认端口。请求带 Origin 时也须匹配网关自身地址或明确列出的来源。`*` 仅用于 CORS 响应。OAuth 仍只允许回环访问。缺少有效凭据返回 401，Host 或 Origin 校验失败返回 403。

普通用户需具有 `Users` 角色和导入预览或发布权限。直连授权限于 `scripts.read`、`scripts.write`、`imports.read`、`imports.write`。管理账号不通过普通用户通道接入。原白名单授权和执行限制保持不变。

### 本机 OAuth 回调

OAuth 发现、注册和授权等接口仅在本机回环入口开放。新注册客户端的回调只接受 `localhost`、`127.0.0.1` 和 `[::1]` 上的 HTTP 或 HTTPS 地址。远程 Dify 或 Docker 容器请使用白名单 Bearer 直连。

### 平台白名单长期令牌

1. 同步平台的 `tbx_accept_user` 表和路由，先部署平台，再更新 MCP 网关和处理导入、调度的 worker。
2. 管理员调用 `POST /user/accept/create`，提交专用账号 `username`、名称 `alias` 和有效期 `expire_policy`（如 `12个月` 或 `永久有效`）。可用 `role_ids` 指定角色，省略时平台绑定普通用户角色。请按实际需要限制角色和数据范围。
3. 安全保存返回的 `data.access_token`，按下方任一种方式完成授权。避免把令牌写入聊天、源码、URL 或日志。
4. 通过 `tools/list` 验证连接，再用 `get_script_context(kind=projects)` 核对实际可见的应用。平台通过 `GET /zsj/autotest/mcp/identity/get` 确认身份与自动化权限。白名单令牌可用于平台接口，业务操作受账号当前角色和数据范围约束，个人中心仍禁止访问。

管理员使用 `POST /user/accept/token_renew` 续签，使用 `POST /user/accept/token_revoke` 撤销，均可传 `user_id` 或 `username`。已有令牌续签后仍有效，撤销后续签会补发新令牌。过期、撤销或停用后，网关返回 401，导入和受托任务在下次核验时停止。补发后需更新连接，并重新授权原有任务。更换账号会切换到新账号的草稿和回执。

### 本机 Dify 弹窗授权

1. 确认 Dify 后端、Worker 和授权浏览器均能访问本机网关，再添加 `http://127.0.0.1:8585/zsj/autotest/mcp/` 并确认客户端使用回环回调。
2. 清除旧的自定义 `Authorization` 请求头和历史授权，保留动态客户端注册，点击授权。Dify 1.21 省略 `resource` 时，网关对已登记且路径以 `/console/api/mcp/oauth/callback` 结尾的回调自动绑定当前 `/zsj/autotest/mcp/`。显式指定其他资源会被拒绝。
3. 在 ScriptRunner 弹窗核对客户端、回调、资源地址和申请权限。只粘贴白名单 Token 原文，点击「验证并授权」。浏览器通过一次性授权码返回 Dify。Dify 使用 PKCE 兑换独立访问令牌和刷新令牌。原始白名单 Token 不进入回调和 OAuth 响应。
4. 刷新工具列表并查询可见项目。共享账号的使用者共用该账号的权限和草稿。建议每个工作区使用独立的最小权限白名单账号。

### 自定义请求头直接访问

在客户端配置对应的本机或远程服务地址和以下请求头，每次访问都携带该请求头。Bearer 后保留一个空格。关闭该连接的 OAuth 自动授权，清除已有 OAuth 凭据以免覆盖请求头。

```http
Authorization: Bearer <平台白名单Token>
```

此方式直接使用平台账号的权限和数据范围。仅配置请求头时无需登记 OAuth 回调。

### 单独启动网关

网关与 FastAPI 平台后端分别运行。网关、平台 API 和执行任务的 worker 应使用同一套 MCP 持久化配置和部署密钥。若已通过一键脚本启动网关，请跳过以下命令。以下是在 `backend/` 下单独运行网关的本机示例。

```bash
.venv/bin/python -m uvicorn applications.mcp.http:create_app \
  --factory --host 0.0.0.0 --port 8585 --no-proxy-headers --no-access-log
```

本机连接填写 `http://127.0.0.1:8585/zsj/autotest/mcp/`。参见 [MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)。

### 授权续期和旧连接迁移

以下迁移说明适用于从旧授权机制切换到白名单授权的部署。已使用白名单的连接不需要因本次目录调整重新授权。

- 升级前等待旧授权下的导入完成，核对依赖旧连接的任务和账号归属。同步更新网关、平台与 Worker。旧 `sr_mcp_` 令牌、旧账号密码或个人令牌签发的 OAuth 凭据及其后台委托失效。使用白名单重新连接，并在核对权限后重新启用相关任务。原有账号的草稿及回执不会自动转移。
- OAuth 授权和直接 Bearer 均跟随平台白名单令牌的实际有效期。平台令牌永久有效时，授权也可永久有效。续签同一令牌后无需重新授权。旧版白名单 OAuth 连接在原刷新凭据到期前成功刷新一次即可切换到新规则，已过期的连接需要重新授权。
- OAuth 访问令牌每 30 分钟到期，客户端可自动刷新，须同时保存新的一次性刷新凭据。刷新不能扩大权限。即使访问令牌尚未到期，白名单令牌过期、撤销、补发或账号停用也会阻止访问和刷新。
- OAuth 状态库保存账号、白名单令牌摘要和授权范围。兑换、续期及每次访问均核验原令牌。通过 `/revoke` 撤销当前 OAuth 访问或刷新令牌可取消该次委托，不影响原白名单令牌直接访问。
- 后台导入与调度在执行前复核授权、白名单令牌和平台权限。短期访问令牌轮换不影响后台委托。需要停止时请停用任务，或撤销对应授权或平台白名单令牌。

### 环境配置

MCP 环境变量仅保留 `MCP_PLATFORM_TOKEN`，供本地 stdio 子进程使用，可由客户端注入。HTTP 客户端各自提供凭据。参见 [环境配置](../.env.example)。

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

### 自然语言创建脚本

> 用户要求创建、生成、编排或复制脚本时，直接调用 `prepare_script`。只追问缺失或有歧义的必要信息，补齐后继续同一份草稿。不要再询问是否保存。返回 `state=published` 时汇报 `cases` 中的正式脚本 ID 和未验证项，无需再调用 `save_script`。用户未要求执行时不要发起业务请求。

HTTP 和 stdio 共用此规则。`create` 和 `copy_case` 默认保存正式脚本，未指定案例类型时默认正案例。`needs_input` 表示仍有阻塞项，按 `questions` 回复后，`revise` 会自动续办。样例不足时保留未验证提示，基准验证失败时等待修正。多份脚本在同一事务中保存。重试时沿用相同的 `request_id` 和原参数。

已有客户端若只需要预览，请在创建或复制时显式传 `draft_only=true`。修订时也可传此参数暂停自动保存。仅预览的草稿、历史草稿、文件导入和已发布脚本的后续编辑仍使用 `save_script` 单独保存。用户已明确要求保存时可直接调用。自动保存沿用当前账号权限，同名冲突会返回草稿 ID 和修订号，保留原脚本。

### 用 AI 生成 Python 和数据库步骤

可以直接告诉 Agent “在订单应用的 dev 环境，用 Python 把订单号转成大写，用订单库查询订单状态，再用 Python 判断是否已完成。先给我看草稿。”

Agent 先调用 `get_script_context`，传入 `kind=configs`、`config_type=DB` 和实际的 `project_id`。返回可见的环境、配置名称、逻辑标识和类型。匹配到多条时，用 `environment_answer` 提交 `question_id`、`env_id` 和 `config_mode`。未匹配时请核对现有配置。不要向模型提供连接地址、用户名或数据库密码。

`prepare_script` 使用以下参数。应用名、环境名、配置名和表字段均为示例。

```json
{
  "action": "create",
  "request_id": "order-state-01",
  "project_name": "订单应用",
  "env_name": "dev",
  "draft_only": true,
  "scripts": [{
    "name": "订单状态检查",
    "script_key": "orders",
    "session_variables": [{"key": "rawId", "value": "abc"}],
    "steps": [
      {"step_key": "init", "name": "处理订单号", "kind": "python",
       "python_expression": "{'orderId': session_variables.get('rawId', '').upper()}"},
      {"step_key": "query", "name": "查询订单", "kind": "database",
       "database": {"config_name": "订单库", "sql": "SELECT status FROM orders WHERE id = '${orderId}'", "columns": ["status"]}},
      {"step_key": "check", "name": "生成完成标记", "kind": "python",
       "python_expression": "{'done': session_variables.get('status_1') == 'DONE'}"}
    ]
  }]
}
```

Python 表达式由 MCP 客户端的 AI 生成，后端校验语法树后编译为平台的 `run()`。表达式必须返回非空字典，支持固定名称取值、字符串处理、类型转换、加减、条件和 JSON 编解码，不开放任意源码、文件、网络或导入模块。示例的 `done` 是变量，未设置失败断言。

查询复用已有 MySQL、TDSQL 或 Oracle 配置，只允许受限的单条 SELECT。参数写成完整的单引号字符串，执行时使用驱动绑定。按列顺序生成字符串变量，首行为 `status_1`，行数为 `status_#`。无结果时不产生首行变量。离线验证将这些步骤标为未验证，实际调试请使用平台原生入口。

### 所属应用、PASO 和环境选择

MCP 的所属应用和 PASO 均指向平台中的 `project`。可以用 `get_script_context(kind="projects")` 查看账号有权访问的应用，返回记录包含应用名称 `project_name`、应用标识 `project_mark` 和主键 `project_id`。建稿、复制、上传和任务预览可用 `paso`、`project_name` 或 `project_id` 三选一。PASO 按字符串输入并保留前导零。名称和标识使用完整匹配。未指定、查无记录或多个应用同时命中时，按 `PROJECT_REQUIRED` 的提示询问用户。选择后沿用原请求键。启动文件转换时传上传会话返回的 `project_id`。

例如用户说“在 CB 下创建脚本”，可直接传 `paso="CB"`，也可先用 `get_script_context(kind="projects", query="CB")` 查询。关键词会在当前账号可见的应用名称和 PASO 中忽略大小写进行匹配，再对结果分页。若有完整匹配，只展示完整匹配项。若只有部分匹配，需请用户确认候选应用。不能只看未筛选的第一页就断定应用不存在。

未指定应用时可调用 `get_script_context(kind="projects", limit=5)`。需要确认时，目录查询返回 `data.question`，建稿、复制、上传和任务预览返回 `PROJECT_REQUIRED` 及 `error.details`。两者均提供 `prompt` 和最多 5 个带编号的 `choices`。相近拼写和无匹配时的可见示例只出现在候选中，不算作搜索命中。当前账号无可见应用时提示核对账号和查询权限。

通过 Dify 或 Coze 接入时，刷新 ScriptRunner 的工具列表。可在智能体提示词中加入以下约定。

> “所属应用”“应用”“PASO”和“appPaso”指同一项。用户说“在 CB 下”时，用 query 搜索 CB。需要选择应用时，展示 question 或 PROJECT_REQUIRED 中的 prompt，等待用户回复。用户按序号选择时，只用最近一次 choices 中对应 number 的 project_id 继续原操作，移除原有的 paso 和 project_name。不要把序号或数字 PASO 当成应用 ID。没有匹配时允许重新输入，不要断言应用不存在。禁止创建或恢复应用。
>
> 建稿时把执行环境放入 env_name，保留用户给出的完整请求地址和原始报文。即使环境目录为空也继续调用 prepare_script。唯一匹配自动复用，多项匹配请用户选择。未指定执行环境时先询问。若 can_create 为 true，询问缺少的名称，列出应用、执行环境、服务地址及 APP 配置名称，得到用户确认后通过 environment_answer 提交创建。遇到权限错误时说明缺少的权限。

`prepare_script(action="create")` 顶层的 `env_name` 对整份草稿生效，步骤可用自己的 `env_name` 覆盖。请求正文中的同名字段保持原样。MCP 按所属应用、环境名和目标地址筛选可见、启用的 APP 配置。HTTP 区分协议、主机和端口，TCP 需要独立的有效端口。用户提供的 `env_ref` 也要在库中核验。同一应用、执行环境、协议和固定地址的步骤合并提问。原生 JMeter 上传预览仍按地址复用唯一可用配置。

通过 `prepare_script` 单独回复环境问题。每次以返回的草稿修订号为准。可用 `get_script_context(kind="draft")` 获取最新问题。遇到 `ENV_SELECTION_REQUIRED` 时使用候选项里的环境绑定 ID 和配置标识，也可用 `env_name` 和 `config_name` 这对完整名称。

```json
{"action":"revise","request_id":"env-choice-01","draft_id":"<draft_id>","expected_revision":1,
 "environment_answer":{"question_id":"<question_id>","env_id":12,"config_mode":"orders"}}
```

遇到 `ENV_REQUIRED` 时补全执行环境名或服务地址。遇到 `ENV_CONFIG_NAME_REQUIRED` 时只需询问新 APP 配置名称并确认创建。以下调用会重新查库，已有匹配则复用。确实缺失时通过平台新增 APP 配置权限立即写入环境绑定和配置，同名不同地址不会覆盖。该写入独立于后续正式脚本保存。

```json
{"action":"revise","request_id":"env-create-01","draft_id":"<draft_id>","expected_revision":1,
 "environment_answer":{"question_id":"<question_id>","env_name":"UAT2","config_name":"订单服务","confirm_create":true}}
```

### 提取范围

HTTP 步骤的 `extracts` 默认使用 `scope="SOME"`（提取部分）。提供 JSONPath 或 XPath 时无需再问范围，JSONPath 的 `$` 也保留为表达式。仅在用户明确要求整个返回数据时传 `scope="ALL"`，此时可以省略 `expr`。XPath 沿用平台 XML 提取器的语法，推荐使用相对路径。叶子元素直接返回文本。

```json
[
  {"name":"orderId","source":"response_json","expr":"$.data.id"},
  {"name":"orderName","source":"response_xml","expr":".//order/name"},
  {"name":"fullBody","source":"response_json","scope":"ALL"}
]
```

### 报文识别

协议来自 HTTP 或 TCP 步骤，正文单独识别。JMeter 的原始正文、MCP 草稿中的文本优先识别为 JSON 对象或 XML。JSON 写入 `request_body`，XML 和 RAW 写入 `request_text`。JSON 会按平台序列化，空白和转义形式可能变化，涉及报文签名时请核对。原生步骤的 JSON 根节点只接受对象。顶层数组、重复键、不完整的报文及普通文本保留为 RAW。JMeter 表单保持表单类型。TCP 的长度位、连接方式和编码与正文格式分开处理。

### 创建“下单 → 查询订单”

这个例子先建草稿，再用已取得的下单响应补全查询步骤的 `orderId`，最后单独保存。先用 `get_script_context` 查询 `projects`、`assets`、`environments`、`configs` 和 `tags`，把查到的 ID 和配置模式填入下面的 `prepare_script` 示例。这里显式传入 `draft_only=true`，避免在补齐关联前自动保存正式脚本。

```json
{
  "action": "create", "request_id": "create-order-flow-01", "project_id": 1, "mode": "single", "draft_only": true,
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

若已有脚本，`prepare_script` 的 `action=copy_case` 接受 `project_id,case_id,expected_case_version,name,request_id`。只复制并改名时直接保存副本。若还需分次编辑，可先用 `draft_only=true` 暂存，完成编辑后直接保存。脚本支持顺序、条件分支、循环和等待。将多个脚本分别保存选 `collection`，需要 A 的输出分别传给 B、C 时选 `chain`。每个消费者都能追溯到生产步骤、提取规则和本轮报告。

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

### 检查草稿并保存

先用 `get_script_context` 取最新草稿。将 `<draft_id>` 替换成建稿或导入返回的标识。查询结果中的 `data.preview` 包含当前修订、问题和保存所需的审阅信息。

```json
{"kind":"draft","draft_id":"<draft_id>"}
```

调用 `verify_script_samples` 做离线诊断。下例的 `3` 代表当前 `revision`，请用实际值替换。只想检查时明确传 `diagnostic`。省略 `purpose` 时默认使用 `baseline`，会登记发布依据。开启自动保存的草稿可能在此时发布，请先查看返回的 `preview.state` 和 `preview.cases`。

```json
{"draft_id":"<draft_id>","revision":3,"purpose":"diagnostic"}
```

| 草稿状态 | 下一步 |
| --- | --- |
| `needs_input` | 按 `questions` 补充信息，用 `prepare_script(action="revise")` 提交当前 `expected_revision`，再读新预览 |
| `ready_for_review` | 核对步骤、绑定、`publication_defaults` 和 `issues`。需要保存时使用本次预览的 `review_id` |
| `published` | 从 `cases` 读取正式 `case_id`，在脚本管理页查看，跳过保存步骤 |

下面是手动发布的 `save_script` 参数。只有在已决定正式保存、且没有需要确认的问题时，才按下例传空数组。若存在 `requires_ack=true` 的问题，逐项核对后将这些问题的全部 `issue_id` 填入 `acknowledged_issue_ids`。草稿发生变化后重新读取预览，使用同一次返回的修订号和审阅标识。保存不会触发脚本执行。

```json
{
  "request_id": "save-order-flow-01",
  "draft_id": "<draft_id>",
  "expected_revision": 3,
  "review_id": "<review_id>",
  "decision": "confirm",
  "acknowledged_issue_ids": []
}
```

### 上传 Python 或 JMeter

JMX 按文件中的测试计划和线程组顺序转换。每个含可转换请求的线程组生成一个脚本，多脚本放在同一份 `collection` 草稿中。线程组继承所属计划的变量和配置，组内同名变量只覆盖本组的值。停用的计划和线程组仍生成脚本，`THREAD_GROUP_DISABLED` 标明全组步骤默认跳过。单独停用的 HTTP、TCP 请求及停用控制器中的步骤也会保留，`NODE_DISABLED` 标明它们默认跳过。停用的配置和处理器不生效。导入不会执行源文件中的请求或插件。

自定义采样器 `priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler` 转为原生 TCP 请求。原生预览通过 `summary.tcp_requests` 单独计数。插件默认采用短连接、十进制 8 位长度头，长度按编码后的正文字节数计算，排除长度位自身。接收超时从毫秒换算为秒。平台保存请求结束符，使用长度头时不额外追加结束符。XML 报文格式异常时保留原文并提示核对。支持从响应正文提取首个匹配的单个 XML 元素内容，未匹配时平台会报告提取失败。

支持的 BeanShell 和 JSR223 内联脚本可转成原生 Python 步骤，清单中标为 `JMX_PYTHON`。遇到 `JMX_AI_REQUIRED`，按 [JMeter 复核流程](jmeter-script-conversion.md#agent-辅助流程) 核对原组件、预览候选并取得用户确认。导入成功后仍要检查跳过的步骤和行为差异。MCP 的 `run_script` 仅支持已登记的 HTTP 接口和允许的原生控制步骤。含 TCP、Python 或数据库步骤的脚本请在平台核对配置及执行权限。

完整导入 JMX 默认使用 `Jmeter导入` 标签。仅导入启用项及其他来源默认使用「AI生成」。平台优先复用同一应用「导入来源」分类中的可见标签，也可复用其他分类中唯一的同名标签。缺少时，MCP 在确认发布的事务中按当前账号权限创建或恢复标签。原生上传预览只查询已有标签，缺少时提示先创建或选择标签。

#### 从上传到草稿

**第一步，创建上传会话。** 调用 `prepare_script_upload`。示例使用应用 ID，也可改用 `project_name` 或 `paso`，三者只选一个。共享连接收到 `EMPLOYEE_NO_REQUIRED` 时，按[工号说明](#何时询问工号)补传工号并沿用原请求键。

```json
{"action":"open","request_id":"orders-upload-01","project_id":1,"format":"auto"}
```

**第二步，上传并核对文件。** 在会话的 `expires_at` 之前打开 `upload_page_url`，使用建立会话的同一平台账号上传。能读取用户所选附件的宿主也可使用 `action=upload`，传 `upload_session_id,request_id,files:[{name,content_base64}]`。JMX 会话合计最多 8 MiB，Python 会话合计最多 2 MiB，Python 和 CSV 单文件最多 1 MiB，最多一个主件和七个 CSV。上传后再次调用 `prepare_script_upload`。

```json
{"action":"get","upload_session_id":"<upload_session_id>"}
```

**第三步，启动转换。** 当会话返回 `status=ready`，调用 `start_script_import`。把会话的 `project_id` 和 `main_file_id` 分别填入 `project_id` 和 `file_id`。下例假设脚本引用了 `orders.csv`，请从同一会话的 `dependencies` 复制文件名和文件 ID。没有依赖时省略整个 `dependencies` 字段。

```json
{
  "request_id": "orders-import-01",
  "project_id": 1,
  "file_id": "<main_file_id>",
  "dependencies": [{"name":"orders.csv","file_id":"<csv_file_id>"}]
}
```

**第四步，检查转换结果。** 用 `get_script_import` 查询本次任务。主文件与所选依赖合计超过 64 KiB 时，Celery 在后台解析。若状态为 `queued` 或 `parsing`，继续用同一 `import_id` 查询。遇到 `failed` 先查看问题清单。收到 `converted` 或 `partial` 后，按 `next_cursor` 翻页核对转换差异和待补配置。

```json
{"import_id":"<import_id>","limit":50}
```

清单较长时可用 `category` 筛选已映射项 `mapped`、待配置项 `config_needed`、行为变化 `changed` 或不支持项 `unsupported`。切换筛选条件时从第一页开始。

**第五步，核对并保存。** 从导入结果取得 `draft_id` 和 `revision`，按[检查草稿并保存](#检查草稿并保存)继续。核对 `publication_defaults` 中的标签和公共接口。显式指定的标签和接口优先。已绑定环境且路径固定的 HTTP 请求按项目、配置、方法和路径匹配公共接口。确认 `save_script` 后，在同一事务中补齐缺失资源并新建脚本。公共接口只登记目标信息，不复制脚本的私有请求头、正文和变量。发布失败时一并回滚本次新增的标签和接口，已有应用和环境配置保持不变。

#### 只导入启用项或补传依赖

- 只需启用组和启用组件时，新建 JMX 草稿可在 `start_script_import` 中传 `enabled_only=true`。这个选项不能和 `target` 同用。
- 补齐同一来源的依赖后，用新的 `request_id` 调用 `start_script_import`，带上更新后的依赖清单和 `target={"draft_id":"…","expected_revision":2}`，修订号取最新值。平台对照上次转换结果合并，保留用户对其他字段的修改。若版本已变化，或文件与用户改了同一字段，检查 `target_outcome=separate` 并取回另存的草稿。

#### JMX 的执行环境

Agent 能读取本地 JMX 且用户未指定应用时，可把初始变量中唯一的 `paso` 或 `appPaso` 交给上传会话选择已有应用。应用不唯一时先核对归属。上传后的文件与会话应用不一致时，MCP 会提示核对，不会自动切换应用。

如已确认整份文件使用 UAT1，调用 `start_script_import` 时传 `"env_name": "UAT1"`。省略时，MCP 对有应用或环境线索的文件按请求地址判断，优先取直接引用的环境名，再看同作用域内唯一同值的环境变量。只有声明、没有实际请求指向的环境不会创建。Host 请求头与实际地址不一致时，请核对虚拟主机路由。

- 在 `jmeter_environments` 查看各组目标 `origin`、覆盖的步骤 `affected_keys` 和计划动作。已有匹配配置显示 `reuse`，缺少配置且环境明确时显示 `create`。同一应用、环境和服务地址下的请求共享配置，端口不同则分组。
- 在 `questions` 核对待选目标。可在 `prepare_script(action="revise")` 中单独传 `"jmeter_environment": {"env_name": "UAT1"}`，一次补齐所有未确定的固定地址。可用 `origins` 限定地址，或用 `config_names` 指定待建服务名，例如 `{"https://orders.example": "订单服务"}`。地址取自预览，已有配置保留原名。动态主机、缺少端口的 TCP 请求或冲突项需要先处理。
- 确认 `save_script` 时，MCP 会复核权限和目标，按需补齐环境字典、应用的 APP 绑定和服务配置。发布回执中 `created`、`reused` 分别表示本次新增和复用的配置。仅预览不会创建环境，保存失败会回滚本次新增记录。重复导入可复用同一批配置，另存为第二份脚本时仍需使用不同的脚本名。

#### 上传文件保存位置

Dify 端接收附件后，需将内容传给 `prepare_script_upload(action="upload")`。仅发送文件 URL 不会触发下载。MCP 工具和浏览器上传页共用项目 MySQL 的 `tbx_autotest_mcp_record` 表。两台服务器无需共享文件目录。Dify 自己保存的原件由 Dify 管理。

| 记录 | 内容 | 有效期 |
| --- | --- | --- |
| `kind=upload`，`record_key=upload_session_id` | `payload.files[].content_base64` 保存 JMX、Python、CSV 文件，按平台账号隔离 | 从开启会话起 30 分钟 |
| `kind=file`，键为 `import_` 加导入 ID | 所选文件合计超过 64 KiB 时，为后台任务另存一份快照。队列仅传账号和任务键 | 任务结束时清理，兜底有效期 24 小时 |

过期记录立即不可读，运行中的网关通常每 5 分钟清扫一次，批量积压时加快清扫。草稿、导入结果和发布后的脚本独立保存。Base64 可以还原文件内容，排查时避免输出 payload。

#### 查询谁上传了附件

上传回执和 `get_script_import(import_id)` 中的 `uploader` 保留已认证的平台用户 ID、用户名和 UTC 上传时间。共享连接额外记录 `uploader.operator.employee_no`、`source=self_reported` 和 `verified=false`。该工号来自建立上传会话时的回答，浏览器补传文件时不会重新核验个人身份。

通过同一平台账号，在草稿预览、发布回执和 `get_script_context(kind="case", case_id=...)` 的 `uploads` 中可查看各文件来源。手工创建或复制的脚本在这些结果的顶层 `operator` 中显示自报工号。历史记录没有工号时不反推。

#### 核对转换后的变量和函数

转换预览保存表达式。会话变量在脚本初始化时生成一次，请求字段在读取时生成。动态参数、嵌套函数和非空的变量回写参数需要核对转换清单。可用 `get_script_context(kind="capabilities",family="functions")` 查看本版开放的函数。

| 源脚本情况 | 在平台中的处理 |
|---|---|
| Python 生成一个值后被两次请求复用 | 生成值声明记录求值时机，两步引用同一变量。日期、毫秒时间戳、UUID、随机整数、指定字符集的字符串等按参数语义转换 |
| JMeter 的 HTTP 状态判断 | 采样器的默认成功范围为 200–399，可表达的显式状态断言落为原生 `response_status`。Python 中的状态断言按源代码转换 |
| JMeter 直接引用上游提取值 | 可确定来源的请求头和查询参数按文本传递，保留原提取规则 |
| JMeter 简单 JSON 路径存在断言 | 缺少路径时失败，路径存在且值为 null 或空字符串时通过。复杂断言以转换清单为准 |
| JMeter 传输设置 | Host、Connection 和报文长度由平台客户端处理。检查重定向与字符编码相关的转换提示 |
| JMeter 读取具名 CSV 附件 | 支持单线程、单 HTTP 采样器、最多 64 次且不越过 EOF 的有限迭代。单个变化列用原生列表循环，多变化列按行展开。保留前导零、空字符串和列间配对，可追溯到 CSV 行号 |
| 动态 Python 调用、未支持的 JMeter 处理器或 CSV 共享语义 | 转换清单标明来源位置和受影响步骤。用户可以补数据或明确缩小转换范围 |

下表按 JMeter 的导入结果列出平台调用。Python 导入可保留等价的日期格式串和显式字符集。

| 目标值 | Python 示例 | JMeter 示例 | 平台函数 |
|---|---|---|---|
| 年月日 | `datetime.now().strftime('%Y%m%d')` | `${__time(yyyyMMdd,)}` | `generate_datetime(fmt=21)` |
| 带分隔符的日期 | `date.today().isoformat()` | `${__time(yyyy-MM-dd,)}` | `generate_datetime(fmt=22)` |
| 时分秒 | `datetime.now().strftime('%H%M%S')` | `${__time(HHmmss,)}` | `generate_datetime(fmt=31)` |
| 年月日时分秒 | `datetime.now().strftime('%Y%m%d%H%M%S')` | `${__time(yyyyMMddHHmmss,)}` | `generate_datetime(fmt=41)` |
| 含三位毫秒的日期时间 | — | `${__time(yyyyMMddHHmmssSSS,)}` | `generate_datetime_milliseconds(fmt='%Y%m%d%H%M%S%f')` |
| 毫秒时间戳 | `time.time_ns() // 1000000` | `${__time()}` | `generate_epoch_milliseconds()` |
| 闭区间随机整数 | `random.randint(1,9)` | `${__Random(1,9,)}` | `generate_random_int(min_=1, max_=9)` |
| 可含前导零的数字串 | `''.join(random.choices('0123456789', k=6))` | `${__RandomString(6,0123456789,)}` | `generate_random_string(length=6)` |
| 自定义字符集 | `''.join(random.choices('aab', k=5))` | `${__RandomString(5,aab,)}` | `generate_random_string(length=5, alphabet='aab')` |
| UUID 字符串 | `str(uuid.uuid4())` | `${__UUID()}` | `generate_uuid()` |

JMX 的日期优先使用 `GenerateUtils.formats` 中的编号。没有对应编号的受支持格式保留格式串，三位毫秒单独处理。随机字符集恰好包含各一次 0 至 9 时省略 `alphabet`，保留其他字符集的顺序和权重。

例如 `${__time(yyyyMMdd,)}362000${__RandomString(14,1234567890,)}` 导入为 `${generate_datetime(fmt=21)}362000${generate_random_string(length=14)}`。固定数字直接拼接，结果为 28 位文本。原生预览与 MCP 共用这一转换。遇到会被平台识别为算式的分隔符或需保留排版的 JSON 文本参数时，转换器才添加空文本标记。已保存的旧表达式仍可解析。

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

如需在 DevOps 发布时额外执行受托任务，创建预览时同时提供 `spec.devops_publish_run=true` 和 `spec.schedule`，创建后再通过 `set_task_schedule` 启动。发布触发默认关闭。为已有任务开启该选项后，重新查询任务详情并用新的 `config_hash` 确认启动。发布与定时执行共用这份委托，停用调度或撤销授权后，发布也不能再启动该受托任务。发布执行还会检查授权人的任务执行权限，沿用发布回执的 `batch_code`，不会占用下一次定时触发。用 `inspect_script_report` 的 `task_code` 和 `batch_code` 可查询对应报告。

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
| `prepare_script` | 正式脚本 ID、步骤映射和发布回执，或仍需补充的问题及草稿修订号 |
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

- 工具列表中只有 3 个导入工具时，检查 stdio 的 `--family` 参数。改为 `all` 后重新连接并刷新工具列表。
- 导入一直停在 `queued` 时，检查 Celery Worker 是否已加载[导入任务](../applications/mcp/tasks/task_mcp_script_import.py)并消费平台默认队列。派发中断时，用原参数和原请求键重试 `start_script_import`，继续跟踪同一任务。
- `UNAUTHENTICATED` 或 HTTP 401 时，检查 stdio 的平台令牌，或重新完成当前 HTTP 端点的授权。`FORBIDDEN` 时核对 OAuth 范围和平台角色的实际操作权限。
- `needs_input`、`partial` 表示已有可编辑结果。按 `issues/questions` 指向的步骤补资产、环境或确认映射，再取新修订。`incomplete` 表示离线演算仍缺证据。
- `REVISION_CONFLICT`、`PLAN_STALE` 表示草稿或执行配置已改变。重读当前草稿或生成新执行预览后提交。
- `REQUEST_KEY_REUSED` 表示同一请求键对应了不同载荷。相同动作重试使用原键，改变内容的新操作使用新键。若真实请求的结果未知，先按已有运行标识核对报告。
