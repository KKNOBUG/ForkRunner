"""通过同一组输入模型生成MCP目录与调用校验。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, TypeAdapter

from .draft_schema import NewDraft, RevisionInput, Save, Verify
from .imports import GetImport, GetUpload, Open, Start, Upload

Key = Annotated[str, Field(min_length=1, max_length=255)]
Obj = dict[str, JsonValue]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContextQuery(Arguments):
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
    query: str | None = None
    project_id: PositiveInt | None = None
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


class CopyCase(Arguments):
    action: Literal["copy_case"]
    request_id: Key
    project_id: PositiveInt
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
        "按项目查询脚本、原生步骤树、环境、任务、草稿、运行回执或系统函数目录。",
    ),
    "prepare_script": (
        NewDraft | RevisionInput | CopyCase,
        "scripts.write",
        "创建或修订接口脚本草稿。按执行顺序提供步骤，可附已发送响应，查看提取、断言和下游传值建议。",
    ),
    "verify_script_samples": (
        Verify,
        "scripts.write",
        "按样例离线验证草稿。baseline 登记发布基准，diagnostic 只返回本次检查。",
    ),
    "save_script": (Save, "scripts.write", "按已审阅的修订号和review_id，将草稿发布到原生脚本管理。"),
    "inspect_script_report": (ReportQuery, "reports.read", "查询授权报告及本次运行的失败原因和可引用响应。"),
    "run_script": (
        RunPreview | Submit,
        "scripts.execute",
        "用户要求执行时先预览目标及配置，再凭plan_id提交真实功能测试。",
    ),
    "create_execution_task": (
        TaskPreview | Submit,
        "tasks.write",
        "预览并创建平台任务，返回可在任务管理页查找的标识。",
    ),
    "set_task_schedule": (Schedule, "tasks.schedule", "按已核对的任务配置和预期摘要，启动或停止调度。"),
    "prepare_script_upload": (
        Open | GetUpload | Upload,
        "imports.write",
        "建立上传会话、交接具名字节或查询用户上传的文件。",
    ),
    "start_script_import": (
        Start,
        "imports.write",
        "将已有file_id的Python或JMX静态转换为草稿，查看无法等价转换的项目。",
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
