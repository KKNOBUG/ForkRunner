"""通过同一组输入模型生成MCP目录与调用校验。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, TypeAdapter

from .draft_schema import DraftOnly, NewDraft, RevisionInput, Save, Verify
from .imports import GetImport, GetUpload, Open, Start, Upload
from .operator_identity import OperatorInput
from .project_selection import ProjectSelection

Key = Annotated[str, Field(min_length=1, max_length=255)]
Obj = dict[str, JsonValue]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContextQuery(Arguments, ProjectSelection):
    kind: Literal[
        "projects",
        "environments",
        "configs",
        "tags",
        "assets",
        "capabilities",
        "drafts",
        "draft",
        "observation",
        "cases",
        "case",
        "tasks",
        "task",
        "chains",
        "chain",
        "run",
    ]
    query: str | None = Field(None, description="搜索关键词。kind=projects 时同时匹配应用名称和 PASO，完整匹配优先")
    case_id: PositiveInt | None = None
    case_code: Key | None = None
    case_type: str | None = None
    case_attr: str | None = None
    tag_ids: list[PositiveInt] | None = None
    task_id: PositiveInt | None = None
    env_id: PositiveInt | None = None
    step_id: PositiveInt | None = None
    draft_id: Key | None = None
    revision: PositiveInt | None = None
    observation_id: Key | None = None
    chain_id: Key | None = None
    run_id: Key | None = None
    family: Literal["functions"] | None = None
    cursor: str | int | None = None
    limit: int = Field(default=20, ge=1, le=100)


class CopyCase(Arguments, OperatorInput, ProjectSelection):
    action: Literal["copy_case"]
    request_id: Key
    draft_only: DraftOnly = False
    case_id: PositiveInt
    expected_case_version: int | str
    name: Key


class RunPreview(Arguments):
    action: Literal["preview"]
    target: Obj
    options: Obj | None = None


class Submit(Arguments):
    action: Literal["submit"]
    plan_id: Key
    request_id: Key


class TaskPreview(Arguments):
    action: Literal["preview"]
    spec: Obj


class Schedule(Arguments):
    action: Literal["start", "stop"]
    request_id: Key
    task_id: PositiveInt
    expected_config_hash: Key


class ReportQuery(Arguments):
    selector: Obj
    only_failed: bool = True
    detail_id: PositiveInt | None = None
    cursor: int | str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class Result(Arguments):
    ok: bool
    data: Obj | None = None
    error: Obj | None = None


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
        "按样例离线验证草稿。baseline 登记发布基准，自动保存模式下解除最后一个阻塞项时直接保存并返回 preview.cases。diagnostic 只返回本次检查。",
    ),
    "save_script": (
        Save, "scripts.write",
        "保存尚未发布的草稿或导入结果。用户已要求创建正式脚本时直接保存，不重复询问。已返回 published 或正式 ID 时无需再次调用。",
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
        "建立上传会话。只接受已有应用的project_id、唯一全名project_name或标识paso。"
        "未指定应用且能读取JMX时，可用唯一的初始变量paso或appPaso选择已有应用。其余情况先确认所属应用。",
    ),
    "start_script_import": (
        Start,
        "imports.write",
        "使用会话返回的project_id和file_id新建草稿。完整导入JMX默认使用Jmeter导入标签，"
        "保留停用步骤并跳过执行。传enabled_only=true可仅导入启用项。仅JMX支持env_name指定整份文件的执行环境。"
        "默认从JMX初始变量识别环境，唯一匹配自动复用。查看jmeter_environments并在发布前展示待建配置，预览不写库。",
    ),
    "get_script_import": (GetImport, "imports.read", "查看导入结果、来源位置、函数映射、草稿版本和待补信息。"),
}
IMPORT_NAMES = frozenset({"prepare_script_upload", "start_script_import", "get_script_import"})
ADAPTERS = {name: TypeAdapter(model) for name, (model, _, _) in TOOLS.items()}


def tool_scope(name: str, args: dict[str, Any]) -> str:
    """按业务动作解析工具需要的授权范围。

    :param name: 工具名
    :param args: 工具参数
    :return: 权限范围
    """
    if name == "get_script_context" and args.get("kind") in {"task", "tasks"}:
        return "tasks.read"
    if name == "verify_script_samples" and args.get("purpose") == "diagnostic":
        return "scripts.read"
    if name == "prepare_script_upload" and args.get("action") == "get":
        return "imports.read"
    return TOOLS[name][1]


def prepare_script_schema(schema: dict) -> None:
    """向仅识别顶层参数的客户端展示脚本编排各操作的输入字段。

    :param schema: 保留原始联合校验规则的工具协议
    :return: 无
    """
    # Dify 只读取顶层 properties，保留 anyOf 让原有客户端继续按操作校验。
    branches = [schema["$defs"][branch["$ref"].split("/")[-1]] for branch in schema["anyOf"]]
    properties = {key: value for branch in branches for key, value in branch["properties"].items()}
    properties["action"] = {
        "type": "string", "enum": [branch["properties"]["action"]["const"] for branch in branches],
        "description": "create 建稿，revise 修改或回复问题，copy_case 复制",
    }
    properties["environment_answer"] = {**properties["environment_answer"], "type": ["object", "null"]}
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
        if name == "prepare_script":
            prepare_script_schema(schema)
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
                outputSchema=Result.model_json_schema(),
                annotations=annotations,
            )
        )
    return result
