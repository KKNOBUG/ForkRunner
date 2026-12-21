"""通过同一组输入模型生成MCP目录与调用校验。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, TypeAdapter

from .draft_schema import REQUEST_ID_DESCRIPTION, DraftOnly, NewDraft, RevisionInput, Save, Verify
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
    ] = Field(
        description=(
            "查询对象。复数形式列出记录，单数形式按标识查详情。assets 查公共接口，configs 查环境配置，"
            "capabilities 查支持能力。"
        ),
    )
    query: str | None = Field(None, description="搜索关键词。kind=projects 时同时匹配应用名称和 PASO，完整匹配优先")
    case_id: PositiveInt | None = Field(None, description="正式用例ID。查 case 详情时与 case_code 二选一，也可用于筛选 cases 或 assets。")
    case_code: Key | None = Field(None, description="平台用例编码。查 case 详情时与 case_id 二选一，也可用于筛选用例列表。")
    case_type: str | None = Field(None, description="筛选用例类型，如用户脚本、公共脚本或公共接口。")
    case_attr: str | None = Field(None, description="按正案例或反案例筛选脚本或接口。")
    tag_ids: list[PositiveInt] | None = Field(None, description="筛选脚本或接口的标签ID列表，取自 tags 查询结果。")
    task_id: PositiveInt | None = Field(None, description="查 task 详情时传入的原生任务ID，可从 tasks 列表获取。")
    env_id: PositiveInt | None = Field(None, description="查 configs 时与 project_id 配合使用的环境绑定ID，取自 environments。")
    step_id: PositiveInt | None = Field(None, description="查 case 详情时定位步骤树中的正式步骤ID。")
    draft_id: Key | None = Field(None, description="查 draft 或 observation 时使用的草稿ID，取自建稿或导入结果。")
    revision: PositiveInt | None = Field(None, description="查草稿或观察记录时指定的修订号，省略时读取当前版本。")
    observation_id: Key | None = Field(None, description="查 observation 时指定的观察记录ID，须属于所选草稿。")
    chain_id: Key | None = Field(None, description="查 chain 详情时使用的串联方案ID，取自发布结果或 chains 列表。")
    run_id: Key | None = Field(None, description="查 run 状态时使用的执行回执ID，由 run_script 提交后返回。")
    family: Literal["functions"] | None = Field(
        None,
        description="kind=capabilities 时传 functions 查询可用生成函数，省略时列出支持能力。",
    )
    cursor: str | int | None = Field(None, description="续查时原样传入上一页的 next_cursor，首次查询省略。")
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的记录数。")


class CopyCase(Arguments, OperatorInput, ProjectSelection):
    action: Literal["copy_case"] = Field(description="从已保存的脚本复制并命名新脚本。")
    request_id: Key = Field(description=REQUEST_ID_DESCRIPTION)
    draft_only: DraftOnly = False
    case_id: PositiveInt = Field(description="要复制的源脚本ID，取自 cases 列表。")
    expected_case_version: int | str = Field(description="源脚本详情中的 case_version，版本变化后需重新查询。")
    name: Key = Field(description="复制后新脚本的名称。")


class RunPreview(Arguments):
    action: Literal["preview"] = Field(description="预览运行目标和环境，返回 plan_id，暂不发送业务请求。")
    target: Obj = Field(
        description=(
            "只选一种目标。正式脚本传 case_id，串联方案传 chain_id，任务传 task_id，试发草稿 HTTP "
            "步骤同时传 draft_id、revision 和 step_key。"
        ),
    )
    options: Obj | None = Field(
        None,
        description=(
            "本次运行参数。脚本可传 initial_inputs 初始值映射、selected_dataset_names 场景名列表、"
            "steps_execute_config 步骤配置，后者以步骤ID字符串为键，值含 env_id、config_type、"
            "config_mode。串联可传 initial_inputs 和 scene_keys，草稿试发仅支持 "
            "initial_inputs，任务省略。"
        ),
    )


class Submit(Arguments):
    action: Literal["submit"] = Field(description="提交已核对的预览计划，实际执行测试或创建任务。")
    plan_id: Key = Field(description="本工具 preview 返回的计划ID，须在有效期内原样提交。")
    request_id: Key = Field(description=REQUEST_ID_DESCRIPTION)


class TaskPreview(Arguments):
    action: Literal["preview"] = Field(description="预览任务配置及触发时间，提交计划后才创建停用状态的任务。")
    spec: Obj = Field(
        description=(
            "填写任务名 name、所属应用（project_id、project_name、paso 三选一）和 target，可选 "
            "description。独立脚本的 target 含不重复的 case_ids，可选 "
            "execute_mode（串行执行或并行执行）、dataset_enabled 和 "
            "cases_execute_config。后者按用例ID字符串配置 execute_count、"
            "involve_env_ids、steps_execute_config，步骤ID映射到 env_id、"
            "config_type、config_mode。串联的 target 传 chain_id 和可选的 scene_keys。"
            "定时任务的 schedule 含 task_periodic_expr（执行1次或执行N次）和 task_schedule_expr。"
            "后者填写 trigger_times 时间列表（HH:MM:SS）。单次填 trigger_dates 和 trigger_month，"
            "重复执行填 trigger_cycle（daily、weekly、monthly），按周另填 trigger_weeks（1 至 7），"
            "按月另填 trigger_month（1 至 31）。timezone 仅支持 Asia/Shanghai。"
            "devops_publish_run=true 需配置调度并在创建后启动。"
        ),
    )


class Schedule(Arguments):
    action: Literal["start", "stop"] = Field(description="start 启用后续调度，stop 停止未来的调度触发。")
    request_id: Key = Field(description=REQUEST_ID_DESCRIPTION)
    task_id: PositiveInt = Field(description="要启停的原生任务ID，取自任务创建回执或任务列表。")
    expected_config_hash: Key = Field(description="传入创建回执或最新 task 详情中的 config_hash，配置变更后需重新核对。")


class ReportQuery(Arguments):
    selector: Obj = Field(
        description=(
            "只选一种定位方式。传 report_code 查指定报告，传 run_id 查本次执行，传 task_code 和 "
            "batch_code 查任务批次，或传 case_id 和 latest 查最近手动执行（manual）"
            "或最近手动失败（manual_failed）。"
        ),
    )
    only_failed: bool = Field(True, description="默认只看失败步骤和断言，传 false 包含成功项。")
    detail_id: PositiveInt | None = Field(None, description="查看所选报告中的指定步骤明细，取自报告查询结果。")
    cursor: int | str | None = Field(None, description="继续读取同一组报告明细时原样传入 next_cursor，首次查询省略。")
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的步骤明细数。")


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
        "遇到JMX_AI_REQUIRED时核对原JMX脚本，按其读写和断言语义生成candidates，禁止执行原文。"
        "assistance.jdbc给出原语句和列的名称，按原分支顺序提交jdbc:映射。无法确认分片目标时先问用户，不猜测连接池。"
        "先预览，向用户逐项说明差异并展示pending_candidates，明确同意后才可带approved_import_id重提。"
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
