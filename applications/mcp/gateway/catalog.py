"""通过同一组输入模型生成MCP目录与调用校验。"""

from __future__ import annotations

from typing import Any, get_args

from mcp.types import Tool, ToolAnnotations
from pydantic import TypeAdapter

from applications.mcp.schemas.draft_schema import NewDraft, RevisionInput, Save, Verify
from applications.mcp.schemas.import_schema import GetImport, GetUpload, Open, Start, Upload
from applications.mcp.schemas.tool_schema import (
    ContextQuery, CopyCase, ReportQuery, Result, RunPreview, Schedule, Submit, TaskPreview,
)


TOOLS = {
    "get_script_context": (
        ContextQuery,
        "scripts.read",
        "按所属应用（PASO）查询脚本、原生步骤树、环境、任务、草稿、运行回执或系统函数目录。"
        "按应用建稿时，先用 kind=projects 和 query 搜索名称或 PASO。若返回 question，向用户展示 prompt 并等待选择。"
        "用户回复序号后，用本轮 choices 对应的 project_id 继续，不得把序号当 ID。",
    ),
    "prepare_script": (
        NewDraft | RevisionInput | CopyCase,
        "scripts.write",
        "创建或复制时若返回EMPLOYEE_NO_REQUIRED，先询问用户工号并用原请求键补传employee_no。"
        "自然语言创建、生成或复制脚本默认直接保存为正式脚本，补齐信息后自动保存，无需再问是否保存。"
        "返回 published 时直接报告 cases 中的正式 ID，不再调用 save_script。仅用户要求暂不保存时传 draft_only=true。"
        "按执行顺序提供步骤，可附已发送响应。未指定案例类型时默认正案例。"
        "数据驱动用scenarios，每项含scene_key、name，overrides传to和value，to含script_key、step_key、part和path。"
        "JSON正文用part=body和JSON Pointer，header和query用现有键名。空串用#空字符串，空格用#单个空格，"
        "null用#NULL，不传字段用#不发送，保留原值则省略覆盖。用户只说空值或#空值时先确认空串还是null。"
        "场景断言expectations支持前三种值，#不发送仅用于请求。不要把特殊标记写进原始报文。"
        "需要 Python 处理时，由 AI 生成 kind=python 的 python_expression，只返回字典表达式，"
        "用 session_variables.get 读取变量，支持字符串处理、类型转换、加减、条件表达式和 json.loads/dumps。"
        "查库用 kind=database，database 传 sql 和按顺序排列的 columns，首行用列名_1。"
        "用 get_script_context 的 configs 和 config_type=DB 查已有配置，按 env_name 和 database.config_name 匹配，"
        "或用 env_ref 指定 DB 的 env_id、config_mode。只允许 SELECT，不索取连接密码，不新建 DB。"
        "提取变量用 extracts。未指定范围或给出 JSONPath、XPath 时默认 scope=SOME，"
        "来源分别用 response_json、response_xml。仅明确要求整个返回数据时传 scope=ALL，可省略 expr。"
        "应用只能选已有记录。创建时把执行环境名传给 env_name，保留完整请求 URL。查不到环境也要先建稿。"
        "已有匹配配置自动绑定。缺少配置时询问用户配置名称，确认后用 revise 单独提交 environment_answer，"
        "包含 question_id、env_name、config_name、confirm_create=true。"
        "JMX导入若有jmeter_environments，待建配置随发布创建。用revise单独传jmeter_environment批量指定待选环境或配置名称。",
    ),
    "verify_script_samples": (
        Verify,
        "scripts.write",
        "按样例离线验证草稿。samples每项用step_key定位步骤，数据驱动时加scene_key，可传iteration_path、request和response，勿传script_key。"
        "baseline 登记发布基准，自动保存模式下解除最后一个阻塞项时直接保存并返回 preview.cases。diagnostic 只返回本次检查。",
    ),
    "save_script": (
        Save, "scripts.write",
        "保存尚未发布的草稿或导入结果。使用最新预览的draft_id、revision作为expected_revision、review_id，"
        "decision=confirm。已确认的警告传acknowledged_issue_ids。用户已要求保存且无待确认项时直接保存。"
        "已返回published或正式ID时无需再次调用。",
    ),
    "inspect_script_report": (ReportQuery, "reports.read", "查询授权报告及本次运行的失败原因和可引用响应。"),
    "run_script": (
        RunPreview | Submit,
        "scripts.execute",
        "用户要求执行时先预览目标及配置，再凭plan_id提交真实功能测试。",
    ),
    "create_execution_task": (
        TaskPreview | Submit,
        "tasks.write",
        "预览并创建平台任务。spec 中的所属应用使用 project_id、project_name 或 paso，未指定时先询问用户。",
    ),
    "set_task_schedule": (Schedule, "tasks.schedule", "按已核对的任务配置和预期摘要，启动或停止调度。"),
    "prepare_script_upload": (
        Open | GetUpload | Upload,
        "imports.write",
        "打开会话时若返回EMPLOYEE_NO_REQUIRED，先询问用户工号并用原请求键补传employee_no。"
        "先用action=open、request_id和所属应用建立会话。仅传已有应用的project_id、唯一全名project_name或标识paso之一。"
        "有原始文件字节时用action=upload、新request_id、upload_session_id和files上传，每项含name和content_base64。"
        "无法读取字节时给用户upload_page_url，不要编造文件内容或在聊天中索取令牌。"
        "查询只传action=get和upload_session_id，禁止传request_id或其他参数。ready后将main_file_id作为file_id传给start_script_import。"
        "未指定应用且能读取JMX时，可用唯一的初始变量paso或appPaso选择已有应用。其余情况先确认所属应用。",
    ),
    "start_script_import": (
        Start,
        "imports.write",
        "使用会话返回的project_id和file_id新建草稿。完整导入JMX默认使用Jmeter导入标签，"
        "JMeter CSV默认保留原文，仅在用户要求按平台特殊值转换时传csv_special_values=true。"
        "保留停用步骤并跳过执行。传enabled_only=true可仅导入启用项。仅JMX支持env_name指定整份文件的执行环境。"
        "遇到JMX_AI_REQUIRED时核对原JMX脚本，按其读写和断言语义生成candidates，禁止执行原文。"
        "assistance.jdbc给出原语句和列的名称，按原分支顺序提交jdbc:映射。无法确认分片目标时先问用户，不猜测连接池。"
        "先预览，向用户逐项说明差异并展示pending_candidates，明确同意后才可带approved_import_id重提。"
        "默认从JMX初始变量识别环境，唯一匹配自动复用。查看jmeter_environments并在发布前展示待建配置，预览不写库。"
        "按next_action继续，converted仅表示转换完成。保存时使用回执的review_id，禁止用空revise获取预览。",
    ),
    "get_script_import": (GetImport, "imports.read", "查看导入进度、来源和草稿审阅状态。按next_action继续，勿重复导入。"),
}
IMPORT_NAMES = frozenset({"prepare_script_upload", "start_script_import", "get_script_import"})
_IMPORT_STATUSES = ["queued", "parsing", "converted", "partial", "failed"]
_RESULT_STATES = {
    "prepare_script": ("state", ["needs_input", "ready_for_review", "published"], "仅published表示已保存正式脚本"),
    "prepare_script_upload": ("status", ["waiting", "uploading", "ready"], "ready表示主文件已上传"),
    "start_script_import": ("status", _IMPORT_STATUSES, "converted表示转换完成，partial和failed须查看issues"),
    "get_script_import": ("status", _IMPORT_STATUSES, "queued和parsing尚未完成，partial和failed须查看issues"),
    "verify_script_samples": ("status", ["passed", "failed", "incomplete"], "检查结果见checks，发布状态见preview.state"),
    "run_script": ("status", ["queued", "running", "passed", "partial", "failed", "blocked", "unknown"],
                   "提交后仅passed表示通过，blocked查看reason，unknown按run_id查回执，勿重复提交"),
}
ADAPTERS = {name: TypeAdapter(model) for name, (model, _, _) in TOOLS.items()}
# 目录保留联合协议，调用时仅校验选中的动作，避免混入其他动作的错误。
ACTION_MODELS = {
    name: {action: model for model in get_args(union) for action in get_args(model.model_fields["action"].annotation)}
    for name, (union, _, _) in TOOLS.items() if get_args(union)
}


def tool_scope(name: str, args: dict[str, Any]) -> str:
    """按业务动作解析工具需要的授权范围。

    :param name: 工具名
    :param args: 工具参数
    :return: 权限范围
    """
    if name == "get_script_context" and args.get("kind") in ("task", "tasks"):
        return "tasks.read"
    if name == "verify_script_samples" and args.get("purpose") == "diagnostic":
        return "scripts.read"
    if name == "prepare_script_upload" and args.get("action") == "get":
        return "imports.read"
    return TOOLS[name][1]


_ACTION_DESCRIPTIONS = {
    "prepare_script": "create 建稿，revise 修改或回复问题，copy_case 复制",
    "prepare_script_upload": "open 打开会话，upload 上传文件，get 查询时只传action和upload_session_id",
}


def _action_schema(name: str, schema: dict) -> None:
    """向仅识别顶层参数的客户端展示建稿和上传各操作的输入字段。

    :param name: 工具名
    :param schema: 保留原始联合校验规则的工具协议
    :return: 无
    """
    # Dify 只读取顶层 properties，保留 anyOf 让原有客户端继续按操作校验。
    branches = [schema["$defs"][branch["$ref"].split("/")[-1]] for branch in schema["anyOf"]]
    properties = {key: value for branch in branches for key, value in branch["properties"].items()}
    properties["action"] = {
        "type": "string", "enum": [branch["properties"]["action"]["const"] for branch in branches],
        "description": _ACTION_DESCRIPTIONS[name],
    }
    if name == "prepare_script":
        for field in ("environment_answer", "jmeter_environment"):
            properties[field] = {**properties[field], "type": ["object", "null"]}
    else:
        properties["request_id"] = {
            **properties["request_id"], "description": "仅open和upload必填，两个动作使用不同请求键，重试沿用原键。get禁止传入。",
        }
        # Dify构造文件数组时不会沿顶层定义解析附件引用。
        properties["files"] = {**properties["files"], "items": schema["$defs"]["Attachment"]}
    schema["properties"] = properties
    schema["required"] = sorted(set.intersection(*(set(branch["required"]) for branch in branches)))


def catalog(names: frozenset[str]) -> list[Tool]:
    """按所选门面生成输入输出协议。

    :param names: 当前门面对外提供的工具名
    :return: MCP工具列表
    """
    result = []
    for name, (_, scope, description) in TOOLS.items():
        if name not in names:
            continue
        schema = ADAPTERS[name].json_schema()
        schema["type"] = "object"
        if name in _ACTION_DESCRIPTIONS:
            _action_schema(name, schema)
        output = Result.model_json_schema()
        if name in _RESULT_STATES:
            field, states, meaning = _RESULT_STATES[name]
            output["properties"]["data"]["properties"] = {
                field: {"type": "string", "enum": states, "description": meaning},
                "reason": {"type": "string", "description": "业务失败原因码"},
                "message": {"type": "string", "description": "业务失败说明"},
                "next_action": {"type": "string", "description": "建议的下一步操作"},
            }
        if name in {"start_script_import", "get_script_import"}:
            output["properties"]["data"]["properties"].update({
                "draft_id": {"type": "string", "description": "转换生成的草稿标识"},
                "revision": {"type": "integer", "description": "导入修订号，保存时传给expected_revision"},
                "state": {"type": "string", "description": "草稿状态，published表示已正式保存"},
                "review_id": {"type": "string", "description": "当前可发布修订的审阅标识"},
                "review_issues": {"type": "array", "items": {"type": "object"}, "description": "发布前需处理或确认的问题"},
                "review_steps": {"type": "array", "items": {"type": "object"}, "description": "离线验证所需的步骤名称和step_key"},
            })
        annotations = ToolAnnotations(
            readOnlyHint=scope.endswith(".read"),
            openWorldHint=name
            in {
                "run_script",
                "set_task_schedule",
            },
        )
        result.append(
            Tool(
                name=name,
                description=description,
                inputSchema=schema,
                outputSchema=output,
                annotations=annotations,
            )
        )
    return result
