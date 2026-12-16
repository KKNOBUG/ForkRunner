# ScriptRunner MCP 使用指南

ScriptRunner MCP 把平台上的接口、脚本、任务和报告接到支持 MCP 的 Agent。用户用自然语言描述目标，Agent 通过结构化工具查询资产、编排步骤、补提取和断言，或提交真实执行。Python 与 JMeter 导入也会生成可接手的草稿。用户可以先检查转换结果，再发布到平台的脚本管理页。

平台账号决定访问权限和正式脚本的创建人 `created_user`。第三方平台无法区分实际操作人时，MCP 会在首次写入前让 Agent 询问本次工号。用户自报的工号未经核验，只记录在 MCP 来源信息中。共享账号下的用户仍共用该账号的可见范围和草稿，工号不提供数据隔离。

## 何时询问工号

| 连接方式 | 工号处理 |
| --- | --- |
| 个人 HTTP OAuth | 使用默认的 `applications.autotest.mcp.http:create_app`。能够识别个人账号时免问，不能用工号覆盖平台身份 |
| 第三方平台共用一个 HTTP 授权账号 | 将下方 Uvicorn 命令的工厂名改成 `applications.autotest.mcp.http:create_shared_app`。支持白名单令牌和 OAuth，逐次追问实际操作人的工号 |
| stdio | 默认按无法区分个人处理。只有令牌由个人独享时，才在启动参数中添加 `--personal-account` 免问 |

共享客户端和个人客户端发出的同一份凭证无法自动区分。HTTP 网关未授权时仍返回 401。stdio 缺少有效平台凭证时，填写工号也无法读写平台。使用共享模式时为该连接配置仅具备所需权限的平台账号，避免通过聊天传递凭证。

`prepare_script_upload(action="open")` 和 `prepare_script(action="create" 或 "copy_case")` 需要工号时，工具返回 `EMPLOYEE_NO_REQUIRED`。此时尚未创建项目、上传会话或草稿，也没有占用请求键。Agent 应将 `error.details.prompt` 展示给用户，等待本人回答。

> 当前连接无法识别实际操作人，请问你的工号是多少？工号仅用于记录本次脚本来源。

收到回答后，用原工具、原参数和原 `request_id` 补传字符串 `employee_no`。保留前导零，最长 64 个字符，以字母或数字开头，可包含点、下划线和连字符。例如用户回答 00127 后，提交以下上传会话请求。

```json
{"action":"open","request_id":"import-orders-01","employee_no":"00127","paso":"ORDERS"}
```

同一上传会话中的附件、后台转换、草稿修订和发布沿用本次回答。新会话、新建草稿和复制脚本须重新询问。已成功的请求不能用同一请求键改报工号。

## 接入本地 Agent

1. 按项目 README 启动平台后端，使用项目已有的 Python 3.13 虚拟环境。平台原生任务使用现有 Celery worker 和 Beat。首次部署本版后端，使用平台管理员刷新路由（`POST /yk/base/router/refresh`），按角色授予需要的项目、脚本、步骤、任务、报告及导入权限。
2. 长期连接使用下文的白名单访问令牌，个人临时连接也支持平台登录令牌。通过客户端的秘密配置将令牌原文传入子进程环境变量 `MCP_PLATFORM_TOKEN`，不带 `Bearer` 前缀。平台与网关分开部署时，配置 `MCP_PLATFORM_URL` 为平台根地址。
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

### 本机一键启动

在工作区根目录执行 `./start.sh`，前后端、Redis、Celery 和 MCP 网关会一同启动。网关只监听 `127.0.0.1:8520`。默认使用个人 OAuth 授权，多人共用同一个平台授权账号时改用 `./start.sh --mcp-shared`。使用 `./stop.sh` 或在启动终端按 Ctrl+C 一起停止。启动前可用 `./start.sh --check` 检查依赖和端口。网关日志在启动输出所示目录的 `mcp.log`。

统一入口为 `http://127.0.0.1:8520/mcp`，服务名为 `ScriptRunner`。一个连接提供 11 个工具，可查询项目，上传 JMX、Python 和附属 CSV，查看转换清单，编辑、验证和保存脚本，执行脚本，管理任务和查询报告。每次调用都按授权范围和平台账号权限校验。

导入返回的 `draft_id` 和 `revision` 可直接用于同一连接的草稿编辑和发布。请先选择已有应用，未指定时按 `PROJECT_REQUIRED` 询问用户。

### Dify 和 Coze

1. 云端平台和其他机器无法通过自身的 `127.0.0.1` 访问开发机。为网关准备客户端和授权浏览器均可访问的 HTTPS 根域名，通过同机反向代理转发至 `127.0.0.1:8520`，保留原始 Host 和路径。域名需同时转发 MCP、OAuth 发现、注册、授权、令牌及上传页面等路由。仅代理网关端口即可。
2. 在 `backend/.env` 设置 `MCP_PUBLIC_URL` 为该根地址，不带路径。将客户端实际展示的非回环 OAuth 回调地址逐条填入 `MCP_OAUTH_REDIRECT_URIS` 的 JSON 数组，再启动。只设置根地址不会创建域名或自动开通网络。
3. 在 [Dify 的工具页](https://docs.dify.ai/en/cloud/use-dify/workspace/tools) 的 MCP 分类添加一个 ScriptRunner 服务，保留 OAuth 动态客户端注册。使用 [Coze 的自定义 MCP](https://docs.coze.cn/mcp) 时，按下方格式填写配置，替换示例域名。若采用[基于 MCP 创建插件](https://docs.coze.cn/guides_create_a_plugin_based_on_mcp)的方式，填写同一个 HTTPS 地址。

```json
{
  "mcpServers": {
    "scriptrunner": {"url": "https://mcp.example.com/mcp"}
  }
}
```

使用 OAuth 时，客户端需要支持授权码流程、PKCE S256 和对应端点的 `resource` 参数。固定服务连接推荐采用平台白名单令牌。

### 平台白名单长期令牌

1. 同步平台的 `tbx_accept_user` 表和路由，先部署平台，再更新 MCP 网关和处理导入、调度的 worker。
2. 管理员调用 `POST /user/accept/create`，提交专用账号 `username`、名称 `alias` 和有效期 `expire_policy`（如 `12个月` 或 `永久有效`）。可用 `role_ids` 指定角色，省略时平台绑定普通用户角色。请按实际需要限制角色和数据范围。
3. 将返回的 `data.access_token` 保存到客户端凭据管理器。HTTP 连接向 `/mcp` 发送 `Authorization: Bearer <白名单访问令牌>`，关闭该连接的 OAuth 自动授权。个人登录令牌不能直接作为 HTTP MCP Bearer 使用。远程连接使用 HTTPS，避免把令牌写入聊天、源码、URL 或日志。
4. 通过 `tools/list` 验证连接，再用 `get_script_context(kind=projects)` 核对实际可见的应用。平台通过 `GET /yk/autotest/mcp/identity/get` 确认身份与自动化权限。白名单令牌可用于平台接口，业务操作受账号当前角色和数据范围约束，个人中心仍禁止访问。

管理员使用 `POST /user/accept/token_renew` 续签，使用 `POST /user/accept/token_revoke` 撤销，均可传 `user_id` 或 `username`。已有令牌续签后仍有效，撤销后续签会补发新令牌。过期、撤销或停用后，网关返回 401，导入和受托任务在下次核验时停止。补发后需更新连接，并重新授权原有任务。更换账号会切换到新账号的草稿和回执。

### 兼容旧版 MCP 集成令牌

本机 Docker 部署的 Dify 使用 `http://scripts.sr.internal/mcp`，专用代理转发到 `http://127.0.0.1:8520/mcp`。在服务的「请求头」中设置 `Authorization`，值为 `Bearer <集成令牌>`。Bearer 后有一个空格。切换已有 OAuth 连接时需清除该连接旧的 OAuth 凭证，避免刷新工具时覆盖请求头。保留原服务器标识符并刷新工具列表。

由部署管理员在 `backend/` 下运行以下命令。将用户 ID、网关根地址和输出路径换成实际值。按需重复 `--scope`，只有明确需要所有工具权限时才改用 `--all-scopes`。

```bash
./.venv/bin/python scripts/mcp_token.py create --owner <用户ID> --name dify --origin http://127.0.0.1:8520 --scope scripts.read --scope imports.read --out <私有目录下的新文件>
./.venv/bin/python scripts/mcp_token.py list
./.venv/bin/python scripts/mcp_token.py revoke <撤销标识>
```

集成令牌仅用于 HTTP MCP 入口，没有固定到期时间，独立于个人登录、退出和密码变更。账号停用期间无法使用，重新启用后未撤销的令牌仍可生效。权限以令牌范围和平台账号当前权限的交集为准。更换网关公开地址或部署密钥后需重新签发。网关须能读取平台账号库，涉及外部网络时使用 HTTPS。

服务端状态库仅保存令牌摘要和授权信息。签发命令只向权限为 600 的新文件写入一次明文。请保护该文件，不要把令牌放进聊天、提示词、源码或 URL。轮换时先签发新令牌，更新客户端并验证，再撤销旧令牌。依赖旧令牌的定时任务需先用新连接重新启用，撤销后后台任务和待处理导入会在下一次授权核验时停止。删除明文文件不会自动撤销令牌。

### 单独启动网关

网关与 FastAPI 平台后端分别运行。网关、平台 API 和执行任务的 worker 应使用同一套 MCP 持久化配置和部署密钥。若已通过一键脚本启动网关，请跳过以下命令。以下是在 `backend/` 下单独运行网关的本机示例。

```bash
MCP_PUBLIC_URL=http://127.0.0.1:8520 \
MCP_PLATFORM_URL=http://127.0.0.1:8518 \
  .venv/bin/python -m uvicorn applications.autotest.mcp.http:create_app \
  --factory --host 127.0.0.1 --port 8520
```

在 Agent 的远程 MCP 设置中，填写 `http://127.0.0.1:8520/mcp`。远程部署把根地址换成对客户端可达的 HTTPS 域名，反向代理保留对应 Host。网关按端点提供 OAuth 受保护资源元数据和 PKCE。核对授权页上的客户端、回调地址、目标服务和权限，在 ScriptRunner 网关输入平台账号和密码并点击「登录并同意授权」。密码只用于调用平台登录接口，网关不保存密码，也不向客户端返回平台凭证。客户端使用非回环回调时，把准确的回调 URI 加到 `MCP_OAUTH_REDIRECT_URIS`。[MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

### 账号授权与自动续期

- 升级时将原有两条 HTTP 连接替换为一个 `/mcp` 连接，重新授权一次，并更新工作流引用的工具。旧地址已移除，旧访问令牌和刷新令牌无法用于新入口。已有草稿和脚本无需迁移。stdio 和附件上传页面仍沿用原有凭证方式。
- 访问令牌最长有效 30 分钟。支持自动刷新的客户端在需要时换取新令牌，必须同时保存新的单次刷新凭证。授权自首次兑换起最长有效 30 天，续期不延长截止时间，也不能扩大权限或切换端点。
- 网关加密保存首次登录的账号标识、用户名和令牌版本，每次续期生成短期内部凭证并调用平台核验。正常登录会话自然到期不影响续期。平台注销、修改密码或停用账号后，原委托无法继续调用平台。到期或授权失效后请重新登录授权。
- 已启用的定时任务继续使用原来的任务授权。撤销旧授权会影响关联调度。如需切换，请用新连接重新启用这些任务并核验后再撤销旧授权。
- 客户端可向 `/revoke` 提交当前访问令牌或刷新令牌以撤销本次授权。不要把密码、授权链接、令牌或授权码发到聊天中。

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

### 自然语言创建脚本

> 用户要求创建、生成、编排或复制脚本时，直接调用 `prepare_script`。只追问缺失或有歧义的必要信息，补齐后继续同一份草稿。不要再询问是否保存。返回 `state=published` 时汇报 `cases` 中的正式脚本 ID 和未验证项，无需再调用 `save_script`。用户未要求执行时不要发起业务请求。

HTTP 和 stdio 共用此规则。`create` 和 `copy_case` 默认保存正式脚本，未指定案例类型时默认正案例。`needs_input` 表示仍有阻塞项，按 `questions` 回复后，`revise` 会自动续办。样例不足时保留未验证提示，基准验证失败时等待修正。多份脚本在同一事务中保存。重试时沿用相同的 `request_id` 和原参数。

已有客户端若只需要预览，请在创建或复制时显式传 `draft_only=true`。修订时也可传此参数暂停自动保存。仅预览的草稿、历史草稿、文件导入和已发布脚本的后续编辑仍使用 `save_script` 单独保存。用户已明确要求保存时可直接调用。自动保存沿用当前账号权限，同名冲突会返回草稿 ID 和修订号，保留原脚本。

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

`verify_script_samples` 的 `purpose=diagnostic` 只做诊断，`purpose=baseline` 会登记本次发布依据。自动保存草稿的最后一个阻塞项解除后，检查返回的 `preview.state` 和 `preview.cases`。需要单独调用 `save_script` 时用最新 `revision` 作为 `expected_revision`，传 `draft_id,review_id,request_id,decision="confirm"`。对准备接受的未验证项逐项传 `acknowledged_issue_ids`。保存回执中的 `case_id` 可直接在脚本管理页查到。

### 上传 Python 或 JMeter

JMX 按文件中的测试计划和线程组顺序转换。每个含可转换请求的线程组生成一个脚本，多脚本放在同一份 `collection` 草稿中。线程组继承所属计划的变量和配置，组内同名变量只覆盖本组的值。停用的计划和线程组仍生成脚本，`THREAD_GROUP_DISABLED` 标明全组步骤默认跳过。单独停用的 HTTP、TCP 请求及停用控制器中的步骤也会保留，`NODE_DISABLED` 标明它们默认跳过。停用的配置和处理器不生效。导入不会执行源文件中的请求或插件。

自定义采样器 `priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler` 转为原生 TCP 请求。原生预览通过 `summary.tcp_requests` 单独计数。插件默认采用短连接、十进制 8 位长度头，长度按编码后的正文字节数计算，排除长度位自身。接收超时从毫秒换算为秒。平台保存请求结束符，使用长度头时不额外追加结束符。XML 报文格式异常时保留原文并提示核对。支持从响应正文提取首个匹配的单个 XML 元素内容，未匹配时平台会报告提取失败。JSR223 内嵌代码只标注影响范围。MCP 远程执行仍受现有 HTTP 执行范围限制。

完整导入的脚本默认使用 `Jmeter导入` 标签。平台优先复用同一应用「导入来源」分类中的可见标签，也可复用其他分类中唯一的同名标签。缺少时，MCP 在确认发布的事务中按当前账号权限创建或恢复标签。原生上传预览只查询已有标签，缺少时提示先创建或选择标签。

1. 调用 `prepare_script_upload`，传 `action=open`、唯一的 `request_id` 及可选的 `format`。使用 `project_id`、`project_name` 或 `paso` 选择已有应用。重试时复用原请求键。HTTP 网关返回 `upload_page_url`，浏览器使用建立会话的同一平台账号上传。
2. 能读取用户所选附件的宿主也可使用 `action=upload`，传 `upload_session_id,request_id,files:[{name,content_base64}]`。随后用 `action=get` 取 `main_file_id` 和具名依赖。单文件最多 1 MiB，会话合计 2 MiB，最多一个主件和七个 CSV。
3. 调用 `start_script_import`，传 `request_id,project_id,file_id`（使用会话返回的项目编号和 `main_file_id`）及 `dependencies`。默认新建独立草稿。只需启用组及其中启用的组件时，在新建 JMX 草稿时传 `enabled_only=true`。用 `get_script_import(import_id)` 分页查看 `mapped/config_needed/changed/unsupported`。返回的 `draft_id/revision` 直接用于编排。只有可确定的语言与控制流子集会被转换。未绑定的公共接口、环境、标签或不支持的处理器会带出位置及影响范围。
4. 补上传同一来源的依赖时，在下次 `start_script_import` 传入 `target={"draft_id":"…","expected_revision":2}`。平台对照上次转换结果合并，保留用户对其他字段的修改。若版本已变化，或文件与用户改了同一字段，回执会指向单独保留的转换稿。
5. 在 `publication_defaults` 核对待补的标签及公共接口。完整导入 JMX 使用「Jmeter导入」，显式仅导入启用项及其他来源沿用「AI生成」。显式指定的标签和接口优先。已绑定环境且路径固定的 HTTP 请求按项目、配置、方法和路径匹配公共接口。确认 `save_script` 后，在同一事务中补齐缺失资源并新建脚本。公共接口只登记目标信息，不复制脚本的私有请求头、正文和变量。发布失败时一并回滚本次新增的标签和接口，已有应用和环境配置保持不变。

#### JMX 的执行环境

Agent 能读取本地 JMX 且用户未指定应用时，可把初始变量中唯一的 `paso` 或 `appPaso` 交给上传会话选择已有应用。应用不唯一时先核对归属。上传后的文件与会话应用不一致时，MCP 会提示核对，不会自动切换应用。

如已确认整份文件使用 UAT1，调用 `start_script_import` 时传 `"env_name": "UAT1"`。省略时，MCP 对有应用或环境线索的文件按请求地址判断，优先取直接引用的环境名，再看同作用域内唯一同值的环境变量。只有声明、没有实际请求指向的环境不会创建。Host 请求头与实际地址不一致时，请核对虚拟主机路由。

- 在 `jmeter_environments` 查看各组目标 `origin`、覆盖的步骤 `affected_keys` 和计划动作。已有匹配配置显示 `reuse`，缺少配置且环境明确时显示 `create`。同一应用、环境和服务地址下的请求共享配置，端口不同则分组。
- 在 `questions` 核对待选目标。可在 `prepare_script(action="revise")` 中单独传 `"jmeter_environment": {"env_name": "UAT1"}`，一次补齐所有未确定的固定地址。可用 `origins` 限定地址，或用 `config_names` 指定待建服务名，例如 `{"https://orders.example": "订单服务"}`。地址取自预览，已有配置保留原名。动态主机、缺少端口的 TCP 请求或冲突项需要先处理。
- 确认 `save_script` 时，MCP 会复核权限和目标，按需补齐环境字典、应用的 APP 绑定和服务配置。发布回执中 `created`、`reused` 分别表示本次新增和复用的配置。仅预览不会创建环境，保存失败会回滚本次新增记录。重复导入可复用同一批配置，另存为第二份脚本时仍需使用不同的脚本名。

#### 查询谁上传了附件

上传回执和 `get_script_import(import_id)` 中的 `uploader` 保留已认证的平台用户 ID、用户名和 UTC 上传时间。共享连接额外记录 `uploader.operator.employee_no`、`source=self_reported` 和 `verified=false`。该工号来自建立上传会话时的回答，浏览器补传文件时不会重新核验个人身份。

通过同一平台账号，在草稿预览、发布回执和 `get_script_context(kind="case", case_id=...)` 的 `uploads` 中可查看各文件来源。手工创建或复制的脚本在这些结果的顶层 `operator` 中显示自报工号。历史记录没有工号时不反推。

主文件与依赖合计超过 64 KiB 时，工具返回 `import_id`，平台通过 Celery 在后台解析。用 `get_script_import` 查看 `queued → parsing → converted/partial` 或 `failed`。部署时让 Worker 消费平台默认队列。遇到派发中断，可重试原来的 `start_script_import` 请求键，继续跟踪同一任务。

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

- `UNAUTHENTICATED` 或 HTTP 401 时，检查 stdio 的平台令牌，或重新完成当前 HTTP 端点的授权。`FORBIDDEN` 时核对 OAuth 范围和平台角色的实际操作权限。
- `needs_input`、`partial` 表示已有可编辑结果。按 `issues/questions` 指向的步骤补资产、环境或确认映射，再取新修订。`incomplete` 表示离线演算仍缺证据。
- `REVISION_CONFLICT`、`PLAN_STALE` 表示草稿或执行配置已改变。重读当前草稿或生成新执行预览后提交。
- `REQUEST_KEY_REUSED` 表示同一请求键对应了不同载荷。相同动作重试使用原键，改变内容的新操作使用新键。若真实请求的结果未知，先按已有运行标识核对报告。
