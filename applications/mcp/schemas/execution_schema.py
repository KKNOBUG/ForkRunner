"""单用例与串联脚本的执行参数和确认请求。"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from applications.autotest.schemas.autotest_step_schema import StepsExecuteConfigBase


class CaseOptions(BaseModel):
    """已登记的执行参数。"""

    model_config = ConfigDict(extra="forbid")
    steps_execute_config: dict[str, StepsExecuteConfigBase] = Field(default_factory=dict)
    initial_inputs: dict[str, Any] = Field(default_factory=dict, max_length=100)
    selected_dataset_names: list[str] = Field(default_factory=list, max_length=100)


class ChainOptions(BaseModel):
    """串联手动运行参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    initial_inputs: dict[str, Any] = Field(default_factory=dict, max_length=100)
    scene_keys: list[str] = Field(default_factory=list, max_length=100)


class CasePreview(BaseModel):
    """已保存脚本的运行设置。"""

    model_config = ConfigDict(extra="forbid")
    case_id: int = Field(gt=0)
    options: CaseOptions = Field(default_factory=CaseOptions)
    all_datasets: bool = False


class CaseSubmit(CasePreview):
    """需要重新核对的单用例运行意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")


class ChainPreview(BaseModel):
    """串联执行预览。"""

    model_config = ConfigDict(extra="forbid")
    chain_id: str = Field(min_length=1, max_length=128)
    options: ChainOptions = Field(default_factory=ChainOptions)


class ChainSubmit(ChainPreview):
    """串联执行的已确认意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")
