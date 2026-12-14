# ScriptRunner 脚本编排与外部脚本导入 MCP 开发方案

**版本** v4 · **状态** 开发提案 · **编排基线** 2026-11-27 · **系统函数与 JMeter 导入复核** 2026-12-01，后端 `0d4a471b`

用户应能在同一次 Agent 对话中找到已有脚本，读懂步骤，编排并保存复杂脚本，在指定环境执行，查看本次失败原因，或把选定脚本加入平台任务管理。上传 Python 或 JMeter 文件走同一套草稿、验证与发布流程。下文工具、草稿表、运行回执及新增 API 均为拟开发契约。

### 审阅结论

| 用户意图 | 原方案的缺口与影响 | 本版交付位置 |
|---|---|---|
| “找出订单回归脚本，看看失败分支做什么” | 资产与草稿查询没有已保存用户脚本的详情契约，旧脚本无法直接接入 | §3.1 已发布脚本检索、树详情、同名消歧与副本来源 |
| “成功则查询，失败则等待再试” | 平面 HTTP 步骤无法表示分支归属、循环次数及执行条件，编辑器也缺少分支的完整往返 | §2.2 递归步骤、变量可达性与编辑器验收 |
| “下单后查支付，帮我接上；这是刚才下单的返回” | 创建示例要求调用方先写出绑定，缺少从下游入参反推、接入已发送响应、增补提取和断言的工具契约 | §3.2.1 在创建或修订时自动推断，§4.1 编译和执行，M2 交付单脚本串联 |
| “用联调环境跑一次，看这次为什么失败” | 原工具只验样例、查历史。单数据集异步运行甚至没有批次号 | §3.8、§5 真实执行、运行回执、报告关联 |
| “把这组脚本设为每周一上午九点执行” | 缺少原生任务、调度启停、时区和触发时间的契约。跨脚本传值另需调度适配 | §3.9、§5.1 任务创建、启用和串联调度 |
| “把附件转成可以在平台执行的脚本” | 普通宿主无法从零拿到文件 ID，部分转换会改变通过条件或请求类型 | §3.10、§6 文件交接、转换边界及真实报文对照 |
| “下单时生成今天的日期和六位随机码，查询时继续用这个码；导入旧脚本也要一样” | 仅替换函数名会改变时间单位、前导零、求值次数或跨步骤传值 | §3.1、§3.2、§6.4 共用平台函数目录、源表达式映射与变量作用域，M2 开放自然语言编排，M5 开放导入核验 |

## 1. 交付范围与调用链

| 产物 | 用户看到什么 | 执行方式 |
|---|---|---|
| 一份脚本，多步请求（`single`） | 一个用户脚本和一棵原生步骤树 | 复用单用例引擎，在本次执行的变量池内传值 |
| 多份独立脚本串联（`chain`） | 每份脚本各有 `case_id`，另有一个 `chain_id`、执行顺序和绑定清单 | 新增串联执行服务，各脚本保留自己的报告。单独运行某个脚本时，由调用方提供声明的外部输入 |
| 导入一组互相独立的测试（`collection`） | 多个可单独编辑的脚本 | 各自运行。导入器按独立测试函数或线程组拆候选；只有用户确认了串联意图才建立链 |

ScriptRunner 通过一个 MCP 入口提供 11 个工具。脚本管理提供查询、草稿、验证、发布、报告、真实执行、创建任务和启停调度八个工具。脚本导入提供文件交接、提交导入和查询导入三个工具。所有工具共享同一授权身份和后端草稿，各自校验所需权限。Agent 把自然语言转成结构化意图，FastAPI 校验并持久化，Celery 承接后台执行，Beat 扫描到期任务。

用户按顺序描述多个接口且要求串起来时，默认生成一份多步骤脚本（single），即使用户没有填写变量名、JSONPath 或 bindings 也要开始推断。明确要求多份脚本独立管理并前后传值时才使用 chain。两种模式共用下游入参匹配、真实响应取证及规则选择流程。

先交付“查一份已有脚本 → 在选定环境运行 → 查本次报告 → 建原生任务”的最短路径，再接入复杂编排、串联和导入。首发覆盖 HTTP 功能测试及第 2.2 节控制流。XML/TCP 等类型按实际可读、可编排、可离线验证、可执行四项分别声明能力。真实请求只在执行动作或已启用的任务触发时产生。

## 2. 通用工具契约

- 工具的 `inputSchema`、`outputSchema` 由同一套 Pydantic DTO 生成。以下字段声明中，`?` 表示可省略，`[]` 表示数组，`|` 表示枚举或联合类型。数组默认值仅在注明时使用。原生资源 ID 为正整数，草稿、文件、导入、运行等 ID 为服务端生成的不透明字符串。输入结构拒绝未知字段；报文和样例中的业务字段原样保留。
- 成功时 MCP 返回 `structuredContent = {ok:true,data:T}` 和一条脱敏的中文文本摘要。工具业务失败返回 `isError:true` 及 `{ok:false,error:{code,message,retryable,details}}`。协议错误按 SDK 处理。下文描述的出参和示例均指 `data`。后端 HTTP 继续使用现有 Response helpers，由 MCP 适配层做转换。
- 草稿未齐、样例断言失败、导入部分完成均有可用业务结果，正常返回相应状态。错误码至少涵盖 `INVALID_ARGUMENT`、`NOT_FOUND`（含不可见对象）、`FORBIDDEN`（可见但无动作权限）、`REVISION_CONFLICT`、`REQUEST_KEY_REUSED`、`REVIEW_STALE`、`CONFIRMATION_REQUIRED`、`NAME_CONFLICT`、`VALIDATION_FAILED`、`DEPENDENCY_UNAVAILABLE`。校验错误定位到 `script_key/step_key/field`。版本冲突返回当前 `revision` 和自调用方版本以来的变更摘要。
- 写请求的 `request_id` 由客户端生成并在网络重试时复用。按用户、工具、请求键及规范化输入摘要登记；同键同载荷取回原操作的结果，同键不同载荷拒绝。新用户意图使用新键。用户身份来自鉴权上下文，客户端不得传入创建人或替其他用户指定权限。
- 预览可重复生成短期计划，不派发业务动作。提交计划的过期、配置漂移或调度摘要冲突分别返回 `PLAN_EXPIRED/PLAN_STALE/CONFIG_CHANGED`；可见资源的数据未就绪返回 `DATA_PENDING`。拒绝时返回可公开的缺项与恢复方式。结果不明是已受理运行的终态，应凭 run_id 查证。

### 2.1 共享类型与路径

| 类型 | 关键字段及约束 |
|---|---|
| `ScriptSpec` | `script_key, name, project_id?, case_attr?, tag_ids?, steps:StepSpec[]`。首版新建「用户脚本」，保存前补齐所属应用、正/反案例和合法标签。`script_key`、`step_key` 是草稿稳定键，可在首次输入时指定，如 `order`、`create_order`；字符串以字母开头，仅含字母、数字、下划线，最长 64，在同一草稿对应集合内唯一。 |
| `ScriptSpec.generated_values?:GeneratedValue[]` | 声明由平台函数产生的值。每项含稳定键、原生函数名、字面量参数、产生位置及消费位置，见 §6.4。省略表示无声明。函数声明与实际业务 JSON 分开保存，可与提取、断言及场景覆盖一起校验。 |
| `StepSpec` | `step_key,name,kind,skipped?` 加该类型专属字段。HTTP 使用 `project_id?,env_ref?,request,extracts?[],assertions?[]`，资产引用与复制使用 `asset_case_id`。控制节点及其子树见 §2.2。 |
| `EnvRef / Request` | `EnvRef={env_id:int,config_type:"APP",config_mode:string}`，其中 `env_id` 是环境**绑定 ID**。HTTP 请求为 `{method,url,headers?,query?,body_kind?,body?}`；首版 headers/query 为键值对象，body_kind 为 `json\|text\|none`。M5 增补 `form_urlencoded`，body 为有序 `[{key,value}]`，逐项验证编码。函数插值可用 `request.templates[]`，见 §6.4.2。重复键、依赖精确编码等无法等价表达的导入项单列。环境名字可在查上下文时解析。 |
| `Extract / Assertion` | 提取 `{name,source,expr,match?,index?}`；首版 `match=one`（默认，需要单值）或 `index`（显式零基下标）。断言 `{assertion_key,source,expr,op,expected?}`；`op` 使用能力目录中的平台比较符，如“等于”。JSON 值保留类型。一元操作允许省略 expected。比较当轮生成值时可用 `expected_from:{value_key}` 代替固定 expected，按断言所在脚本和场景读取生成记录。 |
| `Binding` | `{binding_key,from,to,value_type,origin,decision}`。`from={script_key,step_key,source,expr,match?,index?}`、`{input_key}` 或生成值来源 `{script_key,value_key}`（§6.4）；`to={script_key,step_key,part,path}`。source 首版枚举 `response_json/request_json/response_headers/request_headers`，草稿编译器映射到原生 source；JSON 来源及 Header 映射按平台支持的 JSONPath 读取。目标 part 为 `body/header/query`；body 的 path 为 RFC 6901 JSON Pointer，header/query 的 path 为单个键名。每个目标位置只能有一个有效绑定。 |
| `Input / Scenario / Sample` | 初始输入 `{input_key,value_type,required,default?}`；场景 `{scene_key,name,inputs?:object,overrides?:[{to,value}],expectations?:[{script_key,step_key,assertion_key,expected}]}`。inputs 按 input_key 命名。to 与 Binding 的目标格式相同；同一场景同一目标只允许一条覆盖。覆盖与动态绑定写同一位置时提问，让用户选择参数来源。样例 `{step_key,scene_key?,iteration_path?,request?,response?}`，request 使用 Request 结构，response 可含 `body,headers,status`。样例中的值仅用于演算。 |
| `Question / Issue` | 问题 `{question_id,kind,prompt,choices:[{id,label}],allow_text,affected_keys[]}`；问题及选项 ID 在同一问题有效期内稳定。诊断 `{issue_id,code,severity,requires_ack,message,source_ref?,affected_keys[]}`，severity 为 `info/warning/blocking`。issue_id 根据问题种类、受影响位置和规则生成，同一修订内稳定。source_ref 为 `{file_id,line_start,line_end}` 或 `{file_id,tree_path}`；同名 JMX 节点以同级序号区分。 |
| `Preview` | `{draft_id,revision,state,mode,scripts[],bindings[],observations[],proposals[],questions[],issues[],changes[],review_id?}`。scripts 为有序的脚本与步骤摘要，bindings 展示两端字段，proposals 展示建议、证据与采纳状态，observations 给出可引用的响应摘要。changes 列出相对前一版的新增、修改和移除项。 |

`value_type` 取 `string/integer/number/boolean/object/array/null`，proposed 候选可省略，发布的绑定必填。DTO 中缺字段与显式 JSON `null` 有不同含义。服务端保存原值类型；跨类型转换、数组挑选、覆盖用户指定常量需要明确规则。HTTP 标头目标去重时忽略大小写，Query 和 JSON 字段区分大小写。首版仅编译确定的属性路径与显式非负数组下标；对 JSON 的 index 先编译成确定路径（如 `$.items[0].id`），Header 提取仅支持单键。通配、递归、多结果随机挑选等在缺少离线与运行时一致的基数检查前列入 blocking。发布链节点另按声明类型检查输出，保留数组与对象本身的合法类型。

### 2.2 复杂步骤及平台编辑器契约

`StepSpec` 是按 `kind` 区分的递归联合。所有节点共用 `step_key,name,skipped?`。下表补齐控制节点，HTTP 请求、局部提取和断言沿用上一节。能力目录应给出每类支持的字段组合、限制及能力版本。历史脚本中暂不支持编排的步骤仍可显示类型、名称和位置。

| kind 与草稿字段 | 编译为原生步骤 | 必须保留的行为 |
|---|---|---|
| `http`、`public_api_ref`、`public_script_ref`、`asset_copy` | HTTP 请求、引用接口、引用公共脚本，或按可读源树展开副本 | 引用写 `quote_case_id`，展开的 `quote_steps` 仅供查阅。局部提取/断言仅映射到支持它们的引用接口壳。复制分配新的标识，声明数据源是复制、待补还是用户已排除 |
| `if`，`branches:[{branch_key,type,condition?,steps[]}]` | `branch_items[].branch_type/branch_conditions/branch_children` | 首支 if，后续可有 elif，末尾可有一个无条件 else。条件使用原生 `{condition_expr,condition_compare,condition_value?}`。分支有稳定键，写入时按有序分支生成零基 `branch_index` |
| `loop`，`loop:{mode,count?,iterable?,condition?,interval?,timeout?,on_error?,index_var?,key_var?,value_var?},children[]` | 次数、列表、字典、条件分别映射到 `loop_mode` 与相应 `loop_*` 字段，子树写入 `children` | 预览显示次数或集合来源、间隔、错误策略和条件循环上限。按原生 schema 校验，仅发布能力目录中已验证的模式。保留嵌套次序及循环变量作用域 |
| `wait`，`seconds` | 等待控制的 `wait`（0–300 秒） | 离线演算只记预计等待。禁用节点保留 `step_is_skipped`，不产生输出 |

步骤编辑命令增加 `parent`，只能选 `{script_key}`、`{loop_step_key}` 或 `{if_step_key,branch_key}`。新增或跨容器移动必须指定目标容器，`after_key` 必须是该容器的直接子节点。移动保持子树稳定键，禁止移入其后代。分支元数据或子树整体替换时，预览列出移除的步骤、绑定和受影响场景。生成原生树时深度优先分配整个 case 唯一的 `step_no`，父 ID 交给持久层生成。

编译器按控制流判断消费者实际能否读到输出。条件另一支、跳过节点、空集合循环或尚未执行的步骤都可能没有产值。循环体内可使用本次迭代值，循环外取值须声明可实现的聚合或选择规则。首版无法证明来源唯一且必达的绑定返回阻塞诊断。离线验证按场景评估可确定的条件，只计已走路径，缺输入或迭代样例记 unverified。重复步骤的样例与证据增加 `iteration_path?:int[]` 区分嵌套轮次。

原生占位符替换会把动态值拼成字符串。字符串绑定沿用普通占位符。M2 的 JSON 字段绑定须覆盖常见的数值 ID 和布尔标志：对已接受的绑定，按目标 JSON Pointer 在完成模板渲染、准备序列化时写入当轮成功提取的原类型值。离线、页面手工执行、MCP 与任务复用同一赋值逻辑。类型不符或未接通相应执行入口的组合返回 `UNSUPPORTED_TYPED_BINDING`；对象、数组、显式 null 须逐项通过能力验收后开放。原生 JSON 请求体根当前为字典，顶层数组、标量或显式 JSON null 单列差异。验收要比对实际收到的 JSON 数字 `42` 与字符串 `"42"`。[步骤 schema](../applications/autotest/schemas/autotest_step_schema.py) · [占位符解析](../applications/autotest/services/autotest_runtime/placeholders/resolver.py)

前端现有加载逻辑转换 `children/quote_steps`，缺少对 `branch_items[].branch_children` 的相同处理，保存路径只给顶层节点重新编号。对应工作包含分支与循环的显示和编辑、递归编号及原生树序列化。验收从 Agent 发布开始，经脚本管理打开、修改一个分支、保存，再重读平台树并执行两条分支。比对父子关系、分支归属、兄弟顺序、跳过状态和引用目标。[加载转换](../../frontend/src/pages/controller/scriptManagement/utils/index.js) · [编辑器保存入口](../../frontend/src/pages/controller/scriptManagement/newScript/headerBar/index.jsx) · [原生步骤模型](../applications/autotest/models/autotest_step_model.py) · [树读写](../applications/autotest/services/autotest_step_crud.py)

## 3. 工具的入参与出参

### 3.1 `get_script_context` · 查询与接手

| 入参 | 出参 |
|---|---|
| `kind` 选 `projects/environments/configs/tags/assets/capabilities/drafts/draft/observation/cases/case/tasks/task/chains/chain/run`。目录支持 `project_id?,query?,cursor?,limit?`（默认 20，最大 100）。`configs` 可传环境绑定 ID；`draft` 需要 `draft_id`，可指定历史修订。 | 目录为 `{kind,items[],next_cursor?}`。每项含 `id,label`，环境与配置给出应用、绑定 ID 和可选配置，资产给出 case 类型。能力项给出版本和各阶段支持情况。草稿列表给出状态与更新日期，详情为 `{kind:"draft",preview,snapshot,last_verification?}`。 |

- `cases` 检索平台当前可见的用例，包含此前由页面创建的存量脚本。支持项目、名称关键字、精确 case_code、类型、正反属性、标签过滤。列表返回 `case_id,case_code,name,project_id,case_type,case_version` 和最近执行摘要。按稳定排序分页，歧义时列出标识、应用和版本供选择。`case` 按 `case_id` 或 `case_code` 精确读取，默认给出步骤树摘要、输入要求、可选数据集、按步骤的环境需求和引用位置。可传 `step_id?,cursor?,limit?` 分页展开脱敏字段与子树，服务端返回后续游标并标明截断。隐藏资产只显示权限允许的引用信息，每次展开再次验权。
- `tasks/task` 用于查询原生任务及其应用、用例、调度启用状态、触发时刻和运行历史定位键，按 `task_id` 取详情。`chains/chain` 返回可见串联方案的顺序和绑定，按 `chain_id` 取详情。`run` 按 `run_id` 返回 §3.8 运行回执。只读账号可以查询授权范围内的内容。
- `kind=capabilities` 增加可选过滤 `family=functions`。按中文用途、平台函数名或源函数别名检索，返回原生名称、参数类型/范围/默认值、结果类型、支持的来源写法、可用字段与求值位置、时间精度/时区和规则版本。服务端按目标执行环境可用的目录返回，Agent 据此生成函数声明。已有页面函数选择器继续使用原生查询。[辅助函数查询](../applications/autotest/views/autotest_tool_view.py) · [脚本编辑器函数选择器](../../frontend/src/pages/controller/scriptManagement/newScript/commonVariables/index.jsx)
- 基于已有用例新建时，`prepare_script` 新增独立形态 `{action:"copy_case",request_id,case_id,expected_case_version,project_id,name}`。后端读取授权源树和定义摘要，产生新的 single 草稿及稳定键，保留来源和数据源差异。有暂不支持的节点时列明所在位置，由用户决定可发布范围。原用例、报告和任务引用继续通过原 ID 访问。[用例检索](../applications/autotest/views/autotest_case_view.py) · [步骤树与复制](../applications/autotest/views/autotest_step_view.py)

恢复时返回已确认/已拒绝绑定、缺失信息及最后验证所对应的版本。不同 Agent 经同一用户授权读取，不需要同步聊天记录。同名应用或草稿返回候选，由用户选择。

snapshot 的核心结构为 `{schema_version,mode,scripts,inputs,bindings,scenarios,samples,input_hints,observations,proposals,questions,answers,issues,source_import_ids}`。草稿版号和状态由外层 preview 给出。case_attr 取“正案例”或“反案例”；step_key 在草稿内全局唯一，assertion_key 在步骤内唯一。单脚本 mode 要求恰一份脚本，collection 禁止跨脚本绑定，chain 在发布时至少含两份。单一生产者提供给多个目标时，每个目标有自己的 binding_key。

### 3.2 `prepare_script` · 创建或修改草稿

| 入参 | 出参 |
|---|---|
| 新建形态 `{request_id,action:"create",project_id,mode,scripts:ScriptSpec[],inputs?[],bindings?[],scenarios?[],samples?[],input_hints?[],observations?[],field_rules?[]}`，scripts 至少一项。允许步骤使用其他可见应用。 | `Preview`。首次成功为 revision 1。多步 single 或 chain 自动分析动态入参，bindings 可空。有阻塞问题时返回 needs_input；无阻塞时返回 ready_for_review 及该版 review_id。 |
| 修订形态 `{request_id,action:"revise",draft_id,expected_revision,edits?,answers?,input_hints?[],observations?[],field_rules?[],decisions?[]}`。至少提交一种变更。回答为 `{question_id,choice_id}` 或 `{question_id,text}`。 | 新版 `Preview`。一批变更原子应用。允许只补一次响应，后端随即重算提取、断言和下游绑定建议。过期决定返回版本冲突。 |

edits 为有序的领域命令 `{op,key,value?,parent?,after_key?}`。首版 op 支持 `put_script/put_step/put_binding/put_input/put_scenario/put_sample/put_generated_value/remove/move/set_mode`。key 为 `script/<key>`、`step/<script_key>/<step_key>`、`binding/<key>`、`input/<key>`、`scenario/<key>`、`sample/<scene_key>/<step_key>`、`generated/<script_key>/<value_key>` 或 `mode`。循环样例键另附迭代序列，默认场景键为 `default`。put 接收对应完整 DTO，键须一致，新增默认追加，更新保留原位。move 的目标容器及 after_key 见 §2.2，显式 null 表示首位。remove 可指定脚本或其中元素，返回受影响的下游边。set_mode 需要与脚本数量一致。草稿允许临时不完整。

Agent 在新建时随脚本提交 `generated_values`。修订或移除一项时重新校验其全部消费者。预览在各脚本摘要中返回 `generated_values[]`，显示函数、何时求值、哪些字段共用及尚缺的配置。已有脚本缺省按空数组读取。当用户要求“用刚才生成的编号”时，优先解析已有生成值；指定“用响应里的编号”时走 §3.2.1 的响应提取路径。自然语言输入、外部导入采用同一声明，示例见 §6.4。

以下是用户已明确指定来源、且要求两份独立脚本时的完整输入。由 Agent 自动推断的调用见 §3.2.1。示例 ID 均为虚构。

```json
{
  "request_id": "req-create-01",
  "action": "create",
  "project_id": 7,
  "mode": "chain",
  "scripts": [
    {
      "script_key": "order", "name": "创建订单", "project_id": 7, "case_attr": "正案例", "tag_ids": [3],
      "steps": [{
        "step_key": "create_order", "name": "下单", "kind": "http", "project_id": 7,
        "env_ref": {"env_id": 21, "config_type": "APP", "config_mode": "order_api"},
        "request": {"method": "POST", "url": "/orders", "body_kind": "json", "body": {"product": "A"}}
      }]
    },
    {
      "script_key": "pay", "name": "查询支付", "project_id": 8, "case_attr": "正案例", "tag_ids": [4],
      "steps": [{
        "step_key": "query_pay", "name": "查支付", "kind": "http", "project_id": 8,
        "env_ref": {"env_id": 22, "config_type": "APP", "config_mode": "pay_api"},
        "request": {"method": "GET", "url": "/payment", "query": {"orderNo": ""}},
        "assertions": [{"assertion_key": "pay_state", "source": "response_json", "expr": "$.state", "op": "等于", "expected": "PAID"}]
      }]
    }
  ],
  "bindings": [{
    "binding_key": "order_to_pay",
    "from": {"script_key": "order", "step_key": "create_order", "source": "response_json", "expr": "$.data.orderNo"},
    "to": {"script_key": "pay", "step_key": "query_pay", "part": "query", "path": "orderNo"},
    "value_type": "string", "origin": "user", "decision": "selected"
  }]
}
```

#### 3.2.1 根据下游入参推断串联，使用已有响应补规则

**先看下一步缺什么。** Agent 把接口名称、方法、地址和用户给的参数组成有序步骤，可从已选平台接口补齐请求模板。服务端列出下游 Body、Query、Header 中的占位符、待填参数及用户点名要传递的字段，逐个寻找当前路径上可达的上游来源。用户只说“先下单再查单”，下游需要 `orderNo` 时，应给出“从下单响应提取订单号传给查单”的建议。若上游只有请求且没有已声明的响应结构，先返回含生产步骤、消费位置与所缺证据的 `needs_evidence` 建议，路径留空。用户可补实际返回、选接口定义里的输出字段、直接指定路径，或改用初始输入。路径模板参数也要标出；当前原生 HTTP 执行器未替换 URL 路径变量，尚未接入逐段编码与实际发送验证时将该目标列为不支持，保留用户意图。[HTTP 执行器](../applications/autotest/services/autotest_step_engine.py)

用户说“订单号来自下单接口”但没有给字段路径时，Agent 可传 `input_hints:[{to,meaning?,producer_step_key?}]`。to 使用 §2.1 的消费目标，meaning 可以是用户说的“订单号”。提示按目标合并，允许只有业务含义；未提供提示时仍扫描待填入参。接口名相似和请求先后仅用于候选排序。

**再用已经发生的响应定位字段。** `observations[]` 每项为 `{step_key,scene_key?,iteration_path?,source}`。服务端保存该次观察的位置和来源，返回 `observation_id`。下面三种来源都可触发相同的离线推断。

| source（恰选一种） | 如何取得 |
|---|---|
| `{kind:"inline",request?,response}` | 用户粘贴响应或由获授权宿主交接，response 使用 `{body?,headers?,status?}`。标记为用户提供的样例；可只给正文。 |
| `{kind:"report_detail",report_code,detail_id}` | 从一次真实运行或已落库的整树调试中选定 HTTP 步骤明细。按 §3.5 核验报告、步骤和轮次。未记录的字段保持未知。 |
| `{kind:"capture",capture_id}` | 草稿步骤按 §3.8 实际试发后的服务端回执，或在接口管理／脚本管理的响应页点击拟新增的“用于脚本编排”，交接当前这一次发送的请求与响应。页面交接标明来源为客户端；已有页面缓存丢失时可粘贴报文。 |

按 `get_script_context(kind="observation",draft_id,observation_id,query?,cursor?,limit?)` 返回可选字段 `{source,expr,value_type,present,example_redacted?}`，支持按路径查找及分页。一次响应含多个 `id` 时展示完整路径、所属对象、数组位置和样例类型供选择。区分缺字段、显式 null 和空串。敏感字段可展示名称、路径与类型，规则及回执仅含脱敏样例，实际执行从当轮响应取值。报告访问权和字段披露范围在读取时复核。[接口管理响应状态](../../frontend/src/pages/controller/interfaceManagement/models/interfaceManagement.js) · [脚本管理响应状态](../../frontend/src/pages/controller/scriptManagement/models/scriptManagement.js)

挂接时将实际方法、请求路径、环境及接口身份与目标步骤比对。能确认匹配的观察直接使用；发生漂移或粘贴时缺少请求上下文，则展示差异，按用户指定步骤作为历史样例。重复挂接相同观察复用 observation_id；同一步不同次返回各自保留。新增观察可提供更好的候选，已确认绑定只在来源、类型或可达性改变时重新提问。截断的报文标明可见范围，未展示的路径不能判定为缺失。

**把选择写入草稿。** 每条建议包含 `{proposal_id,kind,producer_step_key,source?,expr?,targets[],assertion?,evidence_refs[],reason,state}`。kind 为 flow、extract 或 assertion，state 为 needs_evidence、proposed、selected 或 rejected。flow 一并生成上游提取和目标参数绑定。业务含义、类型、可达性一致且来源唯一，目标也明确是动态入参时可在草稿预选，并在保存预览中逐项展示。仅凭上下游样例值碰巧相等、多来源都叫 id，或要替换用户指定常量时先列候选。若用户已经明确要串联，仍无来源的必需参数保持 needs_input；没有被选中的可选断言不阻塞保存。

- `decisions[]` 取 `{proposal_id,decision:"accept"或"reject"}`。用户也可直接选响应中的字段，用 `field_rules[] = {step_key,observation_id?,source,expr,extract_as?,targets?,assertions?}`，其中 targets 使用 §2.1 的目标格式，assertions 每项为 `{assertion_key,op,expected?}`。至少指定提取名、一个目标或一条断言。省略 observation_id 时使用本批次同一步骤的唯一观察，多个场景或轮次有歧义时返回候选。只添加断言、只提取变量，以及同一值供多步消费均可单独处理。
- 一次采纳在同一修订内合并所需提取、断言和下游绑定。相同来源和路径共用一条提取；已有手写规则和已拒绝建议保留。预览列出“上游步骤与路径 → 提取名 → 下游参数位置”，断言另列操作符、期望值及依据。观察到业务状态 `CREATED` 时可建议断言等于 CREATED，用户明确要求或认可后才写入。订单号、流水号、时间戳等动态值可建议“不为空”，样例中的具体值不能自动成为等值断言或运行默认值。失败报文默认作为诊断材料，用户声明的反案例可按其错误码建立期望。

**例子。** 用户给出 `POST /orders` 和 `GET /payments`，说明查询参数 `orderNo` 来自这次下单。第一次调用可以完全不指定上游 JSONPath 或变量名。

```json
{
  "action": "create", "request_id": "req-flow-01", "mode": "single", "project_id": 7,
  "scripts": [{
    "script_key": "checkout", "name": "下单并查支付", "project_id": 7, "case_attr": "正案例", "tag_ids": [3],
    "steps": [
      {"step_key": "create_order", "name": "下单", "kind": "http", "project_id": 7,
       "env_ref": {"env_id": 21, "config_type": "APP", "config_mode": "order_api"},
       "request": {"method": "POST", "url": "/orders", "body_kind": "json", "body": {"product": "A"}}},
      {"step_key": "query_pay", "name": "查支付", "kind": "http", "project_id": 7,
       "env_ref": {"env_id": 21, "config_type": "APP", "config_mode": "order_api"},
       "request": {"method": "GET", "url": "/payments", "query": {"orderNo": ""}}}
    ]
  }],
  "input_hints": [{"to": {"script_key": "checkout", "step_key": "query_pay", "part": "query", "path": "orderNo"},
                   "meaning": "本次下单的订单号", "producer_step_key": "create_order"}]
}
```

假设返回草稿 `d_order_flow`、revision 1，预览已定位到缺少来源的 `query_pay.query.orderNo`。随后用户贴出刚才的返回并说“断言订单已创建”。Agent 用一次修订补充响应和业务期望。

```json
{
  "action": "revise", "request_id": "req-observe-01", "draft_id": "d_order_flow", "expected_revision": 1,
  "observations": [{
    "step_key": "create_order", "source": {"kind": "inline",
      "response": {"body": {"data": {"orderNo": "O-21", "state": "CREATED"}, "traceId": "T-09"}}}
  }],
  "field_rules": [{
    "step_key": "create_order", "source": "response_json", "expr": "$.data.state",
    "assertions": [{"assertion_key": "order_created", "op": "等于", "expected": "CREATED"}]
  }]
}
```

预览应给出 `create_order: $.data.orderNo → mcp_create_order_order_no → query_pay: Query.orderNo`，并显示上游断言 `$.data.state 等于 CREATED`。这次修订无需客户端传 bindings。离线用已附观察演算，下游请求应渲染出 `orderNo=O-21`，目标服务收到零请求。发布后受控服务若返回 `O-42`，真实下游请求必须携带 `O-42`。

### 3.3 `verify_script_samples` · 离线验证

| 入参 | 出参 |
|---|---|
| `{draft_id,revision,purpose?,scene_keys?:string[],observation_ids?:string[],samples?:Sample[],input_values?:object,generator_fixtures?:object}`。purpose 默认 baseline，诊断反例用 diagnostic。观察默认只用于推断，显式选中的 observation_ids 可直接作为本次验证样例。默认验证所有场景，无场景使用 default。临时样例按场景、步骤和迭代覆盖；同一位置有多份观察时须选定一份。 | `{verification_id,draft_id,revision,sample_digest,status,counts,checks[],rendered_requests[],issues[]}`。status 为 `passed/failed/incomplete`；counts 含 passed、failed、unverified。check 含 `scene_key,step_key,kind,binding_key?/assertion_key?/value_key?,status,expected?,actual?,reason?`；rendered_requests 含场景、步骤及脱敏请求。 |

使用确定的步骤顺序、源路径、原生提取器/比较器和目标写入规则。提供了响应但断言为假、已提供的上游样例缺少必需字段或值类型错误，记 failed。缺样例、缺迭代轮次或无法判定执行路径，记 unverified。总状态按 failed、incomplete、passed 优先级汇总，无可执行检查时为 incomplete。临时样例及返回的 checks、rendered_requests 均以 `scene_key,step_key,iteration_path` 定位，普通步骤的迭代路径为空。验证按草稿版本、有效样例、输入和能力版本计算摘要。函数样例 `generator_fixtures={clock_at?,timezone?,values?:[{script_key,value_key,scene_key,iteration_path,occurrence,value}]}` 可指定带偏移的固定时刻、业务时区及零基求值序号。校验测试值与源函数的类型、范围和格式，同一生成记录的消费者共用一项。缺少测试值或时钟且需要具体结果时记 unverified。有效时钟、样例及映射规则版本进入验证摘要，报告可追溯对应 value_key。

演算与串联执行采用相同优先级：输入声明的 default → 场景 inputs → 本次显式输入。声明为必需且没有有效值时定位到 input_key；动态绑定按声明来源读取当前场景成功的提取或生成记录。场景的输入覆盖先写入请求模板，之后应用已接受的绑定，最后用本场景期望值比较响应。用例内有场景特定期望时，编译器须选择一种等价表达：可用原生数据矩阵的用场景断言替代被覆盖的固定断言；若比较方式无法在矩阵中表示，使用显式场景期望变量并按场景赋值。两者都不能等价表达时返回 blocking。

### 3.4 `save_script` · 确认并发布

| 入参 | 出参 |
|---|---|
| `{request_id,draft_id,expected_revision,review_id,decision:"confirm",acknowledged_issue_ids?:string[]}`。只接受 ready_for_review 的当前版本，已显示且需接受的非阻塞差异逐项确认；blocking 项须先解决或通过改稿移除相应范围。 | `{publication_id,draft_id,revision,status,cases[],chain_id?,pending_items[],issues[]}`。status 为 `ready/data_pending`；case 项为 `{script_key,case_id,case_code,case_version,step_map[]}`，step_map 项为 `{step_key,step_id,step_code}`。chain 模式才有 chain_id。 |

确认摘要涵盖脚本顺序、应用环境、绑定、断言、导入已排除项与未验证项。`acknowledged_issue_ids` 必须与预览中 requires_ack 的非阻塞问题 ID 集合一致，默认为空数组。各场景的基准验证摘要也写入 review_hash；验证结果改变了保存预览时，重新取得 review_id。受信宿主在用户明确同意后调用；普通聊天可展示同一预览并收集答复。若平台需要可独立核验的真人审批，使用绑定账号的确认页或受信宿主回执；单个模型参数不能作为这种审批凭证。取消时保留草稿。遇超时先按请求键查回执；同一草稿版本即便换请求键也只能产生一份发布结果。重放返回同一 publication_id 和其当前进度，允许恢复 pending 数据。数据源补写和故障恢复见第 5 节。

基准场景的检查失败时，当前修订对应的检查记为 blocking。专门用于证明断言能发现错误的输入用 `purpose=diagnostic` 单独演算，预期结果为 failed。诊断结果独立留痕，发布预览只按当前修订各场景匹配的基准验证归并，局部重验不能覆盖其他场景的失败。尚无样例的检查项单列“未验证”，用户可以在知悉后保存。不可表达的执行语义须先修订。

### 3.5 `inspect_script_report` · 查询真实运行证据

| 入参 | 出参 |
|---|---|
| `{selector,only_failed?:bool,detail_id?:int,limit?:int,cursor?:string}`。selector 恰选一种：`{run_id}`、`{report_code}`、`{case_id,latest:"manual_failed"或"manual"}`、`{task_code,batch_code}`。only_failed 默认 true，limit 默认 20、最大 100。 | `{run_status,reports[],findings[],blocked_nodes[],next_cursor?}`。报告项含脚本、报告号、场景及轮次（如有）；finding 含 `report_code,detail_id,step_code,kind,message,expected?,actual?,binding_key?,upstream_detail_id?,observation_ref?`。有响应的可见明细可返回 §3.2.1 的 `observation_ref={kind:"report_detail",report_code,detail_id}`。blocked_nodes 说明链节点及依赖原因。无手工历史返回空集合。 |

报告树定位步骤，再按 detail_id 取具体期望/实际。循环中的同一步可能有多条明细。上游成功提取可从同一运行的其他明细查证；找不到证据时标为未知。手工、任务批次与链运行按各自 selector 查询。结果默认不返回原始 Cookie、认证头、完整变量池。用户要求基于失败修订时，回到 prepare 建立副本草稿。

用户说“用刚才创建订单的响应”时，以已选运行或报告为范围，传 `only_failed:false` 列出包含成功上游在内的响应明细。若同一步命中多次，展示报告号、场景、轮次和明细 ID（以记录可用字段为准），选定一次后才挂接草稿。取数时核对报告、用例、步骤和明细的关联及读取权限，只返回有权限的字段路径、类型与脱敏示例。旧明细可读取 `response_body/response_text/response_header`；保存了文本时可按实际格式解析，保留空对象、空数组与显式 null 的区别。历史明细缺少 HTTP 状态码专列，缺失项保留为未知。收到过错误响应也可据实分析字段，成功与否及期望值分别判定。[明细查询](../applications/autotest/views/autotest_detail_view.py) · [明细快照字段](../applications/autotest/models/autotest_detail_model.py)

### 3.6 `start_script_import` · 从文件建立草稿

| 入参 | 出参 |
|---|---|
| `{request_id,project_id,file_id,format?:"auto"或"python"或"jmeter",dependencies?:[{name,file_id}],target?:{draft_id,expected_revision}}`。默认 auto，主文件为 .py 或 .jmx；依赖按源脚本引用的逻辑名绑定，首版支持 CSV。 | `{import_id,status,progress,draft_id?,revision?,summary?,issues[]}`。status 为 `queued/parsing/converted/partial/failed`；progress 为 0–100。只有已产出草稿才返回 draft_id 和 revision；summary 参见工具 7。 |

先核用户和项目对每个文件的权限、大小、摘要和已完成状态，再识别实际格式。小任务可以直接完成，大任务写入任务记录后投递 Celery。相同请求重试返回该任务。导入到已有草稿需要版本匹配；后台完成时若版本已变，保留转换结果为独立草稿，返回 partial 及合并冲突，用户可从该草稿继续。

### 3.7 `get_script_import` · 查询进度、清单与交接结果

| 入参 | 出参 |
|---|---|
| `{import_id,category?,cursor?,limit?}`，category 为 `mapped/config_needed/changed/unsupported`；limit 默认 50、最大 200，仅分页清单。 | 返回工具 6 的基础结果，并附 `summary?:{script_count,step_count,by_category},items[],next_cursor?,questions[]`。每项含 `item_id,category,source_ref,script_key?,step_key?,affected_keys[],description,resolution?`。failed 携带可定位的解析错误，queued/parsing 允许 items 为空。 |

converted 表示选定范围完成转换；partial 表示已有草稿且仍存在差异或缺项；解析失败且没有可编辑草稿为 failed。轮询是只读操作。用户确认缩小范围时，由 prepare 创建新修订，保留原转换清单与排除记录供最终预览。

函数项另附 `source_expression_redacted,field_path,occurrence_index,rule_version,value_key?,native_call?,result_type?,evaluation?,reason?`。结合 source_ref 与 affected_keys，可从同一字段里的第二次调用定位到原文件及其下游消费者。用户在 Agent 中可看到“该函数已换成什么、何时生成、谁继续使用”，也能只修订未映射的一项。

### 3.8 `run_script` · 在选定环境真实执行

| 调用 | 输入 | 返回 |
|---|---|---|
| 预览 | `{action:"preview",target,options?}`。target 恰选 `{case_id}`、`{chain_id}`、`{task_id}`、`{draft_id,revision,step_key}`。单 case 支持 `{steps_execute_config?,selected_dataset_names?,initial_inputs?}`；链支持 `{scene_keys?,initial_inputs?}`；现有任务使用已保存配置。草稿单步支持 `{initial_inputs?}`，使用该修订选定的环境 | `{plan_id?,expires_at?,target,description,resolved_environments[],scene_names[],counts,definition_hash,questions[],issues[]}`。给出实际目标环境、脚本顺序、执行次数、用到的数据及有副作用的请求摘要。阻塞项解决后签发短期 plan_id |
| 提交 | `{action:"submit",request_id,plan_id}`，以用户明确要求执行的目标和参数为准。提交前复核权限、版本、目标地址、参数及数据就绪状态 | `{run_id,target,status,submitted_at,record_id?,batch_code?,report_codes[],capture_id?,poll_after_ms?}`。已受理即返回可恢复的 run_id。草稿试发取得响应后在提交回执或按 run_id 查询时返回 capture_id |

“查询最近结果”只用报告工具。“现在跑一次”在目标唯一、环境清楚、具备执行权限时，Agent 可在同一轮完成预览和提交。同名脚本、相对 URL 缺环境、必需输入缺失或定义变化时，先提供候选或差异。预览绑定用户、目标定义、配置及输入摘要，修改后需重取；一个提交计划最多对应一次运行。凭证只接受服务端可解析的授权引用。规则同样适用于外部导入生成的脚本。

草稿试发适用于用户明确说“把这一步发一次”的原生 HTTP 步骤。预览展示实际方法、目标环境、请求摘要及一次发送次数。所有必需输入已解析才可提交，缺少上游值时列出缺项，绝不自动补跑前序或下游。适配器复用既有单步 HTTP 调试，将本次请求指纹、草稿修订、步骤键和实际返回的状态码、允许的响应头及正文登记为受控快照。即使断言失败，有可用响应仍可返回 capture_id；连接失败无响应则保留原因。同一 plan 或同一请求键重试须取回原结果；已可能发出且结果不明时按 unknown 对账。将 `{kind:"capture",capture_id}` 交回 §3.2.1 后即可离线添加提取、断言和下游绑定。用户已有报告、已交接的页面调试响应或粘贴报文时，直接复用对应观察来源，全程无需发送请求。[单步 HTTP 调试](../applications/autotest/services/autotest_step_debug_service.py) · [页面调试响应状态](../../frontend/src/pages/controller/scriptManagement/models/scriptManagement.js)

运行状态统一为 `queued/running/passed/failed/partial/blocked/unknown`。调用方用 `get_script_context(kind=run)` 跟踪进度，看到报告号后可用 `inspect_script_report({selector:{run_id}})` 下钻本次执行。一项请求尚未发出而依赖不可用时标记 blocked。已可能发出却缺少结果时标记 unknown。完整断言结果、不同场景的部分失败和未生成报告的原因分别返回。

### 3.9 `create_execution_task`、`set_task_schedule` · 创建任务与启停调度

| 工具与动作 | 输入 | 返回 |
|---|---|---|
| `create_execution_task` 预览 | `{action:"preview",spec:{name,project_id,target,schedule?,timezone?,description?}}`。target 为独立用例 `{case_ids,execute_mode,cases_execute_config,dataset_enabled,input_refs?}` 或串联 `{chain_id,scene_keys?,input_refs?}`。execute_mode 使用原生“串行执行/并行执行”。schedule 取 `{task_periodic_expr,task_schedule_expr}`，取值见 §5.1 | `{plan_id?,expires_at?,normalized_spec,timezone,next_fire_times[],counts,questions[],issues[]}`。时间预览由平台计算。任务名称、应用、顺序、环境、轮数、数据集策略在确认前可见 |
| `create_execution_task` 创建 | `{action:"submit",request_id,plan_id}` | `{task_id,task_code,name,target,config_hash,enabled:false,timezone,next_fire_times[]}`，任务在平台任务管理可见。尚未启用时返回的触发时刻为预览 |
| `set_task_schedule` 启停 | `{request_id,task_id,action:"start"或"stop",expected_config_hash}`，摘要取自查询详情或创建回执（字段 `config_hash`）。启动前须有有效的未来触发预览、可用环境与完整的持久输入 | `{task_id,task_code,config_hash,enabled,timezone,next_fire_times[]}`。停止后列表为空，已经入队的运行可用原 run_id 跟踪 |

“建一个手工回归任务”只创建禁用任务。“建好并每周执行”可在同一轮创建后启用，分别记录回执；若启用失败，返回已创建的 task_id、禁用状态及原因，重试只做启用。“现在再跑一次”通过 `run_script(target={task_id})` 提交。缺少创建权限、启停权限、运行权限分别处理。自然语言给出的相对时间先换算为部署调度时区的明确日期；无法无损表达的周期或时区规则在创建前说明。

### 3.10 `prepare_script_upload` · 交接脚本附件

| 动作 | 输入 | 返回 |
|---|---|---|
| 建立上传会话 | `{action:"open",request_id,project_id,format?}` | `{upload_session_id,upload_page_url,expires_at,status:"waiting",limits}`。链接打开平台登录页或受限上传页，现有附件宿主也可凭用户授权走同一上传接口 |
| 查询文件 | `{action:"get",upload_session_id}` | `{status,expires_at,main_file_id?,dependencies?:[{name,file_id}],issues[]}`。状态为 waiting、uploading、ready、expired 或 failed。ready 后将主文件与依赖清单交给 `start_script_import` |

没有附件 API 的宿主只需展示上传页面并按会话查询结果。已连接附件的宿主可通过受授权的文件传输通道向 `/file/upload` 提交 `upload_session_id,role:main或dependency,name,file`，请求携带用户授权。临时直传凭证仅交给传输通道。会话绑定用户和项目，页面支持选定一份主文件与多个 CSV，上传完成后服务端核对清单与摘要。会话标识不能单独充当读文件的凭证。

### 3.11 联调示例

用户说“找出订单应用里的创建订单脚本，在联调环境跑一次。再建个每周一上午九点跑它的任务”。Agent 用 `get_script_context` 查到唯一的 case 101，在详情中确认步骤 301 与联调环境绑定 21，再依次调用下列工具。示例 ID 均为虚构标识，实际运行使用上一步回执。

```json
[
  {"tool":"run_script","input":{"action":"preview","target":{"case_id":101},"options":{"steps_execute_config":{"301":{"env_id":21,"config_type":"APP","config_mode":"order_api"}}}}},
  {"tool":"run_script","input":{"action":"submit","request_id":"req-run-01","plan_id":"plan_run_1"}},
  {"tool":"get_script_context","input":{"kind":"run","run_id":"run_1"}},
  {"tool":"inspect_script_report","input":{"selector":{"run_id":"run_1"}}},
  {"tool":"create_execution_task","input":{"action":"preview","spec":{
    "name":"订单周回归","project_id":7,"timezone":"Asia/Shanghai",
    "target":{"case_ids":[101],"execute_mode":"串行执行","dataset_enabled":false,"cases_execute_config":{
      "env_mode":"single","env_id":21,"101":{"execute_count":1,"involve_env_ids":[21],"steps_execute_config":{"301":{"env_id":21,"config_type":"APP","config_mode":"order_api"}}}
    }},
    "schedule":{"task_periodic_expr":"执行N次","task_schedule_expr":{"trigger_cycle":"weekly","trigger_weeks":[1],"trigger_times":["09:00:00"]}}
  }}},
  {"tool":"create_execution_task","input":{"action":"submit","request_id":"req-task-01","plan_id":"plan_task_1"}},
  {"tool":"set_task_schedule","input":{"action":"start","request_id":"req-start-01","task_id":501,"expected_config_hash":"cfg_501"}}
]
```

对话最后返回本次 run_id、报告结论、持久 task_id、调度启用结果及最近触发时间。以下三个响应示例分别说明离线验证、确认发布和文件部分转换。工具外层包装见第 2 节。

```json
{
  "tool": "verify_script_samples",
  "input": {
    "draft_id": "d_order", "revision": 2,
    "samples": [
      {"step_key": "create_order", "response": {"body": {"data": {"orderNo": "O-21"}}}},
      {"step_key": "query_pay", "response": {"body": {"state": "PAID"}}}
    ]
  },
  "data": {
    "verification_id": "v_21", "draft_id": "d_order", "revision": 2, "sample_digest": "sha256:0c2ab30e81128000f390e41270ea620c15b1532a9321d90101ed2b73e23c4c63",
    "status": "passed", "counts": {"passed": 2, "failed": 0, "unverified": 0},
    "checks": [
      {"scene_key": "default", "step_key": "query_pay", "kind": "binding", "binding_key": "order_to_pay", "status": "passed", "actual": "O-21"},
      {"scene_key": "default", "step_key": "query_pay", "kind": "assertion", "assertion_key": "pay_state", "status": "passed", "expected": "PAID", "actual": "PAID"}
    ],
    "rendered_requests": [
      {"scene_key": "default", "step_key": "create_order", "request": {"method": "POST", "url": "/orders", "body_kind": "json", "body": {"product": "A"}}},
      {"scene_key": "default", "step_key": "query_pay", "request": {"method": "GET", "url": "/payment", "query": {"orderNo": "O-21"}}}
    ],
    "issues": []
  }
}
```

```json
{
  "tool": "save_script",
  "input": {"request_id": "req-save-02", "draft_id": "d_order", "expected_revision": 2, "review_id": "r_22", "decision": "confirm"},
  "data": {
    "publication_id": "pub_22", "draft_id": "d_order", "revision": 2, "status": "ready", "chain_id": "ch_22",
    "cases": [
      {"script_key": "order", "case_id": 101, "case_code": "CASE-A", "case_version": 1, "step_map": [{"step_key": "create_order", "step_id": 301, "step_code": "STEP-A"}]},
      {"script_key": "pay", "case_id": 102, "case_code": "CASE-B", "case_version": 1, "step_map": [{"step_key": "query_pay", "step_id": 302, "step_code": "STEP-B"}]}
    ],
    "pending_items": [], "issues": []
  }
}
```

```json
{
  "tool": "get_script_import",
  "input": {"import_id": "im_31", "category": "config_needed"},
  "data": {
    "import_id": "im_31", "status": "partial", "progress": 100, "draft_id": "d_31", "revision": 1,
    "summary": {"script_count": 1, "step_count": 2, "by_category": {"mapped": 5, "config_needed": 1, "changed": 0, "unsupported": 0}},
    "items": [{"item_id": "item_6", "category": "config_needed", "source_ref": {"file_id": "f_31", "tree_path": "/TestPlan[1]/ThreadGroup[1]/CSVDataSet[1]"}, "affected_keys": ["create_order"], "description": "缺少 orders.csv，订单请求缺少场景数据。"}],
    "questions": [{"question_id": "q_csv", "kind": "dependency", "prompt": "请补充 orders.csv，或从本次转换中移除依赖该文件的场景。", "choices": [{"id": "omit", "label": "移除受影响场景"}], "allow_text": true, "affected_keys": ["create_order"]}],
    "issues": [{"issue_id": "csv_missing", "code": "MISSING_DEPENDENCY", "severity": "blocking", "requires_ack": false, "message": "场景数据尚未就绪", "affected_keys": ["create_order"]}]
  }
}
```

## 4. 草稿、绑定和运行怎么存

建议在后端 MySQL 中新增下表。表名统一加 `tbx_autotest_mcp_` 前缀，下表只写后半部分。原生 case/step/task/record/report/detail 继续用现有表。Tortoise 模型采用单列主键。表中无显式 PK 的模型使用自增 BIGINT id，复合业务键使用 UNIQUE 或 unique_together。平台资源 ID 与原模型主键类型一致；时间列使用现有时间约定；快照、清单和回执带 schema_version。正式迁移需先核对当前库的迁移基线。

| 表 | 主键、主要字段 | 约束与主要查询 |
|---|---|---|
| `draft` | `draft_id PK, owner_user, project_id, head_revision, state, created_at, updated_at` | 索引 `(owner_user,project_id,updated_at)`；恢复列表、CAS 更新头版本 |
| `draft_revision` | `draft_id, revision, schema_version, snapshot_json, content_hash, author_user, created_at` | 唯一 `(draft_id,revision)`。快照追加写；含全部有序脚本、步骤、输入、绑定、场景、样例引用、问题、回答、诊断和来源，旧版可复现 |
| `response_capture` | `capture_id PK,owner_user,project_id,origin,request_fingerprint?,run_id?,snapshot_ref,snapshot_digest,expires_at` | 页面交接记录客户端来源，后台试发记录 worker 来源及唯一 run_id。按本次响应生成短期受控引用，成功试发无需创建正式 case、step 或报告 |
| `review` | `review_id PK, draft_id, revision, owner_user, review_hash, displayed_issue_ids, expires_at, accepted_at?, publication_id?` | 同用户、同当前版本和同摘要才能消费；过期可经 get_script_context 读取当前版重新取得预览票据 |
| `verification` | `verification_id PK, draft_id, revision, purpose, sample_digest, result_json, created_at` | 唯一 `(draft_id,revision,purpose,sample_digest)`，摘要含覆盖的场景。原始样例受项目权限约束，展示结果脱敏 |
| `request_record` | `owner_user, tool, request_id, payload_hash, operation_ref, status, created_at` | 唯一 `(owner_user,tool,request_id)`，与对应业务操作同事务占位；读取已提交结果优先于审查已消费的票据 |
| `file`、`import_job` | file：`file_id PK, owner_user, project_id, object_key, name, bytes, digest, state, expires_at`；job：`import_id PK, owner_user, project_id, source_manifest_json, target_draft_id?, target_revision?, state, progress, result_draft_id?, result_revision?, manifest_ref?, error_json?` | 文件索引 `(owner_user,project_id,state)`；任务索引 `(owner_user,created_at)`（任务含时间列）。结果清单按 import_id、item_id 定位；大清单存私有对象并按游标读取 |
| `publication` | `publication_id PK, draft_id, revision, project_id, owner_user, mode, status, artifact_map_json, pending_data_json, created_at` | 唯一 `(draft_id,revision)`。映射保留 script_key→case_id/code/version、step_key→step_id/code 和每步环境引用；单脚本同样可恢复其运行配置 |
| `chain` | `chain_id PK, publication_id UNIQUE, owner_user, project_id, name, created_at` | 一次发布对应一条不可变串联方案；编辑后另存为新的发布。保留可读来源版本，供历史报告追踪 |
| `chain_node` | `chain_id, node_key, ordinal, case_id, case_version, definition_hash, inputs_json, outputs_json, steps_json` | 唯一 `(chain_id,node_key)` 和 `(chain_id,ordinal)`。node_key 即 script_key；steps_json 固化步骤稳定键与原生标识、环境引用。索引 `(case_id,chain_id)` |
| `chain_binding` | `chain_id, binding_key, producer_node_id?, producer_step?, output_key?, input_key?, consumer_node_id, consumer_step, target_part, target_path, target_key_hash, value_type, source_expr_json, origin, decision` | 唯一 `(chain_id,binding_key)` 和 `(chain_id,consumer_node_id,consumer_step,target_key_hash)`。只写最终接受的边。节点 ID 为 chain_node.id 的外键，写入服务在同一事务检查同链归属。摘要取规范化 part 和长度编码的 path，另存原路径。输入型来源只填 input_key。提取输出填生产节点、步骤及 output_key；生成输出另存 value_key 和求值位置，case_start 没有生产步骤 |
| `action_plan` | `plan_id PK,kind,owner_user,project_id,spec_ref,config_hash,expires_at,consumed_at?,result_ref?` | 绑定规范化输入、资源版本和授权主体，提交时与请求登记同事务消费。重复提交只返回原结果 |
| `upload_session` | `upload_session_id PK,owner_user,project_id,status,expires_at,manifest_ref?`，file 记录所属会话与逻辑名 | 同一会话只能有一个 ready 主文件，依赖逻辑名唯一。过期会话需重新申请 |
| `task_binding` | `task_id UNIQUE,publication_id?,chain_id?,config_hash,definition_refs,enabled_by?,client_id?,schedule_grant_ref?,input_refs?` | 平台任务保存在原生表，本表持有 MCP 管理的运行配置和启用主体。链任务绑定不可变发布，详情与历史可追溯 |
| `run` | `run_id PK,target_kind,case_id?,task_id?,chain_id?,draft_id?,revision?,step_key?,owner_user,client_id,grant_ref,trigger,scheduled_for_utc?,status,snapshot_ref,snapshot_digest,scenario_manifest_json,created_at,finished_at?` | 所有触发共用运行回执。调度唯一 `(task_id,scheduled_for_utc)`，手动提交按请求键去重。索引 `(owner_user,created_at)` 和各目标 ID |
| `chain_run_node` | `run_id,scene_key,round_no,node_key,status,report_code?,failure_code?,upstream_keys_json,output_evidence_json,started_at?,finished_at?` | 节点唯一 `(run_id,scene_key,round_no,node_key)`。输出按 output_key 保存值或受控值引用、类型和来源步骤明细，保留策略与执行明细一致 |

小型非敏感样例可内嵌在草稿快照；大样例和原文件在私有文件存储中按 file_id 引用，被活跃草稿/保留版本引用时续期或保留副本。原始文件路径、凭证与签名链接不进入预览或审计。正式发布物持有所需输入定义、数据和环境引用，不依赖临时上传票据继续有效。第一版按所有者恢复草稿，项目数据范围再参与校验；Agent 以被委托的用户身份接手。跨用户共享可另设显式授权。

观察挂接在 draft_revision 中，保存 observation_id、步骤键、场景与迭代、来源类型及定位键、可用字段、内容摘要和受控样例引用。按步骤、场景、迭代与来源身份去重，提案随修订保存稳定 ID、证据与选择。报告型观察保留原授权约束；捕获票据到期后按草稿样例保留策略读取已准入的字段。发布时在 publication 的 artifact_map_json 中登记已接受的单脚本依赖，包括生产及消费 step_code、提取名、目标位置和定义摘要，供原生入口恢复 §4.1 的运行检查。正式定义只依赖规则，不依赖历史响应或 capture_id。

`run.target_kind=draft_step` 使用 `draft_id/revision/step_key` 定位，试发回执通过 run_id 关联 response_capture。其余目标继续使用原生资源 ID。允许在下游仍缺输入时单独预览和试发已就绪的上游，试发成功本身不推进草稿修订。

草稿状态为 `needs_input → ready_for_review → published`。编辑或答复可使草稿在前两种状态间往返。核心发布事务成功即进入 published，数据源进度另存 publication.status。再次发布已保存版本取回原回执；对 published 草稿的明确修订生成下一版，可另名发布新用例，历史链继续指向原发布。只读查看历史快照不发放可写票据。

用于补派任务和可信运行对账的最小持久记录：

- 增加 `outbox`（单列 id 主键、event_key 唯一、kind、object_id、state、attempt、next_attempt_at、lease_until）。提交导入、运行和待补矩阵时与业务记录同事务写入；worker 领取用条件更新，租约到期可重新检查状态，带副作用的运行节点按第 5 节规则恢复。
- 每一待补矩阵用 `(publication_id,step_key,matrix_digest)` 做唯一业务键，可直接作为 outbox 的 event_key。数据库补写完成与完成标志在同一事务内提交；最终所有待补项就绪后计算实际 definition_hash 并将发布置 ready。
- 为每次用例尝试预分配唯一键 `(run_id,scene_key,round_no,node_key,attempt)`，单用例、任务批次与链共用 `run_attempt`。记录 case_id、state、report_code、可选的 record_id/batch_code 及时间。在原生报告写入事务内登记该次 report_code，按 run_id 可恢复完整的一对多关系。若既无报告、又无法断定业务请求是否已发出，按 unknown 处理。

### 4.1 推断、重新计算与编译

1. 草稿保留脚本、容器内步骤和分支的顺序。先采纳用户指定关系及源文件中的真实赋值，再按字段路径、业务含义、类型、数组基数和样例匹配当前控制流可达的前置生产者。同一输出可供多个非相邻步骤使用，跨分支与跨迭代按 §2.2 的规则判断。
2. provenance 的存储字段为 `origin=user/source/inferred`，决定为 `decision=proposed/selected/rejected/keep_literal`。唯一且证据充分的建议可预填，在最终预览中接受。通用 `id/code`、多个生产者、类型不合、原值可能是固定常量、跨环境数据是否互通等分别给出稳定 question_id；保留原值是有效选择。仅有请求时可以声明公共初始输入，也可以提取已发出的请求值；声称来自响应必须有样例、接口定义或用户明确给出的路径。
3. 变更在一个草稿事务内处理：检查 request_id 和 expected_revision，锁定草稿头，应用编辑、回答、观察和规则选择，重算受影响节点与后继，写新版并推进 head。已确认的决定在来源、目标、顺序、类型和环境仍有效时沿用；失效边标为待复核。拒绝决定连同候选身份保存，避免反复问同一件事。旧 review 不可发布新版。
4. 同一生产者的同一路径及匹配规则共用一条原生 `extract_variables`，在其作用域内分配唯一变量名。原生断言将 `op/expected` 映射到 `operation/except_value`。Header、Query 转为 `[{key,value}]`，JSON 对象写 `request_body`，文本写 `request_text` 并选 `raw`。仅字符串绑定编译为普通占位符，动态 JSON 写入及根类型限制见 §2.2。生成值按 §6.4 编译，声明、目标插槽、生成时机和规则版本随脚本保存在修订快照并登记到 publication.artifact_map_json。类型写入直接使用本轮原生函数返回值，JMeter 文本按源规则转为字符串，再依目标处理。若先进入普通占位符渲染，原类型可能已丢失。编辑器按正式步骤标识回显并重存规则，重命名、删除或移动消费者时校验其引用。独立运行下游脚本时显式提供声明的输入，样例只参与演算。
5. 编译器先校验节点类型、执行路径上的变量来源、外部输入声明、期望类型、跨项目资源范围和目标唯一性，再解析原生深度校验的 `data.is_valid`。离线 `passed` 要求本次至少执行一项检查，所有所选场景的应查绑定与断言均通过。用一对正误响应验证同一断言，错误样例须在预定步骤及断言上得到 `failed`。没有已知失败但缺少样例或无法确定路径时返回 `incomplete`。反案例按声明的业务期望比较，例如预期拒单且实际拒单可通过。
6. 脚本应用映射到 `case_project`，HTTP 步骤应用和配置名映射到 `request_project_id/request_config_mode`。运行环境按**实际执行请求步骤的正式 ID**映射，例如 `{"302":{"env_id":22,"config_type":"APP","config_mode":"pay_api"}}`。公共资产引用须保存壳位置到内部请求步骤 ID 的映射。同一资产在一个 case 中被两次引用且选择不同环境时，原生执行配置键会冲突，预览阻断并允许用户选择同一环境或将其中一处改为独立副本。绝对 URL 与选定环境冲突时先解决目标地址。
7. 公共接口壳只合并本地定义变量、提取和断言。向公共接口正文、Header 或 Query 传值，须使用原请求已声明的占位符或经验证的数据源覆盖，否则提示复制为独立步骤。公共脚本引用在独立变量池内执行，结束后回灌宿主；预览按这一作用域检查输入与同名覆盖。[引用执行器](../applications/autotest/services/autotest_step_engine.py) · [编辑器环境配置](../../frontend/src/pages/controller/scriptManagement/newScript/headerBar/envConfig/index.jsx)
8. 从每个下游入参反查来源。优先采用用户指定的路径或源文件中的显式赋值，再比较前驱响应中已观测的字段、接口定义声明的输出与入参的业务含义、名称或别名、类型及基数。预览区分“本次响应已命中”“接口定义已声明”“仅按入参推测”。最近一步可用于排列候选，同名、多义字段或仅有一次值相等时保留候选让用户选。只有下游请求时，先列出待提取的业务字段和所缺证据；收到响应后只重算受影响的建议。一个来源供多个步骤时复用提取，提取规则和业务断言可分别接受。
9. 单脚本发布时，把已接受的必需绑定按正式 case、生产及消费步骤的稳定 `step_code`、提取规则、目标字段和引用所在位置保存。编辑器回存时，后端根据正式标识和字段重新核对映射；改名后仍匹配的绑定沿用，删除、移动到不可达分支或改写相关规则时列出失效绑定，显式修订或解除后才运行。原生执行器当前会继续遍历失败步骤之后的根节点，缺值的占位符可能保留原文。对带上述绑定的发布，页面运行、MCP 与任务统一在执行引擎发送前检查：只采信本次运行、场景、轮次及有效迭代作用域里，指定生产步骤成功完成的提取结果，或绑定指定 value_key 的实际生成记录。缺输出、产出步骤失败或类型不合时，消费者记为 blocked，附 binding_key 和生产步骤证据，跳过该次发送，独立步骤继续执行。与变量池同名的旧值、样例值也不能满足这项检查。原手写脚本沿用既有执行流程。[步骤树回存](../applications/autotest/views/autotest_step_view.py) · [编辑器保存](../../frontend/src/pages/controller/scriptManagement/newScript/headerBar/index.jsx) · [根步骤执行](../applications/autotest/services/autotest_step_engine.py) · [占位符解析](../applications/autotest/services/autotest_runtime/placeholders/resolver.py)

## 5. 发布、执行与故障恢复

**发布事务。** 在同一数据库事务内复核权限、修订、review 摘要及绑定，创建全组 case/step 并将正式标识、publication、chain/node/binding、待补矩阵与确认回执一同提交。发布在用例 CRUD 增加只新建的写入口，业务唯一键为 `(case_project,case_name,case_type,owner_user)`。启用或软删的同键记录均返回带 `script_key` 的 `NAME_CONFLICT`，由用户改名。并发插入以该键的数据库唯一约束兜底，一份失败即整组回滚。原生 `create_case` 命中软删记录会恢复原 ID 和 code，整树更新会清理遗漏的旧步骤，两条路径均不适合发布副本。[用例模型](../applications/autotest/models/autotest_case_model.py) · [现有创建逻辑](../applications/autotest/services/autotest_case_crud.py)

**场景数据。** 保存前检查场景列一致性、case/step 挂载规则及复制数据源的权限。独立矩阵写入以 `(publication_id,step_key,matrix_digest)` 幂等补齐并核对实际内容，全部一致才置 `ready`。中途失败返回 `data_pending`、正式 case_id 与缺项，重放 save 只补缺项。按正式 case_id 反查发布状态，在后端共用就绪检查覆盖页面手工执行、Agent 单脚本或链执行、任务启用及立即运行、Beat 触发和 worker 首次发送前。任务须核齐所有成员，任一关联发布待补则整次执行阻断并列缺项。无发布关联的历史脚本沿用原就绪规则。页面据此展示状态。

**执行串联。** 平台动作、Agent 的 `run_script` 与已启用的链任务复用同一串联服务，领取与回执遵循 §3.8、§3.9 和 §5.1。

1. 核验链中所有资源的当前权限，将 case_version、宿主及引用资产的定义、数据源摘要与发布时比对。漂移返回 `CHAIN_STALE` 和变化项。运行快照冻结宿主树、引用树及其初始变量、场景矩阵、执行参数，记录 `snapshot_ref/digest`。现有 `preloaded_tree` 只覆盖宿主，引用执行器进入壳时仍重读用例和树。链适配器须从同一快照加载引用定义、初始池及所有矩阵，含引用壳数据源。依 §3.8 复核实际目标环境与预览一致并记录，目标漂移在发送前阻断。验收时在入队后修改公共接口及矩阵，验证本次请求仍与确认的快照一致。[引用加载](../applications/autotest/services/autotest_step_engine.py)
2. 为 `run_id + scene_key + round_no` 建独立上下文，固定按 ordinal 顺序运行；各场景隔离。运行所有必需上游已成功且输出可用的节点，复用单 case 服务的 `initial_variables`、`steps_execute_config` 和原生报告。生产者只导出声明的本轮产出。提取项核对 step_code 和明细，生成项核对 value_key、运行上下文、发生位置与求值记录，用 chain_node.outputs_json 的 output_key 标识并在 chain_binding 引用。历史同名值、裸变量池或离线样例不能替代产出记录。
3. 只有本次成功生产且类型匹配的输出才注入消费者。上游断言失败记 `failed`，缺输出、类型不合或上游失败导致的依赖节点记 `blocked`，后续无依赖节点可继续。节点状态为 pending/running/passed/failed/blocked/unknown。整链优先归并结果不明为 `unknown`；所有节点均阻断为 `blocked`，全部通过为 `passed`，部分通过为 `partial`，其余含已知失败为 `failed`。通过以本次执行及原生报告的业务结果为据。
4. 领取节点用唯一键和条件状态更新。Worker 崩溃时先按已登记的关联信息对账；请求可能已发出且无法确认结果时标 unknown，交给用户决定是否新开运行，防止重复下单。跨事务的派发在提交后执行，使用持久待派发记录与定期补扫处理“数据库已提交、队列未收到”的窗口。报告回写记录具体到 node、case、scene、round、report_code 和源明细。

### 5.1 原生任务、调度与运行回执

**M1 运行已保存脚本。** 原生 `POST /yk/autotest/step/execute_or_debugging` 通过 `case_id` 且省略 `steps` 执行保存态。未选数据集时同步生成报告，选择数据集时由 Celery 执行。只选一条数据集时原生返回 `celery_task_id`，`batch_code` 为空，多条才分配批次。新工具 `run_script` 先将用户、已解析的目标、定义摘要、环境预设、数据集和输入引用与本次 `run_id` 一起登记，再经 outbox 派发。执行适配器调用对应单用例或数据集执行服务，沿用原报告事务。普通用例即使从未由 MCP 发布也可按正式 ID 运行。见[步骤执行入口](../applications/autotest/views/autotest_step_view.py)和[参数化执行任务](../celery_scheduler/tasks/task_execute_assign_case.py)。

**M1 创建平台任务。** `create_execution_task` 走原生任务 CRUD，显式填充 `task_project`、`task_name`、非空且无重复的有序 `task_case_ids`、`task_type=多个用例执行`、`task_execute_mode` 及 `dataset_enabled`。单脚本任务也归入该业务类型。将环境配置映射为 `cases_execute_config={env_mode,env_id?,"<case_id>":{execute_count,involve_env_ids,steps_execute_config}}`，其中执行次数为 1–9999，步骤环境使用正式 ID；开启原生任务的数据源会运行各用例的全部场景，若用户只选部分场景须提示此能力差异。持久任务只存可展示的初始输入及受控秘密引用。原生同应用活跃同名返回冲突，遇软删同名且调用者有写权时，预览列出恢复既有 ID 的结果，用户可以改名新建。如预览后出现同名软删行，提交返回配置变化并要求重取预览。提交任务和登记请求回执同事务完成，创建时显式写 `task_enabled=false`，返回原生 `task_id/task_code` 供任务管理页查询。见[任务入参](../applications/autotest/schemas/autotest_task_schema.py)、[任务 CRUD](../applications/autotest/services/autotest_task_crud.py)和[批量执行实现](../applications/autotest/services/autotest_step_crud.py)。

**M1 配置时间与启停。** 按 `normalize_schedule` 生成原生表达式。`执行1次` 须同时写已展开的 `trigger_dates`（精确到秒）及供编辑器回显的 `trigger_month/trigger_times`；`执行N次` 支持 `daily/weekly/monthly`，周需 `trigger_weeks`（1–7），月需 `trigger_month`（1–31），两种时效均最多三个 `HH:MM:SS`。用 `POST /yk/autotest/task/get_schedule_preview` 回显未来至多十次。以服务端时钟将“明天”等相对表述落实到指定时区，回显 IANA 时区及绝对时间；现有计算依赖进程本地时间，部署须验证 API、Beat、worker 与 Celery 配置一致。跨时区循环含夏令时且无法保持触发时刻、每五分钟等原生无法表达的要求，返回可定位的问题。用户要求定时运行时，创建成功后按其意图用 `set_task_schedule` 调用启停服务并回报实际状态；启用失败时保留原任务、回报停用状态并允许只重试启用动作。原生 `/task/run` 是立即投递，`/task/start` 和 `/task/stop` 控制未来调度，已运行的实例继续按各自回执查结果。见[任务路由](../applications/autotest/views/autotest_task_view.py)、[调度规则](../applications/autotest/services/autotest_task_schedule.py)和[Celery 时区配置](../configure/celery_config.py)。

**每次触发的身份和结果。** 提交以及实际执行前按委托主体核验动作权限，批量核齐所有用例、引用资产、数据集及步骤环境绑定的存在性与对应资源族范围。手工运行以本次请求人为主体，复核其立即运行权限，调度停用的任务仍可手工执行。定时运行绑定启用者、client_id 及可撤销的持久调度授权引用。MCP 首次启用旧任务时也登记该关联。Beat 投递及 worker 首次发送前检查任务仍启用、该委托仍有效、用户仍有权限。排队后被停用的定时触发记 blocked，已开始的运行保留回执。短期访问令牌到期与用户撤销持久委托分开处理，队列仅携带运行标识。撤权、资源失效或定义与已确认摘要发生不兼容变化时，记录具体原因并在发出请求前终止。现有 worker 的执行人埋点供归因，需增加上述校验。手工请求沿用 `request_record` 幂等键。持久调度以 `(task_id, scheduled_for_utc)` 唯一登记本次 `run_id` 和 outbox 事件，Beat 重扫或消息重投均取同一回执，继续遵循原生到期判定与执行中互斥。见[数据范围校验](../applications/autotest/services/autotest_scope_guard.py)和[现有调度派发](../celery_scheduler/tasks/task_autotest_case.py)。

共享 `run` 记录覆盖单脚本、原生任务与链。让 worker 的每次执行尝试携带该 ID，在报告写入事务内登记 `run_id → case_id/scene/round/attempt/report_code`，有批次或异步记录时补记 `batch_code/record_id`。原生任务立即触发接口目前只返 `task_id`，接入时必须将预分配的运行关联键贯穿派发与报告事务。`inspect_script_report` 以 `run_id` 返回精确归属的进度、逐份报告及业务结果；断言失败仍生成报告，后台作业退出成功仅表示执行流程完成。若 worker 中断，先对账已提交的报告；已可能发送请求且无结果证据时标记 `unknown`，由用户决定是否启动新运行。

**M4 定时执行串联。** 原生串行批量任务控制用例次序，每个用例都从各自初始变量开始。M4 增加链任务业务类型、原生任务与固定 `chain_id/publication_id` 的关联、任务列表和编辑页回显，以及手动运行和 Beat 对该类型的派发。两条触发路径复用第 5 节串联服务的快照、跨节点绑定、失败传播与上述 `run_id`。M1 在能力目录中仅开放独立用例任务；带跨脚本数据依赖的定时请求在 M4 启用后才可提交。任务执行历史按原生 `task_id/task_code` 定位触发，再按 `run_id` 下钻链节点和报告。

## 6. 外部脚本导入实现

### 6.1 从聊天上传到取得草稿

1. Agent 按 §3.10 调用 `prepare_script_upload(action=open)`。支持附件交接的宿主用上传票据传字节，其他宿主展示平台登录上传页。用户在同一会话提交一个主文件，并按需附上具名 CSV。服务端核对所有者、项目、票据时效、声明与实际字节数、摘要、格式和编码。仅将校验通过的文件置为 ready。
2. Agent 用 `prepare_script_upload(action=get)` 取回当前会话的主文件 ID 与附件清单，随后调用 `start_script_import` 和 `get_script_import`。解析器只消费清单内的不可变文件。依赖逻辑名重复或缺失时列出引用位置，禁止用上传者的本地路径、服务端路径或 URL 自动补件。现有 Excel 入口收取模板并新增或更新公共脚本，本功能单独生成用户草稿。[现有 Excel 导入](../applications/autotest/views/autotest_case_view.py)
3. Python 使用 AST，XML 禁止 DTD、外部实体及外部资源解析。解析进程限制输入字节、节点数、嵌套深度和处理时间，CSV 另限行列数。导入不执行或调试源文件、不运行 JMeter 插件，也不把未识别代码复制为原生可执行步骤。源码、报文和 CSV 值仅作数据。预览和诊断屏蔽凭证，发现硬编码凭证时生成待绑定的运行输入或平台配置引用。[Python AST 解析限制](https://docs.python.org/3.13/library/ast.html#ast.parse)

### 6.2 M5 转换矩阵

| 来源 | 可生成的原生内容 | 变化与阻塞条件 |
|---|---|---|
| Python 入口与变量 | 顶层顺序脚本生成一份候选。可独立识别的测试函数分别生成候选。按实际调用顺序、作用域和赋值解析 `requests` 导入别名、字面量、返回对象和固定 JSON 键或下标。 | 混合多个可能入口时请用户选择。名称被重绑定、动态 helper、fixture、参数化装饰器、异常处理或控制流无法静态还原时，标记其支配或供值的请求。未被调用的函数体不产生请求。 |
| Python HTTP 与断言 | 静态可解析的 HTTP 方法、URL、单值 Header/Query、对象 JSON、响应字段提取与可等价表达的断言，编译成步骤、绑定和规则。 | 平台 `request_body` 根类型是字典。顶层数组、标量、显式 JSON null、重复键、精确字节签名不可直接等价写入。核对重定向、Cookie 会话、超时、URL 插值、断言类型与失败后是否继续。无法保持的行为逐项标明。 [请求 schema](../applications/autotest/schemas/autotest_step_schema.py) [平台载荷与头编码](../applications/autotest/services/autotest_runtime/protocol_http.py) [HTTPX 与 Requests 的区别](https://www.python-httpx.org/compatibility/) |
| JMX 线程组、控制器、HTTP Sampler | 按 test element/hashTree 配对并顺序解析。禁用父节点时排除整个子树。按作用域计算 Defaults、Header Manager、处理器和断言，再附到实际受影响的采样器，包括写在采样器之后的同级作用域元素。确定的 JSON 提取和变量消费生成显式绑定。 | 单列线程数、线程启动间隔、定时、并发及共享状态。功能迁移需确认缩小范围。对随机/全匹配、提取默认值、JMESPath、JSR223、插件、子样本或无法映射的控制器，标注受影响的请求和后继。条件子树不可改成无条件发送。[JMeter 执行顺序和作用域](https://jmeter.apache.org/usermanual/test_plan.html#scoping_rules) |
| JMeter CSV Data Set Config | 单线程且迭代与行的关系已确定时，按原编码、分隔符、表头配置和引号规则读取。每个选定迭代对应一个场景，同一轮各步骤使用同一行。保留空串及 `001` 等字符串。 | 校验行宽、重复列名、缺文件、EOF/recycle、共享模式及迭代次数。发生跨线程抢行、短行继承旧值或循环读回时，只在行为可复现时转换。否则列为配置待补或阻塞，预览显示受影响行与步骤。[JMeter CSV 配置](https://jmeter.apache.org/usermanual/component_reference.html#CSV_Data_Set_Config) |
| Python / JMeter 函数与变量赋值 | 日期格式化、Unix 时间戳、随机整数、随机字符串、UUID 按 §6.4 编译为编辑器可读的函数或原生变量引用。 | 分别检查输入参数、输出格式和使用位置。变量回写、跨线程共享、种子或动态参数见 §6.4 的转换条件。 |

**HTTP 状态判定。** 原生 HTTP 记录 `response_code`，当前提取断言管线只接收响应正文、头和 Cookie 等材料。M5 为 HTTP 增加可选断言来源 `response_status`，从运行响应读取整数，从离线样例读取 `response.status`。缺样例记未验证。同步补齐模型字段说明、schema、前端断言来源和加载保存、执行器及能力目录。编译器把状态规则写入对应采样器生成的步骤。JMeter 普通 HTTP Sampler 即使没有显式断言，也应为其生成默认成功范围 200–399 的判定，再按原作用域合并显式断言。`Ignore Status` 可重置此前结果，处理不了其顺序或子样本时阻塞。Python 的显式状态断言和 `raise_for_status()` 分别按来源语义映射。普通 `requests.get()` 不自动附加 JMeter 的状态规则。能力交付前，受影响的采样器留在草稿并标为 blocking。[平台 HTTP 执行器](../applications/autotest/services/autotest_step_engine.py) [断言管线](../applications/autotest/services/autotest_runtime/exchange/assert_pipeline.py) [JMeter HTTP 成功范围](https://jmeter.apache.org/api/org/apache/jmeter/protocol/http/sampler/HTTPSamplerBase.html) [JMeter 状态与断言](https://jmeter.apache.org/usermanual/component_reference.html#Response_Assertion)

### 6.3 转换清单、补件与验收

- 状态断言约定 `source=response_status,expr="$"`，表示整个整数状态值，兼容原生断言要求 expr 非空的校验。M5 编译 JMeter 默认规则时生成两条同一步断言（大于等于 200、小于 400），在原生报告中保留各自稳定键。状态缺失必须保留未验证或错误证据。已有四类 JSON 和 Header 来源继续分别映射为原生注册键 `response json/request json/response headers/request headers`。[原生来源注册](../applications/autotest/services/autotest_runtime/exchange/extractors.py)
- 分支和循环仅在 §2.2 对应能力已发布且源语义一致时转换。例如固定正整数次数的 JMeter Loop Controller 可映射到次数循环，须保留父级作用域。动态函数决定次数或分支条件时提供源位置与受影响子树。Python 的 `assert x == 1` 还需核对比较类型，原生“等于”可归一化数值字符串，无法保证 `"1"` 和 `1` 的 Python 判定时报告差异。[原生比较器](../applications/autotest/services/autotest_runtime/exchange/assert_compare.py)
- 两个适配器使用同一份 ScriptSpec、bindings、样例和转换清单。每项关联文件摘要、源行或 JMX 同级序号路径、目标稳定键及诊断。记录解析器与能力目录版本。无法转换的要求沿数据和控制依赖传播。用户可在预览中修正、补件或明确排除受影响部分后再发布。
- `import_job` 与派发记录同事务落库。worker 领取后，创建结果草稿与登记结果修订同事务提交，重投返回同一草稿。缺 CSV 等问题允许重新上传附件并以新请求键提交完整清单。补件默认产出单独草稿并保留原草稿和手工修改。用户选择合入时按 §3.6 传入目标及期望修订，已有同源步骤须逐项去重、展示合并差异。版本冲突时保留独立结果。
- 用固定 Python 和 JMX 样本覆盖“取订单号 → 携带订单号查询 → 检查结果”。导入阶段验证目标服务收到零请求。发布后对受控 HTTP 服务运行，独立核对**实际收到**的请求次数、顺序、Header、Query、正文类型、变量值及报告断言。覆盖 200 加错误正文、500 加匹配正文、重定向、禁用子树、作用域断言、多行 CSV、缺件后补传和 worker 重投。即使两种导入生成相同草稿，仍须分别符合预先列出的请求与成败预期。

### 6.4 自然语言、Python 与 JMeter 共用平台函数

**用户在编辑器中看到的结果。** “下单时填今天的日期，生成一个允许前导零的六位订单码，下单和查询都用它。” 日期字段显示原生表达式 `${generate_datetime(fmt='%Y-%m-%d')}`。订单码在下单前生成一次，变量初值显示 `${generate_random_string(length=6, alphabet='0123456789')}`，两个请求都显示 `${order_code}`。用户若说“每发一次请求都换一个码”，两个请求各自持有函数调用。“六位整数”对应 `generate_random_int(min_=100000, max_=999999)`。已有接口把订单码声明为字符串时直接保留前导零；只有格式或复用意图影响报文且上下文仍有歧义时才提问。

**当前实现。** 后端已有 JMX 上传预览和按线程组生成原生脚本的转换器。提交 `0d4a471b` 已支持在 RAW 正文、Header、Query、URL 编码表单和部分初始变量中识别常用的 `__time`、`__Random`、`__RandomString`、`__UUID`。带名回写、动态参数、URL 主机或路径等位置仍有各自限制。基础预览以 `scripts/issues/summary` 返回，M5 在同一解析服务上构造 MCP 草稿和逐项清单，保留页面上传接口的路径、表单和响应。下表是目标规则，实际开放以已发布的服务及 worker 均支持的规则为准。[JMX 上传预览](../applications/autotest/views/autotest_jmeter_import_view.py) · [JMX 请求转换](../applications/autotest/services/autotest_jmeter_http.py) · [初始变量与作用域](../applications/autotest/services/autotest_jmeter_import.py) · [JMeter 函数转换器](../applications/autotest/services/autotest_jmeter_functions.py)

#### 6.4.1 首批可等价转换的写法

下表以 Python 3.13 和 JMeter 5.6.3 为来源基线。日期示例假定来源与执行进程使用相同的本地时区。Python 表达式须通过导入及名称绑定解析，例如 `from random import randint as draw` 后的 `draw(1,9)` 可以识别，遇覆盖该名称的赋值后重新判断。JMeter 先解析函数边界、空参数、转义及可选变量名，再翻译参数。表内平台函数省略外层 `${…}`。[JMeter 函数手册](https://jmeter.apache.org/usermanual/functions.html) · [Python 日期格式](https://docs.python.org/3.13/library/datetime.html#strftime-and-strptime-format-codes) · [Python 随机数](https://docs.python.org/3.13/library/random.html)

| 用途 | Python 来源示例 | JMeter 来源示例 | 平台调用与等价条件 |
|---|---|---|---|
| 今天的日期、日期偏移 | `datetime.now().strftime('%Y-%m-%d')`、`date.today().isoformat()` | `${__time(yyyy-MM-dd,)}` | JMeter 导入使用 `generate_datetime(fmt=22)`，Python 导入保留 `generate_datetime(fmt='%Y-%m-%d')`。对 `(date.today()+timedelta(days=1)).isoformat()` 可加 `day=1`。JMeter 的 `MM` 与 `mm` 分别对应月与分；周历年 `YYYY`、自定义别名、时区或区域依赖项须取得等价定义。`__timeShift` 的基准日期、时长和时区逐项校验，首批不做通用替换。 |
| 小数秒 | `datetime.now().strftime('%H:%M:%S.%f')` | `${__time(HH:mm:ss.SSS,)}` | Python 用 `generate_datetime(fmt='%H:%M:%S.%f', is_microsecond=True)` 保留六位微秒。JMeter 用 `generate_datetime_milliseconds(fmt='%H:%M:%S.%f')` 输出三位毫秒。 |
| Unix 时间戳 | `time.time_ns() // 1_000_000` | `${__time()}`、`${__time(/1000,)}` | 前两种毫秒写法用 `generate_epoch_milliseconds()`；JMeter 除以 1000 的写法用 `generate_epoch_milliseconds(divisor=1000)` 取整秒。校验正整数除数及源类型范围。旧 `generate_timestamp()` 的单位及纪元计算不同。 |
| 闭区间随机整数 | `random.randint(1,9)`、`random.randrange(1,10)` | `${__Random(1,9,)}` | `generate_random_int(min_=1, max_=9)`。对步长为 1 的非空整数 `randrange`，先将排他上界减 1。校验 JMeter 版本支持的整数边界；Python 数值与 JMeter 十进制文本在消费者处分别按原类型渲染。 |
| 指定小数位的随机数 | `round(random.uniform(1,9), 2)` | 首批无对应内置写法 | `generate_random_float(min_=1, max_=9, num_=2)`。保留数值类型。裸 `uniform` 或 `random.random()` 不含四舍五入；要求字符串固定显示两位时还需格式化规则。 |
| 定长随机字符串 | `''.join(random.choices('0123456789', k=6))` | `${__RandomString(6,0123456789,)}` | JMeter 显式给出全部十个数字且各出现一次时，使用 `generate_random_string(length=6)`。其他字符集保留 `alphabet` 参数，有放回抽取并保留重复字符的权重。首批跨语言按可往返的 ASCII 字符及 0–4096 长度验收。JMeter 省略或留空字符集有自己的默认语义，不能补成平台默认数字。 |
| UUID | `str(uuid.uuid4())` | `${__UUID}`、`${__UUID()}` | `generate_uuid()` 生成带连字符的小写 UUID v4 文本。`uuid.uuid4().hex` 要求 32 个无连字符字符，需有对应的格式规则后启用。 |

`generate_datetime`、`generate_random_int` 和 `generate_uuid` 已有原生实现。毫秒格式、Unix 毫秒与可指定字符集的辅助方法已随 `0d4a471b` 加入本地分支。该提交的导入与函数测试共 16 项，通过预览和原生渲染器验证了已支持的子集。Python 静态转换、MCP 编排和各运行入口的端到端验证列入后续里程碑。能力目录以显式映射及部署版本发布，列明签名、参数范围、输出类型和适用位置。原生函数选择器按反射列出的方法还需经过这层校验。编译器只生成函数名和已编码的字面量关键字参数，并用原生解析器验证可往返。外部文本中长得像原生调用的内容也须保留其来源语言的字面语义。[平台函数实现](../common/generate_utils.py) · [原生函数解析](../applications/autotest/services/autotest_runtime/placeholders/functions.py) · [JMeter 时间函数实现](https://github.com/apache/jmeter/blob/rel/v5.6.3/src/functions/src/main/java/org/apache/jmeter/functions/TimeFunction.java)

JMeter 的 `YMD/HMS/YMDHMS` 等别名可由运行属性覆盖。导入时按源运行配置解析别名；用户直接给出 `yyyyMMdd` 时可以直接编译。Python 还需区分同名标准库函数、本地 helper 和显式设置种子的随机源。后续可支持只有一条 return、调用目标和字面量实参均能静态解析的包装函数，按每个实际调用点展开，保留源行和参数。通用脚本解释器及任意函数反射不参与该流程。[JMeter 时间格式和属性](https://jmeter.apache.org/usermanual/functions.html#__time) · [Python 随机源](https://docs.python.org/3.13/library/random.html#random.seed)

#### 6.4.2 用同一次生成的结果串起多个请求

`GeneratedValue` 含 `value_key,function,kwargs,result_type,evaluation,targets[],variable_name?`。`evaluation.when` 取 `case_start`（该脚本上下文初始化）、`step_enter`（每次进入指定步骤）或 `field_read`（字段中该次调用）。后两者包含 `step_key`。`field_read` 另以 `part,path,slot?` 唯一指定当前字段的生成位置，后续命名引用只读这次已生成的结果。`result_type` 是源表达式提供给消费者的类型。

`targets` 按 `step_key,part,path` 定位，支持的字段由能力目录声明；在同一文本字段多处插值时另给零基 `slot`，以草稿模板从左到右的插值位置计数。`value_key` 标识一次源定义，`variable_name` 标识需要复用的原生变量。消费位置、原语句或控制路径调整时重算依赖。

整字段赋值由 target 直接定位。混合文本另外保存 `request.templates[]`，每项为 `{part,path,segments}`。segments 由 `{literal}`、`{value_key}`（生成值）或 `{variable_name}`（已有变量）按原顺序组成，包含原字段所有文本。有模板时以它渲染该字段，只有插值段计入 slot，文字中的美元符号和括号保持原样。body 的 path 为 JSON Pointer，RAW 整段为 `""`，header/query 为键名，form 的 `/0/value` 表示第一项的值。下面的声明在下单前生成订单码，供两个完整字符串字段复用。

```json
{
  "value_key": "new_order_code",
  "function": "generate_random_string",
  "kwargs": {"length": 6, "alphabet": "0123456789"},
  "result_type": "string",
  "evaluation": {"when": "step_enter", "step_key": "create_order"},
  "variable_name": "order_code",
  "targets": [
    {"step_key": "create_order", "part": "body", "path": "/clientOrderCode"},
    {"step_key": "query_order", "part": "query", "path": "clientOrderCode"}
  ]
}
```

| 源脚本实际行为 | 编译及发布条件 |
|---|---|
| Python 先赋值给 `code`，下单和查询都读 `code` | 在原赋值对应的控制位置生成一次。脚本初始化可用 `session_variables`，本步局部可用 `defined_variables`。跨步骤的中途赋值由拟新增的步骤进入处理在原分支/循环内写入会话。只有赋值提前不影响调用次数、可见性和时间含义时才合并到现有步骤。步骤移入循环后，每轮生成、当轮复用。 |
| 源码中有两处独立调用，或同一个 `now` 对象被格式化两次 | 独立调用有两个出现位置，各按源语义求值。共用同一个时间对象要先捕获一次再派生两种格式，跨午夜也要来自同一时刻；缺少派生能力则只标记相关消费者。 |
| JMeter `${__Random(1,9,n)}` 在请求中返回十进制文本，下一个请求读 `${n}` | 回写参数表示把**本次返回值**写到线程变量。仅在可保持原字段求值顺序、变量覆盖顺序与可见范围时，将一次生成结果供当前字段及后续变量共同读取。当前转换器将此形态列为待补，M5 将它作为单独验收项。同字段多次回写且先后关系无法表达时保留诊断。 |
| JMeter 测试计划的 User Defined Variables 在启动时生成，或源计划含多线程、多轮 | UDV 的启动值可在多个线程间相同；平台脚本/数据场景可能分别初始化。只在单一上下文或共享值可保留时映射。采样器字段、User Parameters 的“每轮更新一次”和按迭代缓存的兼容设置分别判断。在单线程样例里相等不足以证明多线程等价。[UDV 作用域](https://jmeter.apache.org/usermanual/component_reference.html#User_Defined_Variables) · [User Parameters](https://jmeter.apache.org/usermanual/component_reference.html#User_Parameters) · [JMeter 属性求值](https://github.com/apache/jmeter/blob/rel/v5.6.3/src/core/src/main/java/org/apache/jmeter/testelement/property/FunctionProperty.java) |

现有整树执行会先收集部分步骤的 `session_variables` 作初始值，执行到用户变量步骤时还会再次解析。编辑器保存时也会过滤根级用户变量节点。M2 将按步赋值登记在发布映射，关联生产步骤的正式标识，跳过判断完成后、渲染请求前只求值一次，另存当轮原类型结果与变量引用。此类赋值不进入初始变量收集，编辑器按同一映射读写。各入口接通前，该组合保留在草稿并列明差异。[初始变量收集](../applications/autotest/services/autotest_step_crud.py) · [编辑器保存](../../frontend/src/pages/controller/scriptManagement/newScript/headerBar/index.jsx)

生成值与已有输入、响应提取、数据集列争用同一字段或变量名时，沿用 §2.1 和 §3.2.1 的来源选择；不得把上游返回的真实订单 ID 改成随机 ID。后续断言若引用生成值，应读取当轮同一个变量。跨脚本复用按 §5 及 `Binding.from={script_key,value_key}` 的显式输入输出传递，单独运行时给出所需输入。每场景、并发运行及任务轮次分别维护当次变量，报告记录脱敏后的已发送值或其证据引用。[运行时变量池](../applications/autotest/services/autotest_step_engine.py) · [RAW 文本渲染](../applications/autotest/services/autotest_runtime/raw_text.py)

#### 6.4.3 转换判定与验收

- **映射判定。** 来源函数、参数、输出、求值位置和目标字段均可等价表达才记 `mapped`。缺少运行时区、JMeter 日期别名属性或配置时记 `config_needed`；明确接受“忽略固定种子”等行为变化才记 `changed` 并保留差异。无法等价的动态参数、嵌套表达式、Python 自定义 helper、有状态的 `random.Random(seed)`、JMeter Random Variable 配置及脚本插件先按 `unsupported` 定位到受影响步骤。用户可选择平台替代函数或提供输入。后续增加编码、散列、计数器等函数时，编码和散列须保留字符集、字节输入及输出格式，计数器须保留初值、步长及线程间共享规则，再登记相应对照样例。
- **字段与类型。** Header、Query、表单和 RAW 按实际序列化方式保留字符与前导零；Python JSON 整数用 §2.2 的按类型写入，RAW JSON 中带引号和不带引号的数字分别验证。URL 路径、控制条件、提取/断言参数仅在对应入口验证等价后开放。测试转义逗号、引号、右花括号、字面 `${…}` 以及两个数字用连字符拼接，防止被当作函数、算术或 URL 编码后改变报文。
- **求值与离线验证。** 上传和编排阶段将函数以规则形式保存，查询和预览展示该规则。规则版本跟随草稿、发布定义和执行快照。离线演算使用固定时钟和按出现位置提供的测试值，写入验证摘要，可重复得到相同结果。真实执行在约定位置按实际时钟或随机源取值，调试回显、提取、断言和报告复用该次发送证据。用计数的测试生成器验证独立调用次数，随机结果允许碰巧相等。
- **固定用例。** 等价的 Python/JMX 样本分别验证午夜跨日、Unix 秒与毫秒、闭区间相等端点、前导零及 UUID 格式。另用 Python 用例验证闰日加一天、六位微秒和排他上界，用 JMX 用例验证三位毫秒和命名回写。给订单码生成器一次测试值 `"000042"`，检查下单的 JSON 字符串、查询的 Query 和断言期望均为这六个字符，调用计数为 1。跳过生产步骤或循环零次时计数为 0，下游显示缺值。反例另含未知函数、空字符集默认值、越界除数、UTC 对本地日期、固定种子及变量覆盖。核对源位置、受影响消费者与发布状态。[Python 时间戳](https://docs.python.org/3.13/library/time.html#time.time_ns) · [Python UUID 格式](https://docs.python.org/3.13/library/uuid.html#uuid.UUID.hex) · [JMeter 随机与日期函数](https://jmeter.apache.org/usermanual/functions.html)
- **入口验收。** 自然语言创建、Python 导入和 JMX 导入分别生成“指定日期格式 + 生成一次订单码 + 查询复用 + 响应断言”的原生脚本。发布后重开页面并重存。让受控 HTTP 服务记录实收 Header、Query、正文类型与值，依次核对接口管理调试、脚本单步调试、整脚本调试、整脚本执行（含 MCP）及手动/定时任务。单步调试下游时提供上游当次变量快照；缺失则提示所需变量。追加两个数据场景、两轮循环和独立并发运行，核对覆盖、提取、断言、报告与实际发送。历史调试响应可用来补规则，下次运行重新生成本次值。

## 7. 后端开发清单与接入点

统一 MCP 服务发布为 `/mcp`，受保护资源发现地址为 `/.well-known/oauth-protected-resource/mcp`，通过 HTTPS Streamable HTTP 使用官方 SDK，共享 DTO 与版本策略。对外先测试一个固定的协议兼容基线（如 2025-11-25），握手协商版本，按上线里程碑开放工具和能力。MCP 服务、FastAPI 与 Worker 的依赖和发布可以分开，SDK 版本与运行时兼容性在 M1 固定。业务实现建议放在 `applications/autotest` 下的独立 schema、model、service 和 view 中，Celery 任务加入现有 worker 注册。前端接入范围包含当前调试响应交接、复杂树读写、文件交接、发布进度、运行环境选择及链任务的列表和详情。

**授权与凭证。** 当前 FastAPI 中间件读取平台 `token` 请求头。远程 MCP 的授权服务需支持资源元数据发现及授权码流程，公共客户端用 PKCE。网关验证签发者、资源受众、有效期、授权范围与撤销状态，向后端换取绑定同一用户、仅面向后端的短期凭证。对每次调用取三者交集：客户端获准动作、该用户真实路由权限、对象在对应资源族的数据范围。建议分别授权 `scripts.read/scripts.write/scripts.execute/tasks.read/tasks.write/tasks.schedule/imports.read/imports.write/reports.read`。执行或启用操作同时复核底层用例的可执行范围；文件读取、任务详情和报告下钻不因已知 ID 而放宽。授权失败按 HTTP 挑战和状态返回；已授权工具的业务失败再使用 §2 错误包装。[现有中间件](../core/middlewares/auth_middleware.py) · [角色规则](../applications/base/services/permission_rule.py) · [MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

**Agent 接入验收。** 对外提供端点、授权范围及“查脚本 → 运行 → 查报告”的最小调用说明。至少用一个真实 Agent 客户端完成授权、初始化、`tools/list`、`tools/call` 和断线后按 ID 接手；额外用只读授权逐项验证。工具描述明确何时会写库或发真实请求。对仅消费文本结果的客户端提供与结构化结果一致的脱敏标识、问题及分页信息。适配层同时检查 HTTP 状态、后端响应体业务 `code`、`data.is_valid` 和断言结果，分别处理协议、校验与业务执行失败。[MCP 工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) · [后端响应](../core/responses/http_response.py)

**运行与数据边界。** 展开的脚本、上传内容和报告属于用户数据，嵌入其中的文字不能发起其他工具动作。运行计划解析实际目的地址，对绝对 URL 和重定向逐跳执行项目授权目标策略，环境密钥只在受控执行端解析。既有脚本中的代码、数据库、Redis、TCP 等步骤，查询可展示类型；真实执行前须展开引用并核实整树均在委托的执行能力内。为文件大小、解析时间、循环及请求总量、并发与结果分页设可配置上限，超限时在预览中返回具体原因。审计关联用户、客户端、动作、资源、request_id、run_id 和结果。脱敏覆盖工具响应、原生运行日志、报告展示和持久快照；访问原始文件需单独验权。配置来源为后端环境配置，示例只列键名。

### 7.1 拟新增的内部 HTTP 接口

以下路径统一以 `/yk/autotest/mcp` 为前缀，由平台或 MCP 门面调用。开发代理的 `/database` 仅用于前端。沿用 `DependPermission` 与 `DataScope` 并逐对象核验，不从客户端接收 owner。路由行为需同时满足项目中文 summary 和后端按路径末段英文动词分类的契约；使用已登记的资源标签。

| 方法与路径 | 建议 summary | 资源标签 / 用途 |
|---|---|---|
| POST `/context/query` | 查询脚本编排上下文 | `ResourceTag.CASE`；项目、环境、配置、标签、脚本树和数据源按各自路由权限及范围返回，task/chain/run 查询分派到相应资源接口 |
| POST `/draft/create`、POST `/draft/update` | 新增脚本草稿、更新脚本草稿 | `CASE`；新建或复制到空草稿、修订已有草稿 |
| POST `/draft/validate` | 查询草稿样例验证结果 | `CASE`；样例离线演算 |
| POST `/capture/create` | 新增脚本响应样例 | `CASE`；接口或脚本响应页在用户选择后交接当前请求与响应，返回 capture_id，并校验项目、来源资产及草稿操作权限。接收样例不会执行 HTTP 步骤 |
| POST `/publication/create` | 新增脚本编排发布 | `CASE`；发布同时核验原生 case 新建、step 整树写及所需 DATASET 写权限，复查源资产可读性。待补矩阵按写入时当前权限恢复 |
| POST `/report/query` | 查询脚本运行证据 | `REPORT`；下钻时检查明细权限 |
| POST `/file/ticket_create`、POST `/file/upload`、GET `/file/get` | 新增脚本上传票据、上传外部测试脚本、查询上传结果 | `CASE`；文件 ID 按归属解析 |
| POST `/import/parse`、GET `/import/get` | 导入外部测试脚本、查询外部脚本导入任务 | `CASE`；对应导入两个工具 |
| POST `/case/run_validate`、POST `/case/execute`、GET `/case/run_get` | 查询脚本执行预览、执行已保存脚本、查询脚本运行 | `STEP`；预览、按计划提交及按 run_id 恢复进度 |
| POST `/draft/step_validate`、POST `/draft/step_execute` | 查询草稿步骤试发预览、执行草稿单步试发 | `STEP`；run_script 的 draft_step 目标另验草稿归属、单步 HTTP 调试权限和环境授权，运行查询复用 `/case/run_get` |
| POST `/task/run_validate`、POST `/task/execute`、GET `/task/run_get`、POST `/chain/query`、GET `/chain/get` | 查询任务执行预览、执行任务或串联方案、查询任务运行、查询串联方案列表、查询串联方案 | `TASK`；case/chain/task 使用同一个 MCP 执行工具，按目标分派并复核底层执行权限 |
| POST `/task/validate`、POST `/task/create`、POST `/task/start`、POST `/task/stop` | 查询任务配置预览、新增执行任务、启动任务调度、停止任务调度 | `TASK`；原生任务搜索和详情复用已有 `/yk/autotest/task/search`、`/yk/autotest/task/get`，MCP 适配补上 config_hash |

执行接口注册后调用后端 `POST /yk/base/router/refresh`，逐条核对资源标签、路径动词、中文摘要、角色补绑及日志。MCP 按 selector 查运行报告时，同时核验目标报告及其明细的归属。前端复用现有脚本和任务菜单；若新增导航项，再按既有菜单服务同步角色可见性。[路由注册](../core/initializations/app_initialization.py) · [刷新入口](../applications/base/views/router_view.py)

### 7.2 复用、新增与兼容边界

| 功能 | 复用现有能力 | 本次新增 |
|---|---|---|
| 身份与资源目录 | [权限契约](../README.md)、[权限行为分类](../common/permission_action.py)、[自动化资源路由](../applications/autotest/views/__init__.py)、[数据范围](../applications/autotest/services/autotest_scope_guard.py) | MCP 身份对接、按动作与真实资源过滤的聚合目录、草稿/文件所有权 |
| 应用和环境 | [环境配置查询](../applications/autotest/views/autotest_env_config_view.py)、[步骤配置模型](../applications/autotest/schemas/autotest_step_schema.py)；已有 `GET /yk/autotest/config/config_names`、`POST /yk/autotest/config/query_assign_config_envs` | 草稿里的环境意图、绝对地址冲突反问、正式 step_id 对应的运行预设 |
| 步骤树与保存 | [整树校验与事务保存](../applications/autotest/views/autotest_step_view.py)、[用例 CRUD](../applications/autotest/services/autotest_case_crud.py)、[步骤 CRUD](../applications/autotest/services/autotest_step_crud.py)；原生输入为 `{case,steps}` | 草稿 DTO→原生树编译、用户确认、稳定键映射、跨用例的发布事务与去重 |
| 数据流与验证 | [变量流校验](../applications/autotest/services/autotest_runtime/validation/variable_flow.py)、[样例提取](../applications/autotest/services/autotest_runtime/exchange/extract_pipeline.py)、[断言管线](../applications/autotest/services/autotest_runtime/exchange/assert_pipeline.py)、[比较规则](../applications/autotest/services/autotest_runtime/exchange/assert_compare.py) | 匹配与提问、顺序及外部输入校验、样例演算、区分未验证和失败 |
| 串联、场景与报告 | [单 case 与批次执行](../applications/autotest/services/autotest_step_crud.py)、[执行引擎](../applications/autotest/services/autotest_step_engine.py)、[数据源保存](../applications/autotest/views/autotest_data_source_view.py)、[报告查询](../applications/autotest/views/autotest_report_view.py)、[明细树](../applications/autotest/views/autotest_detail_view.py) | 跨 case 运行与证据定位、变量隔离、编排预设与失败传播。现有 batch 串行把同一份初始变量传给每个 case；session_transfer 只控制同 case 同轮次的数据集之间继承 |
| 系统函数 | [原生辅助函数](../common/generate_utils.py)、[占位符引擎](../applications/autotest/services/autotest_runtime/placeholders/functions.py)、现有编辑器选择器 | M2 增加函数规则目录、草稿声明及按作用域求值，M5 扩展来源映射及差异清单。读取旧脚本时保留已有原生表达式 |
| Python/JMX 导入 | [JMX 上传预览](../applications/autotest/views/autotest_jmeter_import_view.py) 和 [转换服务](../applications/autotest/services/autotest_jmeter_import.py) 供页面和 MCP 共用，[Excel 导入](../applications/autotest/views/autotest_case_view.py) 继续服务原模板 | 基于 file_id 的收件、Python AST 适配、JMX 结果转草稿、函数来源与目标清单、任务登记及轮询 |

## 8. 实施顺序与验收

M1 可以用现有页面创建的脚本独立验收。M2 提供后续阶段共用的草稿与编译器。M5 的上传、解析和顺序 HTTP 转换可在 M2 后与 M3、M4 并行，导入含控制流或跨脚本绑定时再依赖相应能力。

| 里程碑 | 可交付能力 | 验收条件 |
|---|---|---|
| M1 查询、运行与原生任务 | MCP 身份接入、存量脚本列表与详情、执行预览与回执、报告、独立用例任务创建及启停 | Agent 从跨应用同名候选选中一份旧脚本，在指定环境跑一次。并发两次仅按各自 run_id 取回正确报告，单数据集无 batch_code 同样可查。创建禁用任务后在页面找到它，再启用每周一 09:00 的任务。在测试库用 Beat 和 Worker 验证一次到期只派发一次，停用后下个触发点无新运行 |
| M2 草稿与单脚本发布 | prepare、verify、save、从下游入参推断上游提取、响应交接与单步试发、增补断言、资产复制与引用、自然语言选择系统函数与生成值复用 | 按 §6.4 验证下单时的动态日期和一次生成的订单码。无 bindings 创建“下单 → 查支付”，复用一次响应补齐规则，按下表验收。新 Agent 恢复决定，换修订后旧审批失效，同一版并发只发布一次。页面重开、重存后断言和绑定与预览一致 |
| M3 复杂原生步骤 | 分支、循环、等待、路径和类型校验、前端编辑器往返 | 编排“若响应为待处理则循环查询三次，否则记录成功分支的查询结果”。用两组输入核对实际请求顺序与次数，覆盖 else、空集合、禁用节点、条件未命中和错误策略。回存后仍属原分支，未获支持的动态类型被定位到具体消费者 |
| M4 跨脚本串联与调度 | chain、节点绑定、按运行冻结、链任务适配与多场景报告 | 对 A→B、A→C、B→C 验证不同订单互不串值，缺输出只阻断依赖。手工运行与到期触发都走链服务。排队后修改公共资产，必须按预览快照执行或在发请求前报告漂移 |
| M5 Python / JMeter 导入 | 受限上传、AST/JMX/CSV 静态转换、状态码语义、源函数转换及回写、部分导入与补件 | 对同一意图的原生、Python 和 JMeter 三份脚本按 §6.4 对照实收报文与求值次数。用普通 Agent 上传一份普通 Python 文件和一份 JMX，在平台打开转换结果。按 §6 的预期请求、响应和断言独立比对；验证 500 配正确正文仍能区分两类源语义。缺 CSV、未支持的动态调用可定位，补件与 Worker 重投均不重复产生步骤 |

### 智能串联验收

| 场景 | 从用户视角检查 |
|---|---|
| 初次只提供三份接口请求 | B 的 Query 与 C 的 Body 都需要 A 的订单号。无响应结构时提示给出 A 的返回；补一份响应后在草稿生成一条提取、两个目标。若 A 同时有 buyer.id 和 order.id 且 B 只叫 id，应展示两条路径。选择后重新打开草稿仍采用原选择。 |
| 已经发送过一次 | 分别从成功报告明细、调试页捕获、聊天粘贴得到相同的提取与断言。选择补规则和离线验证时，受控 HTTP 端点计数维持不变。用户明确要求草稿试发一次时，仅 A 计数加一，重复提交回执相同，B 和 C 未发送。跨用户 capture 或明细无法读取。 |
| 修改期望与重试 | 用户选业务状态作等值断言，动态订单号只被提取；再单独补“订单号不为空”。重复挂接同一响应不重复生成规则。错误状态用诊断样例验证，在指定步骤和断言上得到 failed。 |
| 下一次运行换了订单号或丢了字段 | 第一次 A 返回 O-21，第二次返回 O-42，实际收到的 B/C 请求各带当轮值。第三次 A 缺订单号，两项依赖请求均为零并报告上游缺字段。用页面手工、MCP 和任务入口分别验证；独立的无依赖步骤按原调度规则继续。 |
| 返回数值 ID | A 返回 `{"data":{"orderId":42}}`，B 的 JSON 正文要求整数。离线预览和真实请求体均为 `{"orderId":42}`。把样例值换成字符串 `"42"` 后提示类型差异；已发布脚本运行时收到错误类型，应在 B 发送前阻断。 |

发布前用仅有 CASE 写权限的角色验证整树及数据源写入均受各自权限约束。另测跨用户或跨项目读取文件、草稿、引用和报告，执行前撤权，软删同名资源，提交后客户端超时，第二份 case 写入失败整组回滚，数据源只重试待办，以及疑似已发送请求后 worker 中断。回归现有单脚本保存与运行、任务列表和调度、批次报告及 Excel 导入。各里程碑逐项开启能力并保留开关，回退时停止受理新操作，已提交的运行、导入和回执可对账。新增表在独立测试库核对当前迁移基线、演练升级和回滚，再决定上线。
