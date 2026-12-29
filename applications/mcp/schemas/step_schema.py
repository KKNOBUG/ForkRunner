"""草稿脚本、嵌套步骤与生成值的参数校验。"""

import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel, ConfigDict, Field, JsonValue, PositiveInt, StringConstraints, TypeAdapter, ValidationInfo,
    ValidatorFunctionWrapHandler, field_validator, model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from applications.mcp.errors import FieldProblem
from applications.mcp.services.request_body import detect_request_body
from enums import AutoTestTcpConnectType, AutoTestTcpDatagramLength, AutoTestTcpEndSymbol, AutoTestTcpRadix


Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
EnvironmentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Source = Literal["request_json", "response_json", "request_headers", "response_headers", "response_status"]
ValueType = Literal["string", "integer", "number", "boolean", "object", "array", "null"]
MATCH_DESCRIPTION = "one 直接取路径指向的值，index 按 index 指定的位置取值。"
_PYTHON_HINTS = {
    "候选语法无效": ("PYTHON_SYNTAX", "Python表达式语法无效，请检查括号、引号和逗号"),
    "候选必须是非空字典": ("PYTHON_DICT_REQUIRED", "请提供返回非空字典的Python表达式"),
    "候选必须使用唯一的固定输出名": ("PYTHON_OUTPUT_NAME", "字典输出名须为固定且不重复的合法变量名"),
    "候选含敏感字段或模板": ("PYTHON_UNSAFE_INPUT", "请移除敏感字段和模板，使用session_variables.get读取变量"),
    "未知输入": ("PYTHON_UNKNOWN_NAME", "请使用session_variables.get读取已声明的变量"),
    "不支持该函数": ("PYTHON_UNSUPPORTED_CALL", "请使用支持的字符串、类型转换或JSON处理函数"),
}
INDEX_DESCRIPTION = "match=index 时填写从 0 开始的下标。"
SOURCE_EXPR_DESCRIPTION = "JSON 正文或头部使用确定的 JSONPath，如 $.data.id，响应状态码使用 $。"
TARGET_PART_DESCRIPTION = "选择写入位置，即 JSON 正文、请求头或查询参数。"
TARGET_PATH_DESCRIPTION = "正文使用指向已有字段的 JSON Pointer，如 /items/0/id。请求头或查询参数直接填已有键名。"


class DTO(BaseModel):
    """拒绝未知字段并保留业务JSON的值类型。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Env(DTO):
    env_id: PositiveInt = Field(description="应用的环境绑定ID，取自 environments 查询结果。")
    config_type: Literal["APP", "DB"] = Field("APP", description="数据库步骤使用 DB，HTTP 和 TCP 使用 APP。")
    config_mode: Name = Field(description="该环境下配置的逻辑标识，取自 configs 返回的 config_mode，区别于显示名称。")


class Http(DTO):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] = Field(
        description="请求使用的 HTTP 方法，与目标接口一致。",
    )
    url: str = Field(min_length=1, max_length=2048, description="请求地址。已有完整 URL 时保留协议、主机、端口和路径，用于匹配环境。")
    headers: dict[str, JsonValue] = Field(default_factory=dict, description="按请求头名称填写业务值，可引用已定义变量。")
    query: dict[str, JsonValue] = Field(default_factory=dict, description="URL 查询参数的名称和值，不含问号。")
    body_kind: Literal["json", "xml", "text", "raw", "none", "form_urlencoded"] = Field(
        "none",
        description="正文编码方式。对象按 JSON 处理，文本按内容识别，表单需显式选 form_urlencoded。",
    )
    body: JsonValue = Field(None, description="JSON 传对象，XML 和普通文本传字符串，表单传按序排列的 key、value 对象数组，无正文时省略。")

    @model_validator(mode="after")
    def detect_body(self) -> "Http":
        """按HTTP正文内容补齐或校正文本报文类型。

        :return: 正文类型与内容一致的请求
        """
        if self.body_kind == "raw":
            self.body_kind = "text"
        if self.body_kind == "form_urlencoded" or self.body is None:
            return self
        if isinstance(self.body, dict):
            self.body_kind = "json"
        elif isinstance(self.body, str):
            kind, self.body = detect_request_body(self.body)
            self.body_kind = "text" if kind == "raw" else kind
        return self


class TcpExtract(DTO):
    """仅支持从响应文本的同名XML元素中提取首组内容。"""

    name: Key = Field(description="存放提取结果的变量名。")
    source: Literal["response text"] = Field(description="从 TCP 响应文本读取。")
    scope: Literal["SOME"] = Field("SOME", description="提取指定 XML 元素的内容。")
    index: int = Field(strict=True, ge=1, le=1, description="取正则表达式的第一个捕获组，填写 1。")
    expr: str = Field(max_length=512, description="单个同名 XML 元素的非贪婪捕获表达式，如 <id>(.*?)</id>。")

    @field_validator("expr")
    @classmethod
    def validate_capture(cls, value: str, info: ValidationInfo) -> str:
        """校验TCP响应提取使用同名元素和单个非贪婪捕获组。

        :param value: 提取表达式
        :param info: 导入上下文
        :return: 支持的原生提取表达式
        :raises ValueError: 表达式超出支持范围
        """
        from applications.mcp.runtime.extractors.regex import PREFIX, extract_regex
        from applications.mcp.services.jmeter.samplers.tcp import XML_CAPTURE

        if info.context and info.context.get("jmeter_import") and value.startswith(PREFIX):
            extract_regex(value, 1, "response text", "", None)
            return value
        if not XML_CAPTURE.fullmatch(value):
            raise ValueError("TCP提取仅支持单个XML元素的内容")
        return value


class Tcp(DTO):
    """保留TCP报文与帧配置，来源主机和端口仅供匹配环境。"""

    request_url: str | None = Field(None, max_length=2048, description="来源 TCP 服务主机，仅用于匹配环境，执行地址由环境配置解析。")
    request_port: str | None = Field(None, max_length=16, description="来源服务端口的字符串形式，与主机一起匹配环境。")
    request_text: str | None = Field(None, description="原始报文文本，可自动识别 JSON、XML 或普通文本，与 request_body 二选一。")
    request_body: dict[str, JsonValue] | None = Field(None, description="JSON 报文对象，与非空 request_text 互斥。")
    request_args_type: Literal["json", "xml", "raw"] = Field("raw", description="报文格式，解析时会根据实际正文校正。")
    tcp_radix: AutoTestTcpRadix | None = Field(None, description="长度头的编码进制，按目标服务的报文约定选择。")
    tcp_radix_length: int | None = Field(None, ge=2, le=10, description="报文长度字段占用的宽度，与 tcp_radix 配套。")
    tcp_datagram_length: AutoTestTcpDatagramLength | None = Field(None, description="计算报文长度时是否计入长度头本身。")
    tcp_request_end_symbol: AutoTestTcpEndSymbol | None = Field(None, description="发送报文时追加的结束符。")
    tcp_response_end_symbol: str | None = Field(None, max_length=64, description="接收响应的结束标记，留空表示不使用该标记。")
    tcp_connect_type: AutoTestTcpConnectType | None = Field(None, description="TCP 连接方式，包括只发送不等待响应的模式。")
    tcp_encoding: str | None = Field(None, max_length=32, description="报文字符编码，按目标服务要求填写。")
    tcp_hex_string: bool | None = Field(None, description="是否按十六进制字符串处理报文。")
    tcp_response_timeout: float | None = Field(None, gt=0, allow_inf_nan=False, description="等待 TCP 响应的超时时间，单位为秒。")
    extract_variables: list[TcpExtract] = Field(
        default_factory=list, max_length=128,
        description="从响应文本提取 XML 元素内容的变量规则。",
    )

    @model_validator(mode="before")
    @classmethod
    def detect_body(cls, data: Any) -> Any:
        """将TCP正文放入与原生报文类型对应的字段。

        :param data: TCP草稿输入
        :return: 仅含当前正文类型所需字段的输入
        :raises ValueError: 同时提交了两种正文
        """
        if not isinstance(data, dict):
            return data
        fields = dict(data)
        if fields.get("request_body") is not None:
            if fields.get("request_text") not in (None, ""):
                raise ValueError("TCP请求不能同时提交对象和文本正文")
            fields.pop("request_text", None)
            fields["request_args_type"] = "json"
        elif isinstance(fields.get("request_text"), str):
            kind, body = detect_request_body(fields["request_text"])
            fields["request_args_type"] = kind
            if kind == "json":
                fields.pop("request_text")
                fields["request_body"] = body
        return fields


# 导入主机和端口不得写入正式脚本，执行时从同应用的环境配置解析。
TCP_NATIVE_FIELDS = Tcp.model_fields.keys() - {"request_url", "request_port"}


class Extract(DTO):
    name: Key = Field(description="提取结果的变量名，同一步骤内保持唯一。")
    source: Source | Literal["request_xml", "response_xml"] = Field(
        description="选择请求或响应的正文、头部或响应状态码，正文按 JSON 或 XML 选择对应来源。",
    )
    scope: Literal["SOME", "ALL"] = Field("SOME", description="默认按 JSONPath 或 XPath 提取部分，仅明确要求整个来源时选 ALL")
    expr: str | None = Field(
        None, max_length=512,
        description="提取部分内容时必填。JSON 或头部用 JSONPath，XML 用 XPath，响应状态码用 $。提取全部时可省略。",
    )
    match: Literal["one", "index"] = Field("one", description=MATCH_DESCRIPTION)
    index: int | None = Field(default=None, ge=0, description=INDEX_DESCRIPTION)

    @model_validator(mode="after")
    def normalize_expression(self) -> "Extract":
        """为整段提取补齐根路径并将常见XPath写法转换为原生相对路径。

        :return: 供样例验证和正式保存共用的规则
        :raises ValueError: 部分提取缺少表达式
        """
        xml = self.source.endswith("_xml")
        if self.scope == "ALL":
            self.expr = "." if xml else "$"
            return self
        if not self.expr or not self.expr.strip():
            raise ValueError("提取部分时请填写提取表达式")
        if not xml:
            return self
        # 平台通过ElementTree查询相对根节点的路径，叶子元素直接返回文本。
        path = self.expr.strip().removesuffix("/text()")
        if path.startswith("//"):
            path = "." + path
        elif path.startswith("/"):
            root, _, child = path[1:].partition("/")
            if not root or "[" in root or root.startswith("@"):
                raise ValueError("请提供相对于根节点的 XPath")
            path = "./" + child if child else "."
        self.expr = path
        return self


class Assertion(DTO):
    assertion_key: Key = Field(description="步骤内唯一的断言标识，供场景覆盖期望值时引用。")
    source: Source = Field(description="选择要检查的请求或响应 JSON、头部或响应状态码。")
    expr: str = Field(min_length=1, max_length=512, description=SOURCE_EXPR_DESCRIPTION)
    op: Name = Field(description="平台断言比较符，如等于、包含、大于或不为空。")
    expected: JsonValue = Field(None, description="固定期望值，保留原始类型。空值判断可省略，不能与 expected_from 同传。")
    expected_from: dict[Literal["value_key"], Key] | None = Field(
        None,
        description="用 value_key 引用本脚本的生成值作为期望，不能引用 field_read 生成值。",
    )


JMX_VARIABLE = re.compile(r"[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}")


class Variable(DTO):
    @field_validator("key", mode="wrap")
    @classmethod
    def imported_name(cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> str:
        """保留受控导入脚本使用的中文变量名。

        :param value: 变量名
        :param handler: 普通草稿校验器
        :param info: 导入上下文
        :return: 验证后的变量名
        """
        if info.context and info.context.get("jmeter_import") and isinstance(value, str) and JMX_VARIABLE.fullmatch(value):
            return value
        return handler(value)

    key: Key = Field(description="脚本初始变量名，后续步骤可用 ${变量名} 引用。")
    value: JsonValue = Field(description="变量初始值，保留原始 JSON 类型。")
    desc: str | None = Field(None, description="变量的业务用途说明。")


class Condition(DTO):
    condition_expr: str = Field(min_length=1, max_length=128, description="比较左侧的表达式，如 ${status}。")
    condition_compare: Name = Field(description="平台条件比较符，如等于、不等于或包含。")
    condition_value: JsonValue = Field(None, description="比较右侧的目标值，可引用变量。")


def _imported_steps(value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> list["Step"]:
    """在受控导入预算内接收处理器展开后的步骤。

    :param value: 原始步骤
    :param handler: 普通草稿校验器
    :param info: 受控导入上下文
    :return: 已验证的步骤
    """
    if info.context and info.context.get("jmeter_import") and isinstance(value, list) and len(value) > 128:
        return _IMPORTED_STEPS.validate_python(value, context=info.context)
    return handler(value)

class Branch(DTO):
    _step_limit = field_validator("steps", mode="wrap")(_imported_steps)

    branch_key: Key = Field(description="同一条件步骤内唯一的分支标识，供编辑时定位。")
    type: Literal["if", "elif", "else"] = Field(description="按 if、elif、else 的顺序排列，首项为 if，可省略后续分支。")
    condition: Condition | None = Field(None, description="if 和 elif 的判断条件，else 省略。")
    steps: list["Step"] = Field(default_factory=list, max_length=128, description="命中该分支后按顺序执行的子步骤。")


class Loop(DTO):
    mode: Literal["count", "list", "dict", "condition", "次数循环", "列表循环", "字典循环", "条件循环"] = Field(
        description="选择按次数、列表、字典或条件循环，分别配合 count、iterable 或 condition。",
    )
    count: int | str | None = Field(None, description="次数循环的执行次数，发布时需为 1 至 100 的整数。")
    iterable: str | None = Field(None, description="列表或字典循环要遍历的变量表达式。")
    condition: Condition | None = Field(None, description="条件循环的判断规则，需同时提供正数 timeout。")
    interval: float | None = Field(default=None, ge=0, le=60, description="两轮循环之间的等待秒数。")
    timeout: float | None = Field(default=None, ge=0, le=300, description="条件循环的超时秒数，用于限制循环时长。")
    on_error: Literal["break", "stop", "continue", "中断循环", "停止整个用例执行", "继续下一次循环"] = Field(
        "stop",
        description="循环出错时中断当前循环、停止整个用例或继续下一轮。",
    )
    index_var: Key | None = Field(None, description="保存当前轮次索引的变量名。")
    key_var: Key | None = Field(None, description="字典循环中保存当前键的变量名。")
    value_var: Key | None = Field(None, description="保存当前列表元素或字典值的变量名。")


class DatabaseQuery(DTO):
    """使用既有数据库配置执行参数化查询。"""

    sql: str = Field(min_length=1, max_length=4096, description="单条只读 SELECT，参数写成完整字符串 '${orderId}'。")
    columns: list[Key] = Field(min_length=1, max_length=24, description="按查询列顺序指定输出变量名，首行用列名_1，行数用列名_#。")
    config_name: Name | None = Field(None, description="用户指定的已有数据库配置名称，重名时需选择环境。")

    @model_validator(mode="after")
    def validate_query(self) -> "DatabaseQuery":
        """检查查询语句和输出列。

        :return: 已验证的查询配置
        :raises ValueError: 不支持的查询或输出列重复
        """
        from applications.mcp.runtime.jdbc_query import bind_select

        if len(set(self.columns)) != len(self.columns):
            raise FieldProblem("columns", "DUPLICATE_OUTPUT_COLUMN", "查询输出列名不能重复，请按查询列顺序重新命名")
        try:
            bind_select(self.sql, "mysql")
        except ValueError:
            raise FieldProblem("sql", "INVALID_SELECT", "仅支持单条只读SELECT，变量需要用单引号单独包裹") from None
        return self


class Step(DTO):
    _step_limit = field_validator("children", mode="wrap")(_imported_steps)

    step_key: Key = Field(description="草稿内唯一的步骤标识，提取、绑定和修订时沿用原值。")
    name: Name = Field(description="步骤树上显示的步骤名称。")
    # 仅在受控的转换结果和完整发布快照中传递，不开放通用工具写入源码。
    jmeter: SkipJsonSchema[dict | None] = None
    kind: Literal["http", "tcp", "public_api_ref", "wait", "loop", "if", "python", "database"] = Field(
        description=(
            "决定步骤内容。http 用 request，tcp 用 tcp，public_api_ref 用 "
            "asset_case_id，wait 用 seconds，loop 用 loop 和 children，if 用 "
            "branches，python 用 python_expression，database 用 database。"
        ),
    )
    skipped: bool = Field(False, description="设为 true 时保留步骤并跳过执行。")
    project_id: PositiveInt | None = Field(None, description="步骤所访问应用的ID，跨应用调用时填写，省略时沿用脚本所属应用。")
    asset_case_id: PositiveInt | None = Field(None, description="已登记的公共 HTTP 接口ID，取自 assets 查询结果中的 case_id。")
    env_ref: Env | None = Field(None, description="已确定的执行环境绑定及配置标识。")
    env_name: EnvironmentName | None = Field(None, description="当前步骤的执行环境名，覆盖草稿默认环境")
    python_expression: str | None = Field(
        None, min_length=1, max_length=4096,
        description="由 AI 根据需求生成 Python 字典表达式，例如 {'city': session_variables.get('name', '').strip()}。禁止导入和外部调用。",
    )
    database: DatabaseQuery | None = Field(None, description="只读查询，复用应用 DB 环境，禁止传入连接凭据。")
    request: Http | None = Field(None, description="HTTP 请求的地址、方法、参数和正文，仅供 http 步骤使用。")
    tcp: Tcp | None = Field(None, description="TCP 步骤的报文、连接、分帧和响应提取配置。")
    extracts: list[Extract] = Field(default_factory=list, max_length=128, description="HTTP 请求或公共接口引用步骤的变量提取规则。")
    assertions: list[Assertion] = Field(default_factory=list, max_length=128, description="HTTP 请求或公共接口引用步骤的断言规则。")
    seconds: float | None = Field(default=None, ge=0, le=300, description="wait 步骤暂停执行的秒数。")
    loop: Loop | None = Field(None, description="loop 步骤的循环方式、退出条件和异常处理。")
    children: list["Step"] = Field(default_factory=list, max_length=128, description="循环体中每轮按顺序执行的子步骤，至少一项。")
    branches: list[Branch] = Field(default_factory=list, max_length=64, description="条件步骤按顺序判断的分支列表。")

    @model_validator(mode="after")
    def validate_fields(self, info: ValidationInfo) -> "Step":
        """检查步骤类型允许携带的字段。

        :param info: 受控导入上下文
        :return: 通过检查的步骤
        :raises ValueError: 节点携带其他类型的字段
        """
        common = {"step_key", "name", "kind", "skipped"}
        allowed = {
            "http": {"project_id", "asset_case_id", "env_ref", "env_name", "request", "extracts", "assertions"},
            "tcp": {"project_id", "env_ref", "env_name", "tcp"},
            "public_api_ref": {"project_id", "asset_case_id", "env_ref", "env_name", "extracts", "assertions"},
            "loop": {"loop", "children"},
            "if": {"branches"},
            "wait": {"seconds"},
            "python": {"python_expression"},
            "database": {"database", "project_id", "env_name", "env_ref"},
        }
        if self.env_ref and (self.env_ref.config_type == "DB") != (self.kind == "database"):
            raise ValueError("环境配置类型与步骤不一致")
        if "jmeter" in self.model_fields_set:
            if not info.context or not info.context.get("jmeter_import") or not self.jmeter:
                raise ValueError("仅允许使用已转换的JMeter步骤")
            allowed["python"] = {"jmeter"}
            allowed["database"] = {"jmeter", "project_id"}
            allowed["http"].add("jmeter")
            allowed["tcp"].add("jmeter")
        elif self.kind == "python":
            from applications.mcp.services.jmeter.scripting.assist import candidate

            if not self.python_expression:
                raise FieldProblem("python_expression", "missing", "请提供Python字典表达式")
            try:
                candidate(self.python_expression, "", True)
            except ValueError as exc:
                reason, hint = _PYTHON_HINTS.get(str(exc), ("PYTHON_UNSUPPORTED", "请使用受支持的Python字典表达式"))
                raise FieldProblem("python_expression", reason, hint) from None
        elif self.kind == "database" and not self.database:
            raise FieldProblem("database", "missing", "请提供数据库查询和输出列")
        invalid = self.model_fields_set - common - allowed[self.kind]
        if invalid:
            raise ValueError("当前步骤类型不支持字段 " + ", ".join(sorted(invalid)))
        return self


class GeneratedTarget(DTO):
    step_key: Key = Field(description="本脚本中接收生成值的 HTTP 步骤标识。")
    part: Literal["body", "header", "query"] = Field(description=TARGET_PART_DESCRIPTION)
    path: str = Field(description=TARGET_PATH_DESCRIPTION)


class Evaluation(DTO):
    when: Literal["case_start", "step_enter", "field_read"] = Field(
        description=(
            "case_start 在用例初始化时生成，step_enter 在进入指定步骤时生成，field_read "
            "在读取单个目标字段时生成。"
        ),
    )
    step_key: Key | None = Field(None, description="step_enter 和 field_read 需指定未跳过的 HTTP 步骤，case_start 省略。")


class GeneratedValue(DTO):
    value_key: Key = Field(description="脚本内唯一的生成值标识，可供断言引用。")
    function: Name = Field(description="从 capabilities 的 functions 目录选择函数名，参数另填 kwargs。")
    kwargs: dict[str, JsonValue] = Field(default_factory=dict, description="按函数签名填写的关键字参数映射，参数值使用字面量。")
    result_type: ValueType = Field(description="函数返回的 JSON 类型，须与函数目录中的 result_type 一致。")
    evaluation: Evaluation = Field(description="指定生成值的计算时机和所在步骤。")
    targets: list[GeneratedTarget] = Field(
        min_length=1, max_length=128,
        description="使用生成值的请求字段列表，field_read 只能指定一个目标。",
    )
    variable_name: Key | None = Field(None, description="保存生成结果的变量名，默认使用 value_key。field_read 时省略。")


# 仅受控JMX导入可使用处理器展开容量，普通草稿和非生成步骤仍按原上限校验。
DRAFT_STEP_LIMIT = 256
JMX_EXPANDED_LIMIT = DRAFT_STEP_LIMIT * 2
_IMPORTED_STEPS = TypeAdapter(Annotated[list[Step], Field(max_length=JMX_EXPANDED_LIMIT)])


class Script(DTO):
    _step_limit = field_validator("steps", mode="wrap")(_imported_steps)

    script_key: Key = Field(description="草稿内唯一的脚本标识，用于字段绑定、场景和编辑定位。")
    name: Name = Field(description="发布后显示的脚本名称。")
    project_id: PositiveInt | None = Field(None, description="当前脚本所属的应用ID，省略时沿用草稿所属应用。")
    case_attr: Literal["正案例", "反案例"] | None = Field(None, description="案例属性，未指定时按正案例处理。")
    tag_ids: list[PositiveInt] = Field(
        default_factory=list, max_length=128,
        description="脚本关联的标签ID列表，从对应应用的 tags 结果选择。",
    )
    steps: list[Step] = Field(default_factory=list, max_length=128, description="按执行顺序排列的顶层步骤，可嵌套循环和条件分支。")
    session_variables: list[Variable] = Field(default_factory=list, max_length=128, description="脚本开始时初始化的变量列表。")
    generated_values: list[GeneratedValue] = Field(
        default_factory=list, max_length=128,
        description="运行时调用平台函数生成并写入请求字段的规则列表。",
    )


Branch.model_rebuild()
