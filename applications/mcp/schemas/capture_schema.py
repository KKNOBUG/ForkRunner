"""页面提交的调试响应样例。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt


class CaptureBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: JsonValue = None
    headers: dict[str, str] = Field(default_factory=dict)
    status: int = Field(ge=100, le=599)


class CaptureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: PositiveInt
    response: CaptureBody
