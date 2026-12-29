"""原生任务创建与委托调度请求。"""

from pydantic import BaseModel, ConfigDict, Field

from applications.autotest.schemas.autotest_task_schema import AutoTestTaskCreate
from .common_schema import ProjectSelection
from .execution_schema import ChainOptions


class TaskSpec(ProjectSelection):
    """原生任务的创建参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=255)
    target: dict
    schedule: dict | None = None
    devops_publish_run: bool = False
    timezone: str = "Asia/Shanghai"
    description: str | None = Field(default=None, max_length=2048)


class TaskPreview(BaseModel):
    """待运行的原生任务。"""

    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(gt=0)


class TaskSubmit(TaskPreview):
    """包含快照摘要的任务运行意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")


class TaskSchedule(TaskPreview):
    """包含配置摘要的任务启停意图。"""

    expected_config_hash: str = Field(pattern="^[a-f0-9]{64}$")


class ManagedTask(BaseModel):
    """带受托执行绑定的原生任务。"""

    model_config = ConfigDict(extra="forbid")
    native: AutoTestTaskCreate
    chain_id: str | None = Field(default=None, max_length=128)
    chain_options: ChainOptions = Field(default_factory=ChainOptions)
    target_hashes: list[str] = Field(min_length=1, max_length=20)
    plan_id: str | None = Field(default=None, min_length=12, max_length=128)


class TaskReceipt(BaseModel):
    """从已经提交的创建计划恢复任务。"""

    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(min_length=12, max_length=128)
    project_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=255)
