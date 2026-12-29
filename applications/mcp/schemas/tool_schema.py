"""MCP工具调用参数与统一输出结构。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, model_validator

from applications.mcp.errors import FieldProblem
from enums import AutoTestCaseAttr, AutoTestCaseType

from .common_schema import OperatorInput, ProjectSelection
from .draft_schema import REQUEST_ID_DESCRIPTION, DraftOnly


Key = Annotated[str, Field(min_length=1, max_length=255)]
Obj = dict[str, JsonValue]
_QUERY_KEYS = {
    "task": ("task_id",), "chain": ("chain_id",), "run": ("run_id",), "draft": ("draft_id",),
    "observation": ("draft_id", "observation_id"),
}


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
    config_type: Literal["APP", "DB"] | None = Field(None, description="查 configs 时默认 APP，选择 DB 查看可见的数据库配置。")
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

    @model_validator(mode="after")
    def validate_lookup(self) -> "ContextQuery":
        """校验所选查询类型要求的定位字段。

        :return: 已确认资源标识的查询条件
        :raises FieldProblem: 查询缺少必要标识
        """
        for field in _QUERY_KEYS.get(self.kind, ()):
            if not getattr(self, field):
                raise FieldProblem(field, "missing", f"查询{self.kind}时请填写{field}")
        if self.kind == "configs" and not (self.project_id or self.project_name or self.paso):
            raise FieldProblem("project_id", "missing", "查询配置时请填写project_id、project_name或paso")
        if self.kind == "case" and bool(self.case_id) == bool(self.case_code):
            raise FieldProblem("case_id", "CASE_IDENTIFIER", "请在case_id和case_code中填写一项")
        if self.kind == "cases" and self.case_type and self.case_type not in AutoTestCaseType:
            raise FieldProblem("case_type", "literal_error", "请选择用户脚本、公共脚本或公共接口")
        if self.kind in ("cases", "assets") and self.case_attr and self.case_attr not in AutoTestCaseAttr:
            raise FieldProblem("case_attr", "literal_error", "请选择正案例或反案例")
        return self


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


class ToolFailure(Arguments):
    code: str = Field(description="稳定的工具错误码。")
    message: str = Field(description="可展示给用户的原因及修正提示。")
    retryable: bool = Field(description="是否允许稍后按原参数和原请求键重试。结果未知时先查回执。")
    details: JsonValue = Field(description="字段诊断列表或业务定位信息。参数诊断含path、reason和hint。")


class Result(Arguments):
    ok: bool = Field(description="仅表示工具调用是否完成。建稿看data.state，导入、验证和运行看data.status。")
    data: Obj | None = Field(None, description="业务回执。失败或未完成时请检查issues、reason、message和next_action。")
    error: ToolFailure | None = Field(None, description="工具调用失败时的错误信息。")
