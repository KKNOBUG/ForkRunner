"""脚本草稿、规则与离线样例的结构化输入。"""

from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue, PositiveInt, StringConstraints

from .common_schema import OperatorInput, ProjectSelection
from .step_schema import (
    DTO, INDEX_DESCRIPTION, MATCH_DESCRIPTION, SOURCE_EXPR_DESCRIPTION, TARGET_PART_DESCRIPTION,
    TARGET_PATH_DESCRIPTION, EnvironmentName, Http, Key, Name, Script, Source, ValueType,
)


Revision = Annotated[int, Field(ge=1, strict=True)]
Mode = Literal["single", "collection", "chain"]
DraftOnly = Annotated[bool, Field(strict=True, description="仅用户明确要求只预览、只建草稿或暂不保存时传 true。创建脚本默认直接保存。")]


# 多个输入模型共用的参数说明。
REQUEST_ID_DESCRIPTION = "本次操作的唯一请求键。重试或按提示补充工号、所属应用时复用，发起新操作时换新键。"
EXPECTED_REVISION_DESCRIPTION = "目标草稿当前的 revision，版本冲突时先读取最新草稿。"
SCENE_DESCRIPTION = "对应场景的 scene_key，未区分场景时使用 default。"
ITERATION_DESCRIPTION = "按从外到内的顺序填写循环轮次，从 1 开始，非循环步骤留空。"
QUESTION_ID_DESCRIPTION = "使用当前预览返回的环境问题 question_id，环境回复须单独提交。"
OBSERVATIONS_DESCRIPTION = "将调试捕获、报告明细或直接提供的响应关联到草稿步骤。"
INPUT_HINTS_DESCRIPTION = "标出需推断来源的请求字段，可指定上游步骤帮助匹配。"
FIELD_RULES_DESCRIPTION = "按观察字段配置提取、下游绑定或断言，每条规则至少指定一种用途。"


class Target(DTO):
    script_key: Key = Field(description="接收该值的脚本标识，取自 scripts 中的 script_key。")
    step_key: Key = Field(description="接收该值的 HTTP 步骤标识。")
    part: Literal["body", "header", "query"] = Field(description=TARGET_PART_DESCRIPTION)
    path: str = Field(max_length=1024, description=TARGET_PATH_DESCRIPTION)


class Upstream(DTO):
    script_key: Key = Field(description="提供数据的上游脚本标识，跨脚本传值时使用 chain 模式。")
    step_key: Key = Field(description="提供数据的上游步骤标识，须先于消费步骤执行。")
    source: Source = Field(description="从上游请求或响应的 JSON、头部或状态码中选择数据来源。")
    expr: str = Field(min_length=1, max_length=512, description=SOURCE_EXPR_DESCRIPTION)
    match: Literal["one", "index"] = Field("one", description=MATCH_DESCRIPTION)
    index: int | None = Field(default=None, ge=0, description=INDEX_DESCRIPTION)


class InputRef(DTO):
    input_key: Key = Field(description="引用草稿 inputs 中已声明的输入标识。")


class Input(DTO):
    input_key: Key = Field(description="草稿内唯一的输入标识，供绑定、场景和运行时传值。")
    value_type: ValueType = Field(description="输入值的 JSON 类型，默认值和场景传值须与其一致。")
    required: bool = Field(True, description="执行时是否必须提供此输入。")
    default: JsonValue = Field(None, description="未显式传入该输入时采用的默认值。")


class Binding(DTO):
    binding_key: Key = Field(description="草稿内唯一的绑定标识，用于后续修改或移除。")
    source: Upstream | InputRef = Field(alias="from", description="通过 input_key 引用外部输入，或指定上游脚本、步骤、来源和提取路径。")
    to: Target = Field(description="接收数据的已有请求字段，同一字段只能选一个来源。")
    value_type: ValueType = Field(description="传递值的 JSON 类型，请求头和查询参数只支持标量。")
    origin: Literal["user", "source", "inferred"] = Field("user", description="说明绑定来自用户指定、源脚本还是自动推断。")
    decision: Literal["selected", "proposed", "rejected", "keep_literal"] = Field(
        "selected",
        description="selected 启用绑定，proposed 等待确认，rejected 拒绝绑定，keep_literal 保留原值。",
    )


class ScenarioOverride(DTO):
    to: Target = Field(description="当前场景要覆盖的请求字段。")
    value: JsonValue = Field(description=(
        "仅本场景生效。支持#空字符串、#单个空格、#NULL和#不发送。#NULL在JSON正文为null，在请求头和查询参数为空串。"
        "#不发送删除指定字段，保留原值时省略整条覆盖。"))


class ScenarioExpectation(DTO):
    script_key: Key = Field(description="包含目标断言的脚本标识。")
    step_key: Key = Field(description="包含目标断言的步骤标识。")
    assertion_key: Key = Field(description="需要覆盖期望值的已有断言标识。")
    expected: JsonValue = Field(description="场景断言期望值。支持#空字符串、#单个空格和#NULL。#不发送仅适用于请求。")


class Scenario(DTO):
    scene_key: Key = Field(description="草稿内唯一的场景标识，验证或执行时用它选择场景。")
    name: Name = Field(description="用于展示和区分测试数据场景的名称。")
    inputs: dict[Key, JsonValue] = Field(default_factory=dict, description="本场景的输入值映射，键为已声明的 input_key。")
    overrides: list[ScenarioOverride] = Field(default_factory=list, description="本场景中替换请求字段的规则列表。")
    expectations: list[ScenarioExpectation] = Field(default_factory=list, description="本场景中覆盖已有断言期望值的规则列表。")


class Sample(DTO):
    step_key: Key = Field(description="样例对应的草稿步骤标识。")
    scene_key: Key = Field("default", description=SCENE_DESCRIPTION)
    iteration_path: list[int] = Field(default_factory=list, max_length=16, description=ITERATION_DESCRIPTION)
    request: Http | None = Field(None, description="该步骤的 HTTP 请求样例，用于离线核对实际请求。")
    response: dict[str, JsonValue] | None = Field(None, description="响应样例对象，body 填正文，headers 填响应头映射，status 填状态码。")


class Observation(DTO):
    step_key: Key = Field(description="要关联真实请求或响应的草稿步骤标识。")
    scene_key: Key = Field("default", description=SCENE_DESCRIPTION)
    iteration_path: list[int] = Field(default_factory=list, max_length=16, description=ITERATION_DESCRIPTION)
    source: dict[str, JsonValue] = Field(
        description=(
            "按 kind 选择来源。inline 传 response（body、headers、status），可附 request。"
            "capture 传调试返回的 capture_id。report_detail 同时传 report_code 和 "
            "HTTP 步骤的 detail_id。"
        ),
    )


class Hint(DTO):
    to: Target = Field(description="需要推断数据来源的下游请求字段。")
    meaning: str | None = Field(None, description="目标字段的业务含义，用于说明希望传递的数据。")
    producer_step_key: Key | None = Field(None, description="已知数据来源时指定上游步骤，缩小候选范围。")


class Decision(DTO):
    proposal_id: str = Field(description="当前草稿预览中待处理的依赖建议ID。")
    decision: Literal["accept", "reject", "keep_literal"] = Field(
        description="accept 使用建议来源，reject 拒绝此建议，keep_literal 保留目标字段原值。",
    )


class FieldRule(DTO):
    step_key: Key = Field(description="提供观察数据的步骤标识。")
    observation_id: str | None = Field(None, description="该步骤有多份观察时，指定用于取值的 observation_id。")
    source: Source = Field(description="观察记录中的 JSON 正文、头部或响应状态码来源。")
    expr: str = Field(description=SOURCE_EXPR_DESCRIPTION)
    extract_as: Key | None = Field(None, description="将选中字段提取为指定名称的变量。")
    targets: list[Target] = Field(default_factory=list, description="将选中字段绑定到这些下游请求位置。")
    assertions: list[dict[str, JsonValue]] = Field(
        default_factory=list,
        description=(
            "对选中字段添加断言。每项填写 assertion_key、op 及适用的 expected 或 expected_from，"
            "来源和路径沿用本规则。"
        ),
    )


class NewDraft(DTO, OperatorInput, ProjectSelection):
    request_id: Name = Field(description=REQUEST_ID_DESCRIPTION)
    draft_only: DraftOnly = False
    env_name: EnvironmentName | None = Field(None, description="用户指定的默认执行环境名，独立于报文内的业务字段")
    action: Literal["create"] = Field("create", description="创建脚本草稿并按 draft_only 决定是否自动保存。")
    mode: Mode = Field("single", description="single 保存单个脚本，collection 分别保存多个脚本，chain 串联至少两个脚本并支持跨脚本传值。")
    scripts: list[Script] = Field(
        min_length=1, max_length=32,
        description="脚本数组，含 script_key、name、case_attr 和 steps。HTTP 步骤用 step_key、name、kind=http、request(method,url,body)、extracts。不同应用的步骤传 project_id。",
    )
    inputs: list[Input] = Field(default_factory=list, description="声明可由场景或运行时提供的外部输入。")
    bindings: list[Binding] = Field(default_factory=list, description="把外部输入或上游步骤的值传给下游请求字段。")
    samples: list[Sample] = Field(default_factory=list, description="用于离线验证的请求和响应样例，按步骤、场景和迭代定位。")
    scenarios: list[Scenario] = Field(
        default_factory=list, max_length=128,
        description="按scene_key和name组织场景。overrides覆盖请求字段，可使用#空字符串、#NULL、#单个空格、#不发送。expectations覆盖断言期望。",
    )
    observations: list[Observation] = Field(default_factory=list, description=OBSERVATIONS_DESCRIPTION)
    input_hints: list[Hint] = Field(default_factory=list, description=INPUT_HINTS_DESCRIPTION)
    field_rules: list[FieldRule] = Field(default_factory=list, description=FIELD_RULES_DESCRIPTION)


class Edit(DTO):
    op: Literal[
        "put_script",
        "put_step",
        "put_binding",
        "put_input",
        "put_scenario",
        "put_sample",
        "put_generated_value",
        "exclude_import_issue",
        "remove",
        "move",
        "set_mode",
    ] = Field(
        description=(
            "put 系列按键新增或整体替换元素，remove 删除，move 调整顺序，set_mode 切换脚本模式，"
            "exclude_import_issue 记录排除原因。"
        ),
    )
    key: str = Field(
        max_length=256,
        description=(
            "编辑路径。顶层用 script、binding、input 或 scenario 加 /标识。嵌套用 "
            "step/脚本键/步骤键、generated/脚本键/生成值键或 sample/场景键/步骤键。改模式用 mode，"
            "排除问题用 import_issue/问题ID。"
        ),
    )
    value: JsonValue = Field(
        None,
        description=(
            "put 操作传与 key 对应的完整元素对象，标识须一致。set_mode 传 single、collection 或 "
            "chain，排除导入问题传具体原因。"
        ),
    )
    after_key: Key | None = Field(None, description="move 时填目标容器中的参照元素标识，移到它之后。省略时移至首位。")
    parent: dict[str, Key] | None = Field(
        None,
        description=(
            "新增或移动步骤时指定目标容器。顶层传 script_key，循环传 loop_step_key，分支同时传 "
            "if_step_key 和 branch_key。"
        ),
    )


class EnvironmentNames(DTO):
    """按名称选择环境或确认新增固定地址的配置。"""

    question_id: Name = Field(description=QUESTION_ID_DESCRIPTION)
    env_name: EnvironmentName = Field(description="要匹配或新增配置的执行环境名称。")
    config_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] | None = Field(
        None,
        description="用于匹配已有配置或经用户确认后新增的服务配置名称。",
    )
    confirm_create: bool = Field(False, strict=True, description="仅在用户确认配置名称和新增操作后传 true")
    origin: str | None = Field(default=None, max_length=140, description="环境问题返回的原始服务地址，用于核对本次补充的目标。")


class EnvironmentChoice(DTO):
    """按用户选择的环境绑定和已有配置标识回复。"""

    question_id: Name = Field(description=QUESTION_ID_DESCRIPTION)
    env_id: PositiveInt = Field(description="从本次问题的候选项选择环境绑定ID。")
    config_mode: Name = Field(description="与所选 env_id 属于同一候选项的配置逻辑标识。")


class JmeterEnvironment(DTO):
    """一次补充JMX草稿中未确定的环境或更改待建配置名称。"""

    env_name: EnvironmentName | None = Field(None, description="为未确定的固定目标指定执行环境")
    origins: list[Name] = Field(default_factory=list, max_length=256, description="限定本次选择的服务地址，省略时处理全部待选目标")
    config_names: dict[Name, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]] = Field(
        default_factory=dict, max_length=256, description="以预览中的完整origin为键指定待建服务配置名称"
    )


class RevisionInput(DTO):
    request_id: Name = Field(description=REQUEST_ID_DESCRIPTION)
    draft_only: DraftOnly = False
    action: Literal["revise"] = Field(description="修改已有草稿或回复上一次预览中的问题。")
    draft_id: Name = Field(description="要修订的草稿ID，沿用上次建稿或导入返回值。")
    expected_revision: Revision = Field(description=EXPECTED_REVISION_DESCRIPTION)
    edits: list[Edit] = Field(default_factory=list, max_length=128, description="按顺序应用到同一修订的编辑命令，环境回复须单独提交。")
    observations: list[Observation] = Field(default_factory=list, description=OBSERVATIONS_DESCRIPTION)
    input_hints: list[Hint] = Field(default_factory=list, description=INPUT_HINTS_DESCRIPTION)
    field_rules: list[FieldRule] = Field(default_factory=list, description=FIELD_RULES_DESCRIPTION)
    decisions: list[Decision] = Field(default_factory=list, description="对当前预览中的字段绑定建议逐项确认、拒绝或保留原值。")
    jmeter_environment: JmeterEnvironment | None = Field(None, description="仅用于JMX导入草稿，发布前不写入环境库")
    environment_answer: EnvironmentNames | EnvironmentChoice | None = Field(
        None, description="按 question_id 回复。选择已有配置传 env_id 和 config_mode。确认新增传 env_name、config_name 和 confirm_create=true。"
    )


class Fixture(DTO):
    script_key: Key = Field(description="生成值所属脚本的标识。")
    value_key: Key = Field(description="要固定取值的 generated_values 条目标识。")
    scene_key: Key = Field("default", description=SCENE_DESCRIPTION)
    iteration_path: list[int] = Field(default_factory=list, description=ITERATION_DESCRIPTION)
    occurrence: int = Field(default=0, ge=0, description="同一场景和迭代中的生成序号，当前离线验证读取第 0 次。")
    value: JsonValue = Field(description="本次离线验证用的固定结果，须符合生成函数的类型和取值约束。")


class GeneratorFixtures(DTO):
    clock_at: str | None = Field(None, description="日期时间函数使用的固定时刻，填写含时区偏移的 ISO 8601 字符串。")
    timezone: str | None = Field(None, description="将固定时刻转换到指定时区，如 Asia/Shanghai。")
    values: list[Fixture] = Field(default_factory=list, max_length=2048, description="按脚本、生成值、场景和迭代提供确定的离线结果。")


class Verify(DTO):
    draft_id: Name = Field(description="待离线验证的草稿ID。")
    revision: Revision = Field(description="本次验证针对的草稿修订号，取自草稿预览。")
    purpose: Literal["baseline", "diagnostic"] = Field(
        "baseline",
        description="baseline 登记发布基准，满足自动保存条件时会发布。diagnostic 只返回本次诊断。",
    )
    scene_keys: list[Key] = Field(default_factory=list, description="仅验证列出的场景，省略时根据草稿场景和样例确定。")
    observation_ids: list[str] = Field(default_factory=list, description="用作样例的已登记观察ID，同一步骤在同一场景和迭代中只选一份。")
    samples: list[Sample] = Field(default_factory=list, description="本次补充的离线样例，优先于同一位置的草稿样例和观察。")
    input_values: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="以已声明的 input_key 为键提供验证值，覆盖场景值和默认值。",
    )
    generator_fixtures: GeneratorFixtures = Field(
        default_factory=GeneratorFixtures,
        description="为时间、随机数等生成函数指定可复现的验证条件。",
    )


class Save(DTO):
    request_id: Name = Field(description=REQUEST_ID_DESCRIPTION)
    draft_id: Name = Field(description="要正式发布的草稿ID，已发布的脚本无需再次提交。")
    expected_revision: Revision = Field(description=EXPECTED_REVISION_DESCRIPTION)
    review_id: Name = Field(description="取自当前修订可发布预览的 review_id，修订变化后需重新获取。")
    decision: Literal["confirm"] = Field(description="填写 confirm 确认发布当前预览。")
    acknowledged_issue_ids: list[str] = Field(
        default_factory=list,
        description="填写当前预览中所有 requires_ack 为 true 的 issue_id，不附加其他问题ID。",
    )


def dump(item: DTO) -> dict[str, Any]:
    """序列化输入并保留显式给出的空值。

    :param item: 输入模型
    :return: 使用协议字段名的字典
    """
    return item.model_dump(by_alias=True, exclude_unset=True, mode="json")
