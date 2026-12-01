"""脚本草稿、规则与离线样例的结构化输入。"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Revision = Annotated[int, Field(ge=1, strict=True)]
Source = Literal["request_json", "response_json", "request_headers", "response_headers", "response_status"]
ValueType = Literal["string", "integer", "number", "boolean", "object", "array", "null"]
Mode = Literal["single", "collection", "chain"]


class DTO(BaseModel):
    """拒绝未知字段并保留业务JSON的值类型。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Env(DTO):
    env_id: PositiveInt
    config_type: Literal["APP"] = "APP"
    config_mode: Name


class Http(DTO):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    url: str = Field(min_length=1, max_length=2048)
    headers: dict[str, JsonValue] = Field(default_factory=dict)
    query: dict[str, JsonValue] = Field(default_factory=dict)
    body_kind: Literal["json", "text", "none", "form_urlencoded"] = "none"
    body: JsonValue = None


class Extract(DTO):
    name: Key
    source: Source
    expr: str = Field(min_length=1, max_length=512)
    match: Literal["one", "index"] = "one"
    index: int | None = Field(default=None, ge=0)


class Assertion(DTO):
    assertion_key: Key
    source: Source
    expr: str = Field(min_length=1, max_length=512)
    op: Name
    expected: JsonValue = None
    expected_from: dict[Literal["value_key"], Key] | None = None


class Variable(DTO):
    key: Key
    value: JsonValue
    desc: str | None = None


class Condition(DTO):
    condition_expr: str = Field(min_length=1, max_length=128)
    condition_compare: Name
    condition_value: JsonValue = None


class Branch(DTO):
    branch_key: Key
    type: Literal["if", "elif", "else"]
    condition: Condition | None = None
    steps: list["Step"] = Field(default_factory=list, max_length=128)


class Loop(DTO):
    mode: Literal["count", "list", "dict", "condition", "次数循环", "列表循环", "字典循环", "条件循环"]
    count: int | str | None = None
    iterable: str | None = None
    condition: Condition | None = None
    interval: float | None = Field(default=None, ge=0, le=60)
    timeout: float | None = Field(default=None, ge=0, le=300)
    on_error: Literal["break", "stop", "continue", "中断循环", "停止整个用例执行", "继续下一次循环"] = "stop"
    index_var: Key | None = None
    key_var: Key | None = None
    value_var: Key | None = None


class Step(DTO):
    step_key: Key
    name: Name
    kind: Literal["http", "public_api_ref", "wait", "loop", "if"]
    skipped: bool = False
    project_id: PositiveInt | None = None
    asset_case_id: PositiveInt | None = None
    env_ref: Env | None = None
    request: Http | None = None
    extracts: list[Extract] = Field(default_factory=list, max_length=128)
    assertions: list[Assertion] = Field(default_factory=list, max_length=128)
    seconds: float | None = Field(default=None, ge=0, le=300)
    loop: Loop | None = None
    children: list["Step"] = Field(default_factory=list, max_length=128)
    branches: list[Branch] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_fields(self) -> "Step":
        """检查步骤类型允许携带的字段。

        :return: 通过检查的步骤
        :raises ValueError: 节点携带其他类型的字段
        """
        common = {"step_key", "name", "kind", "skipped"}
        allowed = {
            "http": {"project_id", "asset_case_id", "env_ref", "request", "extracts", "assertions"},
            "public_api_ref": {"project_id", "asset_case_id", "env_ref", "extracts", "assertions"},
            "loop": {"loop", "children"},
            "if": {"branches"},
            "wait": {"seconds"},
        }
        invalid = self.model_fields_set - common - allowed[self.kind]
        if invalid:
            raise ValueError("当前步骤类型不支持字段 " + ", ".join(sorted(invalid)))
        return self


class GeneratedTarget(DTO):
    step_key: Key
    part: Literal["body", "header", "query"]
    path: str


class Evaluation(DTO):
    when: Literal["case_start", "step_enter", "field_read"]
    step_key: Key | None = None


class GeneratedValue(DTO):
    value_key: Key
    function: Name
    kwargs: dict[str, JsonValue] = Field(default_factory=dict)
    result_type: ValueType
    evaluation: Evaluation
    targets: list[GeneratedTarget] = Field(min_length=1, max_length=128)
    variable_name: Key | None = None


class Script(DTO):
    script_key: Key
    name: Name
    project_id: PositiveInt | None = None
    case_attr: Literal["正案例", "反案例"] | None = None
    tag_ids: list[PositiveInt] = Field(default_factory=list, max_length=128)
    steps: list[Step] = Field(default_factory=list, max_length=128)
    session_variables: list[Variable] = Field(default_factory=list, max_length=128)
    generated_values: list[GeneratedValue] = Field(default_factory=list, max_length=128)


class Target(DTO):
    script_key: Key
    step_key: Key
    part: Literal["body", "header", "query"]
    path: str = Field(max_length=1024)


class Upstream(DTO):
    script_key: Key
    step_key: Key
    source: Source
    expr: str = Field(min_length=1, max_length=512)
    match: Literal["one", "index"] = "one"
    index: int | None = Field(default=None, ge=0)


class InputRef(DTO):
    input_key: Key


class Input(DTO):
    input_key: Key
    value_type: ValueType
    required: bool = True
    default: JsonValue = None


class Binding(DTO):
    binding_key: Key
    source: Upstream | InputRef = Field(alias="from")
    to: Target
    value_type: ValueType
    origin: Literal["user", "source", "inferred"] = "user"
    decision: Literal["selected", "proposed", "rejected", "keep_literal"] = "selected"


class ScenarioOverride(DTO):
    to: Target
    value: JsonValue


class ScenarioExpectation(DTO):
    script_key: Key
    step_key: Key
    assertion_key: Key
    expected: JsonValue


class Scenario(DTO):
    scene_key: Key
    name: Name
    inputs: dict[Key, JsonValue] = Field(default_factory=dict)
    overrides: list[ScenarioOverride] = Field(default_factory=list)
    expectations: list[ScenarioExpectation] = Field(default_factory=list)


class Sample(DTO):
    step_key: Key
    scene_key: Key = "default"
    iteration_path: list[int] = Field(default_factory=list, max_length=16)
    request: Http | None = None
    response: dict[str, JsonValue] | None = None


class Observation(DTO):
    step_key: Key
    scene_key: Key = "default"
    iteration_path: list[int] = Field(default_factory=list, max_length=16)
    source: dict[str, JsonValue]


class Hint(DTO):
    to: Target
    meaning: str | None = None
    producer_step_key: Key | None = None


class Decision(DTO):
    proposal_id: str
    decision: Literal["accept", "reject", "keep_literal"]


class FieldRule(DTO):
    step_key: Key
    observation_id: str | None = None
    source: Source
    expr: str
    extract_as: Key | None = None
    targets: list[Target] = Field(default_factory=list)
    assertions: list[dict[str, JsonValue]] = Field(default_factory=list)


class NewDraft(DTO):
    request_id: Name
    action: Literal["create"] = "create"
    project_id: PositiveInt
    mode: Mode = "single"
    scripts: list[Script] = Field(min_length=1, max_length=32)
    inputs: list[Input] = Field(default_factory=list)
    bindings: list[Binding] = Field(default_factory=list)
    samples: list[Sample] = Field(default_factory=list)
    scenarios: list[Scenario] = Field(default_factory=list, max_length=128)
    observations: list[Observation] = Field(default_factory=list)
    input_hints: list[Hint] = Field(default_factory=list)
    field_rules: list[FieldRule] = Field(default_factory=list)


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
    ]
    key: str = Field(max_length=256)
    value: JsonValue = None
    after_key: Key | None = None
    parent: dict[str, Key] | None = None


class RevisionInput(DTO):
    request_id: Name
    action: Literal["revise"]
    draft_id: Name
    expected_revision: Revision
    edits: list[Edit] = Field(default_factory=list, max_length=128)
    observations: list[Observation] = Field(default_factory=list)
    input_hints: list[Hint] = Field(default_factory=list)
    field_rules: list[FieldRule] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)


class Fixture(DTO):
    script_key: Key
    value_key: Key
    scene_key: Key = "default"
    iteration_path: list[int] = Field(default_factory=list)
    occurrence: int = Field(default=0, ge=0)
    value: JsonValue


class GeneratorFixtures(DTO):
    clock_at: str | None = None
    timezone: str | None = None
    values: list[Fixture] = Field(default_factory=list, max_length=2048)


class Verify(DTO):
    draft_id: Name
    revision: Revision
    purpose: Literal["baseline", "diagnostic"] = "baseline"
    scene_keys: list[Key] = Field(default_factory=list)
    observation_ids: list[str] = Field(default_factory=list)
    samples: list[Sample] = Field(default_factory=list)
    input_values: dict[str, JsonValue] = Field(default_factory=dict)
    generator_fixtures: GeneratorFixtures = Field(default_factory=GeneratorFixtures)


class Save(DTO):
    request_id: Name
    draft_id: Name
    expected_revision: Revision
    review_id: Name
    decision: Literal["confirm"]
    acknowledged_issue_ids: list[str] = Field(default_factory=list)


def dump(item: DTO) -> dict[str, Any]:
    """序列化输入并保留显式给出的空值。

    :param item: 输入模型
    :return: 使用协议字段名的字典
    """
    return item.model_dump(by_alias=True, exclude_unset=True, mode="json")


Branch.model_rebuild()
