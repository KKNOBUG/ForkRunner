"""脚本执行记录表"""

from tortoise import fields
from applications.base.services.scaffold import ScaffoldModel
from enums.base_enum_cls import StringEnum
from .git_branch_model import GitBranchModel
from .git_script_model import GitScriptModel


class ScriptExecutionStatus(StringEnum):
    """脚本执行状态枚举"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    CANCELED = "CANCELED"


class ScriptExecutionRecordModel(ScaffoldModel):
    """按执行记录保存脚本版本、提交参数和运行状态，旧记录的参数可为空。"""

    script = fields.ForeignKeyField(
        "models.GitScriptModel", related_name="execution_records", on_delete=fields.RESTRICT, description="脚本ID",
    )
    branch_name = fields.CharField(max_length=255, description="执行时的分支名")
    script_name = fields.CharField(max_length=255, description="执行时的脚本文件名")
    commit_sha = fields.CharField(max_length=64, description="本次执行锁定的提交SHA")
    variables = fields.JSONField(null=True, description="本次执行的脚本参数快照")
    operator_user_id = fields.BigIntField(null=True, description="执行操作人ID，系统触发时为空")
    status = fields.CharEnumField(ScriptExecutionStatus, default=ScriptExecutionStatus.PENDING, description="执行状态")
    created_time = fields.DatetimeField(auto_now_add=True, description="任务提交时间")
    end_time = fields.DatetimeField(null=True, description="任务结束时间")
    log_path = fields.CharField(max_length=1024, null=True, description="日志路径，执行结果文件位于同一目录")
    error_message = fields.TextField(null=True, description="执行失败原因")
    celery_id = fields.CharField(max_length=255, null=True, description="用于追踪的Celery任务ID")

    class Meta:
        """支持按脚本或状态查询执行记录"""

        table = "tbx_script_execution_record"
        table_description = "脚本执行-脚本执行记录表"
        indexes = (("script", "created_time"), ("status", "created_time"))


# 按外键依赖顺序注册模型，避免建表时引用不到
__models__ = (GitBranchModel, GitScriptModel, ScriptExecutionRecordModel)
